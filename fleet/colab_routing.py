"""Pure routing logic and host probes for ``offload-target`` (local vs worker vs Colab).

Default stays local: non-opted jobs (``colab_ok=False``) NEVER route to Colab.
When a job opts in (auto-eligible, ``heavy-slot --colab-ok`` or
``HEAVY_SLOT_COLAB_OK=1``), ``decide_route`` answers ``"colab"`` if any of:
  1. local heavy-slot queue has ``>= N`` waiting jobs (configurable ``N``),
  2. this Mac is hot or thermally throttled, or
  3. this Mac is on battery,
  4. the caller's ``HEAVY_SLOT_EST_MIN`` is over ``est_min_threshold``,
  5. the job is big (size bias): its predicted duration or peak memory, from
     ``heavy-slot``'s history of the same command, is over ``size_bias_min`` or
     ``size_bias_rss_mb``, whatever this Mac is doing right now, or
  6. the credit pool is under pace (``pace_state == "PUSH"``): every auto-eligible job goes, or
  7. a warm pool session is up and free (``pool_free``): even a short job starts there in
     seconds, so every auto-eligible job goes.
AND Colab passes budget/floor availability checks, and for 5 and 6 the balance
above the floor covers the job's estimated CU with a margin.

Owner, 11 Dec 2026: "often it's like, oh, the Mac's not busy, so we'll send it to the Mac. But
then subsequently the Mac is busy. So once the job is bigger than a certain size, it should
probably bias towards going there anyway."

Every routing decision can be recorded as a compact JSONL row under
``~/.local/state/fleet/routing-decisions.jsonl`` for observability.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
import datetime as dt
import inspect
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
from typing import Any, Callable, Sequence, Callable, Sequence

from fleet.colab import (
    ColabConfig,
    DEFAULT_CU_PER_HOUR_CPU,
    DEFAULT_EST_MIN_THRESHOLD,
    DEFAULT_HOT_CHIP_C,
    DEFAULT_QUEUE_THRESHOLD,
    DEFAULT_SIZE_BIAS_CU_MARGIN,
    DEFAULT_SIZE_BIAS_MIN,
    DEFAULT_SIZE_BIAS_RSS_MB,
    PACE_FLOOR_MIN,
    PACE_FLOOR_RSS_MB,
    load_ledger,
)
from fleet.colab_guard import daily_cu_spent, log_cached_balance, session_slots_full
from fleet.job_size import SizePrediction, jobs_log_path, predict_size

DEFAULT_DECISION_LOG = Path.home() / ".local/state/fleet/routing-decisions.jsonl"
THROTTLED_STATES = frozenset({"moderate", "heavy", "trapping", "serious", "critical"})
SLOT_POLL_S = 60


@dataclass(frozen=True)
class RoutingConfig:
    queue_threshold: int = DEFAULT_QUEUE_THRESHOLD
    hot_chip_c: float = DEFAULT_HOT_CHIP_C
    est_min_threshold: float = DEFAULT_EST_MIN_THRESHOLD
    size_bias_min: float = DEFAULT_SIZE_BIAS_MIN
    size_bias_rss_mb: float = DEFAULT_SIZE_BIAS_RSS_MB
    size_bias_cu_margin: float = DEFAULT_SIZE_BIAS_CU_MARGIN
    cu_per_hour_cpu: float = DEFAULT_CU_PER_HOUR_CPU

    @classmethod
    def from_colab_config(cls, cfg: ColabConfig) -> "RoutingConfig":
        return cls(
            queue_threshold=max(1, int(cfg.queue_threshold)),
            hot_chip_c=float(cfg.hot_chip_c),
            est_min_threshold=max(0.0, float(cfg.est_min_threshold)),
            size_bias_min=float(cfg.size_bias_min),
            size_bias_rss_mb=float(cfg.size_bias_rss_mb),
            size_bias_cu_margin=float(cfg.size_bias_cu_margin),
            cu_per_hour_cpu=float(cfg.cu_per_hour_cpu),
        )


@dataclass(frozen=True)
class RoutingInputs:
    colab_ok: bool = False
    remote_run: bool = False
    on_battery: bool = False
    chip_c: float | None = None
    thermal: str | None = None
    in_use: bool = False
    locked: bool = False
    queue_waiting: int = 0
    est_min: float | None = None
    local_worker: str | None = None
    colab_available: bool = True
    colab_unavailable_reason: str | None = None
    auto_eligible: bool = False
    eligibility_reason: str | None = None
    # Why auto routing said yes or no for this command, on every row: the classify reason,
    # or why nothing was classified (no command, an explicit opt-in, the kill switch).
    auto_reason: str | None = None
    # Size bias: what ``fleet.job_size`` predicts for this command.
    predicted_min: float | None = None
    predicted_rss_mb: float | None = None
    signature: str | None = None
    # Pace of the credit pool (``fleet.colab_pace``): PUSH, ON PACE, EASE, UNKNOWN or None (not read).
    pace_state: str | None = None
    pace_scale: float | None = None
    # What Colab had when this was decided. A balance of None means the size bias stays off.
    colab_balance_cu: float | None = None
    colab_floor_cu: float | None = None
    colab_daily_ok: bool = True
    session_slots_full: bool = False
    # Would running the job here take this Mac past ``mem_guard_frac`` of its memory?
    mem_would_exceed: bool | None = None
    mem_used_mb: float | None = None
    mem_total_mb: float | None = None
    slot_waited_s: int = 0
    # A warm pool session is up and free (fleet.colab_pool): a job can start on it in seconds.
    pool_free: bool = False


@dataclass(frozen=True)
class RoutingDecision:
    target: str  # "colab" | "<worker>" | "local_gentle" | "local"
    exit_code: int  # 0=offload (worker or colab), 1=stay local, 2=stay local gentle
    reason: str
    triggers: tuple[str, ...] = field(default_factory=tuple)
    size_bias: bool = False

    def stdout_value(self) -> str:
        return self.target if self.exit_code == 0 else ""


def estimated_cu(predicted_min: float | None, cu_per_hour: float) -> float:
    """What a CPU runtime costs for a job of ``predicted_min`` minutes."""
    if predicted_min is None or predicted_min <= 0:
        return 0.0
    return round(predicted_min / 60.0 * max(0.0, float(cu_per_hour)), 4)


def size_thresholds(inputs: RoutingInputs, config: RoutingConfig) -> tuple[float, float]:
    """``(minutes, MB)`` a job must reach for the size bias. Under PUSH they shrink with the
    shortfall (``actual / target``), but not below the floors."""
    if inputs.pace_state == "PUSH" and inputs.pace_scale is not None:
        scale = min(1.0, max(0.0, float(inputs.pace_scale)))
        return (
            max(PACE_FLOOR_MIN, config.size_bias_min * scale),
            max(PACE_FLOOR_RSS_MB, config.size_bias_rss_mb * scale),
        )
    return config.size_bias_min, config.size_bias_rss_mb


def size_trigger(inputs: RoutingInputs, config: RoutingConfig) -> str | None:
    """Why this job is big enough for Colab whatever this Mac is doing, or None."""
    if not (inputs.colab_ok and inputs.auto_eligible):
        return None
    if inputs.pace_state == "PUSH":
        return "pace(PUSH: pool under target, every auto-eligible job goes to Colab)"
    t_min, t_rss = size_thresholds(inputs, config)
    if inputs.predicted_min is not None and inputs.predicted_min >= t_min:
        return f"size(pred {inputs.predicted_min:g} min >= {t_min:g})"
    if inputs.predicted_rss_mb is not None and inputs.predicted_rss_mb >= t_rss:
        return f"size(pred_rss {inputs.predicted_rss_mb:g} MB >= {t_rss:g} MB)"
    return None


def size_covered(inputs: RoutingInputs, config: RoutingConfig) -> bool:
    """The balance above the floor covers the job's estimated CU ``size_bias_cu_margin`` times
    over, and so does today's daily budget. An unread balance is not a yes."""
    if inputs.colab_balance_cu is None or not inputs.colab_daily_ok:
        return False
    est_cu = estimated_cu(inputs.predicted_min, config.cu_per_hour_cpu)
    spare = inputs.colab_balance_cu - float(inputs.colab_floor_cu or 0.0)
    return spare >= est_cu * config.size_bias_cu_margin


