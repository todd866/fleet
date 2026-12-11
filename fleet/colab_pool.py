"""A warm Colab pool: sessions that stay up between jobs, so a short job starts in seconds.

Owner, 11 Dec 2026: "couldn't we just keep an instance spooled up with the right stuff loaded?"

What is here, and what is deliberately not:

* A pool session is a high-memory CPU runtime named ``pool-N``. ``colab-run pool up`` starts
  it and ``colab-run pool down`` stops it. Nothing keeps it alive: Colab deletes a runtime
  when it is idle and caps its life at 12 hours (Colab FAQ), and the pool never runs a
  busy loop against that. A reclaimed session is noticed at the next heartbeat and replaced.
* Its toolchains come from an archive in Google Drive (``MyDrive/colab-runs/pool-cache``):
  elan with the pinned Lean toolchains, Mathlib's built ``.lake`` for each pinned revision,
  rust and a uv cache. An archive is keyed by what the repositories pin
  (``lean-toolchain``, ``lake-manifest.json``, ``rust-toolchain``, ``uv.lock``), so a changed
  pin builds a new one.
* A job on a warm session uploads only what changed since that session's last sync of the
  repository: the same scoped file set ``colab-run auto`` uploads, minus the files whose
  content the session already has. It returns changed files through the same manifest diff
  and leaves the session up. One job runs on a session at a time; when none is free the job
  takes the one-shot path.
* No daemon: every ``colab-run pool`` command, and every pool job, is a heartbeat. A dead
  session is closed in the ledger and rebuilt when the pool is asked for; a session near
  Colab's lifetime limit is recycled between jobs; under ``EASE`` an idle pool goes to 0.

Site values (which repositories to cache, where the token-pool pacer lives, the plan's CU
grant) come from ``colab.toml``. None is in this file.
"""
from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Mapping, Sequence

from fleet.colab import (
    DEFAULT_GPU,
    ColabCLI,
    ColabConfig,
    ColabError,
    UsageInfo,
    cli_detail,
    redact_url_queries,
    append_ledger,
    load_ledger,
    parse_sessions_output,
    save_manifest,
    utc_now_iso,
)
from fleet.colab_pace import EASE, compute_pace

REMOTE_ROOT = "/content/pool"
POOL_DIRNAME = "pool"
STATE_FILE = "state.json"
# A `booting` record older than this was left by a `pool up` that did not finish.
BOOT_TIMEOUT_MIN = 15.0
# Files whose content, taken together, say what a repository pins.
PIN_FILES = ("lean-toolchain", "lake-manifest.json", "rust-toolchain", "rust-toolchain.toml", "uv.lock")
CACHE_STEPS = frozenset({"elan-lean", "rustup-minimal", "uv-install"})
_DEAD_WORDS = ("not found", "no active", "disconnected")


class PoolUnavailable(ColabError):
    """No warm session can take the job: the caller takes the one-shot path instead."""


# --- state ---

def pool_dir(cfg: ColabConfig) -> Path:
    return cfg.state_dir / POOL_DIRNAME


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _parse(raw: Any) -> dt.datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=dt.timezone.utc) if parsed.tzinfo is None else parsed.astimezone(dt.timezone.utc)


def _minutes(raw: Any, now: dt.datetime) -> float:
    """Minutes from the ISO time ``raw`` to ``now``; 0 when ``raw`` is missing or unreadable."""
    at = _parse(raw)
    return max(0.0, (now - at).total_seconds() / 60.0) if at is not None else 0.0


def load_state(cfg: ColabConfig) -> dict[str, Any]:
    path = pool_dir(cfg) / STATE_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    except (OSError, json.JSONDecodeError):
        data = None
    if not isinstance(data, dict):
        data = {}
    sessions = data.get("sessions") if isinstance(data.get("sessions"), dict) else {}
    return {
        "desired": max(0, int(data.get("desired") or 0)),
        "sessions": {k: v for k, v in sessions.items() if isinstance(v, dict)},
    }


def save_state(cfg: ColabConfig, state: Mapping[str, Any]) -> None:
    path = pool_dir(cfg) / STATE_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(state), sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except (OSError, TypeError, ValueError):
        pass


def _lock_path(cfg: ColabConfig, session_id: str) -> Path:
    return pool_dir(cfg) / "locks" / f"{session_id}.lock"


def _pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _lock_free(cfg: ColabConfig, session_id: str) -> bool:
    """No job holds the session: there is no lock, or the lock's process is gone."""
    path = _lock_path(cfg, session_id)
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return True
    try:
        pid = int(raw.split()[0])
    except (IndexError, ValueError):
        pid = None
    if _pid_alive(pid):
        return False
    try:
        os.unlink(path)
    except OSError:
        pass
    return True


# --- the cache ---

