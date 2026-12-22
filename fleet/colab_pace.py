"""Pace the Colab credit pool so that it runs dry at each refill.

Owner, 11 Dec 2026: "ideally I want to see a burn rate where we're running out at the end of each
month, or at least projected to." Most of a monthly grant was still unspent eleven days in.

Three files under ``~/.local/state/colab-runs/`` hold what is known:

* ``balance.jsonl``: one ``{at, balance_cu, rate_per_hour, active}`` row for every balance
  reading (``colab-run usage``, and every routing decision that reads the balance).
* ``refills.jsonl``: ``{at, size_cu}`` for each refill seen: a balance that rose by 500 CU or
  more between two readings.
* ``pace-state.json``: the current state and when it began, so "PUSH for 48 hours" can be said.

``compute_pace`` is pure: target CU/day is ``(balance - end_floor) / days_to_refill``, actual
CU/day is the burn over the last 3 days from the ledger and the balance log, and the state is
``PUSH`` (under 90% of target), ``ON PACE`` or ``EASE`` (over 110%). Routing reads the state;
nothing here starts a session or asks for a GPU.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import datetime as dt
import json
import os
from pathlib import Path
import statistics
from typing import Any, Sequence

from fleet.colab import (
    DEFAULT_END_FLOOR_CU,
    ColabConfig,
    load_ledger,
    utc_now_iso,
)

BALANCE_LOG = "balance.jsonl"
REFILLS_LOG = "refills.jsonl"
PACE_STATE = "pace-state.json"
# A rise of this many CU between two readings is a refill. No job can raise a balance.
REFILL_JUMP_CU = 500.0
# The mid-cycle floor ramps down to the end-of-cycle floor over this many days before a refill.
RAMP_DAYS = 7.0
BURN_WINDOW_DAYS = 3.0
# A balance log shorter than this says nothing about a daily rate yet.
MIN_BALANCE_WINDOW_H = 6.0
PACE_TOLERANCE = 0.10
PUSH_GPU_HINT_AFTER_H = 48.0
# With no refill day known, a cycle is this long from the first reading.
ASSUMED_CYCLE_DAYS = 30
PUSH, ON_PACE, EASE, UNKNOWN = "PUSH", "ON PACE", "EASE", "UNKNOWN"


# --- small file helpers ---

def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def _append_jsonl(path: Path, row: dict[str, Any]) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, separators=(",", ":")) + "\n")
        return True
    except OSError:
        return False


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def parse_iso(raw: Any) -> dt.datetime | None:
    """Aware UTC datetime from an ISO string, or None. A naive time is taken as UTC."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip().replace("Z", "+00:00")
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed.replace(tzinfo=dt.timezone.utc) if parsed.tzinfo is None else parsed.astimezone(dt.timezone.utc)