def memory_would_exceed(
    predicted_rss_mb: float | None,
    used_mb: float | None,
    total_mb: float | None,
    frac: float,
) -> bool | None:
    """Would this job's predicted peak, on top of what is in use now, pass ``frac`` of RAM?
    None when any of the three is unknown."""
    if predicted_rss_mb is None or used_mb is None or total_mb is None or total_mb <= 0:
        return None
    return (predicted_rss_mb + used_mb) > float(frac) * total_mb


def _heat_flags(inputs: RoutingInputs, config: RoutingConfig) -> tuple[bool, bool, str]:
    """Return ``(hot_effective, throttled, note)``."""
    thermal = (inputs.thermal or "").strip().lower()
    throttled = thermal in THROTTLED_STATES
    hot_raw = (bool(thermal) and thermal != "nominal") or (
        inputs.chip_c is not None and inputs.chip_c > config.hot_chip_c
    )
    parts: list[str] = []
    if inputs.chip_c is not None:
        parts.append(f"chip {inputs.chip_c:g}°C")
    if thermal:
        parts.append(f"thermal {thermal}")
    note = ", ".join(parts)

    # Owner, 10 Nov 2026: when the laptop is locked and unused, mild heat is ignored.
    # Active thermal throttling (heavy/trapping/critical) still counts for Colab relief.
    if hot_raw and not inputs.in_use and inputs.locked:
        hot_effective = False
        note = f"{note}, locked and unused so heat is ignored" if note else "locked and unused"
    else:
        hot_effective = hot_raw
    active_throttle = thermal in {"heavy", "trapping", "serious", "critical"}
    return hot_effective, (throttled and (hot_effective or active_throttle)), note