def cache_spec(repo: Path) -> dict[str, Any] | None:
    """What ``repo`` pins, as one cache entry. None when the repository does not exist or pins
    nothing the cache holds."""
    try:
        real = repo.expanduser().resolve()
    except OSError:
        return None
    if not real.is_dir():
        return None
    pins: dict[str, str] = {}
    for name in PIN_FILES:
        path = real / name
        if not path.is_file():
            continue
        try:
            pins[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            return None
    if not pins:
        return None
    key = hashlib.sha256(json.dumps(pins, sort_keys=True).encode()).hexdigest()[:12]
    try:
        toolchain = (real / "lean-toolchain").read_text(encoding="utf-8").strip()
    except OSError:
        toolchain = ""
    return {
        "repo": str(real),
        "repo_id": hashlib.sha256(str(real).encode()).hexdigest()[:16],
        "key": key,
        "archive": f"{key}.tar.gz",
        "toolchain": toolchain,
        "lean": "lean-toolchain" in pins or "lake-manifest.json" in pins,
        "rust": "rust-toolchain" in pins or "rust-toolchain.toml" in pins,
        "uv_lock": "uv.lock" in pins,
        "pins": sorted(pins),
    }


def cache_entries(cfg: ColabConfig) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in cfg.pool_cache_repos:
        spec = cache_spec(Path(raw).expanduser())
        if spec is None or spec["key"] in seen:
            continue
        seen.add(spec["key"])
        out.append(spec)
    return out


def _archive_path(cfg: ColabConfig, spec: Mapping[str, Any]) -> str:
    return f"{cfg.drive_mount.rstrip('/')}/{cfg.pool_cache_dir}/{spec['archive']}"


def repo_id_of(git_root: Path | None) -> str:
    return hashlib.sha256(str(git_root.resolve() if git_root else "").encode()).hexdigest()[:16]


def _restore_key(cfg: ColabConfig, cli: ColabCLI, rec: dict[str, Any], spec: Mapping[str, Any]) -> bool:
    """Put the cache entry on the session's home directories. False when its archive is not in
    Drive yet (``colab-run pool up`` builds it)."""
    session = rec["id"]
    key = spec["key"]
    archive = _archive_path(cfg, spec)
    status = cli.exec_code(session, POOL_CACHE_STATUS.format(archive=archive), timeout=300)
    if status.returncode != 0 or "__pool_cache__ exists=true" not in status.stdout.lower():
        return False
    code = POOL_CACHE_RESTORE.format(
        cfg_json=json.dumps({"archive": archive, "stage": f"{REMOTE_ROOT}/cache/{key}", "key": key})
    )
    res = cli.exec_code(session, code, timeout=3600)
    if res.returncode != 0:
        raise ColabError(f"could not restore cache {key} on {session}: {cli_detail(res, 300)}")
    rec.setdefault("cache", {})[key] = {"staged": f"{REMOTE_ROOT}/cache/{key}/lake/packages", "at": utc_now_iso()}
    return True


def _build_cache(cfg: ColabConfig, cli: ColabCLI, rec: dict[str, Any], spec: Mapping[str, Any]) -> None:
    """Build a cache entry on Colab: upload what the repository pins against, bootstrap, and
    write the archive to Drive. The session keeps the tree it built from."""
    from fleet.colab_auto import detect_bootstrap_steps, prepare_auto_bundle

    session = rec["id"]
    repo = Path(spec["repo"])
    bundle = prepare_auto_bundle(repo, cfg, command=["lake", "build"])
    try:
        steps = [
            s for s in detect_bootstrap_steps(bundle.root, "", {"lean", "rust", "uv"}, "") if s["name"] in CACHE_STEPS
        ]
        if not any(s["name"] == "elan-lean" for s in steps):
            raise ColabError(f"{repo.name} pins no Lean toolchain, so there is nothing to cache")
        if spec["uv_lock"]:
            steps.append({"name": "uv-sync", "cwd": "", "script": "uv sync --frozen"})
        res_up = cli.upload(session, str(bundle.tar_path), "/content/pool/cache-build.tar.gz")
        if res_up.returncode != 0:
            raise ColabError(f"cache upload to {session!r} failed: {cli_detail(res_up)}")
        tree = f"{REMOTE_ROOT}/work/{spec['repo_id']}"
        code = POOL_CACHE_BUILD.format(
            cfg_json=json.dumps({"tree": tree, "steps": steps, "archive": _archive_path(cfg, spec)})
        )
        res = cli.exec_code(session, code, timeout=3600)
        if res.returncode != 0:
            raise ColabError(f"could not build cache {spec['key']} on {session}: {cli_detail(res, 300)}")
        rec.setdefault("cache", {})[spec["key"]] = {
            "staged": f"{REMOTE_ROOT}/cache/{spec['key']}/lake/packages",
            "at": utc_now_iso(),
            "built": True,
        }
        # The tree the archive was built from is already synced to this repository.
        rec.setdefault("repos", {})[spec["repo_id"]] = {
            "root": str(repo),
            "manifest": bundle.pre_manifest,
            "synced_at": utc_now_iso(),
            "apply_ok": True,
        }
    finally:
        bundle.cleanup()


def _provision(cfg: ColabConfig, cli: ColabCLI, rec: dict[str, Any], notes: list[str]) -> None:
    """Mount Drive and put every cache entry on a new session."""
    session = rec["id"]
    res = cli.drivemount(session, cfg.drive_mount)
    if res.returncode != 0:
        raise ColabError(f"Google Drive did not mount on {session}: {cli_detail(res, 200)}")
    for spec in cache_entries(cfg):
        if spec["key"] in rec.get("cache", {}):
            continue
        if _restore_key(cfg, cli, rec, spec):
            notes.append(f"restored cache {spec['key']} ({spec['toolchain'] or 'no toolchain'}) on {session}")
            continue
        _build_cache(cfg, cli, rec, spec)
        notes.append(f"built cache {spec['key']} ({spec['toolchain'] or 'no toolchain'}) on {session}")


# --- liveness, lifetime and idle rules ---

def _alive(cli: ColabCLI, session: str) -> bool:
    res = cli.status(session)
    if res.returncode == 0 and not res.timed_out and not any(w in (res.stdout + res.stderr).lower() for w in _DEAD_WORDS):
        return True
    listing = cli.sessions()
    if listing.returncode == 0:
        return any(s.get("session") == session for s in parse_sessions_output(listing.stdout))
    return False


def _record_session_cu(
    cfg: ColabConfig, rec: dict[str, Any], usage: UsageInfo | None, event: str, note: str, now: dt.datetime
) -> None:
    """Write a ledger row for what the session spent outside its jobs since its last row.

    A job's own CU is written by the job. What is left (the session running idle, or booting)
    counts towards the daily budget like any other spend."""
    start = rec.get("balance_start_cu")
    if usage is None or usage.balance_cu is None or not isinstance(start, (int, float)):
        return
    total = round(max(0.0, float(start) - float(usage.balance_cu)), 4)
    delta = round(total - float(rec.get("cu_jobs") or 0.0) - float(rec.get("cu_recorded") or 0.0), 4)
    rec["cu_total"] = total
    if delta <= 0.0005:
        return
    rec["cu_recorded"] = round(float(rec.get("cu_recorded") or 0.0) + delta, 4)
    append_ledger(
        cfg.state_dir,
        {
            "event": event,
            "job": rec["id"],
            "session": rec["id"],
            "gpu": DEFAULT_GPU,
            "auto": True,
            "pool": True,
            "balance": usage.balance_cu,
            "cu_spent": delta,
            "uptime_s": int(_minutes(rec.get("created_at"), now) * 60),
            "note": note,
        },
    )


def _drop_lock(cfg: ColabConfig, session_id: str) -> None:
    try:
        os.unlink(_lock_path(cfg, session_id))
    except OSError:
        pass


def _stop_session(
    cfg: ColabConfig, cli: ColabCLI, session_id: str, rec: dict[str, Any], usage: UsageInfo | None, note: str
) -> None:
    try:
        cli.stop(session_id)
    except Exception:
        pass
    _record_session_cu(cfg, rec, usage, "pool_end", note, _utcnow())
    rec["state"] = "down"
    rec["ended_at"] = utc_now_iso()
    rec["note"] = note
    _drop_lock(cfg, session_id)


def heartbeat(
    cfg: ColabConfig, cli: ColabCLI, state: dict[str, Any], *, usage: UsageInfo | None = None
) -> list[str]:
    """Check every session. A reclaimed one is closed, one past Colab's lifetime limit is
    recycled, and under ``EASE`` an idle session is stopped and the pool scales to 0.

    Stops sessions and starts none; ``pool_up`` brings the pool back to its size. Returns what
    it did, one line each."""
    notes: list[str] = []
    live = {k: v for k, v in state["sessions"].items() if v.get("state") in ("up", "booting")}
    if not live:
        return notes
    now = _utcnow()
    pace = compute_pace(cfg)
    usage = usage or record_usage_quiet(cfg, cli)
    for session_id, rec in sorted(live.items()):
        age = _minutes(rec.get("created_at"), now)
        idle = _minutes(max(str(rec.get("last_job_at") or ""), str(rec.get("created_at") or "")), now)
        if rec.get("state") == "booting" and age < BOOT_TIMEOUT_MIN:
            continue  # another `pool up` is provisioning it
        if not _alive(cli, session_id):
            _stop_session(cfg, cli, session_id, rec, usage, "reclaimed by Colab")
            notes.append(f"{session_id} was reclaimed by Colab and is closed in the ledger")
            continue
        if rec.get("state") == "booting":
            _stop_session(cfg, cli, session_id, rec, usage, "a pool up that did not finish")
            notes.append(f"{session_id} was left half-started and was stopped")
            continue
        if age >= cfg.pool_max_age_min:
            _stop_session(cfg, cli, session_id, rec, usage, f"recycled at {age:.0f} min (limit {cfg.pool_max_age_min:.0f})")
            notes.append(f"{session_id} recycled after {age:.0f} min: Colab's lifetime limit is near")
            continue
        if pace.state == EASE and idle >= cfg.pool_ease_idle_min:
            _stop_session(cfg, cli, session_id, rec, usage, f"EASE, {idle:.0f} min idle")
            state["desired"] = 0
            notes.append(
                f"{session_id} stopped: {idle:.0f} min idle and the credit pool is under EASE; the pool is scaled to 0"
            )
            continue
        rec["last_heartbeat_at"] = now.isoformat(timespec="seconds")
        _record_session_cu(cfg, rec, usage, "pool_heartbeat", "alive", now)
    return notes


def record_usage_quiet(cfg: ColabConfig, cli: ColabCLI) -> UsageInfo | None:
    from fleet.colab_guard import record_usage

    try:
        usage = cli.usage()
    except Exception:
        return None
    return record_usage(cfg.state_dir, usage)


# --- claiming ---

@dataclass
class Claim:
    session_id: str
    rec: dict[str, Any]
    state: dict[str, Any]
    lock: Path


def free_session(cfg: ColabConfig, *, now: dt.datetime | None = None) -> dict[str, Any] | None:
    """A session that is up, free and inside Colab's lifetime limit, from the pool's own state.

    For routing: nothing is asked of Colab. Liveness is checked when the job claims it."""
    now = now or _utcnow()
    for session_id, rec in sorted(load_state(cfg)["sessions"].items()):
        if rec.get("state") != "up" or _minutes(rec.get("created_at"), now) >= cfg.pool_max_age_min:
            continue
        if _lock_free(cfg, session_id):
            return {"id": session_id, "created_at": rec.get("created_at"), "jobs": int(rec.get("jobs") or 0)}
    return None


def claim_session(cfg: ColabConfig, state: Mapping[str, Any] | None = None, *, now: dt.datetime | None = None) -> Claim | None:
    """Take a free session for one job, or None when none is free."""
    now = now or _utcnow()
    state = dict(state) if state is not None else load_state(cfg)
    for session_id, rec in sorted(state["sessions"].items()):
        if rec.get("state") != "up" or _minutes(rec.get("created_at"), now) >= cfg.pool_max_age_min:
            continue
        lock = _lock_path(cfg, session_id)
        try:
            lock.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            continue
        except OSError:
            return None
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(f"{os.getpid()} {now.isoformat(timespec='seconds')}\n")
        return Claim(session_id, rec, state, lock)
    return None


def release(claim: Claim) -> None:
    try:
        os.unlink(claim.lock)
    except OSError:
        pass


# --- up, down, status ---

def pool_cap(cfg: ColabConfig) -> int:
    """The most sessions the pool may hold: ``[pool] max_size`` (at most 2), and never every
    Colab session slot, so one-off jobs always have one."""
    return max(0, min(int(cfg.pool_max_size), 2, int(cfg.max_active_sessions) - 1))


def pool_metrics(ledger_rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """CU the pool has spent and over how many session-hours, from the ledger's ``pool`` rows."""
    cu = cu_jobs = 0.0
    jobs = 0
    hours_by_session: dict[str, float] = {}
    for row in ledger_rows:
        if not row.get("pool"):
            continue
        spent = float(row.get("cu_spent") or 0.0)
        cu += spent
        session = str(row.get("session") or "")
        uptime = row.get("uptime_s")
        if session and isinstance(uptime, (int, float)):
            hours_by_session[session] = max(hours_by_session.get(session, 0.0), float(uptime) / 3600.0)
        if row.get("event") == "pool_job":
            jobs += 1
            cu_jobs += spent
    hours = sum(hours_by_session.values())
    return {
        "cu": round(cu, 4),
        "hours": round(hours, 3),
        "cu_per_hour": round(cu / hours, 4) if hours > 0.005 else None,
        "jobs": jobs,
        "cu_jobs": round(cu_jobs, 4),
    }


def pool_status(cfg: ColabConfig, cli: ColabCLI | None = None, *, check: bool = True) -> dict[str, Any]:
    """Where the pool stands. With ``check`` and a CLI, each session is asked if it is alive
    first (the heartbeat), which also recycles and scales down."""
    state = load_state(cfg)
    notes: list[str] = []
    if check and cli is not None:
        notes = heartbeat(cfg, cli, state)
        save_state(cfg, state)
    now = _utcnow()
    rows = []
    for session_id, rec in sorted(state["sessions"].items()):
        age = _minutes(rec.get("created_at"), now)
        idle = _minutes(max(str(rec.get("last_job_at") or ""), str(rec.get("created_at") or "")), now)
        free = rec.get("state") == "up" and age < cfg.pool_max_age_min and _lock_free(cfg, session_id)
        rows.append(
            {
                "id": session_id,
                "state": rec.get("state", "?"),
                "age_min": round(age, 1),
                "idle_min": round(idle, 1),
                "free": free,
                "jobs": int(rec.get("jobs") or 0),
                "boot_seconds": rec.get("boot_seconds"),
                "cu": rec.get("cu_total", 0.0),
                "repos": sorted(rec.get("repos", {})),
                "cache": sorted(rec.get("cache", {})),
                "note": rec.get("note", ""),
            }
        )
    pace = compute_pace(cfg)
    return {
        "desired": state["desired"],
        "cap": pool_cap(cfg),
        "pace": pace.state,
        "max_age_min": cfg.pool_max_age_min,
        "ease_idle_min": cfg.pool_ease_idle_min,
        "sessions": rows,
        "free": [r["id"] for r in rows if r["free"]],
        "metrics": pool_metrics(load_ledger(cfg.state_dir)),
        "cache": [
            {"key": s["key"], "archive": s["archive"], "toolchain": s["toolchain"], "repo": s["repo"]}
            for s in cache_entries(cfg)
        ],
        "notes": notes,
    }


def pool_up(cfg: ColabConfig, cli: ColabCLI, size: int | None = None) -> dict[str, Any]:
    """Bring the pool to ``size`` sessions (default: the cap), each bootstrapped from Drive."""
    from fleet.colab_guard import check_colab_availability, UploadGuardError

    state = load_state(cfg)
    cap = pool_cap(cfg)
    state["desired"] = cap if size is None else max(0, min(int(size), cap))
    if state["desired"] == 0:
        return _stop_all(cfg, cli, state, "pool down")
    notes = heartbeat(cfg, cli, state)
    save_state(cfg, state)
    pace = compute_pace(cfg)
    if pace.state == EASE:
        notes.append(
            f"the credit pool is under EASE: a session with no job for {cfg.pool_ease_idle_min:g} min is stopped"
        )
    usage = record_usage_quiet(cfg, cli)
    for n in range(1, state["desired"] + 1):
        session_id = f"pool-{n}"
        rec = state["sessions"].get(session_id)
        if rec is not None and rec.get("state") in ("up", "booting"):
            continue
        ok, why = check_colab_availability(cfg)
        if not ok:
            notes.append(f"{session_id} not started: {why}")
            break
        res = cli.new_session(session_id, gpu=DEFAULT_GPU, high_mem=cfg.pool_high_mem)
        if res.returncode != 0:
            notes.append(f"{session_id} not started: could not provision a runtime: {cli_detail(res, 200)}")
            break
        started = time.monotonic()
        state["sessions"][session_id] = {
            "id": session_id,
            "state": "booting",
            "created_at": utc_now_iso(),
            "balance_start_cu": usage.balance_cu if usage is not None else None,
            "jobs": 0,
            "cu_jobs": 0.0,
            "cu_recorded": 0.0,
            "cache": {},
            "repos": {},
        }
        rec = state["sessions"][session_id]
        save_state(cfg, state)
        try:
            _provision(cfg, cli, rec, notes)
            rec["state"] = "up"
            rec["boot_seconds"] = round(time.monotonic() - started, 1)
            notes.append(f"{session_id} is up in {rec['boot_seconds']:.0f} s")
        except (ColabError, UploadGuardError, OSError) as exc:
            detail = redact_url_queries(str(exc))
            notes.append(f"{session_id} could not be provisioned: {detail}")
            _stop_session(cfg, cli, session_id, rec, None, f"provisioning failed: {detail}")
        usage = record_usage_quiet(cfg, cli)
        _record_session_cu(cfg, rec, usage, "pool_heartbeat", "boot", _utcnow())
        save_state(cfg, state)
    save_state(cfg, state)
    return pool_status(cfg, None, check=False) | {"notes": notes}


def _stop_all(cfg: ColabConfig, cli: ColabCLI, state: dict[str, Any], note: str) -> dict[str, Any]:
    live = {k: v for k, v in state["sessions"].items() if v.get("state") in ("up", "booting")}
    usage = record_usage_quiet(cfg, cli) if live else None
    for session_id, rec in sorted(live.items()):
        _stop_session(cfg, cli, session_id, rec, usage, note)
    state["desired"] = 0
    save_state(cfg, state)
    return pool_status(cfg, None, check=False) | {"notes": [f"stopped {', '.join(sorted(live))}" if live else "no session was up"]}


def format_pool_status(payload: Mapping[str, Any]) -> str:
    """``colab-run pool status`` as a table a person reads at a glance."""
    cap = int(payload["cap"])
    lines = [
        f"Colab pool: {len(payload['free'])} free of {payload['desired']} wanted (cap {cap}); "
        f"credit pool {payload['pace']}"
    ]
    if cap == 0:
        lines.append("The cap is 0: [budget] max_active_sessions leaves no slot for a pool session.")
    if not payload["sessions"]:
        lines.append("No pool session. `colab-run pool up` starts one.")
    for row in payload["sessions"]:
        age = f"{row['age_min']:.0f}m" if row["age_min"] < 120 else f"{row['age_min'] / 60:.1f}h"
        idle = f"{row['idle_min']:.0f}m" if row["idle_min"] < 120 else f"{row['idle_min'] / 60:.1f}h"
        state = row["state"] + (", free" if row["free"] else ", busy" if row["state"] == "up" else "")
        boot = f"{row['boot_seconds']:.0f}s" if isinstance(row.get("boot_seconds"), (int, float)) else "-"
        note = f"  {row['note']}" if row.get("note") and row["state"] != "up" else ""
        lines.append(
            f"  {row['id']:<10} {state:<14} age {age:<6} idle {idle:<6} jobs {row['jobs']:<4} "
            f"{row['cu']:.2f} CU  boot {boot}{note}"
        )
    m = payload["metrics"]
    if m["hours"] > 0 or m["cu"] > 0:
        rate = f"{m['cu_per_hour']:.3g} CU per pool-hour" if m["cu_per_hour"] is not None else "no pool-hours recorded"
        lines.append(
            f"Pool CU: {m['cu']:.2f} over {m['hours']:.1f} pool-hours ({rate}); "
            f"{m['jobs']} job(s) used {m['cu_jobs']:.2f}"
        )
    if payload["cache"]:
        lines.append("Cache: " + "; ".join(f"{c['archive']} ({c['toolchain'] or 'no toolchain'})" for c in payload["cache"]))
    if payload["pace"] == EASE:
        lines.append(f"Under EASE a session with no job for {payload['ease_idle_min']:g} min is stopped.")
    lines.extend(f"  {note}" for note in payload.get("notes", []))
    return "\n".join(lines)


def pace_pool_summary(cfg: ColabConfig) -> dict[str, Any]:
    """The pool's rows for ``colab-run pace``: how many sessions are up and free, and what the
    pool has cost. Reads the pool's state and the ledger; nothing is asked of Colab."""
    state = load_state(cfg)
    now = _utcnow()
    up: list[str] = []
    free: list[str] = []
    for session_id, rec in sorted(state["sessions"].items()):
        if rec.get("state") != "up":
            continue
        up.append(session_id)
        if _lock_free(cfg, session_id) and _minutes(rec.get("created_at"), now) < cfg.pool_max_age_min:
            free.append(session_id)
    return {"desired": state["desired"], "up": up, "free": free} | pool_metrics(load_ledger(cfg.state_dir))


def pool_down(cfg: ColabConfig, cli: ColabCLI) -> dict[str, Any]:
    """Stop every pool session and record what each spent."""
    return _stop_all(cfg, cli, load_state(cfg), "pool down")


def rebuild_after(cfg: ColabConfig, cli: ColabCLI, err: Any = None) -> list[str]:
    """After a pool job: bring the pool back to its size if a session was lost. Nothing is
    asked of Colab while every session it wants is up."""
    state = load_state(cfg)
    if state["desired"] <= 0:
        return []
    up = sum(1 for rec in state["sessions"].values() if rec.get("state") in ("up", "booting"))
    if up >= state["desired"]:
        return []
    if err is not None:
        print(
            f"colab-run: the pool wants {state['desired']} session(s) and {up} is up; rebuilding (colab-run pool up)",
            file=err,
            flush=True,
        )
    return pool_up(cfg, cli, state["desired"])["notes"]


# --- a job on a warm session ---

POOL_CACHE_STATUS = r'''
import os
print("__POOL_CACHE__ exists=" + str(os.path.isfile({archive!r})).lower())
'''

POOL_CACHE_RESTORE = r'''
import json, os, shutil, tarfile, time
CFG = json.loads({cfg_json!r})
t0 = time.time()
stage = CFG["stage"]
shutil.rmtree(stage, ignore_errors=True)
os.makedirs(stage)
with tarfile.open(CFG["archive"], "r:gz") as tf:
    tf.extractall(stage, filter="data")
home = os.path.expanduser("~")

def merge(src, dst):
    """Move src into dst, keeping what dst already holds (another cache entry may have put it there)."""
    if not os.path.isdir(src):
        return
    if not os.path.lexists(dst):
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(src, dst)
        return
    for name in os.listdir(src):
        merge(os.path.join(src, name), os.path.join(dst, name))

merge(stage + "/elan", home + "/.elan")
merge(stage + "/mathlib-cache", home + "/.cache/mathlib")
merge(stage + "/uv-cache", home + "/.cache/uv")
merge(stage + "/rust/cargo", home + "/.cargo")
merge(stage + "/rust/rustup", home + "/.rustup")
print(f"restored key={{CFG['key']}} seconds={{time.time() - t0:.0f}}")
'''

POOL_CACHE_BUILD = r'''
import json, os, shutil, subprocess, sys, tarfile, time
CFG = json.loads({cfg_json!r})
t0 = time.time()
tree = CFG["tree"]
os.makedirs(tree, exist_ok=True)
with tarfile.open("/content/pool/cache-build.tar.gz", "r:gz") as tf:
    tf.extractall(tree, filter="data")
home = os.path.expanduser("~")
env = dict(os.environ)
env["PATH"] = ":".join([home + "/.cargo/bin", home + "/.elan/bin", home + "/.local/bin", env.get("PATH", "/usr/bin:/bin")])
for step in CFG["steps"]:
    print("[pool-cache] bootstrap: " + step["name"], flush=True)
    rc = subprocess.run(["bash", "-c", step["script"]], cwd=tree, env=env).returncode
    if rc != 0:
        sys.exit(f"[pool-cache] bootstrap {{step['name']}} failed (exit {{rc}})")
# What makes a session warm, and nothing of the repository's own build.
holds = [
    ("lake", os.path.join(tree, ".lake")),
    ("elan", os.path.join(home, ".elan")),
    ("mathlib-cache", os.path.join(home, ".cache", "mathlib")),
    ("uv-cache", os.path.join(home, ".cache", "uv")),
    ("rust/cargo", os.path.join(home, ".cargo")),
    ("rust/rustup", os.path.join(home, ".rustup")),
]
part = CFG["archive"] + ".part"
os.makedirs(os.path.dirname(CFG["archive"]), exist_ok=True)
with tarfile.open(part, "w:gz", compresslevel=1) as tf:
    for name, src in holds:
        if os.path.isdir(src):
            tf.add(src, arcname=name)
shutil.copyfile(part, CFG["archive"])
os.unlink(part)
print(f"built key={{CFG['archive'].rsplit('/', 1)[-1]}} seconds={{time.time() - t0:.0f}}")
'''

POOL_APPLY_AND_LAUNCH = r'''
import json, os, shutil, subprocess, sys, tarfile
CFG = json.loads({cfg_json!r})
SUP_SRC = {sup_src!r}

tree = CFG["work_root"]
out_dir = CFG["out_dir"]
os.makedirs(tree, exist_ok=True)
os.makedirs(out_dir, exist_ok=True)

# Mathlib's packages for this repository's pins, hard-linked from the cache (instant, no copy).
staged = CFG.get("staged_packages")
if staged:
    marker = os.path.join(tree, ".lake", ".pool-cache-key")
    current = open(marker, encoding="utf-8").read().strip() if os.path.isfile(marker) else None
    if current != CFG["cache_key"]:
        packages = os.path.join(tree, ".lake", "packages")
        shutil.rmtree(packages, ignore_errors=True)
        os.makedirs(os.path.dirname(packages), exist_ok=True)
        if subprocess.run(["cp", "-al", staged, packages]).returncode != 0:
            subprocess.run(["cp", "-a", staged, packages], check=True)
        with open(marker, "w", encoding="utf-8") as fh:
            fh.write(CFG["cache_key"])

with tarfile.open(CFG["delta"], "r:gz") as tf:
    tf.extractall(tree, filter="data")
removed = 0
for rel in CFG.get("removed", []):
    if ".." in rel.split("/"):
        continue
    path = os.path.join(tree, rel)
    if os.path.isfile(path) and not os.path.islink(path):
        os.unlink(path)
        removed += 1

cfg_path = os.path.join(out_dir, "auto_cfg.json")
with open(cfg_path, "w", encoding="utf-8") as fh:
    json.dump(CFG["job"], fh)
sup_path = os.path.join(out_dir, "supervisor.py")
with open(sup_path, "w", encoding="utf-8") as fh:
    fh.write(SUP_SRC)
for stale in ("exit_code", ".watch_offset", "run.log"):
    try:
        os.unlink(os.path.join(out_dir, stale))
    except OSError:
        pass
sup = subprocess.Popen(
    [sys.executable, sup_path, cfg_path],
    cwd=tree,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    start_new_session=True,
)
with open(os.path.join(out_dir, "pid"), "w", encoding="utf-8") as pf:
    pf.write(str(sup.pid))
print(f"started pid={{sup.pid}} removed={{removed}}")
'''


def run_pool_job(
    claim: Claim,
    *,
    command: Sequence[str],
    cwd: Path,
    cfg: ColabConfig,
    cli: ColabCLI,
    remote_cmd: Sequence[str],
    pull_paths: Sequence[str],
    git_root: Path | None,
    home: Path,
    toolchain: set[str],
    job_id: str,
    poll_interval_s: int,
    reason: str,
    usage_start: UsageInfo | None,
    out: Any,
    err: Any,
):
    """Run ``command`` on a claimed warm session and leave the session up.

    Raises ``PoolUnavailable`` before anything runs when the session or its cache cannot be
    used, so the caller takes the one-shot path instead."""
    from fleet.colab_auto import (
        AUTO_EXIT_SENTINEL,
        REMOTE_AUTO_SUPERVISOR_SRC,
        REMOTE_AUTO_WATCH_TEMPLATE,
        _script_bootstrap_args,
        detect_bootstrap_steps,
        prepare_auto_bundle,
        pack_return_code,
        unpack_auto_return,
    )
    from fleet.colab_eligible import script_runtime_env
    session_id = claim.session_id
    rec = claim.rec
    repo_id = repo_id_of(git_root)

    # Only what changed since this session's last sync of the repository goes up. A sync that
    # did not finish leaves the tree unknown, so everything goes again.
    repo_rec = rec.setdefault("repos", {}).get(repo_id)
    delta_from = repo_rec.get("manifest") if repo_rec and repo_rec.get("apply_ok") else None
    bundle = prepare_auto_bundle(
        cwd, cfg, pull_paths=pull_paths, command=command, home=home, delta_from=delta_from
    )
    steps = detect_bootstrap_steps(
        bundle.root, bundle.sub_rel, set(toolchain), bundle.project_rel,
        **_script_bootstrap_args(command, cwd, dict(os.environ), cfg, bundle.sub_rel),
    )
    spec = cache_spec(git_root) if git_root is not None else None
    staged = None
    if spec is not None and spec["lean"]:
        entry = rec.get("cache", {}).get(spec["key"])
        if entry is None:
            try:
                _restore_key(cfg, cli, rec, spec)
            except ColabError as exc:
                raise PoolUnavailable(str(exc)) from exc
            entry = rec.get("cache", {}).get(spec["key"])
        if entry is None:
            raise PoolUnavailable(f"cache {spec['key']} is not in Drive yet; `colab-run pool up` builds it")
        staged = entry.get("staged")
        # The cache holds elan, the toolchain and Mathlib's oleans: that bootstrap is done.
        steps = [s for s in steps if s["name"] != "elan-lean"]
    save_state(cfg, claim.state)

    tree = f"{REMOTE_ROOT}/work/{repo_id}"
    out_dir = f"{REMOTE_ROOT}/out/{job_id}"
    env_overrides, interpreter_fix = script_runtime_env(list(command), cwd, home, cfg)
    job_cfg = {
        "job_id": job_id,
        "cmd": list(remote_cmd),
        "sub_rel": bundle.sub_rel,
        "bootstrap_steps": steps,
        "work_root": tree,
        "out_dir": out_dir,
        "env_overrides": env_overrides,
        "interpreter_fix": interpreter_fix,
    }
    try:
        if not _alive(cli, session_id):
            rec["state"] = "dead"
            rec["note"] = "reclaimed by Colab before a job started"
            save_state(cfg, claim.state)
            raise PoolUnavailable(f"{session_id} was reclaimed before the job started")
        res_up = cli.upload(session_id, str(bundle.tar_path), f"{REMOTE_ROOT}/delta.tar.gz")
        if res_up.returncode != 0:
            raise PoolUnavailable(f"upload to {session_id!r} failed: {cli_detail(res_up, 200)}")
        res_mf = cli.upload(session_id, str(bundle.pre_manifest_path), f"{out_dir}/pre_manifest.json")
        if res_mf.returncode != 0:
            raise PoolUnavailable(f"manifest upload to {session_id!r} failed")
        rec["repos"][repo_id] = {
            "root": str(git_root or bundle.root),
            "manifest": bundle.pre_manifest,
            "synced_at": utc_now_iso(),
            "apply_ok": False,
        }
        save_state(cfg, claim.state)
        launch = POOL_APPLY_AND_LAUNCH.format(
            cfg_json=json.dumps(
                {
                    "work_root": tree,
                    "out_dir": out_dir,
                    "delta": f"{REMOTE_ROOT}/delta.tar.gz",
                    "removed": bundle.removed,
                    "staged_packages": staged,
                    "cache_key": spec["key"] if spec else None,
                    "job": job_cfg,
                }
            ),
            sup_src=REMOTE_AUTO_SUPERVISOR_SRC,
        )
        res_launch = cli.exec_code(session_id, launch, timeout=600)
        if res_launch.returncode != 0 or "started pid=" not in res_launch.stdout:
            raise PoolUnavailable(
                f"remote launch failed on {session_id!r}: {cli_detail(res_launch, 200)}"
            )
        rec["repos"][repo_id]["apply_ok"] = True

        manifest = {
            "job_id": job_id,
            "session": session_id,
            "attempt": 1,
            "auto": True,
            "pool": True,
            "reason": reason,
            "status": "running",
            "created_at": utc_now_iso(),
            "updated_at": utc_now_iso(),
            "command": list(command),
            "remote_command": list(remote_cmd),
            "source_dir": str(bundle.root),
            "sub_rel": bundle.sub_rel,
            "uploaded_files": bundle.files,
            "bytes_uploaded": bundle.tar_bytes,
            "bootstrap_steps": [s["name"] for s in steps],
            "pull_paths": list(pull_paths),
            "gpu": DEFAULT_GPU,
            "use_drive": False,
            "max_restarts": 0,
            "poll_interval_s": poll_interval_s,
            "balance_start_cu": usage_start.balance_cu if usage_start else None,
            "attempt_balance_start_cu": usage_start.balance_cu if usage_start else None,
            "exit_code": None,
            "cu_spent": 0.0,
        }
        save_manifest(cfg.state_dir, job_id, manifest)
        append_ledger(
            cfg.state_dir,
            {
                "event": "start",
                "auto": True,
                "pool": True,
                "reason": reason,
                "job": job_id,
                "session": session_id,
                "gpu": DEFAULT_GPU,
                "balance": usage_start.balance_cu if usage_start else None,
                "files": len(bundle.files),
                "bytes": bundle.tar_bytes,
                "bytes_uploaded": bundle.tar_bytes,
                "files_uploaded": len(bundle.packed),
                "sync": "delta" if bundle.delta_from_sync else "full",
            },
        )
        watch_code = REMOTE_AUTO_WATCH_TEMPLATE.format(
            poll_s=max(1, int(poll_interval_s)), sentinel=AUTO_EXIT_SENTINEL, out_dir=out_dir
        )

        def _emit_line(chunk: str) -> None:
            for line in chunk.splitlines(keepends=True):
                if AUTO_EXIT_SENTINEL in line:
                    before = line.split(AUTO_EXIT_SENTINEL, 1)[0]
                    if before:
                        out.write(before)
                        out.flush()
                    continue
                out.write(line)
                out.flush()

        finished = False
        rc: int | None = None
        session_lost = False
        for _ in range(6):
            res_w = cli.exec_code_stream(session_id, watch_code, timeout=0, on_stdout=_emit_line)
            if res_w.stderr:
                print(redact_url_queries(res_w.stderr)[-500:], file=err, flush=True)
            m_done = re.search(re.escape(AUTO_EXIT_SENTINEL) + r"(\S+)", res_w.stdout)
            if m_done:
                raw_rc = m_done.group(1)
                rc = int(raw_rc) if raw_rc.lstrip("-").isdigit() else 1
                finished = True
                break
            if "MISSING_PID" in res_w.stdout:
                rc = 1
                break
            if _alive(cli, session_id):
                continue
            session_lost = True
            break

        bytes_downloaded = 0
        written: list[str] = []
        conflicts: list[str] = []
        if finished:
            res_pack = cli.exec_code(
                session_id,
                pack_return_code(pull_paths=pull_paths, work_root=tree, manifest_path=f"{out_dir}/pre_manifest.json", cleanup=True),
                timeout=600,
            )
            if res_pack.returncode == 0:
                ret_tar = Path(bundle.tmpdir.name) / "return.tar.gz"
                res_dl = cli.download(session_id, "/content/return.tar.gz", str(ret_tar), timeout=1800)
                if res_dl.returncode == 0 and ret_tar.is_file():
                    bytes_downloaded = ret_tar.stat().st_size
                    written, conflicts = unpack_auto_return(
                        ret_tar, bundle.root, bundle.local_baseline, is_git=bundle.is_git,
                        pull_paths=pull_paths, warn_stream=err,
                    )
                else:
                    print(f"colab-run: warning: return download failed: {cli_detail(res_dl)}", file=err, flush=True)
            else:
                print(f"colab-run: warning: return pack failed: {cli_detail(res_pack)}", file=err, flush=True)

        exit_code = rc if isinstance(rc, int) else 1
        usage_end = record_usage_quiet(cfg, cli)
        job_cu = 0.0
        if usage_start is not None and usage_end is not None and usage_start.balance_cu is not None and usage_end.balance_cu is not None:
            job_cu = round(max(0.0, float(usage_start.balance_cu) - float(usage_end.balance_cu)), 4)
        now = _utcnow()
        rec["jobs"] = int(rec.get("jobs") or 0) + 1
        rec["last_job_at"] = now.isoformat(timespec="seconds")
        rec["cu_jobs"] = round(float(rec.get("cu_jobs") or 0.0) + job_cu, 4)
        _record_session_cu(cfg, rec, usage_end, "pool_heartbeat", "job end", now)
        if session_lost:
            rec["state"] = "dead"
            rec["note"] = "reclaimed by Colab during a job"
            _drop_lock(cfg, session_id)
        append_ledger(
            cfg.state_dir,
            {
                "event": "pool_job",
                "auto": True,
                "pool": True,
                "reason": reason,
                "job": job_id,
                "session": session_id,
                "gpu": DEFAULT_GPU,
                "balance": usage_end.balance_cu if usage_end else None,
                "cu_spent": job_cu,
                "exit_code": exit_code,
                "finished": finished,
                "uptime_s": int(_minutes(rec.get("created_at"), now) * 60),
            },
        )
        append_ledger(
            cfg.state_dir,
            {
                "event": "run_end",
                "auto": True,
                "pool": True,
                "reason": reason,
                "job": job_id,
                "session": session_id,
                "finished": finished,
                "exit_code": exit_code,
                "bytes_uploaded": bundle.tar_bytes,
                "bytes_downloaded": bytes_downloaded,
                "returned_files": len(written),
                "conflicts": len(conflicts),
                "cu_spent": job_cu,
            },
        )
        manifest.update(
            status="finished" if (finished and exit_code == 0) else "failed",
            exit_code=exit_code,
            bytes_downloaded=bytes_downloaded,
            returned_files=written,
            conflicts=conflicts,
            updated_at=utc_now_iso(),
            cu_spent=job_cu,
        )
        save_manifest(cfg.state_dir, job_id, manifest)
        save_state(cfg, claim.state)
        return {
            "exit_code": exit_code,
            "finished": finished,
            "session_lost": session_lost,
            "bytes_uploaded": bundle.tar_bytes,
            "bytes_downloaded": bytes_downloaded,
            "returned_files": written,
            "conflicts": conflicts,
            "cu_spent": job_cu,
            "balance_after_cu": usage_end.balance_cu if usage_end else None,
        }
    finally:
        bundle.cleanup()
