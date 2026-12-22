"""A warm Colab pool: sessions that stay up between jobs, so a short job starts in seconds.

Owner, 11 Dec 2026: "couldn't we just keep an instance spooled up with the right stuff loaded?"

What is here, and what is deliberately not:

* A pool session is a high-memory CPU runtime named ``pool-N``. ``colab-run pool up`` starts
  it, ``colab-run pool down`` stops it, and ``colab-run pool tick`` (every 5 min) brings one
  up around demand and stops an idle one. Colab deletes a runtime when it is idle and caps
  its life at 12 hours (Colab FAQ); the pool never runs a busy loop against that. A reclaimed
  session is noticed at the next heartbeat and replaced. Within 30 min of that cap, and only
  while demand is on and the pool is below ``max_size``, the tick starts the replacement
  before it stops the old one.
* With Drive mounted, its toolchains come from an archive in Google Drive (``MyDrive/colab-runs/pool-cache``):
  elan with the pinned Lean toolchains, Mathlib's built ``.lake`` for each pinned revision,
  rust and a uv cache. An archive is keyed by what the repositories pin
  (``lean-toolchain``, ``lake-manifest.json``, ``rust-toolchain``, ``uv.lock``), so a changed
  pin builds a new one. Each repo's own ``.lake/build`` is archived beside that, keyed by
  the same pin hash, and restored before a new session is marked free. Without Drive,
  provisioning bootstraps the runtime directly and its work trees last for that session.
* A job on a warm session uploads only what changed since that session's last sync of the
  repository: the same scoped file set ``colab-run auto`` uploads, minus the files whose
  content the session already has. It returns changed files through the same manifest diff
  and leaves the session up. One job runs on a session at a time. Explicit ``--prefer-pool``
  jobs queue ahead of opportunistic users when the pool is busy.
* No long-lived process: every pool command except ``report``, and every pool job, is a
  heartbeat. A dead session is closed in the ledger. The tick stops a free session once it
  has been idle for the pace limit (PUSH 60 min, ON PACE 30, EASE 15) unless this hour or
  the next is busy. The heartbeat's older EASE rule (``ease_idle_min``, 30) still applies
  when a command other than tick looks at the pool. The historical report is read-only
  and never runs a heartbeat.

Site values (which repositories to cache, where the token-pool pacer lives, the plan's CU
grant) come from ``colab.toml``. None is in this file.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from functools import wraps
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import tarfile
import time
import uuid
from typing import Any, Callable, Mapping, Sequence, TextIO

from fleet.colab import (
    DEFAULT_GPU,
    ColabCLI,
    ColabConfig,
    ColabError,
    ColabUnavailableError,
    CmdResult,
    JobSpec,
    UsageInfo,
    cli_deadline,
    cli_detail,
    compute_live_cu_spent,
    job_dir,
    redact_url_queries,
    _atomic_write_json,
    _fetch_job_locked,
    _job_lock,
    _job_template,
    list_jobs,
    load_manifest,
    append_ledger,
    load_ledger,
    parse_sessions_output,
    save_manifest,
    utc_now_iso,
)
from fleet.colab_pace import EASE, compute_pace

PROBE_S = 5
CLAIM_CONFIRM_S = 20
CACHE_PROBE_S = 30
STOP_S = 20
START_S = 120  # Runtime assignment; boot plus cache restore measured ~96 s (11 Dec 2026).
CACHE_RESTORE_S = 600
CACHE_BUILD_S = 3600  # A first Lean cache build can take 50 minutes.
TICK_S = 55
SWEEP_S = 30  # Includes listing, exit probes, best-effort fetches and stops.
TICK_ARCHIVE_S = 45  # Shared by every stop-time archive in a tick.
TICK_FETCH_S = 45  # Shared by all finished submissions in a tick.
WATCH_SLICE_S = 900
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
    """No warm session can take the job. Only fall back if the caller allows it."""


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


def _lease_owner(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""


def _try_lock(file: TextIO) -> bool:
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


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
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if not raw.strip():
        # claim_session has created the file and may still be writing its owner.
        try:
            if time.time() - path.stat().st_mtime < 5:
                return False
        except FileNotFoundError:
            return True
    if raw.startswith("submit "):
        return False  # A submission outlives the local process that launched it.
    try:
        pid = int(raw.split()[0])
    except (IndexError, ValueError):
        pid = None
    return not _pid_alive(pid)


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
    status = cli.exec_code(
        session, POOL_CACHE_STATUS.format(archive=archive), timeout=CACHE_PROBE_S, hard_timeout=CACHE_PROBE_S,
    )
    if status.returncode != 0:
        raise ColabError(f"could not check cache {key} on {session}: {cli_detail(status, 200)}")
    if "__pool_cache__ exists=false" in status.stdout.lower():
        return False
    if "__pool_cache__ exists=true" not in status.stdout.lower():
        raise ColabError(f"no cache status for {key} on {session}")
    code = POOL_CACHE_RESTORE.format(
        cfg_json=json.dumps({"archive": archive, "stage": f"{REMOTE_ROOT}/cache/{key}", "key": key})
    )
    res = cli.exec_code(session, code, timeout=CACHE_RESTORE_S, hard_timeout=CACHE_RESTORE_S)
    if res.returncode != 0:
        raise ColabError(f"could not restore cache {key} on {session}: {cli_detail(res, 300)}")
    rec.setdefault("cache", {})[key] = {"staged": f"{REMOTE_ROOT}/cache/{key}/lake/packages", "at": utc_now_iso()}
    return True


def _bootstrap_repo(cfg: ColabConfig, cli: ColabCLI, rec: dict[str, Any], spec: Mapping[str, Any]) -> None:
    """Bootstrap a guarded source bundle in its warm tree. Archive it when Drive is mounted."""
    from fleet.colab_auto import detect_bootstrap_steps, prepare_auto_bundle

    session = rec["id"]
    repo = Path(spec["repo"])
    bundle = prepare_auto_bundle(repo, cfg, command=["lake", "build"])
    try:
        steps = [
            step for step in detect_bootstrap_steps(
                bundle.root, "", {"lean", "rust", "uv"}, require_mathlib_cache=not rec["drive"],
            ) if step["name"] in CACHE_STEPS
        ]
        if not any(s["name"] == "elan-lean" for s in steps):
            raise ColabError(f"{repo.name} pins no Lean toolchain, so there is nothing to cache")
        if spec["uv_lock"]:
            steps.append({"name": "uv-sync", "cwd": "", "script": "uv sync --frozen"})
        res_up = cli.upload(session, str(bundle.tar_path), "/content/pool/cache-build.tar.gz")
        if res_up.returncode != 0:
            raise ColabError(f"cache upload to {session!r} failed: {cli_detail(res_up)}")
        tree = f"{REMOTE_ROOT}/work/{spec['repo_id']}"
        payload = {"tree": tree, "steps": steps}
        template = POOL_BOOTSTRAP
        if rec["drive"]:
            template = POOL_CACHE_BUILD
            payload["archive"] = _archive_path(cfg, spec)
        code = template.format(cfg_json=json.dumps(payload))
        res = cli.exec_code(session, code, timeout=CACHE_BUILD_S, hard_timeout=CACHE_BUILD_S)
        if res.returncode != 0:
            raise ColabError(f"could not bootstrap {repo.name} on {session}: {cli_detail(res, 300)}")
        if rec["drive"]:
            rec.setdefault("cache", {})[spec["key"]] = {
                "staged": f"{REMOTE_ROOT}/cache/{spec['key']}/lake/packages",
                "at": utc_now_iso(),
                "built": True,
            }
        rec.setdefault("repos", {})[spec["repo_id"]] = {
            "root": str(repo),
            "lean_key": spec["key"],
            "manifest": bundle.pre_manifest,
            "synced_at": utc_now_iso(),
            "apply_ok": True,
        }
    finally:
        bundle.cleanup()


def _provision(cfg: ColabConfig, cli: ColabCLI, rec: dict[str, Any], notes: list[str]) -> None:
    """Prepare the configured repositories, using persistent archives when Drive mounts."""
    session = rec["id"]
    try:
        res = cli.drivemount(session, cfg.drive_mount)
    except (ColabError, OSError) as exc:
        res = CmdResult(1, "", str(exc))
    rec["drive"] = res.returncode == 0 and not res.timed_out
    if not rec["drive"]:
        notes.append(f"Google Drive did not mount on {session}: {cli_detail(res, 200)}")
    for spec in cache_entries(cfg):
        if not rec["drive"]:
            _bootstrap_repo(cfg, cli, rec, spec)
            continue
        if spec["key"] in rec.get("cache", {}):
            continue
        if _restore_key(cfg, cli, rec, spec):
            notes.append(f"restored cache {spec['key']} ({spec['toolchain'] or 'no toolchain'}) on {session}")
        else:
            _bootstrap_repo(cfg, cli, rec, spec)
            notes.append(f"built cache {spec['key']} ({spec['toolchain'] or 'no toolchain'}) on {session}")
        restored = _restore_build_for(cfg, cli, session, spec)
        if restored:
            notes.append(restored)


# --- liveness, lifetime and idle rules ---

def _status_live(cli: ColabCLI, session: str, timeout: int) -> bool:
    res = cli.status(session, timeout=timeout)
    return res.returncode == 0 and not res.timed_out and not any(
        w in (res.stdout + res.stderr).lower() for w in _DEAD_WORDS
    )


def _alive(cli: ColabCLI, session: str) -> bool | None:
    if _status_live(cli, session, PROBE_S):
        return True
    listing = cli.sessions(timeout=PROBE_S)
    if listing.returncode == 0:
        return any(s.get("session") == session for s in parse_sessions_output(listing.stdout))
    return None  # Neither probe confirmed that the runtime was reclaimed.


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
    cfg: ColabConfig, cli: ColabCLI, session_id: str, rec: dict[str, Any], usage: UsageInfo | None, note: str,
    *, archive_deadline: float | None = None, reclaimed: bool = False,
) -> bool:
    # The work tree dies with the runtime. Archive `.lake/build` first so the next session
    # restores it. A session Colab already reclaimed cannot be archived; the hourly copy remains.
    if not reclaimed and rec.get("drive", True) and rec.get("state") in ("up", "booting"):
        try:
            _archive_session_builds(cfg, cli, rec, force=True, deadline=archive_deadline)
        except Exception as exc:
            rec["build_note"] = redact_url_queries(str(exc))[:300]
    if rec.get("state") == "stopping" and _alive(cli, session_id) is False:
        reclaimed = True  # A timed-out stop may have reached Colab.
    if not reclaimed:
        rec.update(state="stopping", note=note)
        try:
            result = cli.stop(session_id, timeout=STOP_S)
        except (ColabError, OSError):
            return False
        if result.returncode:
            return False
    _record_session_cu(cfg, rec, usage, "pool_end", note, _utcnow())
    rec["state"] = "down"
    rec["ended_at"] = utc_now_iso()
    rec["note"] = note
    _drop_lock(cfg, session_id)
    return True


def heartbeat(
    cfg: ColabConfig, cli: ColabCLI, state: dict[str, Any], *, usage: UsageInfo | None = None,
    now: dt.datetime | None = None, check_ease_idle: bool = True,
    archive_deadline: float | None = None, retry_stops: bool = True,
) -> list[str]:
    """Check every session. A reclaimed one is closed, one past Colab's lifetime limit is
    recycled, and under ``EASE`` an idle session is stopped and the pool scales to 0.

    Stops sessions and starts none; ``pool_up`` brings the pool back to its size. Returns what
    it did, one line each."""
    notes: list[str] = []
    live = dict(_live_sessions(state))
    if not live:
        return notes
    now = now or _utcnow()
    ease_idle = check_ease_idle and not _queued(cfg) and compute_pace(cfg, now=now).state == EASE
    usage = usage or record_usage_quiet(cfg, cli)
    for session_id, rec in sorted(live.items()):
        age = _minutes(rec.get("created_at"), now)
        idle = _minutes(max(str(rec.get("last_job_at") or ""), str(rec.get("created_at") or "")), now)
        if rec.get("state") == "booting" and _boot_in_progress(cfg, rec, notes, now):
            continue
        if rec.get("state") == "stopping":
            if not retry_stops:
                continue
            stopped = _stop_session(cfg, cli, session_id, rec, usage, rec["note"], archive_deadline=archive_deadline)
            notes.append(f"{session_id} stopped" if stopped else f"{session_id} stop pending")
            continue
        alive = _alive(cli, session_id)
        if alive is None:
            notes.append(f"{session_id} liveness unknown")
            continue
        if not alive:
            _stop_session(cfg, cli, session_id, rec, usage, "reclaimed by Colab", reclaimed=True)
            notes.append(f"{session_id} was reclaimed by Colab and is closed in the ledger")
            continue
        if not _lock_free(cfg, session_id):
            continue
        if age >= cfg.pool_max_age_min:
            reason = f"recycled at {age:.0f} min (limit {cfg.pool_max_age_min:.0f})"
            stopped = _stop_session(cfg, cli, session_id, rec, usage, reason, archive_deadline=archive_deadline)
            notes.append(f"{session_id} {reason}" if stopped else f"{session_id} stop pending")
            continue
        if ease_idle and idle >= cfg.pool_ease_idle_min:
            stopped = _stop_session(cfg, cli, session_id, rec, usage, f"EASE, {idle:.0f} min idle",
                                    archive_deadline=archive_deadline)
            if not stopped:
                notes.append(f"{session_id} stop pending")
                continue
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
        usage = cli.usage(timeout=PROBE_S)
    except Exception:
        return None
    return record_usage(cfg.state_dir, usage)


# --- runtime admission ---

def _ticket(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{time.monotonic_ns():020d}-{os.getpid()}-{uuid.uuid4().hex}"
    path.touch(exist_ok=False)
    return path


def _live_tickets(directory: Path) -> list[Path]:
    """FIFO on this host. The filename alone identifies a complete ticket, even after a crash."""
    tickets = []
    for path in sorted(directory.glob("*-*-*")):
        parts = path.name.split("-")
        if len(parts) != 3 or not re.fullmatch(r"[0-9]{1,9}", parts[1]):
            continue
        if _pid_alive(int(parts[1])):
            tickets.append(path)
        else:
            path.unlink(missing_ok=True)
    return tickets


def _queued(cfg: ColabConfig) -> list[Path]:
    return _live_tickets(pool_dir(cfg) / "queue")


STALE_MANIFEST_S = 2 * 3600


def _manifest_fresh(cfg: ColabConfig, m: Mapping[str, Any]) -> bool:
    """A 'running' manifest nobody has written for STALE_MANIFEST_S is not evidence of a live runtime.

    12 Dec 2026: fifteen manifests from 4-8 Dec still said 'running', so admission counted phantom runtimes
    and blocked every new launch. Over-admitting is safe: Google refuses and the allocation backoff retries."""
    try:
        age = time.time() - (job_dir(cfg.state_dir, str(m.get("job_id") or m.get("session") or "")) / "manifest.json").stat().st_mtime
    except OSError:
        return False
    return age < STALE_MANIFEST_S


def _runtime_count(cfg: ColabConfig, state: Mapping[str, Any]) -> int:
    """Under tick.lock. Count reservations first: a launcher publishes its manifest before
    dropping its ticket. A pool job uses an already counted runtime."""
    pending = _live_tickets(pool_dir(cfg) / "allocating")
    dedicated = {
        m["session"] for m in list_jobs(cfg.state_dir)
        if m.get("session") and not (m.get("pool") or m.get("pool_token") or m.get("stopped_at"))
        and m.get("status") in ("running", "launching", "stopping")
        and _manifest_fresh(cfg, m)
    }
    return len(_live_sessions(state)) + len(pending) + len(dedicated)


def _allocation_refused(result: CmdResult) -> bool:
    detail = cli_detail(result).lower().replace("_", " ")
    return bool(result.returncode and not result.timed_out and (
        "allocation refused" in detail or "precondition failed" in detail
        or "failed precondition" in detail or "too many active sessions" in detail
    ))


@dataclass
class _AdmissionWait:
    """One deadline for local contention and retries of an explicit refusal of 'new'."""
    cfg: ColabConfig
    timeout: float
    reason: str
    retry_at: float = 0
    backoff: float = 2

    def __post_init__(self) -> None:
        self.deadline = time.monotonic() + self.timeout

    def remaining(self) -> float:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise ColabUnavailableError(
                f"timed out after {self.timeout:g}s waiting for {self.reason} "
                f"([budget] max_runtimes={self.cfg.max_runtimes}, pool cap={pool_cap(self.cfg)})"
            )
        return left

    def refused(self, reason: str = "allocation refused (precondition failed)") -> None:
        self.reason = f"Colab capacity after {reason}"
        self.retry_at = time.monotonic() + self.backoff * random.uniform(0.8, 1.2)
        self.backoff = min(self.backoff * 2, 60)

    def pause(self, *, poll_pool: bool = False) -> None:
        # A warm session can become free even during the allocation backoff.
        delay = self.retry_at - time.monotonic()
        if delay <= 0:
            delay = 1
        time.sleep(min(self.remaining(), min(1, delay) if poll_pool else delay))


@contextmanager
def dedicated_runtime(
    cfg: ColabConfig, cli: ColabCLI, session: str, gpu: str, high_mem: bool, timeout: float,
):
    """Reserve under the same lock as pool boots, then release it for network calls.
    The caller publishes the running manifest before leaving the context."""
    directory = pool_dir(cfg)
    directory.mkdir(parents=True, exist_ok=True)
    wait = _AdmissionWait(cfg, timeout, "a dedicated Colab runtime")
    while True:
        wait.remaining()
        reservation = None
        with (directory / "tick.lock").open("a") as guard:
            if _try_lock(guard) and _runtime_count(cfg, load_state(cfg)) < cfg.max_runtimes:
                reservation = _ticket(directory / "allocating")
        if reservation is not None:
            try:
                result = cli.new_session(session, gpu=gpu, high_mem=high_mem, timeout=min(900, wait.remaining()))
                if not result.returncode:
                    yield
                    return
                if not _allocation_refused(result):
                    raise ColabUnavailableError(
                        f"could not provision Colab runtime for {session!r}: {cli_detail(result)}"
                    )
                wait.refused()
            finally:
                reservation.unlink(missing_ok=True)
        wait.pause()


# --- claiming ---

@dataclass
class Claim:
    session_id: str
    rec: dict[str, Any]
    state: dict[str, Any]
    lock: Path
    owner: str

    def save(self, cfg: ColabConfig) -> None:
        # A tick may have provisioned another slot while this job was running.
        with (pool_dir(cfg) / "tick.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = load_state(cfg)
            current = state["sessions"].get(self.session_id, {})
            if current.get("state") != "up" or any(
                current.get(field) != self.rec.get(field) for field in ("boot_id", "created_at")
            ):
                return
            state["sessions"][self.session_id] = self.rec
            save_state(cfg, state)


def free_session(cfg: ColabConfig, *, now: dt.datetime | None = None) -> dict[str, Any] | None:
    """A session that is up, free and inside Colab's lifetime limit, from the pool's own state.

    For routing: nothing is asked of Colab. Liveness is checked when the job claims it."""
    if _queued(cfg):
        return None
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
    directory = pool_dir(cfg)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "tick.lock").open("a") as guard:
        if not _try_lock(guard):
            return None
        if _queued(cfg):
            return None
        return _claim_locked(cfg, dict(state) if state is not None else load_state(cfg), now)


def _claim_locked(cfg: ColabConfig, state: dict[str, Any], now: dt.datetime) -> Claim | None:
    for session_id, rec in sorted(state["sessions"].items()):
        if rec.get("state") != "up" or _minutes(rec.get("created_at"), now) >= cfg.pool_max_age_min:
            continue
        lock = _lock_path(cfg, session_id)
        try:
            lock.parent.mkdir(parents=True, exist_ok=True)
            if not _lock_free(cfg, session_id):
                continue
            # Only acquire/reap under tick.lock. Read-only routing probes never unlink a lease.
            lock.unlink(missing_ok=True)
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            continue
        except OSError:
            return None
        owner = f"{os.getpid()} {uuid.uuid4().hex}"
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(owner + "\n")
        except BaseException:
            lock.unlink(missing_ok=True)
            raise
        return Claim(session_id, rec, state, lock, owner)
    return None


def wait_for_pool(cfg: ColabConfig, cli: ColabCLI, timeout: float) -> Claim:
    """Only the oldest live waiter may claim a session or request another boot."""
    if not pool_cap(cfg):
        raise PoolUnavailable("pool cap is 0")
    directory = pool_dir(cfg)
    wait = _AdmissionWait(cfg, timeout, "a free warm pool session")
    ticket = _ticket(directory / "queue")
    try:
        while True:
            wait.remaining()
            with (directory / "tick.lock").open("a") as guard:
                if _try_lock(guard) and _queued(cfg)[:1] == [ticket]:
                    token = cli_deadline.set(wait.deadline)
                    try:
                        claim = _claim_or_grow(cfg, cli, wait, guard)
                    finally:
                        cli_deadline.reset(token)
                    if claim is not None:
                        return claim
            wait.pause(poll_pool=True)
    finally:
        ticket.unlink(missing_ok=True)


def _claim_or_grow(cfg: ColabConfig, cli: ColabCLI, wait: _AdmissionWait, guard: TextIO) -> Claim | None:
    now = _utcnow()
    state = load_state(cfg)
    notes: list[str] = []
    # A detached boot can finish between ticks. Adopt its result without probing
    # every busy session each time a waiter wakes.
    for sid, rec in _live_sessions(state):
        if rec["state"] != "booting" or _boot_in_progress(cfg, rec, notes, now):
            continue
        if rec["state"] == "stopping":
            _stop_session(cfg, cli, sid, rec, None, rec["note"])
            wait.retry_at = wait.deadline
        save_state(cfg, state)
        if rec["state"] != "up" and not _live_sessions(state):
            raise PoolUnavailable(rec["note"])
    claim = _claim_locked(cfg, state, now)
    if claim is not None or time.monotonic() < wait.retry_at:
        return claim
    sid = _next_session_id(state, pool_cap(cfg))
    live = _live_sessions(state)
    if sid is None or len(live) >= pool_cap(cfg) or any(r["state"] == "booting" for _, r in live):
        return None
    started, _ = _boot_session(cfg, cli, sid, notes, None, now, wait=wait, guard=guard)
    wait.remaining()
    if started:
        return _claim_locked(cfg, load_state(cfg), _utcnow())
    if started is False and notes:
        # A permanent setup error cannot make a cold pool usable. An existing
        # busy session can still serve this job when released.
        if not _live_sessions(load_state(cfg)):
            raise PoolUnavailable(notes[-1])
        wait.retry_at = wait.deadline
    return None


def release(claim: Claim) -> None:
    try:
        with (claim.lock.parent.parent / "tick.lock").open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            if _lease_owner(claim.lock) == claim.owner:
                claim.lock.unlink()
    except OSError:
        pass


# --- up, down, status ---

# Hard ceiling on warm sessions whatever the site config asks for. It was 2 until 14 Dec 2026, when both
# sessions were held by long replay jobs while Lean builds queued on the laptop (owner: "we need to be
# utilizing the resource more"). The site's [pool] max_size and [budget] max_runtimes still bound it.
POOL_CEILING = 6


def pool_cap(cfg: ColabConfig) -> int:
    """The warm-pool ceiling. Dedicated runtimes also share the local runtime limit."""
    return max(0, min(int(cfg.pool_max_size), POOL_CEILING, int(cfg.max_active_sessions) - 1, cfg.max_runtimes))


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


# --- read-only usage report ---

@dataclass
class _PoolDay:
    up_s: float | None = None
    cu: float | None = None
    jobs: int = 0
    busy_s: float = 0.0
    reasons: Counter[str] = field(default_factory=Counter)
    missing_start: bool = False
    missing_cost: bool = False
    unclosed_jobs: int = 0

    def charge(self, value: Any) -> None:
        if _nonnegative(value):
            self.cu = (self.cu or 0) + value
        else:
            self.missing_cost = True

    def row(self, day: str, *, ledger: bool, tracked: bool) -> dict[str, Any]:
        missing = []
        if self.missing_start:
            missing.append("job start (ledger.jsonl start or manifest.json created_at)")
        if self.unclosed_jobs:
            missing.append("ledger.jsonl pool_job or terminal manifest for unclosed jobs")
        if self.up_s is None:
            missing.append("pool uptime (ledger.jsonl uptime_s, pool decisions or session times)")
        if self.cu is None or self.missing_cost:
            missing.append("ledger.jsonl pool cu_spent")
        if not ledger and not self.jobs:
            missing.append("ledger.jsonl pool jobs or completed pool manifests")
        if not tracked:
            missing.append("pool/events.jsonl fallback history")
        hours = self.up_s / 3600 if self.up_s is not None else None
        jobs = self.jobs if ledger or self.jobs else None
        busy = self.busy_s if jobs is not None and not self.missing_start else None
        cu = None if self.missing_cost else self.cu
        return {
            "day": day,
            "pool_hours": round(hours, 4) if hours is not None else None,
            "cu_spent": round(cu, 4) if cu is not None else None,
            "jobs": jobs,
            "busy_minutes": round(busy / 60, 3) if busy is not None else None,
            "utilisation_pct": round(100 * busy / self.up_s, 2) if busy is not None and self.up_s else None,
            "cu_per_hour": round(cu / hours, 4) if cu is not None and hours else None,
            "cu_per_job": round(cu / jobs, 4) if cu is not None and jobs else None,
            "fallbacks": sum(self.reasons.values()) if tracked else None,
            "top_reason": self.reasons.most_common(1)[0][0] if self.reasons else None,
            "unclosed_jobs": self.unclosed_jobs,
            "missing": missing,
        }


def _nonnegative(value: Any) -> bool:
    return type(value) in (int, float) and 0 <= value and math.isfinite(value)


def pool_report(cfg: ColabConfig, days: int = 7, *, now: dt.datetime | None = None) -> dict[str, Any]:
    """Recorded session-hours and completed pool leases, by UTC day. No probes, locks or writes."""
    now = (now or _utcnow()).astimezone(dt.timezone.utc)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    first = midnight - dt.timedelta(days=days - 1)
    buckets = {(first + dt.timedelta(days=i)).date(): _PoolDay() for i in range(days)}
    directory = pool_dir(cfg)

    def add_span(start: dt.datetime, end: dt.datetime, *, busy: bool = False) -> None:
        start, end = max(first, start), min(now, end)
        while start < end:
            stop = min(end, start.replace(hour=0, minute=0, second=0, microsecond=0) + dt.timedelta(days=1))
            bucket = buckets[start.date()]
            seconds = (stop - start).total_seconds()
            if busy:
                bucket.busy_s += seconds
            else:
                bucket.up_s = (bucket.up_s or 0) + seconds
            start = stop

    # Each uptime is cumulative since boot. Union intervals per slot, so that
    # heartbeat, job and stop observations overlap but successive boots add.
    spans = defaultdict(list)
    starts = {}
    ends = {}
    ledger_since = None
    for row in _read_jsonl(cfg.state_dir / "ledger.jsonl"):
        at = _parse(row.get("at"))
        if not at or at > now:
            continue
        ledger_since = min(ledger_since or at.date(), at.date())
        if not row.get("pool"):
            continue
        sid, job, event = row.get("session"), row.get("job"), row.get("event")
        uptime = row.get("uptime_s")
        if isinstance(sid, str) and _nonnegative(uptime):
            try:
                spans[sid].append((at - dt.timedelta(seconds=uptime), at))
            except OverflowError:
                pass
        if event in ("pool_heartbeat", "pool_end") and at >= first:
            buckets[at.date()].charge(row.get("cu_spent"))
        elif isinstance(job, str):
            if event == "start":
                starts[job] = at
            elif event == "pool_job":
                ends[job] = (at, row.get("cu_spent"))
            elif event == "run_end":
                # Auto also writes a summary with the very same job charge.
                ends.setdefault(job, (at, row.get("cu_spent")))

    # A zero balance delta emits no heartbeat/end row. Tick decisions and
    # the most recent slot record fill those gaps without extending a stale
    # observation up to the time the report happens to be read.
    opened = {}
    for row in _read_jsonl(directory / "decisions.jsonl"):
        sid, at = row.get("session"), _parse(row.get("at"))
        if not isinstance(sid, str) or not at or at > now:
            continue
        if row.get("action") == "up":
            opened[sid] = at
        elif row.get("action") in ("down", "recycle") and sid in opened:
            spans[sid].append((opened.pop(sid), at))
    for sid, rec in load_state(cfg)["sessions"].items():
        created = _parse(rec.get("created_at"))
        if created and (rec.get("boot_seconds") is not None or rec.get("state") == "up" or rec.get("last_heartbeat_at")):
            for key in ("last_heartbeat_at", "last_job_at", "ended_at"):
                if (at := _parse(rec.get(key))) and at <= now:
                    spans[sid].append((created, at))
    for intervals in spans.values():
        through = first
        for start, end in sorted(intervals):
            add_span(max(start, through), end)
            through = max(through, end)
    # today.json is a cumulative sample, not another session. Never call
    # sample_pool_hours here: even a status sample advances its watermark.
    try:
        sample = json.loads((directory / "today.json").read_text())
    except (OSError, ValueError):
        sample = {}
    if isinstance(sample, dict) and _nonnegative(sample.get("on_s")):
        at = _parse(sample.get("day"))
        if at and at.date() in buckets and buckets[at.date()].up_s is None:
            buckets[at.date()].up_s = sample["on_s"]

    # A submit's created_at precedes upload. Prefer the actual launch and,
    # when available, the remote exit time over a later fetch/release.
    finishes = {}
    for m in list_jobs(cfg.state_dir):
        job = m.get("job_id")
        if not isinstance(job, str) or not m.get("pool"):
            continue
        if created := _parse(m.get("created_at")):
            starts.setdefault(job, created)
        if m.get("status") in ("finished", "failed", "finished-unfetched", "stopped"):
            end = _parse(m.get("pool_released_at")) or _parse(m.get("updated_at"))
            if end and end <= now:
                posted, cost = ends.get(job, (end, None))
                ends[job] = (posted, cost if cost is not None else m.get("cu_spent"))
        if finished := _event_time({"start": m.get("pool_finished_epoch")}):
            finishes[job] = finished

    for job, (end, cost) in ends.items():
        if end < first:
            continue
        bucket = buckets[end.date()]
        bucket.jobs += 1
        bucket.charge(cost)
        start = starts.get(job)
        if start is None or start > end:
            bucket.missing_start = True
        else:
            finish = finishes.get(job, end)
            add_span(start, finish if start <= finish <= end else end, busy=True)

    for job, start in starts.items():
        if first <= start <= now and job not in ends:
            buckets[start.date()].unclosed_jobs += 1

    tracking = None
    for row in _read_jsonl(directory / "events.jsonl"):
        at = _parse(row.get("at"))
        if not at or at > now or row.get("event") not in ("tracking", "fallback"):
            continue
        tracking = min(tracking or at, at)
        if at >= first and row["event"] == "fallback":
            reason = " ".join(str(row.get("reason") or "-").split())
            buckets[at.date()].reasons[reason] += 1

    total = _PoolDay()
    rows = []
    for day, bucket in buckets.items():
        rows.append(bucket.row(
            day.isoformat(), ledger=ledger_since is not None and day >= ledger_since,
            tracked=tracking is not None and day >= tracking.date(),
        ))
        if bucket.up_s is not None:
            total.up_s = (total.up_s or 0) + bucket.up_s
        if bucket.cu is not None:
            total.cu = (total.cu or 0) + bucket.cu
        total.jobs += bucket.jobs
        total.busy_s += bucket.busy_s
        total.reasons.update(bucket.reasons)
        total.missing_start |= bucket.missing_start
        total.missing_cost |= bucket.missing_cost
        total.unclosed_jobs += bucket.unclosed_jobs
    return {
        "timezone": "UTC", "days": rows,
        "total": total.row("total", ledger=ledger_since is not None, tracked=tracking is not None),
        "fallbacks_since": tracking.isoformat() if tracking else None,
    }


def format_pool_report(payload: Mapping[str, Any]) -> str:
    def number(value: float | None, places: int = 2) -> str:
        return "-" if value is None else f"{value:.{places}f}"

    total = payload["total"]
    lines = []
    for row in [*payload["days"], total]:
        reason = row["top_reason"] or ""
        if len(reason) > 40:
            reason = reason[:39] + "…"
        unit = "job" if row["jobs"] == 1 else "jobs"
        lines.append(
            f"{row['day']:<10} {number(row['pool_hours']):>6} h {number(row['cu_spent']):>6} CU "
            f"{number(row['jobs'], 0):>3} {unit:<4} {number(row['busy_minutes'], 1):>6} min "
            f"{number(row['utilisation_pct'], 1):>5} % {number(row['cu_per_job']):>6} CU/job "
            f"{number(row['fallbacks'], 0):>3} fresh" + (f" ({reason})" if reason else "")
        )
    unit = "job" if total["jobs"] == 1 else "jobs"
    lines.append(
        f"served {number(total['jobs'], 0)} {unit} / {number(total['pool_hours'])} pool-h; "
        f"{number(total['cu_per_hour'])} CU per pool-hour; {number(total['cu_per_job'])} CU per served job"
    )
    return "\n".join(lines)


def _provision_error_time(rec: Mapping[str, Any]) -> dt.datetime | None:
    # Older boots only saved a note. A timeout could also have gone through
    # stopping before the slot went down.
    if not str(rec.get("note", "")).startswith(("could not provision a runtime", "provisioning failed")):
        return None
    return _parse(rec.get("error_at")) or _parse(rec.get("ended_at")) or _parse(rec.get("created_at"))


def pool_status(
    cfg: ColabConfig, cli: ColabCLI | None = None, *, check: bool = True, now: dt.datetime | None = None
) -> dict[str, Any]:
    """Where the pool stands. With ``check`` and a CLI, each session is asked if it is alive
    first (the heartbeat), which also recycles and scales down."""
    state = load_state(cfg)
    notes: list[str] = []
    now = now or _utcnow()
    if check and cli is not None:
        directory = pool_dir(cfg)
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / "tick.lock").open("a") as guard:
            if _try_lock(guard):
                state = load_state(cfg)
                notes = heartbeat(cfg, cli, state, now=now)
                save_state(cfg, state)
            else:
                notes.append("pool update in progress, showing local state")
    rows = []
    for session_id, rec in sorted(state["sessions"].items()):
        age = _minutes(rec.get("created_at"), now)
        idle = _minutes(max(str(rec.get("last_job_at") or ""), str(rec.get("created_at") or "")), now)
        free = rec.get("state") == "up" and age < cfg.pool_max_age_min and _lock_free(cfg, session_id)
        note = " ".join(str(rec.get("note") or "").split())
        error_at = _provision_error_time(rec)
        error_age = max(0.0, (now - error_at).total_seconds() / 60) if error_at else None
        if rec.get("state") == "down" and error_age is not None and error_age >= 60:
            note, error_age = "", None
        rows.append(
            {
                "id": session_id,
                "state": rec.get("state", "?"),
                "drive": rec.get("drive", True),
                "age_min": round(age, 1),
                "idle_min": round(idle, 1),
                "free": free,
                "jobs": int(rec.get("jobs") or 0),
                "boot_seconds": rec.get("boot_seconds"),
                "cu": rec.get("cu_total", 0.0),
                "repos": sorted(rec.get("repos", {})),
                "cache": sorted(rec.get("cache", {})),
                "note": note,
                "error_age_min": round(error_age, 1) if error_age is not None else None,
            }
        )
    pace = compute_pace(cfg, now=now)
    profile = load_profile(cfg)
    queued = len(_queued(cfg))
    busy = sum(row["state"] == "up" and not row["free"] for row in rows)
    return {
        "desired": min(pool_cap(cfg), max(state["desired"], busy + queued)),
        "queued": queued,
        "max_runtimes": cfg.max_runtimes,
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
        "notes": [" ".join(note.split()) for note in notes],
        "today": sample_pool_hours(cfg, now=now),
        "profile": profile,
        "busy_line": format_busy_line(profile),
        "push_idle_min": cfg.pool_push_idle_min,
        "on_pace_idle_min": cfg.pool_on_pace_idle_min,
        "tick_ease_idle_min": cfg.pool_tick_ease_idle_min,
    }


def pool_up(
    cfg: ColabConfig, cli: ColabCLI, size: int | None = None, *, wait_timeout: float | None = None,
) -> dict[str, Any]:
    """Explicit up waits for admission. Opportunistic warm-ups can defer to the next tick."""
    directory = pool_dir(cfg)
    directory.mkdir(parents=True, exist_ok=True)
    cap = pool_cap(cfg)
    desired = cap if size is None else max(0, min(int(size), cap))
    wait = _AdmissionWait(cfg, wait_timeout, "pool capacity") if wait_timeout is not None else None
    notes: list[str] = []
    with (directory / "tick.lock").open("a") as guard:
        while not _try_lock(guard):
            if wait is None:
                return pool_status(cfg, check=False) | {"notes": ["pool update in progress"]}
            wait.pause()
        state = load_state(cfg)
        state["desired"] = desired
        if desired == 0:
            return _stop_all(cfg, cli, state, "pool down")
        notes = heartbeat(cfg, cli, state)
        save_state(cfg, state)
        if compute_pace(cfg).state == EASE:
            notes.append(
                f"the credit pool is under EASE: a session with no job for {cfg.pool_ease_idle_min:g} min is stopped"
            )
        usage = record_usage_quiet(cfg, cli)
        while True:
            state = load_state(cfg)
            if len(_live_sessions(state)) >= min(desired, state["desired"]):
                break
            sid = _next_session_id(state, cap)
            if sid is None:
                break
            started, usage = _boot_session(cfg, cli, sid, notes, usage, _utcnow(),
                                           background=False, wait=wait, guard=guard)
            if started is None and wait is not None:
                fcntl.flock(guard, fcntl.LOCK_UN)
                wait.pause()
                while not _try_lock(guard):
                    wait.pause()
                wait.remaining()
            elif not started:
                break
    return pool_status(cfg, None, check=False) | {"notes": notes}


def _stop_all(cfg: ColabConfig, cli: ColabCLI, state: dict[str, Any], note: str) -> dict[str, Any]:
    live = dict(_live_sessions(state))
    usage = record_usage_quiet(cfg, cli) if live else None
    notes = []
    for session_id, rec in sorted(live.items()):
        stopped = _stop_session(cfg, cli, session_id, rec, usage, note)
        notes.append(f"stopped {session_id}" if stopped else f"{session_id} stop pending")
    state["desired"] = 0
    save_state(cfg, state)
    return pool_status(cfg, None, check=False) | {"notes": notes or ["no session was up"]}


def format_pool_status(payload: Mapping[str, Any]) -> str:
    """``colab-run pool status`` as a table a person reads at a glance."""
    cap = int(payload["cap"])
    today = payload.get("today") or {}
    on_h = float(today.get("on_h") or 0.0)
    idle_h = float(today.get("idle_h") or 0.0)
    lines = [
        f"Colab pool: {len(payload['free'])} free of {payload['desired']} wanted (cap {cap}); "
        f"{payload['queued']} queued; credit pool {payload['pace']}",
        f"  on    {on_h:5.1f} h  today",
        f"  idle  {idle_h:5.1f} h  today",
        f"  busy  {payload.get('busy_line') or '—'}",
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
        if note and row.get("error_age_min") is not None:
            detail = note if len(note) <= 78 else note[:36] + "…" + note[-41:]
            lines.append(f"  {row['id']:<10} {state:<14} error {row['error_age_min']:.0f}m ago{detail}")
            continue
        if row.get("drive") is False:
            note += "  no Drive: builds kept in memory only"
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
    directory = pool_dir(cfg)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "tick.lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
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


# --- a repo's own .lake/build, kept across sessions ---
#
# The toolchain archive makes elan and Mathlib instant. The first `lake build` is still about
# 50 minutes, because the repository's own `.lake/build` (oleans and traces) was never cached.
# An archive of that tree, keyed by repo and by the toolchain/manifest hash, is what turns the
# next cold start into a restore plus the modules that actually changed.

BUILD_KEEP = 2
BUILD_HOUR_S = 3600.0
# One build-tree archive to Drive (a few hundred MB). Healthy runs take seconds to a few minutes.
BUILD_ARCHIVE_S = 600
RECYCLE_LEAD_MIN = 30.0
DEMAND_WINDOW_MIN = 30.0
PROFILE_DAYS = 14
BUSY_LEAD_MIN = 10.0
_HEALTH_TOKENS = frozenset(
    {
        "health",
        "healthkit",
        "applehealth",
        "medical",
        "patient",
        "patients",
        "clinical",
        "hipaa",
        "ehr",
        "fhir",
        "dicom",
        "pathology",
        "prescription",
        "biometric",
        "biometrics",
    }
)
_DOW = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
WARM_THREADS: list[Any] = []


def is_health_or_medical(text: str) -> bool:
    """True when a path, label or command names health or medical data.

    Tick and the warm-up never treat that work as demand: the pool stays down rather than
    start a runtime for it. Tokens are the same health set the upload guard uses, matched on
    path segments so a word inside a longer token is not a hit."""
    if not text:
        return False
    for seg in re.split(r"[/\\]", text):
        parts = [p for p in re.split(r"[^a-z0-9]+", seg.lower()) if p]
        tokens = set(parts)
        if len(parts) >= 2:
            tokens.add("".join(parts))
        if tokens & _HEALTH_TOKENS:
            return True
    return False


def _build_folder(cfg: ColabConfig, repo_id: str) -> str:
    return f"{cfg.drive_mount.rstrip('/')}/{cfg.pool_cache_dir}/builds/{repo_id}"


def _build_archive_path(cfg: ColabConfig, repo_id: str, key: str, now: dt.datetime) -> str:
    stamp = now.strftime("%Y%m%dT%H%M%S") + f"{now.microsecond:06d}"
    return f"{_build_folder(cfg, repo_id)}/{key}-{stamp}.tar.gz"


def _append_pool_log(path: Path, row: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
    except OSError:
        pass


def _log_build(cfg: ColabConfig, row: dict[str, Any]) -> None:
    _append_pool_log(pool_dir(cfg) / "build.jsonl", row)


def record_fallback(cfg: ColabConfig, command: str, reason: str) -> None:
    _append_pool_log(pool_dir(cfg) / "events.jsonl", {
        "at": utc_now_iso(), "event": "fallback", "command": command, "reason": reason,
    })


def _pin_key(repo_root: str | None) -> str:
    if not repo_root:
        return "unpinned"
    spec = cache_spec(Path(repo_root))
    return str(spec["key"]) if spec else "unpinned"


POOL_BUILD_ARCHIVE = r'''
import json, os, tarfile
print("__POOL_BUILD_ARCHIVE__")
CFG = json.loads({cfg_json!r})
root = CFG["work_root"]
build = os.path.join(root, ".lake", "build")

def _size(path):
    total = 0
    if os.path.isfile(path):
        try:
            return os.path.getsize(path)
        except OSError:
            return 0
    for dirpath, _, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(dirpath, name))
            except OSError:
                pass
    return total

if not os.path.isdir(build):
    print("__POOL_BUILD__ archived=false reason=empty")
else:
    extras = []
    total = _size(build)
    manifest = os.path.join(root, "lake-manifest.json")
    if os.path.isfile(manifest):
        extras.append(manifest)
        total += _size(manifest)
    lake = os.path.join(root, ".lake")
    if os.path.isdir(lake):
        for dirpath, _, files in os.walk(lake):
            rel = os.path.relpath(dirpath, lake)
            if rel == "build" or rel.startswith("build" + os.sep):
                continue
            for name in files:
                if name.endswith(".trace"):
                    path = os.path.join(dirpath, name)
                    extras.append(path)
                    total += _size(path)
    if total > int(CFG["max_bytes"]):
        print("__POOL_BUILD__ archived=false reason=size bytes=" + str(total))
    else:
        dest = CFG["archive"]
        part = dest + ".part"
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with tarfile.open(part, "w:gz", compresslevel=1) as tf:
            tf.add(build, arcname=".lake/build")
            for path in extras:
                tf.add(path, arcname=os.path.relpath(path, root))
        os.replace(part, dest)
        folder = os.path.dirname(dest)
        names = [n for n in os.listdir(folder) if n.endswith(".tar.gz")]
        ranked = sorted(names, key=lambda n: os.path.getmtime(os.path.join(folder, n)), reverse=True)
        for old in ranked[2:]:
            try:
                os.unlink(os.path.join(folder, old))
            except OSError:
                pass
        print("__POOL_BUILD__ archived=true bytes=" + str(total) + " kept=" + str(min(2, len(ranked))))
'''

POOL_BUILD_RESTORE = r'''
import json, os, tarfile
print("__POOL_BUILD_RESTORE__")
CFG = json.loads({cfg_json!r})
folder = CFG["folder"]
key = CFG["key"]
root = CFG["work_root"]
if not os.path.isdir(folder):
    print("__POOL_BUILD__ restored=false reason=none")
else:
    cands = []
    prefix = key + "-"
    for name in os.listdir(folder):
        if name.startswith(prefix) and name.endswith(".tar.gz"):
            cands.append(os.path.join(folder, name))
    if not cands:
        print("__POOL_BUILD__ restored=false reason=none")
    else:
        newest = max(cands, key=os.path.getmtime)
        os.makedirs(root, exist_ok=True)
        with tarfile.open(newest, "r:gz") as tf:
            tf.extractall(root, filter="data")
        print("__POOL_BUILD__ restored=true archive=" + os.path.basename(newest))
'''


def _archive_repo_build(
    cfg: ColabConfig,
    cli: ColabCLI,
    rec: dict[str, Any],
    repo_id: str,
    *,
    force: bool,
    now: dt.datetime | None = None,
    timeout: float = BUILD_ARCHIVE_S,
) -> str:
    """Archive one work tree's `.lake/build`. At most once an hour unless ``force`` (a stop)."""
    repo = rec.get("repos", {}).get(repo_id)
    if not isinstance(repo, dict):
        return "empty"
    now = now or _utcnow()
    if not force:
        last = _parse(repo.get("build_archived_at"))
        if last is not None and (now - last).total_seconds() < BUILD_HOUR_S:
            return "hour"
    key = _pin_key(str(repo.get("root") or ""))
    archive = _build_archive_path(cfg, repo_id, key, now)
    code = POOL_BUILD_ARCHIVE.format(
        cfg_json=json.dumps(
            {
                "work_root": f"{REMOTE_ROOT}/work/{repo_id}",
                "archive": archive,
                "max_bytes": int(cfg.pool_build_max_bytes),
                "repo_id": repo_id,
                "key": key,
            }
        )
    )
    try:
        # Bounded: on 11 Dec a stop-time archive hung on a stale Drive mount and held the
        # launchd tick (one instance at a time) for an hour while the idle session ran on.
        res = cli.exec_code(rec["id"], code, timeout=timeout, hard_timeout=timeout)
    except Exception as exc:
        _log_build(
            cfg,
            {
                "at": now.isoformat(timespec="seconds"),
                "action": "error",
                "repo_id": repo_id,
                "reason": redact_url_queries(str(exc))[:300],
            },
        )
        return "error"
    out = res.stdout or ""
    if res.returncode != 0:
        _log_build(
            cfg,
            {
                "at": now.isoformat(timespec="seconds"),
                "action": "error",
                "repo_id": repo_id,
                "reason": redact_url_queries(cli_detail(res, 200)),
            },
        )
        return "error"
    if "reason=size" in out:
        _log_build(
            cfg,
            {
                "at": now.isoformat(timespec="seconds"),
                "action": "skip",
                "repo_id": repo_id,
                "reason": f"archive over {cfg.pool_build_max_bytes} bytes",
                "detail": redact_url_queries(out.strip())[:300],
            },
        )
        return "skip"
    if "archived=true" in out:
        repo["build_archived_at"] = now.isoformat(timespec="seconds")
        _log_build(
            cfg,
            {
                "at": now.isoformat(timespec="seconds"),
                "action": "archive",
                "repo_id": repo_id,
                "key": key,
                "archive": archive.rsplit("/", 1)[-1],
            },
        )
        return "ok"
    return "empty"