def decide_route(inputs: RoutingInputs, config: RoutingConfig | None = None) -> RoutingDecision:
    """Pure routing function: decide between local, gentle local, LAN worker, or Colab."""
    cfg = config or RoutingConfig()

    if inputs.remote_run:
        return RoutingDecision(
            target="local",
            exit_code=1,
            reason="running on a worker",
            triggers=(),
        )

    hot, throttled, heat_note = _heat_flags(inputs, cfg)
    queue_full = inputs.queue_waiting >= cfg.queue_threshold

    colab_triggers: list[str] = []
    if queue_full:
        colab_triggers.append(f"queue={inputs.queue_waiting}>={cfg.queue_threshold}")
    if throttled:
        colab_triggers.append(f"throttled({heat_note or 'thermal'})")
    elif hot:
        colab_triggers.append(f"hot({heat_note or 'chip'})")
    if inputs.on_battery:
        colab_triggers.append("on_battery")
    if inputs.est_min is not None and inputs.est_min > cfg.est_min_threshold:
        colab_triggers.append(f"est_min={inputs.est_min:g}>{cfg.est_min_threshold:g}")

    # Size bias and pace: Colab because of what the job is, not because of this Mac's state now.
    # It needs the balance above the floor to cover the job's estimated CU with a margin.
    trigger = size_trigger(inputs, cfg)
    size_bias = bool(trigger) and size_covered(inputs, cfg)
    size_note = ""
    if trigger and not size_bias:
        est = estimated_cu(inputs.predicted_min, cfg.cu_per_hour_cpu)
        what = "today's daily budget" if inputs.colab_balance_cu is not None and not inputs.colab_daily_ok else "the balance above the floor"
        size_note = (
            f"; size bias off: {what} does not cover about {est:g} CU "
            f"x {cfg.size_bias_cu_margin:g} margin"
        )
    if size_bias:
        colab_triggers.append(trigger or "")

    # 7. A warm pool session is free: however short the job, and whatever this Mac is doing,
    #    it starts on Colab in seconds (the session is already booted and tooled).
    if inputs.pool_free and inputs.colab_ok and inputs.auto_eligible:
        colab_triggers.append("warm pool session free")

    # 1. Opted-in Colab routing: ONLY when colab_ok=True AND at least one Colab trigger fires.
    colab_refusal = ""
    if inputs.colab_ok and colab_triggers:
        if inputs.colab_available:
            return RoutingDecision(
                target="colab",
                exit_code=0,
                reason=f"colab-ok and {', '.join(colab_triggers)}; route to colab",
                triggers=tuple(colab_triggers),
                size_bias=size_bias,
            )
        colab_refusal = inputs.colab_unavailable_reason or "colab unavailable"
        if size_bias and inputs.session_slots_full:
            # Every Colab session slot is taken. When the job would not fit in this Mac's memory,
            # ``probe_and_decide`` has already waited for a slot (``slot_waited_s``); either way
            # it runs here at background priority, not at the owner's expense.
            waited = f"waited {inputs.slot_waited_s // 60} min for a Colab slot; " if inputs.slot_waited_s else ""
            if inputs.mem_would_exceed:
                fit = (
                    f"it would take this Mac past its memory limit "
                    f"({inputs.mem_used_mb:g} of {inputs.mem_total_mb:g} MB in use)"
                )
            elif inputs.mem_would_exceed is False:
                fit = "it fits in this Mac's memory"
            else:
                fit = "its memory need is unknown"
            return RoutingDecision(
                target="local_gentle",
                exit_code=2,
                reason=(
                    f"{waited}colab skipped ({colab_refusal}); {trigger}; {fit}, "
                    "so it runs here at background priority"
                ),
                triggers=tuple(colab_triggers),
                size_bias=True,
            )

    # 2. Classic local / LAN worker routing (non-opted jobs, or Colab fallback).
    local_triggers: list[str] = []
    if inputs.in_use:
        local_triggers.append("in use")
    if inputs.on_battery:
        local_triggers.append("on battery")
    if hot:
        local_triggers.append(f"hot ({heat_note})" if heat_note else "hot")

    if not local_triggers:
        suffix = f" ({heat_note})" if heat_note else ""
        if colab_refusal:
            return RoutingDecision(
                target="local",
                exit_code=1,
                reason=f"colab skipped ({colab_refusal}){size_note}; on mains, cool, and idle{suffix}; stay local",
                triggers=tuple(colab_triggers),
                size_bias=size_bias,
            )
        return RoutingDecision(
            target="local",
            exit_code=1,
            reason=f"on mains, cool, and idle{suffix}{size_note}; stay local",
            triggers=(),
        )

    reason_head = ", ".join(local_triggers)
    if colab_refusal:
        reason_head = f"{reason_head}; colab skipped ({colab_refusal})"
    reason_head = f"{reason_head}{size_note}"

    if inputs.local_worker:
        return RoutingDecision(
            target=inputs.local_worker,
            exit_code=0,
            reason=f"{reason_head}; worker {inputs.local_worker}",
            triggers=tuple(local_triggers),
            size_bias=size_bias,
        )

    if inputs.on_battery:
        return RoutingDecision(
            target="local",
            exit_code=1,
            reason=f"{reason_head}, but no worker reachable",
            triggers=tuple(local_triggers),
            size_bias=size_bias,
        )

    return RoutingDecision(
        target="local_gentle",
        exit_code=2,
        reason=f"{reason_head}; no worker free and cool, so run here at background priority",
        triggers=tuple(local_triggers),
        size_bias=size_bias,
    )