def add_one_month(moment: dt.datetime) -> dt.datetime:
    """The same day next month (or the month's last day), at the same time."""
    year, month = (moment.year + 1, 1) if moment.month == 12 else (moment.year, moment.month + 1)
    days_in = [31, 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    return moment.replace(year=year, month=month, day=min(moment.day, days_in[month - 1]))


def _num(val: Any) -> float | None:
    return float(val) if isinstance(val, (int, float)) and not isinstance(val, bool) else None


# --- balance log and refill detection ---

def ledger_cu_since(rows: Sequence[dict[str, Any]], since: dt.datetime) -> float:
    """CU spent on ledger rows at or after ``since`` (``run_end`` echoes a stop and is skipped)."""
    total = 0.0
    for row in rows:
        if row.get("event") == "run_end":
            continue
        at = parse_iso(row.get("at"))
        val = _num(row.get("cu_spent"))
        if at is not None and at >= since and val is not None and val > 0:
            total += val
    return total


def detect_refill(
    prev_balance: float | None,
    balance: float | None,
    spend_between_cu: float = 0.0,
    *,
    jump_cu: float = REFILL_JUMP_CU,
) -> float | None:
    """Size in CU of the refill between two readings, or None when there was none.

    A rise of ``jump_cu`` or more is a refill: spending only lowers a balance, so nothing in the
    ledger can account for a rise. Its size is the rise plus whatever was spent while it arrived.
    """
    if prev_balance is None or balance is None:
        return None
    jump = balance - prev_balance
    if jump <= 0 or jump + max(0.0, spend_between_cu) < jump_cu:
        return None
    return round(jump + max(0.0, spend_between_cu), 4)


def append_balance(
    state_dir: Path,
    balance_cu: float,
    rate_per_hour: float | None = None,
    active: int | None = None,
    *,
    at: dt.datetime | None = None,
    ledger_rows: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Append one reading to ``balance.jsonl`` and note a refill if this reading shows one.
    Returns the row, or None when the log could not be written."""
    now = at or dt.datetime.now(dt.timezone.utc)
    rows = read_jsonl(state_dir / BALANCE_LOG)
    prev = rows[-1] if rows else None
    prev_at = parse_iso(prev.get("at")) if prev else None
    prev_bal = _num(prev.get("balance_cu")) if prev else None
    spend = 0.0
    if prev_at is not None:
        spend = ledger_cu_since(load_ledger(state_dir) if ledger_rows is None else ledger_rows, prev_at)
    size = detect_refill(prev_bal, float(balance_cu), spend)
    if size is not None:
        _append_jsonl(state_dir / REFILLS_LOG, {"at": now.isoformat(timespec="seconds"), "size_cu": size})
    row = {
        "at": now.isoformat(timespec="seconds"),
        "balance_cu": round(float(balance_cu), 4),
        "rate_per_hour": rate_per_hour,
        "active": active,
    }
    return row if _append_jsonl(state_dir / BALANCE_LOG, row) else None


def next_refill(
    refills: Sequence[dict[str, Any]],
    *,
    refill_day: int | None,
    first_reading: dt.datetime | None,
    now: dt.datetime,
) -> tuple[dt.datetime, bool]:
    """``(refill moment, assumed)``. The most recent refill seen sets the date: one calendar
    month after it. Before any is seen, ``refill_day`` (day of month) in ``colab.toml`` is used;
    unset, the date is assumed to be 30 days after the first reading, in 30-day cycles."""
    for row in reversed(refills):
        seen = parse_iso(row.get("at"))
        if seen is None:
            continue
        nxt = add_one_month(seen)
        while nxt <= now:
            # The projected refill passed without one being seen: no reading was taken around
            # then, or the grant came late. The next one is a month further on.
            nxt = add_one_month(nxt)
        return nxt, False
    if refill_day is not None:
        day = min(max(int(refill_day), 1), 28)
        this_month = dt.datetime(now.year, now.month, day, tzinfo=dt.timezone.utc)
        nxt_year, nxt_month = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
        next_month = dt.datetime(nxt_year, nxt_month, day, tzinfo=dt.timezone.utc)
        # On the refill day itself the grant is taken as already in the balance.
        return (this_month if this_month > now - dt.timedelta(hours=12) else next_month), False
    start = first_reading or now
    base = start
    nxt = base + dt.timedelta(days=ASSUMED_CYCLE_DAYS)
    while nxt <= now:
        base, nxt = nxt, nxt + dt.timedelta(days=ASSUMED_CYCLE_DAYS)
    return nxt, True


# --- burn and rates from the ledger ---

def balance_burn_per_day(
    rows: Sequence[dict[str, Any]],
    now: dt.datetime,
    *,
    window_days: float = BURN_WINDOW_DAYS,
) -> tuple[float | None, float | None]:
    """``(CU/day, window in days)`` from the balance log: the net fall since the last reading at
    or before the window's start. Rises (a refill) do not count. With no reading that old, the
    window shrinks to the log's own span once that is at least six hours; else None."""
    stamps = [(parse_iso(r.get("at")), _num(r.get("balance_cu"))) for r in rows]
    stamps = [(t, b) for t, b in stamps if t is not None and b is not None]
    if len(stamps) < 2:
        return None, None
    since = now - dt.timedelta(days=window_days)
    base_idx = max((i for i, (t, _b) in enumerate(stamps) if t <= since), default=-1)
    if base_idx < 0:
        base_idx = 0
        window = (now - stamps[0][0]).total_seconds() / 86400.0
        if window * 24.0 < MIN_BALANCE_WINDOW_H:
            return None, None
    elif base_idx == len(stamps) - 1:
        # Every reading is older than the window: nothing was read inside it.
        return None, None
    else:
        window = window_days
    drop = 0.0
    prev = stamps[base_idx][1]
    for _t, bal in stamps[base_idx + 1 :]:
        if bal < prev:
            drop += prev - bal
        prev = bal
    return round(drop / window, 4), window


def _job_rates(rows: Sequence[dict[str, Any]], gpu: str) -> list[float]:
    """CU/hour of each finished run on ``gpu`` that lasted at least 12 minutes."""
    started: dict[str, dt.datetime] = {}
    rates: list[float] = []
    for row in rows:
        at = parse_iso(row.get("at"))
        job = str(row.get("job") or "")
        if at is None or not job:
            continue
        if row.get("event") == "start":
            started[job] = at
        elif row.get("event") == "stop":
            cu = _num(row.get("cu_spent"))
            begin = started.get(job)
            if cu is None or cu <= 0 or begin is None or begin >= at:
                continue
            if str(row.get("gpu") or "CPU").upper() != gpu.upper():
                continue
            hours = (at - begin).total_seconds() / 3600.0
            if hours >= 0.2:
                rates.append(cu / hours)
    return rates


def cu_per_hour_from_ledger(rows: Sequence[dict[str, Any]], gpu: str) -> float | None:
    """Median CU/hour of the ledger's finished runs on ``gpu``, or None when there are too few."""
    rates = _job_rates(rows, gpu)
    if len(rates) < 3:
        return None
    return round(float(statistics.median(rates)), 4)


# --- pace ---

def ramped_floor(balance_floor_cu: float, end_floor_cu: float, days_to_refill: float | None) -> float:
    """The mid-cycle floor, falling linearly to the end floor over the last seven days."""
    hi = max(float(balance_floor_cu), float(end_floor_cu))
    lo = float(end_floor_cu)
    if days_to_refill is None or days_to_refill >= RAMP_DAYS:
        return hi
    return round(lo + (hi - lo) * max(0.0, days_to_refill) / RAMP_DAYS, 4)


@dataclass(frozen=True)
class Pace:
    state: str = UNKNOWN
    balance_cu: float | None = None
    refill_at: str | None = None
    refill_assumed: bool = True
    days_to_refill: float | None = None
    target_cu_per_day: float | None = None
    actual_cu_per_day: float | None = None
    ledger_cu_per_day: float = 0.0
    balance_cu_per_day: float | None = None
    floor_cu: float = DEFAULT_END_FLOOR_CU
    end_floor_cu: float = DEFAULT_END_FLOOR_CU
    # ``actual / target`` while under PUSH (never above 1); routing scales its size thresholds by it.
    shortfall_ratio: float | None = None
    # CU that will be left over at the refill if the burn stays as it is.
    shortfall_cu: float | None = None
    push_hours: float | None = None
    # A reporting scenario only. Keep the budget guard and routing rate conservative.
    account_days_to_floor: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def classify_burn(target: float, actual: float | None) -> str:
    if actual is None:
        return UNKNOWN
    if actual < target * (1.0 - PACE_TOLERANCE):
        return PUSH
    if actual > target * (1.0 + PACE_TOLERANCE) and actual - target > 0.5:
        return EASE
    return ON_PACE


def push_since(state_dir: Path, state: str, now: dt.datetime, *, persist: bool = True) -> dt.datetime | None:
    """When the current state began. ``pace-state.json`` keeps it between calls, so a PUSH that
    routing kept seeing for two days counts as two days old at the next ``colab-run pace``."""
    path = state_dir / PACE_STATE
    since = now
    try:
        stored = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    except (OSError, json.JSONDecodeError):
        stored = None
    if isinstance(stored, dict) and stored.get("state") == state:
        began = parse_iso(stored.get("since"))
        if began is not None and began <= now:
            since = began
    if persist:
        _write_json(path, {"state": state, "since": since.isoformat(timespec="seconds"), "at": now.isoformat(timespec="seconds")})
    return since if state == PUSH else None


def compute_pace(
    cfg: ColabConfig,
    *,
    now: dt.datetime | None = None,
    ledger_rows: Sequence[dict[str, Any]] | None = None,
    balance_rows: Sequence[dict[str, Any]] | None = None,
    refills: Sequence[dict[str, Any]] | None = None,
    persist: bool = True,
) -> Pace:
    """Where the pool stands against a burn that runs it dry at the refill."""
    ref = now or dt.datetime.now(dt.timezone.utc)
    ledger = load_ledger(cfg.state_dir) if ledger_rows is None else list(ledger_rows)
    bal_rows = read_jsonl(cfg.state_dir / BALANCE_LOG) if balance_rows is None else list(balance_rows)
    seen = read_jsonl(cfg.state_dir / REFILLS_LOG) if refills is None else list(refills)

    balance = next((_num(r.get("balance_cu")) for r in reversed(bal_rows) if _num(r.get("balance_cu")) is not None), None)
    if balance is None:
        push_since(cfg.state_dir, UNKNOWN, ref, persist=persist)
        return Pace(
            state=UNKNOWN,
            floor_cu=ramped_floor(cfg.balance_floor_cu, cfg.end_of_cycle_floor_cu, None),
            end_floor_cu=float(cfg.end_of_cycle_floor_cu),
        )

    first = parse_iso(bal_rows[0].get("at")) if bal_rows else None
    refill_at, assumed = next_refill(seen, refill_day=cfg.refill_day, first_reading=first, now=ref)
    days_left = max((refill_at - ref).total_seconds() / 86400.0, 0.0)
    # Under half a day from the refill the whole remainder is the day's target.
    days = max(days_left, 0.5)

    end_floor = float(cfg.end_of_cycle_floor_cu)
    target = round(max(0.0, balance - end_floor) / days, 4)
    since_window = ref - dt.timedelta(days=BURN_WINDOW_DAYS)
    ledger_rate = round(ledger_cu_since(ledger, since_window) / BURN_WINDOW_DAYS, 4)
    bal_rate, _window = balance_burn_per_day(bal_rows, ref)
    candidates = [r for r in (ledger_rate, bal_rate) if r is not None]
    actual = round(max(candidates), 4) if candidates else None

    # Simultaneous jobs can each see the same account balance drop. Interpret
    # that drop once for the forecast, without changing the routing decision.
    floor = ramped_floor(cfg.balance_floor_cu, end_floor, days_left)
    last = next((parse_iso(r.get("at")) for r in reversed(bal_rows)
                 if _num(r.get("balance_cu")) is not None), None)
    fresh = last is not None and dt.timedelta(0) <= ref - last <= dt.timedelta(hours=1)
    account_days = None
    if fresh and balance <= floor:
        account_days = 0.0
    elif fresh and bal_rate is not None and bal_rate > 0:
        account_days = round((balance - floor) / bal_rate, 1)

    state = classify_burn(target, actual)
    began = push_since(cfg.state_dir, state, ref, persist=persist)
    ratio = round(min(1.0, actual / target), 4) if state == PUSH and actual is not None and target > 0 else (0.0 if state == PUSH else None)
    return Pace(
        state=state,
        balance_cu=balance,
        refill_at=refill_at.strftime("%Y-%m-%d"),
        refill_assumed=assumed,
        days_to_refill=round(days_left, 2),
        target_cu_per_day=target,
        actual_cu_per_day=actual,
        ledger_cu_per_day=ledger_rate,
        balance_cu_per_day=bal_rate,
        floor_cu=floor,
        account_days_to_floor=account_days,
        end_floor_cu=end_floor,
        shortfall_ratio=ratio,
        shortfall_cu=round(max(0.0, target - actual), 4) * days if state == PUSH and actual is not None else None,
        push_hours=round((ref - began).total_seconds() / 3600.0, 1) if state == PUSH and began is not None else None,
    )


def effective_floor_cu(cfg: ColabConfig, *, now: dt.datetime | None = None) -> float:
    """The floor a launch must clear now: the mid-cycle floor, or its ramp near the refill."""
    return compute_pace(cfg, now=now, persist=False).floor_cu


def gpu_shortfall(ledger_rows: Sequence[dict[str, Any]], shortfall_cu: float, estimates: dict[str, float]) -> list[dict[str, Any]]:
    """Hours of GPU work the shortfall would pay for, on each GPU named in ``estimates``. The
    rate is the ledger's own where it has runs on that GPU; else the configured estimate."""
    out: list[dict[str, Any]] = []
    for gpu, estimate in estimates.items():
        rate = cu_per_hour_from_ledger(ledger_rows, gpu)
        from_ledger = rate is not None
        rate = rate if rate is not None else float(estimate)
        out.append(
            {
                "gpu": gpu,
                "cu_per_hour": rate,
                "rate_source": "ledger" if from_ledger else "estimate",
                "hours": round(shortfall_cu / rate, 1) if rate > 0 else None,
            }
        )
    return out


def format_pace(pace: Pace, gpu_hours: Sequence[dict[str, Any]] = ()) -> str:
    if pace.state == UNKNOWN or pace.balance_cu is None:
        return "Colab pace: unknown (no balance reading yet; `colab-run usage` takes the first one)"
    refill = f"Refill: {pace.refill_at}" + (" (refill date assumed: 30 days from the first reading)" if pace.refill_assumed else "")
    lines = [
        f"Colab pool: {pace.balance_cu:.2f} CU",
        refill,
        f"Days to refill: {pace.days_to_refill:g}",
        f"Target: {pace.target_cu_per_day:.1f} CU/day to reach the {pace.end_floor_cu:.0f} CU end floor; "
        f"routing estimate (3 d): {pace.actual_cu_per_day:.1f} CU/day (ledger {pace.ledger_cu_per_day:.1f}, balance log "
        + (f"{pace.balance_cu_per_day:.1f})" if pace.balance_cu_per_day is not None else "n/a)")
        + f" -> {pace.state}",
        f"Floor now: {pace.floor_cu:.0f} CU (mid-cycle guard; ramps to the end floor over the last 7 days)",
    ]
    if pace.account_days_to_floor is not None:
        lines.append(
            f"At the observed account rate, about {pace.account_days_to_floor:g} days to today's floor "
            "(no refills or expirations)."
        )
    if pace.balance_cu_per_day is not None and pace.ledger_cu_per_day > pace.balance_cu_per_day:
        lines.append("The ledger can count the same account debit for overlapping jobs.")
    if pace.state == PUSH and pace.push_hours is not None and pace.push_hours >= PUSH_GPU_HINT_AFTER_H and pace.shortfall_cu is not None:
        parts = ", ".join(
            f"{g['hours']:g} h on {g['gpu']} ({g['rate_source']})" for g in gpu_hours if g.get("hours") is not None
        )
        lines.append(
            f"At the routing estimate, the projected surplus above the end floor is {pace.shortfall_cu:.0f} CU. "
            + (f"That covers {parts} of GPU work. " if parts else "")
            + "GPU is opt-in only: colab-run auto --gpu <TYPE> -- <cmd>"
        )
    return "\n".join(lines)