def _archive_session_builds(
    cfg: ColabConfig, cli: ColabCLI, rec: dict[str, Any], *, force: bool, deadline: float | None = None
) -> None:
    now = _utcnow()
    for repo_id in list(rec.get("repos", {})):
        timeout = BUILD_ARCHIVE_S if deadline is None else min(BUILD_ARCHIVE_S, deadline - time.monotonic())
        if timeout < 1:
            break
        _archive_repo_build(cfg, cli, rec, str(repo_id), force=force, now=now, timeout=timeout)


def _restore_build_for(cfg: ColabConfig, cli: ColabCLI, session: str, spec: Mapping[str, Any]) -> str | None:
    code = POOL_BUILD_RESTORE.format(
        cfg_json=json.dumps(
            {
                "folder": _build_folder(cfg, str(spec["repo_id"])),
                "key": str(spec["key"]),
                "work_root": f"{REMOTE_ROOT}/work/{spec['repo_id']}",
            }
        )
    )
    try:
        res = cli.exec_code(session, code, timeout=CACHE_RESTORE_S, hard_timeout=CACHE_RESTORE_S)
    except Exception as exc:
        _log_build(
            cfg,
            {
                "at": utc_now_iso(),
                "action": "error",
                "repo_id": spec.get("repo_id"),
                "reason": redact_url_queries(str(exc))[:300],
            },
        )
        return None
    if res.returncode != 0:
        _log_build(
            cfg,
            {
                "at": utc_now_iso(),
                "action": "error",
                "repo_id": spec.get("repo_id"),
                "reason": redact_url_queries(cli_detail(res, 200)),
            },
        )
        return None
    if "restored=true" not in (res.stdout or ""):
        return None
    name = ""
    m = re.search(r"archive=(\S+)", res.stdout or "")
    if m:
        name = m.group(1)
    return f"restored build {name or spec['key']} for {spec['repo_id']} on {session}"