def count_heavy_slot_waiting(
    heavy_slot_dir: Path | None = None,
    *,
    check_pid_alive: bool = True,
) -> int:
    """Count live ``state == 'waiting'`` entries under ``heavy-slot/queue/*.json``."""
    base = heavy_slot_dir or Path(
        os.environ.get("HEAVY_SLOT_DIR") or (Path.home() / ".local/state/heavy-slot")
    )
    qdir = base / "queue"
    if not qdir.is_dir():
        return 0
    count = 0
    for entry in qdir.glob("*.json"):
        try:
            obj = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(obj, dict) or obj.get("state") != "waiting":
            continue
        pid = obj.get("pid")
        if check_pid_alive and isinstance(pid, int) and pid > 0:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            except PermissionError:
                pass
        count += 1
    return count


def _probe_on_battery() -> bool:
    try:
        out = subprocess.run(
            ["/usr/bin/pmset", "-g", "ps"],
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        ).stdout
        first = out.splitlines()[0] if out else ""
        return "Battery Power" in first
    except (OSError, subprocess.SubprocessError):
        return False


def _probe_glancebar() -> tuple[float | None, str | None]:
    for cand in (
        Path("/Applications/Glancebar.app/Contents/MacOS/Glancebar"),
        Path.home() / "Applications/Glancebar.app/Contents/MacOS/Glancebar",
    ):
        if cand.is_file() and os.access(cand, os.X_OK):
            try:
                out = subprocess.run(
                    [str(cand), "--sample"],
                    text=True,
                    capture_output=True,
                    timeout=5,
                    check=False,
                ).stdout
            except (OSError, subprocess.SubprocessError):
                return None, None
            chip_m = re.search(r'"chipC"\s*:\s*([0-9.]+)', out)
            th_m = re.search(r'"thermal"\s*:\s*"([a-zA-Z]+)"', out)
            chip_c = float(chip_m.group(1)) if chip_m else None
            thermal = th_m.group(1).lower() if th_m else None
            return chip_c, thermal
    return None, None


def _probe_in_use_and_locked() -> tuple[bool, bool]:
    in_use = False
    locked = False
    try:
        console = subprocess.run(
            ["/usr/bin/stat", "-f", "%Su", "/dev/console"],
            text=True,
            capture_output=True,
            timeout=3,
            check=False,
        ).stdout.strip() or "root"
    except (OSError, subprocess.SubprocessError):
        console = "root"

    idle_s: int | None = None
    try:
        io_hid = subprocess.run(
            ["/usr/sbin/ioreg", "-c", "IOHIDSystem"],
            text=True,
            capture_output=True,
            timeout=3,
            check=False,
        ).stdout
        m = re.search(r"HIDIdleTime\D+(\d+)", io_hid)
        if m:
            idle_s = int(m.group(1)) // 1_000_000_000
    except (OSError, subprocess.SubprocessError):
        pass

    if console not in ("root", "loginwindow") and (idle_s is None or idle_s < 600):
        in_use = True

    try:
        io_root = subprocess.run(
            ["/usr/sbin/ioreg", "-n", "Root", "-d1"],
            text=True,
            capture_output=True,
            timeout=3,
            check=False,
        ).stdout
        if re.search(r'"CGSSessionScreenIsLocked"\s*=\s*Yes', io_root):
            locked = True
    except (OSError, subprocess.SubprocessError):
        pass

    return in_use, locked


def _probe_local_worker(on_battery: bool, heavy_slot_dir: Path | None = None) -> str | None:
    state = heavy_slot_dir or Path(
        os.environ.get("HEAVY_SLOT_DIR") or (Path.home() / ".local/state/heavy-slot")
    )
    try:
        state.mkdir(parents=True, exist_ok=True)
    except OSError:
        state = Path(os.environ.get("TMPDIR", "/tmp")) / "heavy-slot-state"
        state.mkdir(parents=True, exist_ok=True)
    if not os.access(state, os.W_OK):
        state = Path(os.environ.get("TMPDIR", "/tmp")) / "heavy-slot-state"
        state.mkdir(parents=True, exist_ok=True)

    want_args = ["pick"] if on_battery else ["pick", "--ready"]
    suffix = "".join(want_args)
    cache = state / f"offload-probe.{suffix}"
    now = time.time()
    try:
        if cache.is_file() and (now - cache.stat().st_mtime) < 180:
            cached = cache.read_text(encoding="utf-8", errors="replace").strip()
            return cached or None
    except OSError:
        pass

    rr = Path.home() / ".local/bin/remote-run"
    result = ""
    if rr.is_file() and os.access(rr, os.X_OK):
        try:
            proc = subprocess.run(
                [str(rr), *want_args],
                text=True,
                capture_output=True,
                timeout=20,
                check=False,
            )
            if proc.returncode == 0:
                result = proc.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            result = ""
    try:
        cache.write_text(result, encoding="utf-8")
    except OSError:
        pass
    return result or None


def resolve_decision_log_path(config_path: Path | None = None) -> Path:
    env_p = os.environ.get("OFFLOAD_DECISION_LOG")
    if env_p:
        return Path(env_p).expanduser()
    cfg_p = config_path
    if cfg_p is None:
        env_cfg = os.environ.get("COLAB_RUN_CONFIG")
        cfg_p = Path(env_cfg).expanduser() if env_cfg else Path.home() / ".config/fleet/colab.toml"
    if cfg_p.is_file():
        import tomllib

        try:
            raw = tomllib.loads(cfg_p.read_text(encoding="utf-8"))
            routing = raw.get("routing", {}) if isinstance(raw, dict) else {}
            if isinstance(routing, dict) and routing.get("decision_log"):
                return Path(str(routing["decision_log"])).expanduser()
        except (OSError, ValueError):
            pass
    return DEFAULT_DECISION_LOG


def append_routing_decision(
    log_path: Path,
    decision: RoutingDecision,
    inputs: RoutingInputs,
    config: RoutingConfig,
    *,
    label: str = "",
) -> bool:
    """Append one compact JSONL line describing the routing decision."""
    row: dict[str, Any] = {
        "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "host": socket.gethostname().split(".")[0],
        "label": label or os.environ.get("HEAVY_SLOT_LABEL", ""),
        "target": decision.target,
        "exit_code": decision.exit_code,
        "reason": decision.reason,
        "triggers": list(decision.triggers),
        "colab_ok": inputs.colab_ok,
        "queue_waiting": inputs.queue_waiting,
        "queue_threshold": config.queue_threshold,
        "on_battery": inputs.on_battery,
        "chip_c": inputs.chip_c,
        "thermal": inputs.thermal,
        "in_use": inputs.in_use,
        "locked": inputs.locked,
        "local_worker": inputs.local_worker,
        "colab_available": inputs.colab_available,
        "auto_eligible": inputs.auto_eligible,
        "auto_reason": inputs.auto_reason,
        "est_min": inputs.est_min,
        "est_min_threshold": config.est_min_threshold,
        # Size bias and pace, on every row (None when nothing was predicted or read).
        "signature": inputs.signature,
        "predicted_min": inputs.predicted_min,
        "predicted_rss_mb": inputs.predicted_rss_mb,
        "size_bias": decision.size_bias,
        "pace_state": inputs.pace_state,
    }
    if decision.size_bias or inputs.pace_state == "PUSH":
        row["est_cu"] = estimated_cu(inputs.predicted_min, config.cu_per_hour_cpu)
        row["colab_balance_cu"] = inputs.colab_balance_cu
        row["colab_floor_cu"] = inputs.colab_floor_cu
    if inputs.session_slots_full:
        row["session_slots_full"] = True
    if inputs.mem_would_exceed is not None:
        row["mem_would_exceed"] = inputs.mem_would_exceed
        row["mem_used_mb"] = inputs.mem_used_mb
        row["mem_total_mb"] = inputs.mem_total_mb
    if inputs.slot_waited_s:
        row["slot_waited_s"] = inputs.slot_waited_s
    if inputs.pool_free:
        row["pool_free"] = True
    if inputs.eligibility_reason:
        row["eligibility_reason"] = inputs.eligibility_reason
    if inputs.colab_unavailable_reason:
        row["colab_unavailable_reason"] = inputs.colab_unavailable_reason
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, separators=(",", ":")) + "\n")
        return True
    except OSError:
        return False