# --- hours, profile, tick ---

def _atomic_json(path: Path, payload: Mapping[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(dict(payload), sort_keys=True, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except (OSError, TypeError, ValueError):
        pass


def sample_pool_hours(cfg: ColabConfig, *, now: dt.datetime | None = None) -> dict[str, float]:
    """Add the time since the last sample to today's on-hours and idle-hours.

    The first sample only sets the mark, so a status just after boot does not invent a day of
    uptime. A free session counts as idle; one holding a job counts as on only."""
    now = now or _utcnow()
    day = now.strftime("%Y-%m-%d")
    path = pool_dir(cfg) / "today.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, json.JSONDecodeError):
        raw = {}
    if not isinstance(raw, dict) or raw.get("day") != day:
        raw = {"day": day, "on_s": 0.0, "idle_s": 0.0, "at": None}
    at = _parse(raw.get("at"))
    if at is not None:
        state = load_state(cfg)
        for sid, rec in state["sessions"].items():
            if rec.get("state") != "up":
                continue
            created = _parse(rec.get("created_at")) or now
            span = max(0.0, (now - max(at, created)).total_seconds())
            raw["on_s"] = float(raw.get("on_s") or 0.0) + span
            if _lock_free(cfg, sid):
                raw["idle_s"] = float(raw.get("idle_s") or 0.0) + span
    raw["at"] = now.isoformat(timespec="seconds")
    raw["day"] = day
    _atomic_json(path, raw)
    return {
        "on_h": round(float(raw.get("on_s") or 0.0) / 3600.0, 2),
        "idle_h": round(float(raw.get("idle_s") or 0.0) / 3600.0, 2),
    }


def load_profile(cfg: ColabConfig) -> dict[str, Any]:
    path = pool_dir(cfg) / "profile.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, json.JSONDecodeError):
        data = {}
    return data if isinstance(data, dict) else {}


def format_busy_line(profile: Mapping[str, Any]) -> str:
    """One line: weekday and UTC hour ranges that were busy both of the last two weeks."""
    rows = profile.get("busy") if isinstance(profile.get("busy"), list) else []
    by: dict[int, list[int]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            dow = int(row["dow"])
            hour = int(row["hour"])
        except (KeyError, TypeError, ValueError):
            continue
        if 0 <= dow <= 6 and 0 <= hour <= 23:
            by.setdefault(dow, []).append(hour)
    parts: list[str] = []
    for dow in range(7):
        hours = sorted(set(by.get(dow, [])))
        if not hours:
            continue
        ranges: list[str] = []
        start = prev = hours[0]
        for hour in hours[1:]:
            if hour == prev + 1:
                prev = hour
                continue
            ranges.append(f"{start:02d}Z" if start == prev else f"{start:02d}–{prev:02d}Z")
            start = prev = hour
        ranges.append(f"{start:02d}Z" if start == prev else f"{start:02d}–{prev:02d}Z")
        parts.append(f"{_DOW[dow]} {' '.join(ranges)}")
    return " ".join(parts) if parts else "—"


def _read_jsonl(path: Path | None) -> list[dict[str, Any]]:
    if path is None or not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def _row_blob(row: Mapping[str, Any]) -> str:
    return " ".join(str(row.get(k) or "") for k in ("label", "reason", "cwd", "path", "source", "cmd", "command"))


def _heavy_tool(cmd: str) -> bool:
    from fleet.job_size import command_signature

    sig = command_signature(cmd)
    head = sig.split(" ", 1)[0] if sig else ""
    # Builds only. Python jobs in heavy-slot are mostly this Mac's own background tools
    # (embedders, collectors) that never go to Colab; counting them marked ~70% of the
    # week busy and held an idle session (11 Dec 2026). A Python sweep that is meant for
    # Colab shows up as an eligible routing row instead.
    return head in {"lake", "cargo"}


def _event_time(row: Mapping[str, Any]) -> dt.datetime | None:
    at = _parse(row.get("at"))
    if at is not None:
        return at
    start = row.get("start")
    if isinstance(start, (int, float)) and not isinstance(start, bool):
        try:
            return dt.datetime.fromtimestamp(float(start), dt.timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    return None


def _hour_of_week(moment: dt.datetime) -> int:
    return moment.weekday() * 24 + moment.hour


def build_profile(
    routing_rows: Sequence[Mapping[str, Any]],
    job_rows: Sequence[Mapping[str, Any]],
    *,
    now: dt.datetime,
) -> dict[str, Any]:
    """Hour-of-week demand over the last 14 days.

    Each hour-of-week occurs twice in that window. It is busy only when both occurrences had
    eligible work: a Colab-eligible routing decision, or a heavy-slot ``lake`` / ``cargo``
    build. One week's spike does not keep a session warm the next week. Health and
    medical paths are ignored."""
    weeks: dict[int, set[int]] = {}
    window = dt.timedelta(days=PROFILE_DAYS)
    week = dt.timedelta(days=7)

    def _mark(moment: dt.datetime) -> None:
        age = now - moment
        if age.total_seconds() < 0 or age > window:
            return
        bucket = 0 if age < week else 1
        weeks.setdefault(_hour_of_week(moment), set()).add(bucket)

    for row in routing_rows:
        if is_health_or_medical(_row_blob(row)):
            continue
        eligible = row.get("auto_eligible")
        if eligible is False and row.get("target") != "colab":
            continue
        if eligible is not True and row.get("target") != "colab" and not row.get("colab_ok"):
            continue
        moment = _event_time(row)
        if moment is not None:
            _mark(moment)
    for row in job_rows:
        cmd = str(row.get("cmd") or row.get("command") or "")
        if is_health_or_medical(_row_blob(row)) or not _heavy_tool(cmd):
            continue
        moment = _event_time(row)
        if moment is not None:
            _mark(moment)
    busy = []
    for how in sorted(weeks):
        if weeks[how] >= {0, 1}:
            dow, hour = divmod(how, 24)
            busy.append({"dow": dow, "hour": hour, "label": f"{_DOW[dow]} {hour:02d}:00Z"})
    return {
        "at": now.isoformat(timespec="seconds"),
        "window_days": PROFILE_DAYS,
        "weeks": 2,
        "rule": "busy when both of the last 2 weeks had eligible work in this hour-of-week",
        "why": (
            "Each hour-of-week occurs twice in 14 days. Requiring both keeps a one-off spike "
            "from holding a session the following week."
        ),
        "busy": busy,
    }


def _busy_set(profile: Mapping[str, Any]) -> set[int]:
    out: set[int] = set()
    for row in profile.get("busy") or []:
        if isinstance(row, dict):
            try:
                out.add(int(row["dow"]) * 24 + int(row["hour"]))
            except (KeyError, TypeError, ValueError):
                continue
    return out


def parse_heavy_status(text: str) -> tuple[bool, bool]:
    """``(all_held, mentions_waiting)`` from ``heavy-slot status``.

    A slot marked ``off`` is outside the limit and does not have to be held. Held means every
    slot still in service is busy."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip().lower().startswith("slot ")]
    active = [ln for ln in lines if ": off" not in ln.lower()]
    held = bool(active) and all(": free" not in ln.lower() for ln in active)
    return held, "waiting" in text.lower()


def _queued_jobs(rows: Sequence[Mapping[str, Any]], now: dt.datetime) -> int:
    """Jobs that had to wait because every heavy slot was held. Health paths are not counted."""
    n = 0
    window = DEMAND_WINDOW_MIN * 60.0
    for row in rows:
        if is_health_or_medical(_row_blob(row)):
            continue
        if row.get("queued") or str(row.get("event") or "") in {"wait", "queued"}:
            n += 1
            continue
        moment = _event_time(row)
        try:
            waited_n = float(row.get("waited"))
        except (TypeError, ValueError):
            waited_n = 0.0
        if moment is not None and waited_n > 0 and 0 <= (now - moment).total_seconds() <= window:
            n += 1
    return n


def recent_colab_routes(rows: Sequence[Mapping[str, Any]], now: dt.datetime) -> list[dict[str, Any]]:
    """Colab-eligible jobs routed to Colab in the last 30 minutes, health paths left out."""
    out: list[dict[str, Any]] = []
    window = DEMAND_WINDOW_MIN * 60.0
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        moment = _event_time(row)
        if moment is None or not (0 <= (now - moment).total_seconds() <= window):
            continue
        if row.get("target") != "colab":
            continue
        if row.get("auto_eligible") is False and not row.get("colab_ok"):
            continue
        if is_health_or_medical(_row_blob(row)):
            continue
        out.append(dict(row))
    return out


def tick_idle_min(cfg: ColabConfig, pace_state: str) -> float:
    if pace_state == "PUSH":
        return float(cfg.pool_push_idle_min)
    if pace_state == "EASE":
        return float(cfg.pool_tick_ease_idle_min)
    return float(cfg.pool_on_pace_idle_min)


def _decide(cfg: ColabConfig, action: str, reason: str, **extra: Any) -> dict[str, Any]:
    row = {
        "at": utc_now_iso(),
        "action": action,
        "reason": redact_url_queries(reason)[:500],
        **extra,
    }
    _append_pool_log(pool_dir(cfg) / "decisions.jsonl", row)
    return row


def _live_sessions(state: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    return [(sid, rec) for sid, rec in state["sessions"].items() if rec.get("state") in ("up", "booting", "stopping")]


def _next_session_id(state: Mapping[str, Any], cap: int) -> str | None:
    for n in range(1, cap + 1):
        sid = f"pool-{n}"
        rec = state["sessions"].get(sid)
        if rec is None or rec.get("state") not in ("up", "booting", "stopping"):
            return sid
    return None


def _provision_boot(cfg: ColabConfig, cli: ColabCLI, rec: dict[str, Any]) -> None:
    """Publish only this boot's result. Pool commands own the shared session state."""
    notes: list[str] = []
    started = time.monotonic()
    try:
        _provision(cfg, cli, rec, notes)
        rec["state"] = "up"
        rec["boot_seconds"] = round(time.monotonic() - started, 1)
        notes.append(f"{rec['id']} is up in {rec['boot_seconds']:.0f} s")
    except Exception as exc:
        detail = " ".join(redact_url_queries(str(exc)).split())[:300]
        rec.update(state="stopping", note=f"provisioning failed: {detail}", error_at=utc_now_iso())
        notes.append(f"{rec['id']} {rec['note']}")
    _atomic_write_json(pool_dir(cfg) / f"{rec['id']}.boot.json", {"record": rec, "notes": notes})


def _launch_provision(cfg: ColabConfig, cli: ColabCLI, rec: dict[str, Any], lease_fd: int) -> subprocess.Popen:
    # The worker inherits the boot lease, but none of launchd's pipes or the tick lock.
    settings = asdict(cfg) | {"state_dir": str(cfg.state_dir), "colab_bin": cli.colab_bin, "auth": cli.auth}
    return subprocess.Popen(
        [sys.executable, "-m", "fleet.colab_pool", json.dumps(settings), json.dumps(rec)],
        cwd=Path(__file__).resolve().parents[1], pass_fds=(lease_fd,), start_new_session=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _boot_in_progress(cfg: ColabConfig, rec: dict[str, Any], notes: list[str], now: dt.datetime) -> bool:
    """Adopt a matching worker result, or recover a boot whose owner disappeared."""
    token = rec.get("boot_id")
    if token:
        with (pool_dir(cfg) / "boot.lock").open("a+") as lease:
            if not _try_lock(lease):
                lease.seek(0)
                if lease.read().strip() == token:
                    return True
        try:
            result = json.loads((pool_dir(cfg) / f"{rec['id']}.boot.json").read_text())
        except (OSError, ValueError):
            result = {}
        finished = result.get("record", {})
        if finished.get("boot_id") == token:
            rec.update(finished)
            notes.extend(result["notes"])
            return False
    elif _minutes(rec.get("created_at"), now) < BOOT_TIMEOUT_MIN:
        return True  # A boot record from an older version.
    rec.update(state="stopping", note="a pool up that did not finish")
    return False


@contextmanager
def _outside_pool_lock(guard: TextIO):
    """The boot lease and published booting record protect a slow allocation."""
    fcntl.flock(guard, fcntl.LOCK_UN)
    try:
        yield
    finally:
        fcntl.flock(guard, fcntl.LOCK_EX)


def _boot_session(
    cfg: ColabConfig, cli: ColabCLI, session_id: str, notes: list[str], usage: UsageInfo | None,
    now: dt.datetime, *, guard: TextIO, background: bool = True, wait: _AdmissionWait | None = None,
) -> tuple[bool | None, UsageInfo | None]:
    """Called under tick.lock. None means retry admission after releasing the lock."""
    from fleet.colab_guard import check_colab_availability, session_slots_full

    directory = pool_dir(cfg)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "boot.lock").open("a+") as lease:
        if not _try_lock(lease):
            notes.append("a pool boot is already in progress")
            return None, usage
        state = load_state(cfg)
        if session_id in dict(_live_sessions(state)) or len(_live_sessions(state)) >= pool_cap(cfg):
            return False, usage
        if _runtime_count(cfg, state) >= cfg.max_runtimes:
            if wait is None:
                notes.append(f"{session_id} deferred: max_runtimes={cfg.max_runtimes} reached")
            return None, usage
        if usage is None:
            usage = record_usage_quiet(cfg, cli)
        ok, why = check_colab_availability(cfg, cli=cli)
        if not ok:
            if wait is not None and session_slots_full(why):
                wait.refused(why)
                return None, None  # Refresh usage on the next attempt.
            notes.append(f"{session_id} not started: {why}")
            return False, usage
        deadline = cli_deadline.get()
        if wait is None and deadline is not None and deadline - time.monotonic() < 1:
            notes.append(f"{session_id} boot deferred to the next tick")
            return False, usage
        token = uuid.uuid4().hex
        lease.truncate(0)
        lease.write(token)
        lease.flush()
        rec = {
            "id": session_id, "state": "booting", "boot_id": token, "created_at": now.isoformat(timespec="seconds"),
            "balance_start_cu": usage.balance_cu if usage else None,
            "jobs": 0, "cu_jobs": 0.0, "cu_recorded": 0.0, "cache": {}, "repos": {},
        }
        timeout = START_S if background else 900
        if wait is not None:
            timeout = min(timeout, wait.remaining())
        state["sessions"][session_id] = rec
        if background and wait is not None:
            state["desired"] = max(state["desired"], len(_live_sessions(state)))
        _atomic_write_json(directory / STATE_FILE, state)
        with _outside_pool_lock(guard):
            res = cli.new_session(session_id, gpu=DEFAULT_GPU, high_mem=cfg.pool_high_mem, timeout=timeout)
        state = load_state(cfg)
        current = state["sessions"].get(session_id, {})
        if current.get("boot_id") == token and current.get("state") != "booting":
            # pool down can finish while Colab is still answering "new". The boot lease
            # prevents reuse of the name until we have reconciled that late runtime.
            current.update(state="stopping", note="boot cancelled during runtime creation")
            _stop_session(cfg, cli, session_id, current, usage, current["note"])
            save_state(cfg, state)
            return False, usage
        state["sessions"][session_id] = rec
        # 'colab new' saves the named session before printing its final READY
        # line. The tick's shared deadline can expire as the CLI exits. In
        # that case continue normal provisioning, never start a second runtime.
        ready = any(stream.rstrip().splitlines()[-1:] == ["[colab] Session READY."]
                    for stream in (res.stdout, res.stderr))
        if res.returncode and not (ready and (res.timed_out or _alive(cli, session_id) is True)):
            message = " ".join(cli_detail(res, 200).split())
            message = message.removeprefix(f"[colab] Creating session '{session_id}'...").strip()
            if res.timed_out:
                message = "timed out" + (f" ({message})" if message else "")
            elif ready:
                message = "could not confirm session after READY"
            message = message or f"exit {res.returncode}"
            detail = f"could not provision a runtime: {message}"
            rec.update(state="stopping" if res.timed_out else "down", note=detail, error_at=utc_now_iso())
            save_state(cfg, state)
            if wait is not None and not ready and _allocation_refused(res):
                wait.refused()
                return None, usage
            notes.append(f"{session_id} not started: {detail}")
            return False, usage
        if background:
            try:
                _launch_provision(cfg, cli, rec, lease.fileno())
            except OSError as exc:
                notes.append(f"{session_id} could not launch provisioning: {exc}")
        else:
            with _outside_pool_lock(guard):
                _provision_boot(cfg, cli, dict(rec))
    # Other commands can change the pool during a foreground build, including pool down.
    state = load_state(cfg)
    rec = state["sessions"].get(session_id, {})
    if rec.get("boot_id") != token or rec.get("state") != "booting":
        return rec.get("boot_id") == token and rec.get("state") == "up", usage
    if _boot_in_progress(cfg, rec, notes, now):
        notes.append(f"{session_id} provisioning in background")
        return True, usage
    if rec["state"] == "stopping":
        _stop_session(cfg, cli, session_id, rec, usage, rec["note"])
    usage = record_usage_quiet(cfg, cli)
    _record_session_cu(cfg, rec, usage, "pool_heartbeat", "boot", _utcnow())
    save_state(cfg, state)
    return rec["state"] == "up", usage


def _close_dead(
    cfg: ColabConfig, cli: ColabCLI, state: dict[str, Any], usage: UsageInfo | None, now: dt.datetime
) -> list[str]:
    notes: list[str] = []
    for sid, rec in _live_sessions(state):
        if rec.get("state") == "booting" and _boot_in_progress(cfg, rec, notes, now):
            continue
        if rec.get("state") == "stopping":
            stopped = _stop_session(cfg, cli, sid, rec, usage, rec["note"])
            notes.append(f"{sid} stopped" if stopped else f"{sid} stop pending")
            continue
        if _alive(cli, sid) is not False:
            continue
        _stop_session(cfg, cli, sid, rec, usage, "reclaimed by Colab", reclaimed=True)
        notes.append(f"{sid} was reclaimed by Colab and is closed in the ledger")
    return notes


_SUBMIT_EXIT_PROBE = """
import os
path = JOB_ROOT + "/out/exit_code"
if os.path.isfile(path):
    with open(path) as marker:
        print("SUBMIT_EXIT", int(marker.read()), int(os.stat(path).st_mtime))
elif not os.path.exists(JOB_ROOT + "/out/pid"):
    print("SUBMIT_NO_PID")
"""


_EXIT_MARKER = re.compile(r"^SUBMIT_EXIT (-?[0-9]{1,10}) ([0-9]{1,12})$", re.MULTILINE)


def _one_shot_candidate(m: Mapping[str, Any]) -> bool:
    if not m.get("job_id") or not m.get("session"):
        return False
    if m.get("pool") or m.get("pool_token") or m.get("stopped_at") or m.get("status") == "stopped":
        return False
    if m.get("auto"):
        pid = m.get("watcher_pid")
        # Older manifests cannot establish that their watcher died.
        return type(pid) is int and pid > 0 and not _pid_alive(pid)
    return True


def _fetch_orphan_changes(cfg: ColabConfig, cli: ColabCLI, m: dict[str, Any], deadline: float) -> None:
    """Keep auto's work-tree outputs in the job directory without changing the owner's checkout."""
    from fleet.colab_auto import pack_return_code

    code = pack_return_code(pull_paths=m.get("pull_paths", []), work_root="/content/work",
                            manifest_path="/content/pre_manifest.json")
    remaining = deadline - time.monotonic()
    if remaining < 1:
        raise ColabError("return archive deadline reached")
    res = cli.exec_code(m["session"], code, timeout=remaining, hard_timeout=remaining)
    if res.returncode or res.timed_out:
        raise ColabError(cli_detail(res, 200))
    remaining = int(deadline - time.monotonic())
    if remaining < 1:
        raise ColabError("return download deadline reached")
    path = job_dir(cfg.state_dir, m["job_id"]) / "return.tar.gz"
    partial = path.with_suffix(".part")
    try:
        res = cli.download(m["session"], "/content/return.tar.gz", str(partial), timeout=remaining)
        if res.returncode or res.timed_out:
            raise ColabError(cli_detail(res, 200))
        partial.replace(path)
    finally:
        partial.unlink(missing_ok=True)


def _sweep_one_shots(
    cfg: ColabConfig, cli: ColabCLI, manifests: Sequence[dict[str, Any]], now: dt.datetime,
    usage: UsageInfo | None, deadline: float,
) -> list[str]:
    candidates = [m for m in manifests if _one_shot_candidate(m)]
    remaining = deadline - time.monotonic()
    if not candidates or remaining < 1:
        return []
    try:
        listing = cli.sessions(timeout=min(PROBE_S, remaining))
    except (ColabError, OSError) as exc:
        return [f"one-shot sweep could not list sessions: {redact_url_queries(str(exc))[:200]}"]
    if listing.returncode or listing.timed_out:
        return []
    live = {row["session"]: row["gpu"] for row in parse_sessions_output(listing.stdout)}
    for sid, _ in _live_sessions(load_state(cfg)):
        live.pop(sid, None)
    notes = []
    for snapshot in sorted(candidates, key=lambda m: m.get("sweep_checked_at", "")):
        job, session = snapshot["job_id"], snapshot["session"]
        if session not in live:
            continue
        if deadline - time.monotonic() < 1:
            break
        with _job_lock(cfg, job) as lock:
            if not _try_lock(lock):
                continue
            m = load_manifest(cfg.state_dir, job)
            if m["session"] != session or not _one_shot_candidate(m):
                continue
            try:
                _sweep_one_shot(cfg, cli, m, live[session], now, usage, deadline, notes)
            except (ColabError, OSError) as exc:
                notes.append(f"{job}: {redact_url_queries(str(exc))[:200]}")
    return notes


def _sweep_one_shot(cfg: ColabConfig, cli: ColabCLI, m: dict[str, Any], hardware: str, now: dt.datetime,
                    usage: UsageInfo | None, deadline: float, notes: list[str]) -> None:
    job, session = m["job_id"], m["session"]
    attached = m.get("auto", False)
    m["sweep_checked_at"] = now.isoformat()
    save_manifest(cfg.state_dir, job, m)
    if not attached or hardware != DEFAULT_GPU or m.get("gpu", DEFAULT_GPU) != DEFAULT_GPU:
        # A fresh exit marker is required even if a local watcher or an earlier tick
        # observed completion. A failed probe never authorizes stopping a GPU.
        timeout = min(PROBE_S, deadline - time.monotonic())
        if timeout < 1:
            return
        probe = cli.exec_code(session, _job_template(_SUBMIT_EXIT_PROBE, m), timeout=timeout, hard_timeout=timeout)
        match = _EXIT_MARKER.search(probe.stdout)
        if probe.returncode or probe.timed_out or not match:
            return
        rc, finished = map(int, match.groups())
        if not attached:
            fetched = _parse(m.get("fetched_at"))
            if (not m.get("sweep_stop_pending") and fetched and fetched.timestamp() >= finished
                    and m.get("fetched_exit_code", rc) == rc):
                return
            if now.timestamp() - finished < 3600:
                return
        m["exit_code"] = rc

    # Persist intent before fetching. A successful fetch followed by a failed stop
    # must still be stopped next tick. Reserve time for the stop even if packing hangs.
    if deadline - time.monotonic() < 2:
        return
    m["sweep_stop_pending"] = True
    save_manifest(cfg.state_dir, job, m)
    fetch_deadline = min(time.monotonic() + 12, deadline - 1)
    remaining = fetch_deadline - time.monotonic()
    if attached:
        try:
            _fetch_orphan_changes(cfg, cli, m, time.monotonic() + remaining / 2)
        except (ColabError, OSError) as exc:
            notes.append(f"{job}: return archive failed: {redact_url_queries(str(exc))[:200]}")
    try:
        remaining = fetch_deadline - time.monotonic()
        if remaining >= 1:
            _fetch_job_locked(job, cfg, cli, remaining, remaining, tick_deadline=fetch_deadline)
    except (ColabError, OSError, EOFError, ValueError, tarfile.TarError) as exc:
        notes.append(f"{job}: output collection failed: {redact_url_queries(str(exc))[:200]}")
    timeout = min(STOP_S, deadline - time.monotonic())
    if timeout <= 0:
        return
    stopped = cli.stop(session, timeout=timeout)
    if stopped.returncode or stopped.timed_out:
        notes.append(f"{job}: stop pending")
        return
    m = load_manifest(cfg.state_dir, job)
    total = compute_live_cu_spent(m, usage)
    delta = round(total - float(m.get("cu_spent") or 0), 4) if total is not None else None
    event = "orphan_stopped" if attached else "finished_unfetched_stopped"
    m.update(status="stopped", sweep_event=event, stopped_at=utc_now_iso(), cu_spent=total or 0.0,
             balance_end_cu=usage.balance_cu if usage else None)
    m.pop("sweep_stop_pending", None)
    save_manifest(cfg.state_dir, job, m)
    append_ledger(cfg.state_dir, {"event": event, "job": job, "session": session, "gpu": hardware,
                                  "auto": attached, "cu_spent": delta, "exit_code": m.get("exit_code")})
    notes.append(f"{job}: {event}")


def _collect_submissions(
    cfg: ColabConfig, cli: ColabCLI, manifests: Sequence[dict[str, Any]], now: dt.datetime,
    usage: UsageInfo | None, archive_deadline: float,
) -> tuple[list[str], set[str]]:
    """Called under tick.lock. Skip jobs a submitter, fetcher or watcher is updating."""
    deadline = min(time.monotonic() + TICK_FETCH_S, cli_deadline.get() or float("inf"))
    notes = []
    finished_sessions: set[str] = set()
    pending = []
    leases = {p.stem: _lease_owner(p) for p in (pool_dir(cfg) / "locks").glob("*.lock")}
    for m in manifests:
        if not m.get("pool_token"):
            continue
        if not m.get("pool_released_at"):
            pending.append(m)
        elif leases.get(m["session"]) == "submit " + m["pool_token"]:
            # Recover a release interrupted after committing the manifest but before unlink.
            _drop_lock(cfg, m["session"])
    # Give a deferred job its turn before retrying one that consumed the last tick.
    for snapshot in sorted(pending, key=lambda m: m.get("pool_fetch_attempt_at", "")):
        job = snapshot["job_id"]
        with _job_lock(cfg, job) as lock:
            if not _try_lock(lock):
                continue
            manifest = load_manifest(cfg.state_dir, job)
            if manifest.get("pool_token") != snapshot["pool_token"] or manifest.get("pool_released_at"):
                continue
            session = manifest["session"]
            owned = _lease_owner(_lock_path(cfg, session)) == "submit " + manifest["pool_token"]
            rec = load_state(cfg)["sessions"].get(session, {})
            if not owned or rec.get("state") in (None, "dead", "down"):
                _mark_submit_lost(cfg, manifest, owned)
                notes.append(f"{job}: session lost")
            elif rec["state"] == "up":
                _collect_submission(cfg, cli, manifest, now, usage, deadline, archive_deadline, notes, finished_sessions)
    return notes, finished_sessions


def _mark_submit_lost(cfg: ColabConfig, manifest: dict[str, Any], owned: bool) -> None:
    job, session = manifest["job_id"], manifest["session"]
    manifest.update(status="session_lost", pool_released_at=utc_now_iso())
    save_manifest(cfg.state_dir, job, manifest)
    append_ledger(cfg.state_dir, {"event": "session_lost", "pool": True, "job": job, "session": session})
    if owned:
        _drop_lock(cfg, session)


def confirm_submit_lost(cfg: ColabConfig, cli: ColabCLI, manifest: dict[str, Any]) -> bool:
    """A resume can replace an active lease only after its session is confirmed gone."""
    session = manifest["session"]
    with (pool_dir(cfg) / "tick.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        owned = _lease_owner(_lock_path(cfg, session)) == "submit " + manifest["pool_token"]
        if owned:
            if _alive(cli, session) is not False:
                return False
            state = load_state(cfg)
            rec = state["sessions"].get(session)
            if rec:
                _stop_session(cfg, cli, session, rec, record_usage_quiet(cfg, cli), "reclaimed by Colab", reclaimed=True)
                save_state(cfg, state)
        _mark_submit_lost(cfg, manifest, owned)
        return True


def _collect_submission(
    cfg: ColabConfig, cli: ColabCLI, manifest: dict[str, Any], now: dt.datetime, usage: UsageInfo | None,
    deadline: float, archive_deadline: float, notes: list[str], finished_sessions: set[str],
) -> None:
    job, session = manifest["job_id"], manifest["session"]
    try:
        probe = cli.exec_code(session, _job_template(_SUBMIT_EXIT_PROBE, manifest),
                              timeout=PROBE_S, hard_timeout=PROBE_S)
        output = probe.stdout if not probe.returncode and not probe.timed_out else ""
    except (ColabError, OSError):
        output = ""
    if manifest["status"] == "launching" and "SUBMIT_NO_PID" in output.splitlines():
        # No local submitter holds the job lock. Fence a possibly dispatched launch.
        manifest["status"] = "failed"
        try:
            _finish_pool_submit_locked(cfg, cli, manifest, completed=False, usage=usage,
                                       archive_deadline=archive_deadline)
        except ColabError as exc:
            notes.append(str(exc))  # The stopping session is retried next tick.
        return
    match = _EXIT_MARKER.search(output)
    if match:
        rc, finished_epoch = map(int, match.groups())
    elif manifest.get("pool_finished_epoch") is not None:
        rc, finished_epoch = manifest["exit_code"], manifest["pool_finished_epoch"]
    else:
        return
    finished_sessions.add(session)
    if manifest.get("pool_finished_epoch") != finished_epoch:
        manifest.update(exit_code=rc, pool_finished_epoch=finished_epoch)
        save_manifest(cfg.state_dir, job, manifest)
    remaining = deadline - time.monotonic()
    expired = now.timestamp() - finished_epoch >= 3600
    if remaining >= 1:
        try:
            _fetch_job_locked(job, cfg, cli, remaining, remaining,
                              tick_deadline=deadline, tick_usage=usage)
        except (ColabError, OSError, EOFError, tarfile.TarError) as exc:
            manifest["pool_fetch_attempt_at"] = now.isoformat()
            manifest["pool_fetch_failures"] = manifest.get("pool_fetch_failures", 0) + 1
            manifest["pool_fetch_error"] = redact_url_queries(str(exc))[:300]
            notes.append(f"{job}: collection failed: {manifest['pool_fetch_error']}")
        else:
            notes.append(f"{job}: outputs collected")
            return
    elif not expired or not manifest.get("pool_fetch_failures"):
        return
    if expired or manifest.get("pool_fetch_failures", 0) >= 3:
        manifest["status"] = "finished-unfetched"
        _finish_pool_submit_locked(cfg, cli, manifest, completed=True, usage=usage)
        notes.append(f"{job}: outputs left uncollected")
    else:
        save_manifest(cfg.state_dir, job, manifest)


def _run_heavy_status() -> str:
    try:
        proc = subprocess.run(
            ["heavy-slot", "status"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout or ""


def pool_has_free_or_booting(cfg: ColabConfig, *, now: dt.datetime | None = None) -> bool:
    now = now or _utcnow()
    state = load_state(cfg)
    for sid, rec in state["sessions"].items():
        if rec.get("state") == "booting":
            if _boot_in_progress(cfg, rec, [], now) or rec.get("state") == "up":
                return True
        if rec.get("state") == "up" and _minutes(rec.get("created_at"), now) < cfg.pool_max_age_min and _lock_free(cfg, sid):
            return True
    return False


def _single_tick(run: Callable) -> Callable:
    """Skip overlapping ticks. The kernel releases the lock if its owner dies."""
    @wraps(run)
    def locked(cfg: ColabConfig, cli: ColabCLI, **kwargs: Any) -> dict[str, Any]:
        directory = pool_dir(cfg)
        directory.mkdir(parents=True, exist_ok=True)
        # The state lock is released during 'new' so another job can return its
        # session. Keep the tick itself single-instance throughout that call.
        with (directory / "tick.run.lock").open("a") as tick, (directory / "tick.lock").open("a") as lock:
            if not _try_lock(tick) or not _try_lock(lock):
                return {"skipped": "pool state is being updated", "actions": []}
            deadline = time.monotonic() + TICK_S
            token = cli_deadline.set(deadline)
            try:
                return run(cfg, cli, guard=lock, **kwargs)
            finally:
                cli_deadline.reset(token)

    return locked


@_single_tick
def pool_tick(
    cfg: ColabConfig,
    cli: ColabCLI,
    *,
    guard: TextIO,
    now: dt.datetime | None = None,
    routing_log: Path | None = None,
    routing_rows: Sequence[Mapping[str, Any]] | None = None,
    heavy_slot_dir: Path | None = None,
    heavy_status: str | None = None,
    jobs: Sequence[Mapping[str, Any]] | None = None,
    probe_heavy: bool = False,
) -> dict[str, Any]:
    """One idempotent pass: read demand, log what changes, and do only that.

    Starts nothing on a GPU. Health and medical paths are not demand. A second call with the
    same world appends no decision and starts no extra session."""
    archive_deadline = time.monotonic() + TICK_ARCHIVE_S
    sweep_deadline = time.monotonic() + SWEEP_S
    now = now or _utcnow()
    today = sample_pool_hours(cfg, now=now)
    events = pool_dir(cfg) / "events.jsonl"
    if not events.exists():
        # Distinguish a quiet day from a day before fallback logging existed.
        _append_pool_log(events, {"at": now.isoformat(), "event": "tracking"})
    if routing_rows is None:
        routing_rows = _read_jsonl(routing_log)
    if jobs is None:
        jobs = _read_jsonl((heavy_slot_dir / "jobs.jsonl") if heavy_slot_dir is not None else None)
    if heavy_status is None and probe_heavy:
        heavy_status = _run_heavy_status()
    heavy_status = heavy_status or ""

    profile = build_profile(routing_rows, jobs, now=now)
    _atomic_json(pool_dir(cfg) / "profile.json", profile)
    busy = _busy_set(profile)
    how = _hour_of_week(now)
    nxt = (how + 1) % (7 * 24)
    minutes_to_next = 60.0 - now.minute - now.second / 60.0
    busy_now = how in busy
    busy_next = nxt in busy
    busy_soon = busy_next and minutes_to_next <= BUSY_LEAD_MIN

    routes = recent_colab_routes(routing_rows, now)
    held, waiting_word = parse_heavy_status(heavy_status)
    queued_n = _queued_jobs(jobs, now)
    health_only = bool(jobs) and all(is_health_or_medical(_row_blob(row)) for row in jobs)
    if waiting_word and queued_n == 0 and not health_only:
        queued_n = 1
    # With a status reading, demand is "every slot held and something is queued".
    # With only the job log, a job that waited in this window is that same fact.
    if heavy_status.strip():
        heavy_demand = held and queued_n > 0
    else:
        heavy_demand = queued_n > 0

    manifests = list_jobs(cfg.state_dir)
    usage = record_usage_quiet(cfg, cli)
    notes = _sweep_one_shots(cfg, cli, manifests, now, usage, sweep_deadline)
    state = load_state(cfg)
    notes.extend(_close_dead(cfg, cli, state, usage, now))
    save_state(cfg, state)
    collected, finished_sessions = _collect_submissions(cfg, cli, manifests, now, usage, archive_deadline)
    notes.extend(collected)
    state = load_state(cfg)

    running = 0
    for sid, rec in _live_sessions(state):
        if rec.get("state") == "up" and sid not in finished_sessions and not _lock_free(cfg, sid):
            running += 1
    queued = len(_queued(cfg))
    demand_now = bool(routes) or running + queued > 0 or heavy_demand
    demand_reasons: list[str] = []
    if routes:
        age_min = min(_minutes(r.get("at"), now) for r in routes)
        demand_reasons.append(f"routing {age_min:.0f} min ago")
    if running:
        demand_reasons.append(f"{running} pool job running")
    if queued:
        demand_reasons.append(f"{queued} queued for the pool")
    if heavy_demand:
        demand_reasons.append("heavy slots full, jobs queued")
    if busy_now:
        demand_reasons.append("busy hour now")
    elif busy_soon:
        demand_reasons.append(f"busy hour in {minutes_to_next:.0f} min")

    pace = compute_pace(cfg, now=now)
    cap = pool_cap(cfg)
    pressure = max(len(routes), running + queued + (queued_n if heavy_demand else 0))
    # A busy hour is demand to keep one session, including when the tick first runs inside it
    # (the 10 min lead is so the session is already up; missing the lead should not leave the
    # hour cold).
    keep = demand_now or busy_now or busy_soon
    want = 1 if keep else 0
    if keep and pressure >= 2:
        want = min(pressure, cap)
    # With credit to spend, keep one session free beyond the busy ones, so the next job starts in
    # seconds instead of waiting behind a long one (14 Dec 2026: 0 free of 2 for over an hour).
    if keep and cfg.pool_spare_when_push and pace.state == "PUSH" and running >= want:
        want = running + 1
    want = min(want, cap)
    demand_on = demand_now or busy_now or busy_next or busy_soon

    actions: list[dict[str, Any]] = []
    state = load_state(cfg)
    state["desired"] = want
    save_state(cfg, state)
    boot_deferred = False
    # Recycle while demand holds: start the replacement first, and only when that fits in the cap,
    # then stop the old free session. A busy session is left until its job ends.
    for sid, rec in list(_live_sessions(state)):
        if rec.get("state") != "up":
            continue
        age = _minutes(rec.get("created_at"), now)
        if age < cfg.pool_max_age_min - RECYCLE_LEAD_MIN:
            continue
        if not demand_on and age < cfg.pool_max_age_min:
            continue
        state = load_state(cfg)
        rec = state["sessions"].get(sid) or rec
        if rec.get("state") != "up":
            continue
        live_n = len(_live_sessions(state))
        created = _parse(rec.get("created_at"))
        younger = False
        for other_id, other in _live_sessions(state):
            if other_id == sid or other["state"] != "up":
                continue
            other_at = _parse(other.get("created_at"))
            if created is not None and other_at is not None and other_at > created:
                younger = True
        if not younger and live_n < cap and (demand_on or age >= cfg.pool_max_age_min):
            new_id = _next_session_id(state, cap)
            if new_id is not None:
                started, usage = _boot_session(cfg, cli, new_id, notes, usage, now, guard=guard)
                state = load_state(cfg)
                if started:
                    younger = state["sessions"][new_id]["state"] == "up"
                else:
                    boot_deferred = True  # Do not retry a refused replacement in this tick.
        if younger and _lock_free(cfg, sid) and state["sessions"].get(sid, {}).get("state") == "up":
            if age >= cfg.pool_max_age_min - RECYCLE_LEAD_MIN and (demand_on or age >= cfg.pool_max_age_min):
                fresh = state["sessions"][sid]
                reason = (
                    f"recycled at {age:.0f} min, replacement up first"
                    if age < cfg.pool_max_age_min
                    else f"recycled at {age:.0f} min"
                )
                stopped = _stop_session(cfg, cli, sid, fresh, usage, reason, archive_deadline=archive_deadline)
                save_state(cfg, state)
                if not stopped:
                    notes.append(f"{sid} stop pending")
                    continue
                actions.append(_decide(cfg, "recycle", reason, session=sid, pace=pace.state))
                notes.append(f"{sid} {reason}")
    state = load_state(cfg)

    # Bring the pool up to `want`. Never a GPU, never past the cap.
    for _ in range(want - len(_live_sessions(state))):
        if boot_deferred or len(_live_sessions(state)) >= want:
            break
        sid = _next_session_id(state, cap)
        if sid is None:
            break
        reason = "; ".join(demand_reasons) or "demand"
        started, usage = _boot_session(cfg, cli, sid, notes, usage, now, guard=guard)
        state = load_state(cfg)
        if not started:
            break
        actions.append(_decide(cfg, "up", reason, session=sid, pace=pace.state, want=want))
        notes.append(f"{sid} started: {reason}")

    # Stop free sessions that have been idle past the pace limit, unless this hour or the next
    # is busy. Never stop one a job holds. Never go below `want` while the hour is protected;
    # when the hour is quiet, idle sessions above `want` (including down to zero) stop.
    protected = busy_now or busy_next
    if not protected:
        limit = tick_idle_min(cfg, pace.state)
        idle_free: list[tuple[float, str]] = []
        for sid, rec in _live_sessions(state):
            if rec.get("state") != "up" or not _lock_free(cfg, sid):
                continue
            idle = _minutes(max(str(rec.get("last_job_at") or ""), str(rec.get("created_at") or "")), now)
            if idle >= limit:
                idle_free.append((idle, sid))
        idle_free.sort(reverse=True)
        live_n = sum(rec["state"] == "up" for _, rec in _live_sessions(state))
        for idle, sid in idle_free:
            if live_n <= want:
                break
            rec = state["sessions"].get(sid)
            if rec is None or rec.get("state") != "up":
                continue
            reason = f"idle {idle:.0f} min, {pace.state}, hour quiet"
            stopped = _stop_session(cfg, cli, sid, rec, usage, reason, archive_deadline=archive_deadline)
            save_state(cfg, state)
            if not stopped:
                notes.append(f"{sid} stop pending")
                continue
            actions.append(_decide(cfg, "down", reason, session=sid, pace=pace.state))
            notes.append(f"{sid} stopped: {reason}")
            live_n -= 1
    # Keep the lifetime backstop. The tick already applied its own pace and busy-hour idle policy.
    notes.extend(heartbeat(
        cfg, cli, state, usage=usage, now=now, check_ease_idle=False,
        archive_deadline=archive_deadline, retry_stops=False,
    ))
    for rec in state["sessions"].values():
        error_at = _provision_error_time(rec)
        if rec.get("state") == "down" and error_at and error_at < now.replace(microsecond=0):
            rec.pop("note", None)
            rec.pop("error_at", None)
    save_state(cfg, state)
    live = _live_sessions(state)
    free = [
        sid for sid, rec in live
        if rec["state"] == "up" and _minutes(rec.get("created_at"), now) < cfg.pool_max_age_min and _lock_free(cfg, sid)
    ]
    return {
        "want": want,
        "cap": cap,
        "pace": pace.state,
        "demand_now": demand_now,
        "busy_now": busy_now,
        "busy_next": busy_next,
        "busy_soon": busy_soon,
        "pressure": pressure,
        "queued": queued,
        "reasons": demand_reasons,
        "actions": [{k: v for k, v in a.items() if k != "at"} | {"at": a.get("at")} for a in actions],
        "notes": notes,
        "free": free,
        "sessions": [sid for sid, rec in live],
        "profile": profile,
        "today": today,
        "busy_line": format_busy_line(profile),
    }


def format_pool_tick(payload: Mapping[str, Any]) -> str:
    """One line when the tick holds, or one line per up, down or recycle."""
    if payload.get("skipped"):
        return f"tick  skipped   {payload['skipped']}"
    actions = payload.get("actions") or []
    if not actions:
        return f"tick  held   want {payload.get('want', 0)}  {payload.get('pace', '')}".rstrip()
    lines = []
    for action in actions:
        lines.append(
            f"tick  {str(action.get('action', '')):<8} {str(action.get('session', '')):<8} {action.get('reason', '')}"
        )
    return "\n".join(lines)


def spawn_pool_if_cold(
    cfg: ColabConfig,
    cli: ColabCLI,
    ready: Any | None = None,
) -> Any | None:
    """Start one CPU pool session on a daemon thread when none is free or booting.

    The caller does not join the thread, so the job that noticed the cold pool never waits
    on the boot. ``ready``, when set, is waited on first so the boot does not share the
    caller's Colab calls."""
    if pool_cap(cfg) < 1 or pool_has_free_or_booting(cfg):
        return None

    def _run() -> None:
        if ready is not None:
            ready.wait(timeout=7200)
        try:
            if pool_has_free_or_booting(cfg):
                return
            state = load_state(cfg)
            live = len(_live_sessions(state))
            if live >= pool_cap(cfg):
                return
            before = {sid for sid, _rec in _live_sessions(state)}
            pool_up(cfg, cli, live + 1)
            after = load_state(cfg)
            started = [
                sid
                for sid, rec in _live_sessions(after)
                if sid not in before and rec.get("state") in ("up", "booting")
            ]
            if started:
                _decide(
                    cfg,
                    "up",
                    "auto routed a job and no pool session was free or booting",
                    session=started[0],
                )
        except Exception as exc:
            _decide(cfg, "up", "auto warm failed: " + redact_url_queries(str(exc))[:300])

    thread = __import__("threading").Thread(target=_run, name="colab-pool-warm", daemon=True)
    thread.start()
    WARM_THREADS.append(thread)
    return thread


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

POOL_BOOTSTRAP = r'''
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
'''

POOL_CACHE_BUILD = POOL_BOOTSTRAP + r'''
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
import json, os, shutil, subprocess, sys, tarfile, time
CFG = json.loads({cfg_json!r})
SUP_SRC = {sup_src!r}

tree = CFG["work_root"]
out_dir = CFG["out_dir"]
os.makedirs(tree, exist_ok=True)
os.makedirs(out_dir, exist_ok=True)

# Mathlib's packages for this repository's pins, hard-linked from the cache (instant, no copy).
staged = CFG.get("staged_packages")
if CFG.get("local_packages") and os.path.isdir(CFG["local_packages"]):
    staged = CFG["local_packages"]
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

if CFG.get("submit_root"):
    # Each submission keeps its own artifacts. Legacy commands may address /content/out,
    # /content/work and /content/checkpoints directly while they hold the session.
    base = CFG["submit_root"]
    ckpt = os.path.join(base, "checkpoints")
    os.makedirs(ckpt, exist_ok=True)
    for name in ("work", "out", "checkpoints"):
        alias = os.path.join("/content", name)
        if os.path.islink(alias):
            os.unlink(alias)
        os.symlink(os.path.join(base, name), alias)
    cached = CFG.get("cached_build")
    dest = os.path.join(tree, ".lake", "build")
    if cached and not os.path.lexists(dest):
        os.makedirs(cached, exist_ok=True)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        os.symlink(cached, dest)
    with open(os.path.join(out_dir, ".meta.json"), "w", encoding="utf-8") as fh:
        json.dump(dict(job_id=CFG["job"]["job_id"], checkpoint_dir=ckpt, drive_out_dir="", started_at=time.time()), fh)

control_dir = CFG.get("submit_root") or out_dir
cfg_path = os.path.join(control_dir, "auto_cfg.json")
with open(cfg_path, "w", encoding="utf-8") as fh:
    json.dump(CFG["job"], fh)
sup_path = os.path.join(control_dir, "supervisor.py")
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


def _require_live_claim(cfg: ColabConfig, cli: ColabCLI, claim: Claim) -> None:
    alive = _alive(cli, claim.session_id)
    if alive is None:
        # A slow control plane can exhaust both short probes. The session is
        # leased and nothing has been dispatched. Confirm once before upload,
        # without extending routine pool ticks or retrying a launched command.
        if _status_live(cli, claim.session_id, CLAIM_CONFIRM_S):
            return
        raise PoolUnavailable(f"could not confirm liveness of {claim.session_id}")
    if not alive:
        claim.rec.update(state="dead", note="reclaimed by Colab before a job started")
        claim.save(cfg)
        raise PoolUnavailable(f"{claim.session_id} was reclaimed before the job started")


def _pool_packages(
    cfg: ColabConfig, cli: ColabCLI, rec: dict[str, Any], git_root: Path | None,
) -> tuple[str | None, str | None]:
    spec = cache_spec(git_root) if git_root is not None else None
    staged = None
    if rec.get("drive", True) and spec is not None and spec["lean"]:
        entry = rec.get("cache", {}).get(spec["key"])
        if entry is None or entry.get("built"):
            # A freshly built archive has not been extracted to the staging directory yet.
            try:
                _restore_key(cfg, cli, rec, spec)
            except ColabError as exc:
                raise PoolUnavailable(str(exc)) from exc
            entry = rec.get("cache", {}).get(spec["key"])
        if entry is None or entry.get("built"):
            raise PoolUnavailable(f"cache {spec['key']} is not in Drive yet; `colab-run pool up` builds it")
        staged = entry.get("staged")
    return staged, spec["key"] if spec else None


def _launch_pool_command(cli: ColabCLI, session: str, payload: dict[str, Any]) -> CmdResult:
    from fleet.colab_auto import REMOTE_AUTO_SUPERVISOR_SRC

    launch = POOL_APPLY_AND_LAUNCH.format(cfg_json=json.dumps(payload), sup_src=REMOTE_AUTO_SUPERVISOR_SRC)
    result = cli.exec_code(session, launch, timeout=600)
    if result.returncode or "started pid=" not in result.stdout:
        raise ColabError(f"remote launch failed on {session!r}: {cli_detail(result, 200)}")
    return result


def try_submit_on_pool(
    spec: JobSpec, cfg: ColabConfig, cli: ColabCLI, tar_path: Path, manifest: dict[str, Any],
) -> CmdResult:
    """Launch submit's validated bundle or raise PoolUnavailable if safe to fall back."""
    from fleet.colab_auto import _claim_pool, classify_explicit_job, detect_bootstrap_steps

    if not spec.queue_for_pool and free_session(cfg) is None:
        raise PoolUnavailable("no free pool session")
    cwd = ((spec.repo_dir if spec.git_ref else None) or spec.source_dir or Path.cwd()).resolve()
    if spec.git_ref:
        from fleet.colab_eligible import script_invocation

        # A checkout's shell script cannot vouch for a different copy in a Git archive.
        if script_invocation(spec.command) is not None:
            raise PoolUnavailable("cannot review a shell script by path at a Git ref")
        if any(Path(p).name == ".colab-deny" for p in manifest["uploaded_files"]):
            raise PoolUnavailable("Git archive contains .colab-deny")
        if cfg.auto_max_bundle_mb > 0 and manifest["bundle_bytes"] > cfg.auto_max_bundle_mb * 1024**2:
            raise PoolUnavailable("Git archive exceeds the pool bundle size cap")
    env, elig = classify_explicit_job(spec.command, cwd, cfg)
    claim = _claim_pool(
        cfg, spec.command, cwd, env, elig,
        wait_cli=cli if spec.queue_for_pool else None, wait_timeout=spec.wait_timeout,
    )
    reserved = False
    try:
        token = uuid.uuid4().hex
        root = f"{REMOTE_ROOT}/submit/{token}"
        _require_live_claim(cfg, cli, claim)
        # Only the archived revision knows its dependency pins. Never lend it packages,
        # build output or automatic bootstrap steps inferred from the local checkout.
        staged, key = _pool_packages(cfg, cli, claim.rec, None if spec.git_ref else cwd)
        repo_id = repo_id_of(cwd)
        local_build = not claim.rec.get("drive", True) and bool(key)
        warm_repo = claim.rec.get("repos", {}).get(repo_id, {})
        local_packages = (f"{REMOTE_ROOT}/work/{repo_id}/.lake/packages"
                          if local_build and warm_repo.get("lean_key") == key else None)
        if staged:
            # A restored cache may predate the first source sync. Register its build
            # tree for the usual stop-time archive without claiming the sources match.
            claim.rec.setdefault("repos", {}).setdefault(repo_id, {"root": str(cwd), "apply_ok": False})
        claim.save(cfg)
        delta = root + "/job.tar.gz"
        uploaded = cli.upload(claim.session_id, str(tar_path), delta)
        if uploaded.returncode:
            raise PoolUnavailable(f"upload to {claim.session_id!r} failed: {cli_detail(uploaded, 200)}")
        from fleet.colab_auto import lake_cache_max_bytes, merge_lake_artifact_env

        submit_env = {
            "COLAB_RUN_OUT": "/content/out",
            "COLAB_RUN_CHECKPOINT_DIR": "/content/checkpoints",
            "COLAB_RUN_RESUME": "0",
        }
        submit_env, artifact_cache = merge_lake_artifact_env(
            submit_env, list(spec.command), cfg, pool=True,
        )
        # Transfer ownership before launch. If the transport drops after dispatch we
        # must neither replay the command on a fresh session nor lease this one again.
        with (pool_dir(cfg) / "tick.lock").open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            if _lease_owner(claim.lock) != claim.owner:
                raise PoolUnavailable("warm session was reclaimed before launch")
            manifest.update(
                session=claim.session_id, pool=True, pool_token=token, status="launching",
                artifact_cache=artifact_cache,
            )
            save_manifest(cfg.state_dir, spec.job_id, manifest)
            tmp = claim.lock.with_suffix(".tmp")
            tmp.write_text(f"submit {token}\n", encoding="utf-8")
            os.replace(tmp, claim.lock)
            reserved = True
        job = {
            "job_id": spec.job_id,
            "cmd": list(spec.command),
            "work_root": root + "/work",
            "out_dir": root + "/out",
            "submit_root": root,
            "env_overrides": submit_env,
            "lake_cache_max_bytes": lake_cache_max_bytes(cfg),
        }
        if not spec.git_ref and not claim.rec.get("drive", True):
            # Detached jobs execute only their allow-listed source tree. A repository
            # prepared at boot can lend its packages, just as a Drive cache does.
            job["bootstrap_steps"] = [
                step for step in detect_bootstrap_steps(
                    cwd, "", set(), included=set(manifest["uploaded_files"]), require_mathlib_cache=True,
                ) if step["name"] == "elan-lean"
            ]
        payload = {
            "work_root": job["work_root"], "out_dir": job["out_dir"], "submit_root": root,
            "removed": [], "delta": delta, "staged_packages": staged, "cache_key": key,
            "local_packages": local_packages,
            "cached_build": f"{REMOTE_ROOT}/work/{repo_id}/.lake/build" if staged or local_build else None,
            "job": job,
        }
        return _launch_pool_command(cli, claim.session_id, payload)
    except BaseException as exc:
        if reserved:
            # Retire an ambiguous launch before freeing its lease. Never run the command twice.
            manifest["status"] = "failed"
            finish_pool_submit(cfg, cli, manifest, completed=False)
            if not isinstance(exc, Exception):
                raise
            raise ColabError(f"could not confirm launch of {spec.job_id!r} on {claim.session_id}: {exc}") from exc
        if manifest.get("pool_token") or not isinstance(exc, (ColabError, OSError)):
            raise
        raise PoolUnavailable(f"upload or launch failed ({exc})") from exc
    finally:
        if not reserved:
            release(claim)


def finish_pool_submit(
    cfg: ColabConfig, cli: ColabCLI, manifest: dict[str, Any], *, completed: bool,
) -> CmdResult:
    """Return only this submission's lease. An unfinished job needs its runtime stopped."""
    if manifest.get("pool_released_at"):
        return CmdResult(0, "session already released", "")
    with (pool_dir(cfg) / "tick.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _finish_pool_submit_locked(cfg, cli, manifest, completed=completed, usage=record_usage_quiet(cfg, cli))


def _finish_pool_submit_locked(
    cfg: ColabConfig, cli: ColabCLI, manifest: dict[str, Any], *, completed: bool, usage: UsageInfo | None,
    archive_deadline: float | None = None,
) -> CmdResult:
    session = manifest["session"]
    lock_path = _lock_path(cfg, session)
    if _lease_owner(lock_path) != "submit " + manifest["pool_token"]:
        return CmdResult(0, "session already released", "")
    state = load_state(cfg)
    rec = state["sessions"][session]
    before = manifest.get("attempt_balance_start_cu")
    after = usage.balance_cu if usage else None
    cost = round(max(0.0, before - after), 4) if before is not None and after is not None else 0.0
    rec["jobs"] = int(rec.get("jobs", 0)) + 1
    rec["last_job_at"] = utc_now_iso()
    rec["cu_jobs"] = round(float(rec.get("cu_jobs") or 0.0) + cost, 4)
    if completed:
        _record_session_cu(cfg, rec, usage, "pool_heartbeat", "job end", _utcnow())
    elif not _stop_session(cfg, cli, session, rec, usage, "submitted job stopped", archive_deadline=archive_deadline):
        rec["cu_jobs"] -= cost
        rec["jobs"] -= 1
        save_state(cfg, state)
        raise ColabError(f"could not stop submitted job on {session!r}")
    manifest.update(pool_released_at=utc_now_iso(), balance_end_cu=after, cu_spent=cost)
    if completed and manifest["status"] != "finished-unfetched":
        manifest["status"] = "finished" if manifest["exit_code"] == 0 else "failed"
    elif not completed and manifest["status"] != "failed":
        manifest["status"] = "stopped"
    append_ledger(cfg.state_dir, {
        "event": "pool_job", "pool": True, "reason": "submit", "gpu": DEFAULT_GPU,
        "session": session, "job": manifest["job_id"], "exit_code": manifest.get("exit_code"),
        "status": manifest["status"], "finished": completed, "balance": after, "cu_spent": cost,
    })
    save_state(cfg, state)
    save_manifest(cfg.state_dir, manifest["job_id"], manifest)
    if completed:
        _drop_lock(cfg, session)
    return CmdResult(0, "session released", "")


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
        _script_bootstrap_args,
        detect_bootstrap_steps,
        prepare_auto_bundle,
        pack_return_code,
        stream_auto_watch,
        unpack_auto_return,
    )
    from fleet.colab_eligible import script_runtime_env
    _require_live_claim(cfg, cli, claim)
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
    script_args = _script_bootstrap_args(command, cwd, dict(os.environ), cfg, bundle.sub_rel)
    steps = detect_bootstrap_steps(
        bundle.root, bundle.sub_rel, set(toolchain), bundle.project_rel,
        require_mathlib_cache=not rec.get("drive", True),
        **script_args,
    )
    staged, cache_key = _pool_packages(cfg, cli, rec, git_root)
    # Subprojects may pin a different toolchain from the provisioned repository.
    warm_root = (
        repo_rec and cache_key and repo_rec.get("lean_key") == cache_key and delta_from is not None
        and not script_args.get("script_dirs") and not bundle.sub_rel and not bundle.project_rel
        and bundle.root == git_root and all(delta_from.get(name) == bundle.pre_manifest.get(name)
                                            for name in ("lakefile.toml", "lakefile.lean"))
    )
    if staged or warm_root:
        steps = [s for s in steps if s["name"] != "elan-lean"]
    claim.save(cfg)

    tree = f"{REMOTE_ROOT}/work/{repo_id}"
    out_dir = f"{REMOTE_ROOT}/out/{job_id}"
    from fleet.colab_auto import lake_cache_max_bytes, merge_lake_artifact_env

    env_overrides, interpreter_fix = script_runtime_env(list(command), cwd, home, cfg)
    env_overrides, artifact_cache = merge_lake_artifact_env(
        env_overrides, list(command), cfg, pool=True,
    )
    job_cfg = {
        "job_id": job_id,
        "cmd": list(remote_cmd),
        "sub_rel": bundle.sub_rel,
        "bootstrap_steps": steps,
        "work_root": tree,
        "out_dir": out_dir,
        "env_overrides": env_overrides,
        "interpreter_fix": interpreter_fix,
        "lake_cache_max_bytes": lake_cache_max_bytes(cfg),
    }
    try:
        res_up = cli.upload(session_id, str(bundle.tar_path), f"{REMOTE_ROOT}/delta.tar.gz")
        if res_up.returncode != 0:
            raise PoolUnavailable(f"upload to {session_id!r} failed: {cli_detail(res_up, 200)}")
        res_mf = cli.upload(session_id, str(bundle.pre_manifest_path), f"{out_dir}/pre_manifest.json")
        if res_mf.returncode != 0:
            raise PoolUnavailable(f"manifest upload to {session_id!r} failed: {cli_detail(res_mf, 200)}")
        prev_repo = rec["repos"].get(repo_id)
        rec["repos"][repo_id] = {
            "root": str(git_root or bundle.root),
            "manifest": bundle.pre_manifest,
            "synced_at": utc_now_iso(),
            "apply_ok": False,
        }
        if warm_root:
            rec["repos"][repo_id]["lean_key"] = cache_key
        if isinstance(prev_repo, dict) and prev_repo.get("build_archived_at"):
            rec["repos"][repo_id]["build_archived_at"] = prev_repo["build_archived_at"]
        claim.save(cfg)
        try:
            _launch_pool_command(cli, session_id, {
                "work_root": tree, "out_dir": out_dir, "delta": f"{REMOTE_ROOT}/delta.tar.gz",
                "removed": bundle.removed, "staged_packages": staged, "cache_key": cache_key, "job": job_cfg,
            })
        except BaseException:
            rec.update(state="stopping", note="unconfirmed pool job launch")
            claim.save(cfg)
            raise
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
            "artifact_cache": artifact_cache,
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
        finished, rc, session_lost = stream_auto_watch(
            cli,
            session_id,
            out_dir=out_dir,
            poll_interval_s=poll_interval_s,
            out=out,
            err=err,
            mac_slice_s=WATCH_SLICE_S,
            session_still_usable=lambda: _alive(cli, session_id),
        )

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
        if finished and exit_code == 0 and rec.get("drive", True):
            _archive_repo_build(cfg, cli, rec, repo_id, force=False, now=now)
        save_manifest(cfg.state_dir, job_id, manifest)
        claim.save(cfg)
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


if __name__ == "__main__":
    settings, record = map(json.loads, sys.argv[1:])
    settings["state_dir"] = Path(settings["state_dir"])
    config = ColabConfig(**settings)
    _provision_boot(config, ColabCLI(config.colab_bin, config.auth), record)