def _parse_est_min_env() -> float | None:
    raw = os.environ.get("HEAVY_SLOT_EST_MIN")
    if not raw:
        return None
    try:
        val = float(raw.strip())
    except ValueError:
        return None
    return val if val >= 0 else None


def _accepts_estimated_cu(fn: Any) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "estimated_cu" in params or any(p.kind is p.VAR_KEYWORD for p in params.values())


def _ask_colab(fn: Any, cfg: ColabConfig, est_cu: float) -> tuple[bool, str | None]:
    """Ask the availability check, naming the job's estimated CU when it takes one."""
    if fn is None:
        return True, None
    if est_cu > 0 and _accepts_estimated_cu(fn):
        return fn(cfg, estimated_cu=est_cu)
    return fn(cfg)


def _default_warn(message: str) -> None:
    print(f"offload-target: {message}", file=sys.stderr, flush=True)


def await_colab_slot(
    *,
    cfg: ColabConfig,
    availability_fn: Any,
    usage_fn: Any = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    max_wait_min: float,
    poll_s: int = SLOT_POLL_S,
    est_cu: float = 0.0,
    warn: Callable[[str], None] = _default_warn,
    parent_pid: int | None = None,
    reason: str | None = None,
) -> tuple[bool, str | None, int]:
    """Wait for a Colab session slot to free. Returns ``(available, reason, seconds waited)``.

    ``reason`` is the refusal that started the wait; it is what comes back if the wait ends
    with every slot still taken. Each poll takes a fresh usage reading (``usage_fn(cfg)``), so
    it does not sit on the 15 minute cache. It stops as soon as Colab is available, or when the
    refusal is no longer the session limit (the daily budget, say), or at ``max_wait_min``, or
    when the process that asked (``parent_pid``) is gone.
    """
    parent = os.getppid() if parent_pid is None else parent_pid
    max_wait_s = max(0, int(max_wait_min * 60))
    waited = 0
    while waited < max_wait_s:
        if parent > 0:
            try:
                os.kill(parent, 0)
            except ProcessLookupError:
                break
            except OSError:
                pass
        sleep_fn(poll_s)
        waited += poll_s
        if usage_fn is not None:
            usage = usage_fn(cfg)
            active = getattr(usage, "active_assignments", None)
            if active is not None and cfg.max_active_sessions > 0 and active >= cfg.max_active_sessions:
                if waited % 300 == 0:
                    warn(f"still waiting for a Colab session slot ({waited // 60} min)")
                continue
        ok, reason = _ask_colab(availability_fn, cfg, est_cu)
        if ok or not session_slots_full(reason):
            return ok, reason, waited
        if waited % 300 == 0:
            warn(f"still waiting for a Colab session slot ({waited // 60} min)")
    return False, reason, waited


_VM_USED_LABELS = (
    "Pages active",
    "Pages wired down",  # "Pages wired down memory" on newer macOS
    "Pages occupied by compressor",  # "Pages stored in compressor" on older macOS
    "Pages stored in compressor",
)


def parse_vm_stat(text: str) -> tuple[int, float] | None:
    """``(page size in bytes, pages in use)`` from ``vm_stat`` output: active, wired and
    compressor pages, the ones another job cannot simply evict to make room."""
    page_m = re.search(r"page size of (\d+) bytes", text)
    if not page_m:
        return None
    pages = 0.0
    for label in _VM_USED_LABELS:
        m = re.search(r"^" + re.escape(label) + r"[^:\n]*:\s*([\d,]+)\.?\s*$", text, re.MULTILINE)
        if m:
            pages += int(m.group(1).replace(",", ""))
    return int(page_m.group(1)), pages


def probe_memory() -> tuple[float | None, float | None]:
    """``(total MB, used MB)`` of this Mac's memory, or ``(None, None)``. Used is what cannot be
    evicted to make room: on macOS active, wired and compressed pages; on Linux, total minus
    available."""
    total_mb: float | None = None
    try:
        raw = subprocess.run(
            ["/usr/sbin/sysctl", "-n", "hw.memsize"],
            text=True,
            capture_output=True,
            timeout=3,
            check=False,
        ).stdout.strip()
        total_mb = int(raw) / 1_048_576.0
    except (OSError, subprocess.SubprocessError, ValueError):
        total_mb = None
    if total_mb is not None:
        try:
            vm = subprocess.run(
                ["/usr/bin/vm_stat"],
                text=True,
                capture_output=True,
                timeout=3,
                check=False,
            ).stdout
            parsed = parse_vm_stat(vm)
            used_mb = round(parsed[1] * parsed[0] / 1_048_576.0, 1) if parsed and parsed[1] > 0 else None
        except (OSError, subprocess.SubprocessError):
            used_mb = None
        return total_mb, used_mb
    try:
        info: dict[str, int] = {}
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            key, _sep, val = line.partition(":")
            digits = val.strip().split()[0] if val.strip() else ""
            if digits.isdigit():
                info[key.strip()] = int(digits)
        if "MemTotal" in info and "MemAvailable" in info:
            return info["MemTotal"] / 1024.0, (info["MemTotal"] - info["MemAvailable"]) / 1024.0
    except OSError:
        pass
    return None, None


def probe_and_decide(
    *,
    colab_ok: bool,
    cfg: ColabConfig | None = None,
    queue_threshold: int | None = None,
    est_min: float | None = None,
    est_min_threshold: float | None = None,
    auto_eligible: bool = False,
    eligibility_reason: str | None = None,
    auto_reason: str | None = None,
    heavy_slot_dir: Path | None = None,
    colab_availability_fn: Any = None,
    command: Sequence[str] | None = None,
    usage_fn: Any = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    mem_probe_fn: Callable[[], tuple[float | None, float | None]] | None = None,
    warn: Callable[[str], None] = _default_warn,
) -> tuple[RoutingDecision, RoutingInputs, RoutingConfig]:
    """Probe the live host state and evaluate ``decide_route``.

    ``command`` is the job after ``--``. When ``colab_ok``, its size is predicted from
    ``heavy-slot``'s history, the pace of the Colab credit pool is read, and a job that is big
    enough, or a pool that is under pace, asks Colab for a slot whatever this Mac is doing.
    ``usage_fn(cfg)`` takes a live balance reading while waiting for a Colab session slot;
    ``sleep_fn`` and ``mem_probe_fn`` exist so a test can supply its own.
    """
    from fleet.colab_pace import compute_pace, cu_per_hour_from_ledger

    colab_cfg = cfg or ColabConfig.load()
    rcfg = RoutingConfig.from_colab_config(colab_cfg)
    ledger_rate = cu_per_hour_from_ledger(load_ledger(colab_cfg.state_dir), "CPU")
    if ledger_rate is not None:
        # What CPU runtimes have actually cost, once the ledger holds enough of them.
        rcfg = replace(rcfg, cu_per_hour_cpu=ledger_rate)
    if queue_threshold is not None or est_min_threshold is not None:
        rcfg = replace(
            rcfg,
            queue_threshold=max(1, int(queue_threshold)) if queue_threshold is not None else rcfg.queue_threshold,
            est_min_threshold=(
                max(0.0, float(est_min_threshold)) if est_min_threshold is not None else rcfg.est_min_threshold
            ),
        )

    eff_est_min = _parse_est_min_env() if est_min is None else est_min

    common: dict[str, Any] = {
        "est_min": eff_est_min,
        "auto_eligible": auto_eligible,
        "eligibility_reason": eligibility_reason,
        "auto_reason": auto_reason,
        # Read from the pool's own record: nothing is asked of Colab. The job checks that the
        # session is alive when it claims it, and takes a one-shot session if it is not.
        "pool_free": False,
    }
    if os.environ.get("REMOTE_RUN") == "1":
        inputs = RoutingInputs(colab_ok=colab_ok, remote_run=True, **common)
        return decide_route(inputs, rcfg), inputs, rcfg

    if colab_ok:
        from fleet.colab_pool import free_session

        try:
            common["pool_free"] = free_session(colab_cfg) is not None
        except Exception:
            common["pool_free"] = False

    # 1. How big is this job? (history of the same command signature, else the caller's estimate)
    pred = SizePrediction()
    if colab_ok and command:
        pred = predict_size(command, jobs_log_path(heavy_slot_dir), est_min=eff_est_min)
    common.update(predicted_min=pred.predicted_min, predicted_rss_mb=pred.predicted_rss_mb, signature=pred.signature)
    est_cu = estimated_cu(pred.predicted_min, rcfg.cu_per_hour_cpu)

    # 2. Where does the pool stand? A cached reading (15 min old at most) joins the balance log
    #    once, then the pace comes from the log, whatever its age. Nothing here touches the network.
    reading = log_cached_balance(colab_cfg.state_dir) if colab_ok else None
    pace = compute_pace(colab_cfg, persist=False) if colab_ok else None
    common.update(
        pace_state=pace.state if pace is not None else None,
        pace_scale=pace.shortfall_ratio if pace is not None else None,
        colab_floor_cu=pace.floor_cu if pace is not None else None,
        colab_balance_cu=reading.balance_cu if reading is not None else None,
    )

    on_battery = _probe_on_battery()
    chip_c, thermal = _probe_glancebar()
    in_use, locked = _probe_in_use_and_locked()
    queue_waiting = count_heavy_slot_waiting(heavy_slot_dir)

    # Ask Colab only when colab_ok=True and a trigger would use it.
    pre_inputs = RoutingInputs(
        colab_ok=colab_ok,
        on_battery=on_battery,
        chip_c=chip_c,
        thermal=thermal,
        in_use=in_use,
        locked=locked,
        queue_waiting=queue_waiting,
        local_worker=None,
        colab_available=True,
        **common,
    )
    hot_eff, throttled_eff, _ = _heat_flags(pre_inputs, rcfg)
    long_job = eff_est_min is not None and eff_est_min > rcfg.est_min_threshold
    wants_colab = colab_ok and (
        bool(size_trigger(pre_inputs, rcfg))
        or bool(common.get("pool_free"))
        or queue_waiting >= rcfg.queue_threshold
        or throttled_eff
        or hot_eff
        or on_battery
        or long_job
    )

    colab_available = True
    colab_reason: str | None = None
    if wants_colab:
        colab_available, colab_reason = _ask_colab(colab_availability_fn, colab_cfg, est_cu)
        # A live probe just took a reading, or the check read the cache: either way the reading
        # this decision used is in the balance log (once per reading).
        reading = log_cached_balance(colab_cfg.state_dir) or reading
    if pace is not None:
        pace = compute_pace(colab_cfg)  # also records when the current state began
        common.update(
            pace_state=pace.state,
            pace_scale=pace.shortfall_ratio,
            colab_floor_cu=pace.floor_cu,
            colab_balance_cu=reading.balance_cu if reading is not None else None,
            # The daily budget must also cover the estimate for the size bias to apply.
            colab_daily_ok=(
                est_cu <= 0
                or (colab_cfg.daily_budget_cu - daily_cu_spent(load_ledger(colab_cfg.state_dir))) >= est_cu
            ),
        )

    # Probe LAN worker only when needed (not already answered by Colab, and a local trigger exists).
    need_worker = (on_battery or hot_eff or in_use) and not (wants_colab and colab_available)
    worker = _probe_local_worker(on_battery, heavy_slot_dir) if need_worker else None

    slots_full = (not colab_available) and session_slots_full(colab_reason)
    common.update(colab_available=colab_available, colab_unavailable_reason=colab_reason, local_worker=worker)

    mem_total = mem_used = None
    would_exceed: bool | None = None
    waited_s = 0
    held = replace(pre_inputs, session_slots_full=slots_full, **common)
    if slots_full and size_trigger(held, rcfg) and size_covered(held, rcfg):
        # Every Colab session slot is taken. The job waits for one only if running it here would
        # take this Mac past ``mem_guard_frac`` of its memory; otherwise it runs here, gently.
        mem_total, mem_used = (mem_probe_fn or probe_memory)()
        would_exceed = memory_would_exceed(pred.predicted_rss_mb, mem_used, mem_total, colab_cfg.mem_guard_frac)
        if would_exceed:
            warn(
                f"every Colab session slot is taken ({colab_reason}); "
                f"running it here would need {pred.predicted_rss_mb:g} MB on top of {mem_used:g} of "
                f"{mem_total:g} MB, so waiting up to {colab_cfg.size_bias_slot_wait_min:g} min for a slot"
            )
            colab_available, colab_reason, waited_s = await_colab_slot(
                cfg=colab_cfg,
                availability_fn=colab_availability_fn,
                usage_fn=usage_fn,
                sleep_fn=sleep_fn,
                max_wait_min=colab_cfg.size_bias_slot_wait_min,
                est_cu=est_cu,
                warn=warn,
                reason=colab_reason,
            )
            slots_full = (not colab_available) and session_slots_full(colab_reason)
            common.update(colab_available=colab_available, colab_unavailable_reason=colab_reason)
            if waited_s:
                warn("a Colab session slot came free" if colab_available else f"no Colab session slot after {waited_s // 60} min")

    inputs = RoutingInputs(
        colab_ok=colab_ok,
        remote_run=False,
        on_battery=on_battery,
        chip_c=chip_c,
        thermal=thermal,
        in_use=in_use,
        locked=locked,
        queue_waiting=queue_waiting,
        session_slots_full=slots_full,
        mem_would_exceed=would_exceed,
        mem_used_mb=mem_used,
        mem_total_mb=mem_total,
        slot_waited_s=waited_s,
        **common,
    )
    decision = decide_route(inputs, rcfg)
    return decision, inputs, rcfg
