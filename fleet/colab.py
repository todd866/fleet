"""Generic Google Colab job runner for Fleet.

Generalises the proven ``colab --auth adc`` workflow (usage lookup, background
execution with keep-busy watcher, zombie-safe ``/proc/<pid>/stat`` liveness
check, and disconnect recovery) into a project-agnostic CLI (``colab-run``).

Checkpoint contract for resumable jobs:
  * Colab runtimes are ephemeral and may be reclaimed or disconnected at any
    time. Durable Google Drive checkpoints are enabled AUTOMATICALLY for any
    job with ``--est-cu >= 5`` (as if ``--drive`` were passed) unless
    ``--no-drive`` is explicitly given (which emits a loud warning).
  * ``colab-run`` exports:
      - ``COLAB_RUN_JOB``            stable job identifier
      - ``COLAB_RUN_OUT``            local runtime output dir (``/content/out``)
      - ``COLAB_RUN_CHECKPOINT_DIR`` persistent Drive checkpoint directory
                                     (or ``/content/checkpoints`` when Drive is off)
      - ``COLAB_RUN_RESUME``         ``"1"`` when restarting after a disconnect
                                     or when prior checkpoints are present
  * Jobs MUST write resumable checkpoint files atomically (write temp file,
    flush/fsync, then ``os.replace(tmp, final)``) inside
    ``$COLAB_RUN_CHECKPOINT_DIR`` and, on startup (especially when
    ``COLAB_RUN_RESUME == "1"``), load existing checkpoints from
    ``$COLAB_RUN_CHECKPOINT_DIR`` to skip completed work.
  * Outputs written to ``$COLAB_RUN_OUT`` are fetched to
    ``~/.local/state/colab-runs/<job>/out/`` when the job finishes.

Auth & secrets:
  * Delegates exclusively to ``colab --auth <mode>`` (default ``adc``). Never
    reads, copies, logs, or prints OAuth tokens or credential files.
"""
from __future__ import annotations

import argparse
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
import datetime as dt
import fcntl
import gzip
import json
import os
import posixpath
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import tomllib
from typing import Any, Callable, Sequence, TextIO

DEFAULT_CONFIG_PATH = Path.home() / ".config/fleet/colab.toml"
DEFAULT_STATE_DIR = Path.home() / ".local/state/colab-runs"
DEFAULT_DRIVE_MOUNT = "/content/drive"
DEFAULT_DRIVE_ROOT = "MyDrive/colab-runs"
DEFAULT_AUTH = "adc"
DEFAULT_GPU = "CPU"
DEFAULT_FLOOR_CU = 600.0
DEFAULT_DAILY_BUDGET_CU = 100.0
DEFAULT_QUEUE_THRESHOLD = 2
DEFAULT_HOT_CHIP_C = 60.0
DEFAULT_EST_MIN_THRESHOLD = 10.0
DEFAULT_MAX_RESTARTS = 2
DEFAULT_POLL_INTERVAL_S = 30
DEFAULT_HEARTBEAT_INTERVAL_S = 300
SNAPSHOT_PACK_TIMEOUT_S = 60
DEFAULT_STATUS_TIMEOUT_S = 30.0
DEFAULT_PS_TIMEOUT_S = 30.0
DEFAULT_STOP_PROBE_TIMEOUT_S = 20.0
DEFAULT_STOP_FETCH_TIMEOUT_S = 120.0
DEFAULT_DURABLE_CHECKPOINT_EST_CU = 5.0
PROGRESS_WINDOW_S = 900.0
DEFAULT_AUTO_POLL_INTERVAL_S = 5
DEFAULT_MAX_ACTIVE_SESSIONS = 3
DEFAULT_MAX_RUNTIMES = 2
DEFAULT_ADMISSION_TIMEOUT_S = 300
DEFAULT_AUTO_MAX_BUNDLE_MB = 500.0
# Size bias (owner, 11 Dec 2026): a job this big goes to Colab whatever the Mac is doing.
DEFAULT_SIZE_BIAS_MIN = 20.0
DEFAULT_SIZE_BIAS_RSS_MB = 6000.0
DEFAULT_SIZE_BIAS_CU_MARGIN = 2.0
DEFAULT_SIZE_BIAS_SLOT_WAIT_MIN = 30.0
DEFAULT_MEM_GUARD_FRAC = 0.85
# Under PUSH the thresholds shrink with the shortfall, but no lower than this.
PACE_FLOOR_MIN = 5.0
PACE_FLOOR_RSS_MB = 2000.0
# Pace of the credit pool.
DEFAULT_END_FLOOR_CU = 50.0
# A CPU runtime's cost, CU/hour: the ledger's own median replaces it once it has the runs.
DEFAULT_CU_PER_HOUR_CPU = 0.5
# Estimates until the ledger holds runs on that GPU; never used to add a GPU to a job.
DEFAULT_CU_PER_HOUR_GPU = {"L4": 4.8, "A100": 12.0}
# Warm pool. A Colab runtime is deleted when idle and runs at most 12 hours (Colab FAQ), so a
# pool session is recycled between jobs before that.
DEFAULT_POOL_MAX_SIZE = 2
DEFAULT_POOL_MAX_AGE_MIN = 720.0
DEFAULT_POOL_EASE_IDLE_MIN = 30.0
DEFAULT_POOL_CACHE_DIR = "MyDrive/colab-runs/pool-cache"
# How long `pool tick` leaves a free session up with no job, by pace. The heartbeat's
# `ease_idle_min` is separate: under EASE it still scales the pool to 0.
DEFAULT_POOL_PUSH_IDLE_MIN = 60.0
DEFAULT_POOL_ON_PACE_IDLE_MIN = 30.0
DEFAULT_POOL_TICK_EASE_IDLE_MIN = 15.0
DEFAULT_POOL_BUILD_MAX_BYTES = 3 * 1024 * 1024 * 1024
DEFAULT_LEAN_DEV_ARTIFACT_CACHE_MAX_GB = 60.0
EX_COLAB_UNAVAILABLE = 76
VALID_GPUS = ("T4", "L4", "G4", "A100", "H100")
HEARTBEAT_PREFIX = "__COLAB_HEARTBEAT__="
PROBE_PREFIX = "__COLAB_PROBE__="
WATCH_POLL_ALIVE = "__COLAB_WATCH_ALIVE__"


class ColabError(RuntimeError):
    """Base error for colab-run operations."""


class ColabUnavailableError(ColabError):
    """Raised when Colab cannot run a job right now (budget, floor, session limit, auth)."""


class JobActiveError(ColabError):
    """Raised when ``colab-run stop`` refuses to terminate a live progressing job without ``--kill``."""


@dataclass
class ColabConfig:
    """Site-overridable configuration loaded from ``~/.config/fleet/colab.toml``."""

    colab_bin: str = ""
    auth: str = DEFAULT_AUTH
    state_dir: Path = field(default_factory=lambda: DEFAULT_STATE_DIR)
    drive_mount: str = DEFAULT_DRIVE_MOUNT
    drive_root: str = DEFAULT_DRIVE_ROOT
    default_gpu: str = DEFAULT_GPU
    balance_floor_cu: float = DEFAULT_FLOOR_CU
    daily_budget_cu: float = DEFAULT_DAILY_BUDGET_CU
    max_active_sessions: int = DEFAULT_MAX_ACTIVE_SESSIONS
    max_runtimes: int = DEFAULT_MAX_RUNTIMES
    queue_threshold: int = DEFAULT_QUEUE_THRESHOLD
    hot_chip_c: float = DEFAULT_HOT_CHIP_C
    est_min_threshold: float = DEFAULT_EST_MIN_THRESHOLD
    max_restarts: int = DEFAULT_MAX_RESTARTS
    poll_interval_s: int = DEFAULT_POLL_INTERVAL_S
    heartbeat_interval_s: int = DEFAULT_HEARTBEAT_INTERVAL_S
    allowed_gpus: tuple[str, ...] = VALID_GPUS
    deny_patterns: tuple[str, ...] = ()
    deny_roots: tuple[str, ...] = ()
    auto_enabled: bool = True
    auto_extra_tools: tuple[str, ...] = ()
    auto_deny_tools: tuple[str, ...] = ()
    auto_max_bundle_mb: float = DEFAULT_AUTO_MAX_BUNDLE_MB
    # When set, one-shot automatic CPU runtimes use this; when None, follow pool_high_mem.
    auto_high_mem: bool | None = None
    # Size bias: a job predicted to run this long, or to peak this high in memory, goes to Colab
    # whatever this Mac is doing right now.
    size_bias_min: float = DEFAULT_SIZE_BIAS_MIN
    size_bias_rss_mb: float = DEFAULT_SIZE_BIAS_RSS_MB
    # The balance above the floor must cover the job's estimated CU this many times over.
    size_bias_cu_margin: float = DEFAULT_SIZE_BIAS_CU_MARGIN
    # With every Colab session slot taken, a size-biased job that would not fit in this Mac's
    # memory waits this long for a slot before running here at background priority.
    size_bias_slot_wait_min: float = DEFAULT_SIZE_BIAS_SLOT_WAIT_MIN
    mem_guard_frac: float = DEFAULT_MEM_GUARD_FRAC
    # Pace: the pool should run dry at each refill.
    end_of_cycle_floor_cu: float = DEFAULT_END_FLOOR_CU
    refill_day: int | None = None
    # CU/hour used to estimate a job's cost when the ledger has too few runs of its kind.
    cu_per_hour_cpu: float = DEFAULT_CU_PER_HOUR_CPU
    cu_per_hour_gpu: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_CU_PER_HOUR_GPU))
    # Warm pool (fleet.colab_pool). Every site value comes from colab.toml.
    pool_max_size: int = DEFAULT_POOL_MAX_SIZE
    pool_max_age_min: float = DEFAULT_POOL_MAX_AGE_MIN
    pool_ease_idle_min: float = DEFAULT_POOL_EASE_IDLE_MIN
    pool_push_idle_min: float = DEFAULT_POOL_PUSH_IDLE_MIN
    pool_on_pace_idle_min: float = DEFAULT_POOL_ON_PACE_IDLE_MIN
    pool_tick_ease_idle_min: float = DEFAULT_POOL_TICK_EASE_IDLE_MIN
    pool_build_max_bytes: int = DEFAULT_POOL_BUILD_MAX_BYTES
    pool_high_mem: bool = True
    # Keep one warm session free beyond the busy ones while the credit pace says PUSH.
    pool_spare_when_push: bool = False
    pool_cache_dir: str = DEFAULT_POOL_CACHE_DIR
    pool_cache_repos: tuple[str, ...] = ()
    pool_pace_hook: str = ""
    # The plan's monthly grant, CU: what the token-pool pacer's `left%` is a share of.
    grant_cu: float | None = None
    # Lake artifact cache for development Lean builds on Colab (never used for verification).
    lean_dev_artifact_cache: bool = True
    lean_dev_artifact_cache_max_gb: float = DEFAULT_LEAN_DEV_ARTIFACT_CACHE_MAX_GB

    @classmethod
    def load(cls, path: Path | None = None) -> "ColabConfig":
        cfg_path = path
        if cfg_path is None:
            env_cfg = os.environ.get("COLAB_RUN_CONFIG")
            cfg_path = Path(env_cfg).expanduser() if env_cfg else DEFAULT_CONFIG_PATH
        data: dict[str, Any] = {}
        if cfg_path.is_file():
            with cfg_path.open("rb") as fh:
                raw = tomllib.load(fh)
            if isinstance(raw, dict):
                data = raw

        colab_sec = data.get("colab", {}) if isinstance(data.get("colab"), dict) else {}
        budget_sec = data.get("budget", {}) if isinstance(data.get("budget"), dict) else {}
        routing_sec = data.get("routing", {}) if isinstance(data.get("routing"), dict) else {}
        upload_sec = data.get("upload", {}) if isinstance(data.get("upload"), dict) else {}
        auto_sec = data.get("auto", {}) if isinstance(data.get("auto"), dict) else {}

        def pick(sec: dict[str, Any], key: str, default: Any) -> Any:
            if key in sec:
                return sec[key]
            return data.get(key, default)

        state_raw = os.environ.get("COLAB_RUN_STATE_DIR") or str(
            pick(colab_sec, "state_dir", DEFAULT_STATE_DIR)
        )
        colab_bin = os.environ.get("COLAB_CLI") or str(pick(colab_sec, "colab_bin", ""))
        auth = str(pick(colab_sec, "auth", DEFAULT_AUTH))
        drive_mount = str(pick(colab_sec, "drive_mount", DEFAULT_DRIVE_MOUNT))
        drive_root = str(pick(colab_sec, "drive_root", DEFAULT_DRIVE_ROOT)).strip("/")
        floor = float(pick(budget_sec, "balance_floor_cu", DEFAULT_FLOOR_CU))
        daily = float(pick(budget_sec, "daily_budget_cu", DEFAULT_DAILY_BUDGET_CU))
        max_sessions = int(pick(budget_sec, "max_active_sessions", DEFAULT_MAX_ACTIVE_SESSIONS))
        queue_n_env = os.environ.get("OFFLOAD_COLAB_QUEUE_THRESHOLD") or os.environ.get(
            "COLAB_QUEUE_THRESHOLD"
        )
        queue_n = int(queue_n_env) if queue_n_env else int(
            pick(routing_sec, "queue_threshold", DEFAULT_QUEUE_THRESHOLD)
        )
        hot_c = float(pick(routing_sec, "hot_chip_c", DEFAULT_HOT_CHIP_C))
        est_min_env = os.environ.get("OFFLOAD_COLAB_EST_MIN_THRESHOLD") or os.environ.get(
            "COLAB_EST_MIN_THRESHOLD"
        )
        est_min_threshold = float(est_min_env) if est_min_env else float(
            pick(routing_sec, "est_min_threshold", DEFAULT_EST_MIN_THRESHOLD)
        )
        max_restarts = int(pick(colab_sec, "max_restarts", DEFAULT_MAX_RESTARTS))
        poll_s = int(pick(colab_sec, "poll_interval_s", DEFAULT_POLL_INTERVAL_S))
        heartbeat_s = int(pick(colab_sec, "heartbeat_interval_s", DEFAULT_HEARTBEAT_INTERVAL_S))
        allowed_raw = pick(budget_sec, "allowed_gpus", list(VALID_GPUS))
        allowed_gpus = tuple(str(g).upper() for g in allowed_raw) if isinstance(allowed_raw, list) else VALID_GPUS
        deny_patterns_raw = pick(upload_sec, "deny_patterns", [])
        deny_patterns = tuple(str(p) for p in deny_patterns_raw) if isinstance(deny_patterns_raw, list) else ()
        deny_roots_raw = pick(upload_sec, "deny_roots", [])
        deny_roots = tuple(str(p) for p in deny_roots_raw) if isinstance(deny_roots_raw, list) else ()

        auto_enabled_raw = auto_sec.get("enabled", True)
        auto_enabled = bool(auto_enabled_raw)
        extra_tools_raw = auto_sec.get("extra_tools", [])
        auto_extra_tools = tuple(str(t) for t in extra_tools_raw) if isinstance(extra_tools_raw, list) else ()
        deny_tools_raw = auto_sec.get("deny_tools", [])
        auto_deny_tools = tuple(str(t) for t in deny_tools_raw) if isinstance(deny_tools_raw, list) else ()
        auto_max_bundle_mb = float(auto_sec.get("max_bundle_mb", DEFAULT_AUTO_MAX_BUNDLE_MB))
        auto_high_mem = bool(auto_sec["high_mem"]) if "high_mem" in auto_sec else None

        size_bias_min = max(0.0, float(pick(routing_sec, "size_bias_min", DEFAULT_SIZE_BIAS_MIN)))
        size_bias_rss_mb = max(0.0, float(pick(routing_sec, "size_bias_rss_mb", DEFAULT_SIZE_BIAS_RSS_MB)))
        size_bias_cu_margin = max(0.0, float(pick(routing_sec, "size_bias_cu_margin", DEFAULT_SIZE_BIAS_CU_MARGIN)))
        slot_wait_min = max(0.0, float(pick(routing_sec, "size_bias_slot_wait_min", DEFAULT_SIZE_BIAS_SLOT_WAIT_MIN)))
        mem_guard_frac = min(1.0, max(0.0, float(pick(routing_sec, "mem_guard_frac", DEFAULT_MEM_GUARD_FRAC))))
        end_floor = float(pick(budget_sec, "end_of_cycle_floor_cu", DEFAULT_END_FLOOR_CU))
        refill_day_raw = budget_sec.get("refill_day")
        try:
            refill_day = int(refill_day_raw) if refill_day_raw is not None else None
        except (TypeError, ValueError):
            refill_day = None
        cu_cpu = max(0.0, float(pick(budget_sec, "cu_per_hour_cpu", DEFAULT_CU_PER_HOUR_CPU)))
        gpu_estimates_raw = budget_sec.get("cu_per_hour_gpu", {})
        gpu_estimates = (
            {str(k).upper(): max(0.0, float(v)) for k, v in gpu_estimates_raw.items()}
            if isinstance(gpu_estimates_raw, dict)
            else dict(DEFAULT_CU_PER_HOUR_GPU)
        )

        lean_sec = data.get("lean", {}) if isinstance(data.get("lean"), dict) else {}
        lean_dev_artifact_cache = bool(lean_sec.get("dev_artifact_cache", True))
        try:
            lean_dev_artifact_cache_max_gb = float(
                lean_sec.get("dev_artifact_cache_max_gb", DEFAULT_LEAN_DEV_ARTIFACT_CACHE_MAX_GB)
            )
        except (TypeError, ValueError):
            lean_dev_artifact_cache_max_gb = DEFAULT_LEAN_DEV_ARTIFACT_CACHE_MAX_GB
        lean_dev_artifact_cache_max_gb = max(0.0, lean_dev_artifact_cache_max_gb)

        return cls(
            colab_bin=colab_bin,
            auth=auth,
            state_dir=Path(state_raw).expanduser(),
            drive_mount=drive_mount,
            drive_root=drive_root,
            default_gpu=DEFAULT_GPU,
            balance_floor_cu=floor,
            daily_budget_cu=daily,
            max_active_sessions=max_sessions,
            max_runtimes=max(1, int(pick(budget_sec, "max_runtimes", DEFAULT_MAX_RUNTIMES))),
            queue_threshold=queue_n,
            hot_chip_c=hot_c,
            est_min_threshold=est_min_threshold,
            max_restarts=max_restarts,
            poll_interval_s=poll_s,
            heartbeat_interval_s=heartbeat_s,
            allowed_gpus=allowed_gpus,
            deny_patterns=deny_patterns,
            deny_roots=deny_roots,
            auto_enabled=auto_enabled,
            auto_extra_tools=auto_extra_tools,
            auto_deny_tools=auto_deny_tools,
            auto_max_bundle_mb=auto_max_bundle_mb,
            auto_high_mem=auto_high_mem,
            size_bias_min=size_bias_min,
            size_bias_rss_mb=size_bias_rss_mb,
            size_bias_cu_margin=size_bias_cu_margin,
            size_bias_slot_wait_min=slot_wait_min,
            mem_guard_frac=mem_guard_frac,
            end_of_cycle_floor_cu=end_floor,
            refill_day=refill_day,
            cu_per_hour_cpu=cu_cpu,
            cu_per_hour_gpu=gpu_estimates,
            lean_dev_artifact_cache=lean_dev_artifact_cache,
            lean_dev_artifact_cache_max_gb=lean_dev_artifact_cache_max_gb,
            **cls._pool_fields(pick, budget_sec, data),
        )

    @staticmethod
    def _pool_fields(pick: Any, budget_sec: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
        """The ``[pool]`` section and ``[budget] grant_cu`` of colab.toml."""
        raw = data.get("pool", {}) if isinstance(data.get("pool"), dict) else {}

        def num(key: str, default: float) -> float:
            try:
                return float(raw.get(key, default))
            except (TypeError, ValueError):
                return default

        repos_raw = raw.get("cache_repos", [])
        repos = tuple(str(r).strip() for r in repos_raw if str(r).strip()) if isinstance(repos_raw, list) else ()
        grant_raw = budget_sec.get("grant_cu")
        try:
            grant = float(grant_raw) if grant_raw is not None else None
        except (TypeError, ValueError):
            grant = None
        max_size = int(num("max_size", DEFAULT_POOL_MAX_SIZE))
        max_sessions = int(pick(budget_sec, "max_active_sessions", DEFAULT_MAX_ACTIVE_SESSIONS))
        # At least one session slot stays free for one-off jobs.
        try:
            build_gb = float(raw.get("build_max_gb", DEFAULT_POOL_BUILD_MAX_BYTES / (1024 ** 3)))
        except (TypeError, ValueError):
            build_gb = DEFAULT_POOL_BUILD_MAX_BYTES / (1024 ** 3)
        return {
            "pool_max_size": max(0, min(max_size, max_sessions - 1)),
            "pool_max_age_min": max(1.0, num("max_age_min", DEFAULT_POOL_MAX_AGE_MIN)),
            "pool_ease_idle_min": max(0.0, num("ease_idle_min", DEFAULT_POOL_EASE_IDLE_MIN)),
            "pool_push_idle_min": max(0.0, num("push_idle_min", DEFAULT_POOL_PUSH_IDLE_MIN)),
            "pool_on_pace_idle_min": max(0.0, num("on_pace_idle_min", DEFAULT_POOL_ON_PACE_IDLE_MIN)),
            "pool_tick_ease_idle_min": max(0.0, num("tick_ease_idle_min", DEFAULT_POOL_TICK_EASE_IDLE_MIN)),
            "pool_build_max_bytes": max(1, int(build_gb * (1024 ** 3))),
            "pool_high_mem": bool(raw.get("high_mem", True)),
            "pool_spare_when_push": bool(raw.get("spare_when_push", False)),
            "pool_cache_dir": str(raw.get("drive_cache_dir", DEFAULT_POOL_CACHE_DIR)).strip("/"),
            "pool_cache_repos": repos,
            "pool_pace_hook": str(raw.get("pace_hook", "") or "").strip(),
            "grant_cu": grant if grant is not None and grant > 0 else None,
        }

    def resolved_colab_bin(self) -> str:
        if self.colab_bin:
            return str(Path(self.colab_bin).expanduser())
        local = Path.home() / ".local/bin/colab"
        if local.is_file() and os.access(local, os.X_OK):
            return str(local)
        found = shutil.which("colab")
        if found:
            return found
        return str(local)


@dataclass(frozen=True)
class UsageInfo:
    balance_cu: float | None
    rate_per_hour: float | None
    active_assignments: int | None
    raw_output: str


@dataclass(frozen=True)
class CmdResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False


# A runtime proxy URL carries its credential in the query. Errors and logs keep the path.
_URL_QUERY = re.compile(r"(https?://[^\s'\"<>?#]+)\?[^\s'\"<>]*")
# One try, then these waits. A mount or a transfer that is still failing is reported.
TRANSPORT_RETRY_DELAYS_S = (5, 15, 45)
TRANSFER_RETRY_WINDOW_S = 90
_TRANSIENT_PHRASES = (
    "connection was lost",
    "connection aborted",
    "connection reset",
    "remote end closed",
    "remotedisconnected",
    "connectionerror",
    "protocolerror",
    "500 server error",
    "502 server error",
    "503 server error",
    "504 server error",
)
_FIVE_XX = re.compile(r"\b5\d\d\b")


def redact_url_queries(text: str) -> str:
    """Drop the query string from every http(s) URL. Idempotent."""
    if not text or "?" not in text:
        return text or ""
    return _URL_QUERY.sub(r"\1", text)


def cli_detail(res: CmdResult, limit: int | None = None) -> str:
    """Stdout and stderr for an error, with query strings removed, then trimmed to the end."""
    text = redact_url_queries(((res.stdout or "") + (res.stderr or "")).strip())
    if limit is not None and len(text) > limit:
        return text[-limit:]
    return text


def _clean_result(res: CmdResult) -> CmdResult:
    return CmdResult(
        res.returncode,
        redact_url_queries(res.stdout or ""),
        redact_url_queries(res.stderr or ""),
        res.timed_out,
    )


def _transient_transport(res: CmdResult) -> bool:
    """A connection loss or an HTTP 5xx. Timeouts and 4xx are the caller's to handle."""
    if res.returncode == 0 or res.timed_out:
        return False
    text = ((res.stdout or "") + "\n" + (res.stderr or "")).lower()
    if any(phrase in text for phrase in _TRANSIENT_PHRASES):
        return True
    return bool(_FIVE_XX.search(text) and ("server error" in text or "status code" in text or "http" in text))


def retry_transport(call: Callable[[], CmdResult], sleeper: Callable[[float], None]) -> CmdResult:
    """Call ``call`` once and up to three more times. Sleep 5s, 15s, then 45s between them.

    Only a connection loss or an HTTP 5xx is retried. After the last failure the result's
    stderr says how many attempts were made.
    """
    delays = TRANSPORT_RETRY_DELAYS_S
    last: CmdResult | None = None
    for attempt in range(1 + len(delays)):
        last = _clean_result(call())
        if not _transient_transport(last):
            return last
        if attempt < len(delays):
            sleeper(delays[attempt])
    assert last is not None
    note = f"failed after {1 + len(delays)} attempts (connection lost or HTTP 5xx)"
    stderr = ((last.stderr or "").rstrip() + "\n" + note).strip()
    return CmdResult(last.returncode, last.stdout, stderr, last.timed_out)


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def utc_today() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")


def parse_usage_output(raw: str) -> UsageInfo:
    bal_m = re.search(r"Current balance:\s*([\d.]+)", raw)
    rate_m = re.search(r"Usage rate:\s*([\d.]+)", raw)
    act_m = re.search(r"Active assignments:\s*(\d+)", raw)
    return UsageInfo(
        balance_cu=float(bal_m.group(1)) if bal_m else None,
        rate_per_hour=float(rate_m.group(1)) if rate_m else None,
        active_assignments=int(act_m.group(1)) if act_m else None,
        raw_output=raw,
    )


def sanitize_job_id(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw.strip()).strip("-.")
    if not cleaned:
        raise ColabError("job id must contain at least one alphanumeric character")
    if len(cleaned) > 64:
        cleaned = cleaned[:64].rstrip("-.")
    return cleaned


def generate_job_id(prefix: str = "job") -> str:
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
    tag = sanitize_job_id(prefix)[:24]
    return f"{tag}-{stamp}-{secrets.token_hex(3)}"


DRIVE_CONSENT_RC = 78
DRIVE_CONSENT_MESSAGE = (
    "Google Drive needs browser consent for this runtime; automation does not open a "
    "browser, so Drive was not mounted. The job continues with local checkpoints "
    "(fetched back to the Mac) when Drive was only switched on automatically; pass "
    "--no-drive to skip the attempt."
)
_DRIVE_CONSENT_MARKERS = (
    "Google Drive Authorization needed",
    "Press Enter after you have granted access",
    "unauthorized_redirect_uri",
)


def drive_consent_requested(res: "CmdResult") -> bool:
    """True when the colab CLI asked for interactive Drive consent."""
    text = f"{res.stdout}\n{res.stderr}"
    return any(marker in text for marker in _DRIVE_CONSENT_MARKERS)


# A pool tick shares one wall-clock budget across its foreground CLI subprocesses.
# Detached provisioning and interactive commands run outside this context.
cli_deadline: ContextVar[float | None] = ContextVar("colab_cli_deadline", default=None)


# BROWSER=false alone only adds a failing first choice. Python can then
# fall through to macOS Launch Services. Keep the CLI interpreter and disable
# browser dispatch inside this child only, including implicit Drive requests.
_NO_BROWSER = """import runpy, sys, webbrowser
def deny(*args, **kwargs):
    return False
webbrowser.open = webbrowser.open_new = webbrowser.open_new_tab = deny
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0],run_name='__main__')
"""


def unattended_cli(cmd: list[str]) -> list[str]:
    path = shutil.which(cmd[0])
    if path:
        try:
            with open(path, 'rb') as f:
                first = f.readline(512).strip()
            if re.fullmatch(rb'#!/[^\r\n]+/python[0-9.]*',first):
                return [os.fsdecode(first[2:]), '-I', '-c', _NO_BROWSER, path, *cmd[1:]]
        except OSError:
            pass
    return cmd


class ColabCLI:
    """Thin subprocess wrapper over ``colab --auth <mode>``."""

    def __init__(self, colab_bin: str, auth: str = DEFAULT_AUTH) -> None:
        self.colab_bin = colab_bin
        self.auth = auth
        self.transport_sleeper = time.sleep

    def run(self, *args: str, timeout: int | float | None = None) -> CmdResult:
        if (deadline := cli_deadline.get()) is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return CmdResult(124, "", "pool tick deadline reached", timed_out=True)
            timeout = remaining if timeout is None else min(remaining, timeout)
        cmd = [self.colab_bin, "--auth", self.auth, *args]
        try:
            # Automation never opens a browser or waits at a prompt (owner, 11 Dec 2026: login
            # pages from unknown agents are "not a reliable way of doing infrastructure").
            # The child denies webbrowser calls. No stdin and a new session (no
            # controlling terminal, so /dev/tty cannot be opened) stop the CLI waiting for Enter.
            proc = subprocess.run(
                unattended_cli(cmd),
                text=True,
                capture_output=True,
                check=False,
                timeout=timeout,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                env={**os.environ, "BROWSER": "false"},
            )
            return _clean_result(CmdResult(
                returncode=proc.returncode,
                stdout=proc.stdout or "",
                stderr=proc.stderr or "",
                timed_out=False,
            ))
        except subprocess.TimeoutExpired as exc:
            stdout = (
                exc.stdout
                if isinstance(exc.stdout, str)
                else (exc.stdout.decode("utf-8", errors="replace") if exc.stdout else "")
            )
            stderr = (
                exc.stderr
                if isinstance(exc.stderr, str)
                else (exc.stderr.decode("utf-8", errors="replace") if exc.stderr else "")
            )
            return _clean_result(CmdResult(returncode=124, stdout=stdout, stderr=stderr, timed_out=True))
        except OSError as exc:
            return _clean_result(CmdResult(returncode=127, stdout="", stderr=str(exc), timed_out=False))

    def usage(self, timeout: int | float = 120) -> UsageInfo:
        res = self.run("usage", timeout=timeout)
        return parse_usage_output(res.stdout + ("\n" + res.stderr if res.stderr else ""))

    def new_session(
        self,
        session: str,
        gpu: str = DEFAULT_GPU,
        *,
        high_mem: bool = False,
        timeout: int = 900,
    ) -> CmdResult:
        args: list[str] = ["new", "-s", session]
        if gpu.upper() != "CPU":
            args.extend(["--gpu", gpu.upper()])
        if high_mem:
            args.append("--high-mem")
        return self.run(*args, timeout=timeout)

    def drivemount(
        self,
        session: str,
        mount_path: str = DEFAULT_DRIVE_MOUNT,
        timeout: int = 300,
    ) -> CmdResult:
        res = retry_transport(
            lambda: self.run("drivemount", "-s", session, mount_path, timeout=timeout),
            self.transport_sleeper,
        )
        if drive_consent_requested(res):
            return CmdResult(
                returncode=DRIVE_CONSENT_RC,
                stdout="",
                stderr=DRIVE_CONSENT_MESSAGE,
                timed_out=False,
            )
        return res

    def upload(self, session: str, local_path: str, remote_path: str, timeout: int = 900) -> CmdResult:
        return self._transfer("upload", session, local_path, remote_path, timeout)

    def download(self, session: str, remote_path: str, local_path: str, timeout: int = 1800) -> CmdResult:
        return self._transfer("download", session, remote_path, local_path, timeout)

    def ls(self, session: str, remote_path: str, timeout: int | float = 60) -> CmdResult:
        return self.run("ls", "-s", session, remote_path, timeout=timeout)

    def _transfer(self, verb: str, session: str, src: str, dst: str, timeout: int) -> CmdResult:
        deadline = time.monotonic() + timeout
        if (outer_deadline := cli_deadline.get()) is not None:
            deadline = min(deadline, outer_deadline)
        # The contents API returns 500 if the upload's destination directory is missing.
        parent = posixpath.dirname(dst.rstrip("/")) if verb == "upload" else ""

        def once() -> CmdResult:
            remaining = deadline - time.monotonic()
            if remaining > 0 and parent not in ("", "/", "/content"):
                made = self.exec_code(
                    session, f"import os\nos.makedirs({parent!r}, exist_ok=True)\n",
                    hard_timeout=min(120, remaining),
                )
                if made.returncode:
                    return made
                remaining = deadline - time.monotonic()
            if remaining <= 0:
                return CmdResult(124, "", f"{verb} timed out", timed_out=True)
            return self.run(verb, "-s", session, src, dst, timeout=remaining)

        def sleep(delay: float) -> None:
            # Large transfers get their normal timeout on the first attempt. After a
            # connection failure the retries and their backoff share at most 90 seconds.
            nonlocal deadline
            now = time.monotonic()
            deadline = min(deadline, now + TRANSFER_RETRY_WINDOW_S)
            self.transport_sleeper(min(delay, max(0.0, deadline - now)))

        return retry_transport(once, sleep)

    def exec_code(
        self,
        session: str,
        code: str,
        timeout: int | float = 600,
        *,
        hard_timeout: float | None = None,
    ) -> CmdResult:
        fd, path = tempfile.mkstemp(prefix="colab_run_", suffix=".py")
        try:
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(code)
            if hard_timeout is not None:
                cli_timeout = max(1, int(hard_timeout))
                outer_timeout: int | float | None = max(0.5, float(hard_timeout))
            else:
                cli_timeout = int(timeout)
                outer_timeout = (float(timeout) + 60.0) if timeout else None
            return self.run(
                "exec",
                "-s",
                session,
                "-f",
                path,
                "--timeout",
                str(cli_timeout),
                timeout=outer_timeout,
            )
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    def exec_code_stream(
        self,
        session: str,
        code: str,
        *,
        timeout: int | float = 0,
        hard_timeout: float | None = None,
        on_stdout: Callable[[str], None] | None = None,
    ) -> CmdResult:
        """Execute ``code`` on ``session`` and stream stdout lines to ``on_stdout``."""
        if type(self).exec_code is not ColabCLI.exec_code:
            res = self.exec_code(session, code, timeout=int(timeout))
            if on_stdout is not None and res.stdout:
                on_stdout(res.stdout)
            return res

        fd, path = tempfile.mkstemp(prefix="colab_run_", suffix=".py")
        try:
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(code)
            cli_timeout = max(1, int(hard_timeout)) if hard_timeout is not None else int(timeout)
            cmd = [
                self.colab_bin,
                "--auth",
                self.auth,
                "exec",
                "-s",
                session,
                "-f",
                path,
                "--timeout",
                str(cli_timeout),
            ]
            sub_env = dict(os.environ)
            sub_env["PYTHONUNBUFFERED"] = "1"
            # Same rule as ColabCLI.run: automation never opens a browser. Without this the streaming
            # path let the CLI open Google's Drive consent page on the owner's screen (14 Dec 2026).
            sub_env["BROWSER"] = "false"
            try:
                proc = subprocess.Popen(
                    unattended_cli(cmd),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                    env=sub_env,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except OSError as exc:
                return CmdResult(returncode=127, stdout="", stderr=str(exc), timed_out=False)

            stderr_chunks: list[str] = []

            def _drain_stderr() -> None:
                assert proc.stderr is not None
                for chunk in proc.stderr:
                    stderr_chunks.append(chunk)

            t_err = threading.Thread(target=_drain_stderr, daemon=True)
            t_err.start()

            timed_out_flag = [False]
            timer: threading.Timer | None = None
            if hard_timeout is not None and hard_timeout > 0:
                def _kill_on_timeout() -> None:
                    timed_out_flag[0] = True
                    try:
                        proc.kill()
                    except OSError:
                        pass

                timer = threading.Timer(float(hard_timeout), _kill_on_timeout)
                timer.daemon = True
                timer.start()

            stdout_chunks: list[str] = []
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    stdout_chunks.append(line)
                    if on_stdout is not None:
                        on_stdout(line)
                proc.wait()
            finally:
                if timer is not None:
                    timer.cancel()
            t_err.join(timeout=5)
            return CmdResult(
                returncode=124 if timed_out_flag[0] else (proc.returncode if proc.returncode is not None else 1),
                stdout="".join(stdout_chunks),
                stderr="".join(stderr_chunks),
                timed_out=timed_out_flag[0],
            )
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    def status(self, session: str, timeout: int | float = 30) -> CmdResult:
        return self.run("status", "-s", session, timeout=timeout)

    def sessions(self, timeout: int | float = 15) -> CmdResult:
        return self.run("sessions", timeout=timeout)

    def stop(self, session: str, timeout: int | float = 300) -> CmdResult:
        return self.run("stop", "-s", session, timeout=timeout)


REMOTE_LAUNCH_TEMPLATE = r'''
import json, os, shutil, subprocess, sys, tarfile, time

JOB_ID = {job_id!r}
CMD = {cmd!r}
REQUIREMENTS_FILE = {requirements_file!r}
PIP_PACKAGES = {pip_packages!r}
DRIVE_CHECKPOINT_DIR = {drive_checkpoint_dir!r}
DRIVE_OUT_DIR = {drive_out_dir!r}
FORCE_RESUME = {force_resume!r}

shutil.rmtree("/content/work", ignore_errors=True)
os.makedirs("/content/work", exist_ok=True)
os.makedirs("/content/out", exist_ok=True)
with tarfile.open("/content/job.tar.gz", "r:gz") as tf:
    tf.extractall("/content/work", filter="data")

if REQUIREMENTS_FILE:
    req_path = os.path.join("/content/work", REQUIREMENTS_FILE)
    if not os.path.isfile(req_path):
        print("requirements file missing in bundle:", req_path, file=sys.stderr)
        sys.exit(2)
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r", req_path], check=True)
if PIP_PACKAGES:
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", *PIP_PACKAGES], check=True)

checkpoints_found = 0
if DRIVE_CHECKPOINT_DIR:
    os.makedirs(DRIVE_CHECKPOINT_DIR, exist_ok=True)
    if DRIVE_OUT_DIR:
        os.makedirs(DRIVE_OUT_DIR, exist_ok=True)
    for _root, _dirs, _files in os.walk(DRIVE_CHECKPOINT_DIR):
        checkpoints_found += len(_files)
    ckpt_dir = DRIVE_CHECKPOINT_DIR
else:
    ckpt_dir = "/content/checkpoints"
    os.makedirs(ckpt_dir, exist_ok=True)
    if os.path.isfile("/content/checkpoints.tar.gz"):
        with tarfile.open("/content/checkpoints.tar.gz", "r:gz") as ctf:
            ctf.extractall(ckpt_dir, filter="data")
    for _root, _dirs, _files in os.walk(ckpt_dir):
        checkpoints_found += len(_files)

has_gpu = shutil.which("nvidia-smi") is not None and subprocess.run(
    ["nvidia-smi"], capture_output=True
).returncode == 0

_meta = {{
    "job_id": JOB_ID,
    "checkpoint_dir": ckpt_dir,
    "drive_out_dir": DRIVE_OUT_DIR or "",
    "started_at": time.time(),
}}
with open("/content/out/.meta.json.tmp", "w", encoding="utf-8") as _mf:
    json.dump(_meta, _mf)
os.replace("/content/out/.meta.json.tmp", "/content/out/.meta.json")

runner_src = """
import os, shutil, subprocess, sys

cmd = json.loads(os.environ["_COLAB_RUN_CMD_JSON"])
drive_out = os.environ.get("_COLAB_RUN_DRIVE_OUT", "")
log_path = "/content/out/run.log"
rc_path = "/content/out/exit_code"
child_env = dict(os.environ)
child_env["PYTHONUNBUFFERED"] = "1"
with open(log_path, "a", encoding="utf-8", buffering=1) as log:
    try:
        proc = subprocess.Popen(cmd, cwd="/content/work", stdout=log, stderr=subprocess.STDOUT, env=child_env)
    except OSError as exc:
        print(exc, file=log)
        rc = 127 if isinstance(exc, FileNotFoundError) else 126
    else:
        with open("/content/out/child_pid", "w", encoding="utf-8") as pf:
            pf.write(str(proc.pid))
        rc = proc.wait()
tmp_rc = rc_path + ".tmp"
with open(tmp_rc, "w", encoding="utf-8") as rf:
    rf.write(str(rc) + "\\n")
os.replace(tmp_rc, rc_path)
if drive_out:
    try:
        os.makedirs(drive_out, exist_ok=True)
        for name in ("run.log", "exit_code"):
            src = os.path.join("/content/out", name)
            if os.path.isfile(src):
                shutil.copy2(src, os.path.join(drive_out, name))
    except Exception:
        pass
sys.exit(rc)
"""
with open("/content/_colab_supervisor.py", "w", encoding="utf-8") as sf:
    sf.write("import json\n" + runner_src)

env = dict(os.environ)
env["PYTHONUNBUFFERED"] = "1"
env["COLAB_RUN_JOB"] = JOB_ID
env["COLAB_RUN_OUT"] = "/content/out"
env["COLAB_RUN_CHECKPOINT_DIR"] = ckpt_dir
env["COLAB_RUN_RESUME"] = "1" if (FORCE_RESUME or checkpoints_found > 0) else "0"
env["COLAB_RUN_GPU"] = "1" if has_gpu else "0"
# A dedicated runtime never uses Lake's development artifact cache: such a job may be an
# independent verification, which builds from source.
env["LAKE_ARTIFACT_CACHE"] = "false"
env.pop("LAKE_CACHE_DIR", None)
env["_COLAB_RUN_CMD_JSON"] = json.dumps(CMD)
env["_COLAB_RUN_DRIVE_OUT"] = DRIVE_OUT_DIR or ""

for stale in ("/content/out/exit_code", "/content/out/.watch_offset"):
    try:
        os.unlink(stale)
    except OSError:
        pass

sup = subprocess.Popen(
    [sys.executable, "/content/_colab_supervisor.py"],
    cwd="/content/work",
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    env=env,
    start_new_session=True,
)
with open("/content/out/pid", "w", encoding="utf-8") as pf:
    pf.write(str(sup.pid))
print(f"started pid={{sup.pid}} gpu={{int(has_gpu)}} checkpoints_found={{checkpoints_found}} resume={{env['COLAB_RUN_RESUME']}}")
if has_gpu:
    print(subprocess.run(
        ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
        capture_output=True, text=True,
    ).stdout.strip())
'''


REMOTE_WATCH_TEMPLATE = r'''
# Single-slice liveness probe + log flush. Returning after each poll keeps the
# Colab kernel responsive to concurrent status/ps/stop calls while preventing
# idle runtime reclamation. Uses zombie-safe /proc/<pid>/stat checks.
import datetime as dt, json, os, shutil, subprocess, sys, time

POLL_S = {poll_s!r}
pid_path = JOB_ROOT + "/out/pid"
log_path = JOB_ROOT + "/out/run.log"
rc_path = JOB_ROOT + "/out/exit_code"
off_path = JOB_ROOT + "/out/.watch_offset"
meta_path = JOB_ROOT + "/out/.meta.json"

if not os.path.exists(pid_path):
    print("MISSING_PID", flush=True)
    raise SystemExit(2)

pid = open(pid_path, encoding="utf-8").read().strip()

def _alive(p):
    try:
        stat_txt = open(f"/proc/{{p}}/stat", encoding="utf-8").read()
        state = stat_txt.split(")")[-1].split()[0]
        return state not in ("Z", "X")
    except OSError:
        return False

def _newest_file(root_dir, exclude=()):
    if not root_dir or not os.path.isdir(root_dir):
        return None
    best = None
    for dp, _ds, fs in os.walk(root_dir):
        for fn in fs:
            if fn in exclude:
                continue
            fp = os.path.join(dp, fn)
            try:
                st = os.stat(fp)
            except OSError:
                continue
            if best is None or st.st_mtime > best[0]:
                best = (st.st_mtime, os.path.relpath(fp, root_dir), st.st_size)
    if best is None:
        return None
    mtime_iso = dt.datetime.fromtimestamp(best[0], dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {{"path": best[1], "size": best[2], "mtime": mtime_iso, "mtime_epoch": best[0]}}

def _last_log_line(path, max_bytes=8192):
    if not os.path.isfile(path):
        return ""
    try:
        sz = os.path.getsize(path)
        with open(path, "rb") as fh:
            if sz > max_bytes:
                fh.seek(sz - max_bytes)
            chunk = fh.read().decode("utf-8", errors="replace")
        for ln in reversed(chunk.splitlines()):
            s = ln.strip()
            if s:
                return s[:160]
    except OSError:
        pass
    return ""

offset = 0
if os.path.exists(off_path):
    try:
        offset = int(open(off_path, encoding="utf-8").read().strip())
    except ValueError:
        offset = 0

def flush_new_log(off):
    if not os.path.exists(log_path):
        return off, False
    size = os.path.getsize(log_path)
    if size < off:
        off = 0
    if size == off:
        return off, False
    with open(log_path, "rb") as fh:
        fh.seek(off)
        chunk = fh.read(size - off)
    sys_out = chunk.decode("utf-8", errors="replace")
    if sys_out:
        print(sys_out, end="" if sys_out.endswith("\n") else "\n", flush=True)
    with open(off_path, "w", encoding="utf-8") as of:
        of.write(str(size))
    return size, True

ckpt_dir = JOB_ROOT + "/checkpoints"
if os.path.isfile(meta_path):
    try:
        meta = json.load(open(meta_path, encoding="utf-8"))
        if meta.get("checkpoint_dir"):
            ckpt_dir = meta["checkpoint_dir"]
    except Exception:
        pass

offset, _ = flush_new_log(offset)
is_alive = _alive(pid)

gpu_util = None
gpu_mem = None
if shutil.which("nvidia-smi"):
    _gr = subprocess.run(
        ["nvidia-smi", "--query-gpu=utilization.gpu,memory.used", "--format=csv,noheader,nounits"],
        capture_output=True, text=True,
    )
    if _gr.returncode == 0 and _gr.stdout.strip():
        _parts = [x.strip() for x in _gr.stdout.strip().splitlines()[0].split(",")]
        if _parts:
            try:
                gpu_util = float(_parts[0])
            except ValueError:
                pass
        if len(_parts) > 1:
            gpu_mem = _parts[1]

log_mtime = None
if os.path.isfile(log_path):
    try:
        log_mtime = os.path.getmtime(log_path)
    except OSError:
        pass

rc_val = open(rc_path, encoding="utf-8").read().strip() if os.path.exists(rc_path) else ""
probe = {{
    "alive": is_alive,
    "gpu_util": gpu_util,
    "gpu_mem": gpu_mem,
    "newest_out": _newest_file(JOB_ROOT + "/out", (".watch_offset", ".meta.json", "pid", "child_pid", "exit_code")),
    "newest_ckpt": _newest_file(ckpt_dir),
    "log_mtime_epoch": log_mtime,
    "last_log": _last_log_line(log_path),
    "remote_now_epoch": time.time(),
    "exit_code": rc_val or None,
}}
print("__COLAB_HEARTBEAT__=" + json.dumps(probe, separators=(",", ":")), flush=True)
if is_alive:
    print("__COLAB_WATCH_ALIVE__", flush=True)
else:
    offset, _ = flush_new_log(offset)
    rc = open(rc_path, encoding="utf-8").read().strip() if os.path.exists(rc_path) else "unknown"
    print(f"JOB FINISHED exit_code={{rc}}", flush=True)
'''


REMOTE_PROBE_TEMPLATE = r'''
import datetime as dt, json, os, shutil, subprocess, time

DRIVE_CHECKPOINT_DIR = {drive_checkpoint_dir!r}
pid_path = JOB_ROOT + "/out/pid"
rc_path = JOB_ROOT + "/out/exit_code"
log_path = JOB_ROOT + "/out/run.log"
meta_path = JOB_ROOT + "/out/.meta.json"

pid = open(pid_path, encoding="utf-8").read().strip() if os.path.exists(pid_path) else None
is_alive = False
if pid:
    try:
        st = open(f"/proc/{{pid}}/stat", encoding="utf-8").read().split(")")[-1].split()[0]
        is_alive = st not in ("Z", "X")
    except OSError:
        is_alive = False

ckpt_dir = DRIVE_CHECKPOINT_DIR or JOB_ROOT + "/checkpoints"
if not DRIVE_CHECKPOINT_DIR and os.path.isfile(meta_path):
    try:
        meta = json.load(open(meta_path, encoding="utf-8"))
        if meta.get("checkpoint_dir"):
            ckpt_dir = meta["checkpoint_dir"]
    except Exception:
        pass

def _newest_file(root_dir, exclude=()):
    if not root_dir or not os.path.isdir(root_dir):
        return None
    best = None
    for dp, _ds, fs in os.walk(root_dir):
        for fn in fs:
            if fn in exclude:
                continue
            fp = os.path.join(dp, fn)
            try:
                st = os.stat(fp)
            except OSError:
                continue
            if best is None or st.st_mtime > best[0]:
                best = (st.st_mtime, os.path.relpath(fp, root_dir), st.st_size)
    if best is None:
        return None
    mtime_iso = dt.datetime.fromtimestamp(best[0], dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {{"path": best[1], "size": best[2], "mtime": mtime_iso, "mtime_epoch": best[0]}}

def _last_log_line(path, max_bytes=8192):
    if not os.path.isfile(path):
        return ""
    try:
        sz = os.path.getsize(path)
        with open(path, "rb") as fh:
            if sz > max_bytes:
                fh.seek(sz - max_bytes)
            chunk = fh.read().decode("utf-8", errors="replace")
        for ln in reversed(chunk.splitlines()):
            s = ln.strip()
            if s:
                return s[:160]
    except OSError:
        pass
    return ""

gpu_util = None
gpu_mem = None
if shutil.which("nvidia-smi"):
    _gr = subprocess.run(
        ["nvidia-smi", "--query-gpu=utilization.gpu,memory.used", "--format=csv,noheader,nounits"],
        capture_output=True, text=True,
    )
    if _gr.returncode == 0 and _gr.stdout.strip():
        _parts = [x.strip() for x in _gr.stdout.strip().splitlines()[0].split(",")]
        if _parts:
            try:
                gpu_util = float(_parts[0])
            except ValueError:
                pass
        if len(_parts) > 1:
            gpu_mem = _parts[1]

log_mtime = None
if os.path.isfile(log_path):
    try:
        log_mtime = os.path.getmtime(log_path)
    except OSError:
        pass

rc_val = open(rc_path, encoding="utf-8").read().strip() if os.path.exists(rc_path) else ""
probe = {{
    "alive": is_alive,
    "gpu_util": gpu_util,
    "gpu_mem": gpu_mem,
    "newest_out": _newest_file(JOB_ROOT + "/out", (".watch_offset", ".meta.json", "pid", "child_pid", "exit_code")),
    "newest_ckpt": _newest_file(ckpt_dir),
    "log_mtime_epoch": log_mtime,
    "last_log": _last_log_line(log_path),
    "remote_now_epoch": time.time(),
    "exit_code": rc_val or None,
}}
print("__COLAB_PROBE__=" + json.dumps(probe, separators=(",", ":")), flush=True)
'''


REMOTE_STATUS_TEMPLATE = r'''
import os, subprocess

DRIVE_CHECKPOINT_DIR = {drive_checkpoint_dir!r}
pid_path = JOB_ROOT + "/out/pid"
rc_path = JOB_ROOT + "/out/exit_code"
log_path = JOB_ROOT + "/out/run.log"

pid = open(pid_path, encoding="utf-8").read().strip() if os.path.exists(pid_path) else None
alive = False
if pid:
    try:
        st = open(f"/proc/{{pid}}/stat", encoding="utf-8").read().split(")")[-1].split()[0]
        alive = st not in ("Z", "X")
    except OSError:
        alive = False

rc = open(rc_path, encoding="utf-8").read().strip() if os.path.exists(rc_path) else ""
print("state=running" if alive else f"state=finished exit_code={{rc or 'unknown'}}")
if DRIVE_CHECKPOINT_DIR and os.path.isdir(DRIVE_CHECKPOINT_DIR):
    cnt = sum(len(fs) for _, _, fs in os.walk(DRIVE_CHECKPOINT_DIR))
    print(f"checkpoints={{cnt}} dir={{DRIVE_CHECKPOINT_DIR}}")
if os.path.exists(log_path):
    print("--- run.log tail ---")
    print(subprocess.run(["tail", "-n", "20", log_path], capture_output=True, text=True).stdout, end="")
if subprocess.run(["which", "nvidia-smi"], capture_output=True).returncode == 0:
    gpu = subprocess.run(
        ["nvidia-smi", "--query-gpu=utilization.gpu,memory.used", "--format=csv,noheader"],
        capture_output=True, text=True,
    ).stdout.strip()
    if gpu:
        print("gpu:", gpu)
'''


REMOTE_PACK_OUT = r'''
import json, os, tarfile

def _flt(ti):
    if os.path.basename(ti.name) in (".watch_offset", "child_pid"):
        return None
    return ti

extra_ckpt_dir = None
if JOB_ROOT == "/content" and os.path.isfile(JOB_ROOT + "/out/.meta.json"):
    try:
        _meta = json.load(open(JOB_ROOT + "/out/.meta.json", encoding="utf-8"))
        _cdir = _meta.get("checkpoint_dir")
        if _cdir and os.path.isdir(_cdir) and os.path.abspath(_cdir) != JOB_ROOT + "/checkpoints":
            if not os.path.abspath(_cdir).startswith(JOB_ROOT + "/out/"):
                extra_ckpt_dir = _cdir
    except Exception:
        pass

with tarfile.open(JOB_ROOT + "/out.tar.gz", "w:gz") as tf:
    if os.path.isdir(JOB_ROOT + "/out"):
        tf.add(JOB_ROOT + "/out", arcname="out", filter=_flt)
    has_local_ckpt = os.path.isdir(JOB_ROOT + "/checkpoints")
    if has_local_ckpt:
        tf.add(JOB_ROOT + "/checkpoints", arcname="checkpoints", filter=_flt)
    if extra_ckpt_dir:
        try:
            arc = "drive_checkpoints" if has_local_ckpt else "checkpoints"
            tf.add(extra_ckpt_dir, arcname=arc, filter=_flt)
        except Exception:
            pass
print("packed")
'''


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}h{m:02d}m{s:02d}s"
    if m > 0:
        return f"{m}m{s:02d}s"
    return f"{s}s"


def _parse_iso_utc(raw: str | None) -> dt.datetime | None:
    if not raw:
        return None
    txt = str(raw).strip()
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(txt)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def elapsed_seconds_from_manifest(
    manifest: dict[str, Any],
    *,
    now_utc: dt.datetime | None = None,
) -> float:
    created = _parse_iso_utc(manifest.get("created_at"))
    if created is None:
        return 0.0
    now = now_utc or dt.datetime.now(dt.timezone.utc)
    return max(0.0, (now - created).total_seconds())


def compute_live_cu_spent(
    manifest: dict[str, Any],
    usage: UsageInfo | None,
) -> float | None:
    prior = float(manifest.get("cu_spent", 0.0) or 0.0)
    if manifest.get("stopped_at"):
        return round(prior, 4)
    start_bal = manifest.get("attempt_balance_start_cu")
    if start_bal is None:
        start_bal = manifest.get("balance_start_cu")
    if (
        usage is not None
        and isinstance(usage.balance_cu, (int, float))
        and isinstance(start_bal, (int, float))
    ):
        delta = max(0.0, float(start_bal) - float(usage.balance_cu))
        return round(prior + delta, 4)
    return round(prior, 4) if prior > 0 else None


def _format_newest_file(info: dict[str, Any] | None) -> str:
    if not isinstance(info, dict) or not info.get("path"):
        return "none"
    path = str(info["path"])
    size = info.get("size")
    mtime = info.get("mtime") or "?"
    size_str = f"{int(size)}B" if isinstance(size, (int, float)) else "?B"
    return f"{path}({size_str},{mtime})"


def format_heartbeat_line(
    job_id: str,
    *,
    elapsed_s: float,
    alive: bool | None,
    gpu_util_pct: float | None,
    cu_spent: float | None,
    newest_out: dict[str, Any] | None,
    newest_ckpt: dict[str, Any] | None,
    last_log: str,
    now_iso: str | None = None,
) -> str:
    ts = now_iso or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    alive_str = "yes" if alive is True else ("no" if alive is False else "unknown")
    gpu_str = f"{gpu_util_pct:.0f}%" if isinstance(gpu_util_pct, (int, float)) else "n/a"
    cu_str = f"{cu_spent:.4f}" if isinstance(cu_spent, (int, float)) else "n/a"
    out_str = _format_newest_file(newest_out)
    ckpt_str = _format_newest_file(newest_ckpt)
    clean_log = " ".join(str(last_log or "").split())[:160].replace('"', "'")
    return (
        f"[{ts}] heartbeat job={job_id} elapsed={format_elapsed(elapsed_s)} "
        f"alive={alive_str} gpu_util={gpu_str} cu_spent={cu_str} "
        f"newest_out={out_str} newest_ckpt={ckpt_str} last_log=\"{clean_log}\""
    )


def save_heartbeat(state_dir: Path, job_id: str, snapshot: dict[str, Any]) -> Path:
    path = job_dir(state_dir, job_id) / "heartbeat.json"
    _atomic_write_json(path, snapshot)
    return path


def load_heartbeat(state_dir: Path, job_id: str) -> dict[str, Any] | None:
    path = job_dir(state_dir, job_id) / "heartbeat.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def append_ledger(state_dir: Path, entry: dict[str, Any]) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / "ledger.jsonl"
    record = dict(entry)
    record.setdefault("at", utc_now_iso())
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, separators=(",", ":")) + "\n")
    return path


def load_ledger(state_dir: Path) -> list[dict[str, Any]]:
    path = state_dir / "ledger.jsonl"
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


def job_dir(state_dir: Path, job_id: str) -> Path:
    return state_dir / sanitize_job_id(job_id)


def _job_lock(cfg: ColabConfig, job_id: str) -> TextIO:
    # Keep the lock outside the job directory: its existence distinguishes a new submit.
    path = cfg.state_dir / ".job-locks" / sanitize_job_id(job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path.open("a")


def load_manifest(state_dir: Path, job_id: str) -> dict[str, Any]:
    path = job_dir(state_dir, job_id) / "manifest.json"
    if not path.is_file():
        raise ColabError(f"unknown job {job_id!r}: {path} does not exist")
    return json.loads(path.read_text(encoding="utf-8"))


def save_manifest(state_dir: Path, job_id: str, manifest: dict[str, Any]) -> Path:
    path = job_dir(state_dir, job_id) / "manifest.json"
    _atomic_write_json(path, manifest)
    return path


def read_allow_file(path: Path) -> list[str]:
    if not path.is_file():
        raise ColabError(f"allow-file not found: {path}")
    items: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        items.append(line)
    return items


def stage_source_for_git_ref(repo: Path, git_ref: str, allow_paths: Sequence[str], staging_dir: Path) -> None:
    """Export tracked files at ``git_ref`` (restricted to ``allow_paths``) into ``staging_dir``."""
    staging_dir.mkdir(parents=True, exist_ok=True)
    cmd = ["git", "-C", str(repo), "archive", "--format=tar", git_ref]
    if allow_paths:
        cmd.append("--")
        cmd.extend(allow_paths)
    proc = subprocess.run(cmd, capture_output=True, check=False)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise ColabError(f"git archive {git_ref} failed: {err}")
    with tempfile.NamedTemporaryFile(suffix=".tar", delete=False) as tf:
        tf.write(proc.stdout)
        tar_path = tf.name
    try:
        with tarfile.open(tar_path, "r") as arc:
            arc.extractall(staging_dir, filter="data")
    finally:
        try:
            os.unlink(tar_path)
        except OSError:
            pass


def pack_files_to_tarball(root: Path, rel_files: Sequence[str], dest_tar: Path) -> int:
    """Create a deterministic gzipped tarball of ``rel_files`` relative to ``root``."""
    total_bytes = 0
    with tarfile.open(dest_tar, "w:gz") as tf:
        for rel in sorted(set(rel_files)):
            src = root / rel
            total_bytes += src.stat().st_size
            tf.add(src, arcname=rel, recursive=False)
    return total_bytes


def collect_basic_allow_files(root: Path, allow_paths: Sequence[str]) -> list[str]:
    """Resolve explicit relative allow-listed paths under ``root``."""
    if not allow_paths:
        raise ColabError("explicit --allow paths are required before uploading to Colab")
    resolved_root = root.resolve()
    files: list[str] = []
    for raw in allow_paths:
        rel = raw.strip()
        if not rel:
            continue
        if Path(rel).is_absolute():
            raise ColabError(f"allow path must be relative to source root: {rel!r}")
        cand = (resolved_root / rel).resolve()
        try:
            cand.relative_to(resolved_root)
        except ValueError as exc:
            raise ColabError(f"allow path escapes source root: {rel!r}") from exc
        if not cand.exists():
            raise ColabError(f"allow path does not exist: {rel!r}")
        if cand.is_file():
            files.append(cand.relative_to(resolved_root).as_posix())
        elif cand.is_dir():
            for child in sorted(cand.rglob("*")):
                if child.is_file():
                    files.append(child.relative_to(resolved_root).as_posix())
    return sorted(set(files))


@dataclass
class JobSpec:
    job_id: str
    command: list[str]
    source_dir: Path | None = None
    git_ref: str | None = None
    repo_dir: Path | None = None
    allow_paths: list[str] = field(default_factory=list)
    requirements: str | None = None
    pip_packages: list[str] = field(default_factory=list)
    gpu: str = DEFAULT_GPU
    high_mem: bool = False
    use_drive: bool = False
    no_drive: bool = False
    drive_subdir: str | None = None
    max_restarts: int = DEFAULT_MAX_RESTARTS
    poll_interval_s: int = DEFAULT_POLL_INTERVAL_S
    heartbeat_interval_s: int = DEFAULT_HEARTBEAT_INTERVAL_S
    floor_cu: float | None = None
    daily_budget_cu: float | None = None
    estimated_cu: float = 0.0
    no_pool: bool = False
    no_pool_reason: str | None = "--no-pool"  # None for an ordinary dedicated run.
    prefer_pool: bool = False
    pool_fallback: str | None = None
    wait_timeout: float = DEFAULT_ADMISSION_TIMEOUT_S

    @property
    def queue_for_pool(self) -> bool:
        return self.prefer_pool and self.pool_fallback != "dedicated"


def resolve_durable_checkpoints(spec: JobSpec) -> tuple[bool, bool, str | None]:
    """Return ``(use_drive, auto_enabled, warning_message)`` for ``spec``.

    Any job with ``--est-cu >= 5`` enables Drive checkpoints automatically
    unless ``--no-drive`` is explicitly passed. Long/GPU jobs running without
    durable Drive checkpoints return a loud warning message.
    """
    est = float(spec.estimated_cu or 0.0)
    gpu_upper = (spec.gpu or DEFAULT_GPU).upper()
    is_long = est >= DEFAULT_DURABLE_CHECKPOINT_EST_CU

    if spec.no_drive:
        if is_long or gpu_upper != "CPU":
            return (
                False,
                False,
                f"WARNING: NO DURABLE CHECKPOINTS — job={spec.job_id} (gpu={gpu_upper}, est_cu={est:g}) "
                "is running WITHOUT Google Drive checkpoints (--no-drive). Checkpoints in "
                "/content/checkpoints will be LOST if the Colab runtime disconnects or is reclaimed! "
                "Omit --no-drive (or pass --drive) for durable checkpoints.",
            )
        return False, False, None

    if spec.use_drive or spec.drive_subdir:
        return True, False, None

    if is_long:
        return True, True, None

    if gpu_upper != "CPU":
        return (
            False,
            False,
            f"WARNING: NO DURABLE CHECKPOINTS — GPU job={spec.job_id} (gpu={gpu_upper}, est_cu={est:g}) "
            "is running WITHOUT Google Drive checkpoints. Pass --drive (or --est-cu >= "
            f"{DEFAULT_DURABLE_CHECKPOINT_EST_CU:g}) so checkpoints survive runtime disconnects.",
        )
    return False, False, None


def _drive_paths(cfg: ColabConfig, spec: JobSpec) -> tuple[str | None, str | None]:
    use_drive, _auto, _warn = resolve_durable_checkpoints(spec)
    if not use_drive:
        return None, None
    sub = (spec.drive_subdir or f"{cfg.drive_root}/{spec.job_id}").strip("/")
    base = f"{cfg.drive_mount.rstrip('/')}/{sub}"
    return f"{base}/checkpoints", f"{base}/out"


def _session_name_for_attempt(job_id: str, attempt: int) -> str:
    return job_id if attempt <= 1 else f"{job_id}-r{attempt}"


def _default_file_resolver(root: Path, allow: Sequence[str], cfg: ColabConfig) -> list[str]:
    from fleet.colab_guard import resolve_upload_files

    return resolve_upload_files(
        root,
        allow,
        extra_deny_patterns=cfg.deny_patterns,
        extra_deny_roots=cfg.deny_roots,
    )


def _prepare_bundle(
    spec: JobSpec,
    cfg: ColabConfig,
    file_resolver: Callable[[Path, Sequence[str], ColabConfig], list[str]] | None = None,
) -> tuple[list[str], int, Path | None, tempfile.TemporaryDirectory[str] | None]:
    """Validate and optionally stage source files; returns (rel_files, bytes, tar_path, tmpdir)."""
    from fleet.colab_eligible import resolve_job_scope
    from fleet.colab_guard import UploadGuardError, check_path_confidential, check_path_privacy

    source = ((spec.repo_dir if spec.git_ref else None) or spec.source_dir or Path.cwd()).resolve()
    scope, _ = resolve_job_scope(source, home=Path.home())
    if scope and scope.is_git:
        # --dir and git archive can make a protected subtree look like the upload root.
        for prefix in scope.name_paths(source):
            if prefix != ".":
                refusal = check_path_confidential(prefix) or check_path_privacy(prefix, cfg.deny_patterns)
                if refusal:
                    raise UploadGuardError(f"refusing private/sensitive source directory {prefix!r}: {refusal}")
    resolver = file_resolver or _default_file_resolver
    tmpdir = tempfile.TemporaryDirectory(prefix="colab_bundle_")
    tmp_path = Path(tmpdir.name)
    try:
        allow = list(spec.allow_paths)
        if spec.requirements and spec.requirements not in allow:
            allow.append(spec.requirements)
        if spec.git_ref:
            if not allow or not any(str(p).strip() for p in allow):
                raise UploadGuardError(
                    "explicit --allow paths are required per job; implicit full-ref upload is refused"
                )
            stage_dir = tmp_path / "src"
            stage_source_for_git_ref(source, spec.git_ref, allow, stage_dir)
            root = stage_dir
        else:
            root = source
        rel_files = resolver(root, allow, cfg)
        if not rel_files:
            raise ColabError("allow-list matched zero files to upload")
        tar_path = tmp_path / "job.tar.gz"
        total_bytes = pack_files_to_tarball(root, rel_files, tar_path)
        return rel_files, total_bytes, tar_path, tmpdir
    except Exception:
        tmpdir.cleanup()
        raise


def _check_launch_policy(
    cli: ColabCLI,
    cfg: ColabConfig,
    spec: JobSpec,
) -> tuple[UsageInfo, dict[str, Any]]:
    """Verify GPU opt-in, balance floor, and UTC daily CU budget before launching."""
    from fleet.colab_guard import (
        BudgetGuardError,
        check_budget_and_floor,
        daily_cu_spent,
        record_usage,
        validate_gpu_request,
    )
    from fleet.colab_pace import effective_floor_cu

    gpu = validate_gpu_request(spec.gpu, allowed_gpus=cfg.allowed_gpus)
    usage = record_usage(cfg.state_dir, cli.usage())
    # No explicit floor: the paced one, which comes down to the end-of-cycle floor near a refill.
    floor = (effective_floor_cu(cfg) if spec.floor_cu is None else spec.floor_cu)
    daily_budget = cfg.daily_budget_cu if spec.daily_budget_cu is None else spec.daily_budget_cu
    spent_today = daily_cu_spent(load_ledger(cfg.state_dir))
    check = check_budget_and_floor(
        usage.balance_cu,
        spent_today,
        floor_cu=floor,
        daily_budget_cu=daily_budget,
        estimated_cu=spec.estimated_cu,
    )
    if not check.ok:
        append_ledger(
            cfg.state_dir,
            {
                "event": "refused",
                "job": spec.job_id,
                "gpu": gpu,
                "balance": usage.balance_cu,
                "spent_today_cu": spent_today,
                "daily_budget_cu": daily_budget,
                "floor_cu": floor,
                "reason": check.reason,
            },
        )
        raise BudgetGuardError(check.reason)
    return usage, {
        "gpu": gpu,
        "floor_cu": floor,
        "daily_budget_cu": daily_budget,
        "spent_today_cu": spent_today,
        "remaining_today_cu": check.remaining_today_cu,
    }


def dry_run_plan(
    spec: JobSpec,
    cfg: ColabConfig,
    cli: ColabCLI | None = None,
    *,
    probe_usage: bool = False,
    file_resolver: Callable[[Path, Sequence[str], ColabConfig], list[str]] | None = None,
) -> dict[str, Any]:
    """Compute what would be uploaded and where the job would run without touching Colab."""
    from fleet.colab_guard import (
        check_budget_and_floor,
        daily_cu_spent,
        read_cached_balance,
        validate_gpu_request,
        write_usage_cache,
    )

    gpu = validate_gpu_request(spec.gpu, allowed_gpus=cfg.allowed_gpus)
    rel_files, total_bytes, _tar_path, tmpdir = _prepare_bundle(
        spec, cfg, file_resolver=file_resolver
    )
    if tmpdir is not None:
        tmpdir.cleanup()

    spent_today = daily_cu_spent(load_ledger(cfg.state_dir))
    floor = cfg.balance_floor_cu if spec.floor_cu is None else spec.floor_cu
    daily_budget = cfg.daily_budget_cu if spec.daily_budget_cu is None else spec.daily_budget_cu
    balance = read_cached_balance(cfg.state_dir)
    if balance is None and probe_usage and cli is not None:
        u = cli.usage(timeout=30)
        balance = u.balance_cu
        write_usage_cache(cfg.state_dir, u)

    if balance is None and spent_today >= daily_budget:
        budget = check_budget_and_floor(
            floor,
            spent_today,
            floor_cu=floor,
            daily_budget_cu=daily_budget,
            estimated_cu=spec.estimated_cu,
        )
    else:
        budget = check_budget_and_floor(
            balance,
            spent_today,
            floor_cu=floor,
            daily_budget_cu=daily_budget,
            estimated_cu=spec.estimated_cu,
        )
    use_drive, drive_auto_enabled, durable_warning = resolve_durable_checkpoints(spec)
    ckpt_dir, drive_out_dir = _drive_paths(cfg, spec)
    session = _session_name_for_attempt(spec.job_id, 1)
    where = f"colab ({gpu}{' high-mem' if spec.high_mem else ''})"
    source_desc = (
        f"git:{spec.git_ref} ({(spec.repo_dir or spec.source_dir or Path.cwd()).resolve()})"
        if spec.git_ref
        else str((spec.source_dir or Path.cwd()).resolve())
    )
    return {
        "dry_run": True,
        "where": where,
        "job_id": spec.job_id,
        "session": session,
        "gpu": gpu,
        "high_mem": spec.high_mem,
        "source": source_desc,
        "command": list(spec.command),
        "files": rel_files,
        "file_count": len(rel_files),
        "bundle_bytes": total_bytes,
        "requirements": spec.requirements,
        "pip_packages": list(spec.pip_packages),
        "use_drive": use_drive,
        "drive_auto_enabled": drive_auto_enabled,
        "durable_checkpoint_warning": durable_warning,
        "drive_checkpoint_dir": ckpt_dir,
        "drive_out_dir": drive_out_dir,
        "local_out_dir": str(job_dir(cfg.state_dir, spec.job_id) / "out"),
        "budget": asdict(budget),
    }


def format_dry_run_plan(plan: dict[str, Any]) -> str:
    ckpt_desc = plan["drive_checkpoint_dir"] or "/content/checkpoints (headless; pass --drive for Drive mount)"
    if plan.get("drive_auto_enabled") and plan.get("drive_checkpoint_dir"):
        ckpt_desc = f"{plan['drive_checkpoint_dir']} (auto-enabled for --est-cu >= {DEFAULT_DURABLE_CHECKPOINT_EST_CU:g})"
    lines = [
        f"dry-run: would run on {plan['where']}",
        f"  job:        {plan['job_id']} (session {plan['session']})",
        f"  source:     {plan['source']}",
        f"  command:    {' '.join(plan['command'])}",
        f"  outputs:    {plan['local_out_dir']}",
        f"  checkpoint: {ckpt_desc}",
        f"  budget:     {'OK' if plan['budget']['ok'] else 'BLOCKED'} — {plan['budget']['reason']}",
        f"  upload:     {plan['file_count']} file(s), {plan['bundle_bytes']} bytes:",
    ]
    if plan.get("durable_checkpoint_warning"):
        lines.insert(6, f"  warning:    {plan['durable_checkpoint_warning']}")
    for f in plan["files"]:
        lines.append(f"    - {f}")
    return "\n".join(lines)


def _launch_dedicated_submit(
    spec: JobSpec, cfg: ColabConfig, cli: ColabCLI, manifest: dict[str, Any], tar_path: Path, *, force_resume: bool,
) -> CmdResult:
    session = manifest["session"]
    staging = tar_path.parent
    if manifest["use_drive"]:
        res_dm = cli.drivemount(session, cfg.drive_mount)
        if res_dm.returncode == DRIVE_CONSENT_RC and manifest["drive_auto_enabled"]:
            # Drive was only switched on because the job is long: carry on headless.
            print(f"colab-run: {DRIVE_CONSENT_MESSAGE}", file=sys.stderr)
            manifest.update(use_drive=False, drive_checkpoint_dir=None, drive_out_dir=None)
            manifest["durable_checkpoint_warning"] = (
                f"WARNING: NO DURABLE CHECKPOINTS — job={spec.job_id}: Drive needs browser "
                "consent, so checkpoints stay in /content/checkpoints and are fetched back."
            )
        elif res_dm.returncode != 0:
            cli.stop(session)
            raise ColabError(
                f"could not mount Google Drive at {cfg.drive_mount}: "
                f"{cli_detail(res_dm)}"
            )

    res_up = cli.upload(session, str(tar_path), "/content/job.tar.gz")
    if res_up.returncode != 0:
        cli.stop(session)
        raise ColabError(
            f"upload to {session!r} failed: {cli_detail(res_up)}"
        )

    # In headless mode (no interactive drivemount), restore any prior local checkpoints.
    local_ckpt_dir = job_dir(cfg.state_dir, spec.job_id) / "checkpoints"
    if not manifest["use_drive"] and local_ckpt_dir.is_dir():
        ckpt_files = [p for p in local_ckpt_dir.rglob("*") if p.is_file()]
        if ckpt_files:
            ckpt_tar = staging / "checkpoints.tar.gz"
            with tarfile.open(ckpt_tar, "w:gz") as ctf:
                for cp in sorted(ckpt_files):
                    ctf.add(cp, arcname=cp.relative_to(local_ckpt_dir).as_posix(), recursive=False)
            # The upload endpoint rejects ~1 GB bodies (500/400); send parts and join remotely.
            part_bytes = 64 * 1024 * 1024
            if ckpt_tar.stat().st_size <= part_bytes:
                res_cup = cli.upload(session, str(ckpt_tar), "/content/checkpoints.tar.gz")
            else:
                parts: list[str] = []
                with open(ckpt_tar, "rb") as fh:
                    while True:
                        data = fh.read(part_bytes)
                        if not data:
                            break
                        part = staging / f"ckpt.part{len(parts):04d}"
                        part.write_bytes(data)
                        remote = f"/content/ckpt.part{len(parts):04d}"
                        for _attempt in range(3):
                            res_cup = cli.upload(session, str(part), remote)
                            if res_cup.returncode == 0:
                                break
                        part.unlink()
                        if res_cup.returncode != 0:
                            break
                        parts.append(remote)
                if res_cup.returncode == 0:
                    join = (
                        "import os\n"
                        f"parts = {parts!r}\n"
                        "with open('/content/checkpoints.tar.gz', 'wb') as out:\n"
                        "    for p in parts:\n"
                        "        with open(p, 'rb') as f:\n"
                        "            out.write(f.read())\n"
                        "        os.remove(p)\n"
                        f"assert os.path.getsize('/content/checkpoints.tar.gz') == {ckpt_tar.stat().st_size}\n"
                    )
                    res_cup = cli.exec_code(session, join, timeout=600)
            if res_cup.returncode != 0:
                cli.stop(session)
                raise ColabError(
                    f"checkpoint upload to {session!r} failed: {cli_detail(res_cup)}"
                )

    launch_code = REMOTE_LAUNCH_TEMPLATE.format(
        job_id=spec.job_id,
        cmd=spec.command,
        requirements_file=spec.requirements,
        pip_packages=spec.pip_packages,
        drive_checkpoint_dir=manifest["drive_checkpoint_dir"],
        drive_out_dir=manifest["drive_out_dir"],
        force_resume=force_resume,
    )
    res_exec = cli.exec_code(session, launch_code, timeout=600)
    if res_exec.returncode != 0:
        cli.stop(session)
        raise ColabError(
            f"remote launch failed on {session!r}: {cli_detail(res_exec)}"
        )
    return res_exec


def submit_job(
    spec: JobSpec,
    cfg: ColabConfig,
    cli: ColabCLI,
    *,
    attempt: int = 1,
    force_resume: bool = False,
    policy_check: Callable[[ColabCLI, ColabConfig, JobSpec], tuple[UsageInfo, dict[str, Any]]] | None = None,
    file_resolver: Callable[[Path, Sequence[str], ColabConfig], list[str]] | None = None,
    warn_stream: Any = None,
) -> dict[str, Any]:
    """Validate guardrails, pack allow-listed files, provision Colab, and launch."""
    with _job_lock(cfg, spec.job_id) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ColabError(f"job {spec.job_id!r} is already being updated") from None
        return _submit_job_locked(spec, cfg, cli, attempt, force_resume, policy_check, file_resolver, warn_stream)


def _submit_pool_skip_reason(spec: JobSpec, gpu: str, use_drive: bool, retry: bool) -> str | None:
    if spec.no_pool:
        return spec.no_pool_reason
    if gpu != "CPU":
        return "GPU requested"
    if spec.high_mem:
        return "high-mem"
    if retry:
        return "resumed or retried job"
    if spec.estimated_cu >= DEFAULT_DURABLE_CHECKPOINT_EST_CU:
        return f"est-cu >= {DEFAULT_DURABLE_CHECKPOINT_EST_CU:g}"
    if use_drive or spec.drive_subdir:
        return "Drive/durable checkpoints requested"
    if spec.git_ref and not spec.prefer_pool:
        return "--git-ref"
    if spec.requirements:
        return "--requirements"
    if spec.pip_packages:
        return "--pip"
    return None


def report_pool_fallback(cfg: ColabConfig, subcommand: str, reason: str, err: Any) -> None:
    from fleet.colab_pool import record_fallback

    reason = " ".join(redact_url_queries(reason).splitlines())
    record_fallback(cfg, subcommand, reason)
    print(f"colab-run {subcommand}: not using the warm pool: {reason}; starting a fresh runtime",
          file=err, flush=True)


def _submit_job_locked(
    spec: JobSpec, cfg: ColabConfig, cli: ColabCLI, attempt: int, force_resume: bool,
    policy_check: Callable | None, file_resolver: Callable | None, warn_stream: Any,
) -> dict[str, Any]:
    err_out = warn_stream if warn_stream is not None else sys.stderr
    checker = policy_check or _check_launch_policy
    usage, policy_meta = checker(cli, cfg, spec)
    gpu = str(policy_meta.get("gpu", (spec.gpu or DEFAULT_GPU).upper()))

    use_drive, drive_auto_enabled, durable_warning = resolve_durable_checkpoints(spec)
    if durable_warning:
        print(durable_warning, file=err_out, flush=True)

    session = _session_name_for_attempt(spec.job_id, attempt)
    ckpt_dir, drive_out_dir = _drive_paths(cfg, spec)

    jdir = job_dir(cfg.state_dir, spec.job_id)
    existing: dict[str, Any] = {}
    if (jdir / "manifest.json").is_file():
        existing = json.loads((jdir / "manifest.json").read_text(encoding="utf-8"))

    if existing.get("pool_token") and not existing.get("pool_released_at"):
        from fleet.colab_pool import confirm_submit_lost

        if not force_resume or not confirm_submit_lost(cfg, cli, existing):
            raise ColabError(f"job {spec.job_id!r} already has a pool submission; watch, fetch or stop it first")
    if force_resume and attempt != int(existing.get("attempt", 1)) + 1:
        raise ColabError(f"job {spec.job_id!r} has already been resumed")

    rel_files, total_bytes, tar_path, tmpdir = _prepare_bundle(spec, cfg, file_resolver=file_resolver)
    manifest: dict[str, Any] = {
        "job_id": spec.job_id,
        "session": session,
        "attempt": attempt,
        "status": "running",
        "created_at": existing.get("created_at") or utc_now_iso(),
        "updated_at": utc_now_iso(),
        "command": spec.command,
        "source_dir": str(spec.source_dir.resolve()) if spec.source_dir else None,
        "git_ref": spec.git_ref,
        "repo_dir": str(spec.repo_dir.resolve()) if spec.repo_dir else None,
        "allow_paths": list(spec.allow_paths),
        "uploaded_files": rel_files,
        "bundle_bytes": total_bytes,
        "requirements": spec.requirements,
        "pip_packages": list(spec.pip_packages),
        "gpu": gpu,
        "high_mem": spec.high_mem,
        "use_drive": use_drive,
        "no_drive": spec.no_drive,
        "estimated_cu": float(spec.estimated_cu or 0.0),
        "drive_auto_enabled": drive_auto_enabled,
        "durable_checkpoint_warning": durable_warning,
        "drive_checkpoint_dir": ckpt_dir,
        "drive_out_dir": drive_out_dir,
        # A resume uses a dedicated runtime. Keep pool-only requests on the pool.
        "max_restarts": 0 if spec.queue_for_pool else spec.max_restarts,
        "poll_interval_s": spec.poll_interval_s,
        "heartbeat_interval_s": spec.heartbeat_interval_s,
        "balance_start_cu": existing.get("balance_start_cu", usage.balance_cu),
        "attempt_balance_start_cu": usage.balance_cu,
        "launch_output": "",
        "exit_code": None,
        "cu_spent": float(existing.get("cu_spent", 0.0)),
    }
    try:
        assert tar_path is not None
        subcommand = "run" if spec.prefer_pool else "submit"
        reason = _submit_pool_skip_reason(spec, gpu, use_drive, attempt != 1 or force_resume or jdir.exists())
        res_exec = None
        if not spec.no_pool and reason is None:
            from fleet.colab_pool import PoolUnavailable, try_submit_on_pool

            try:
                res_exec = try_submit_on_pool(spec, cfg, cli, tar_path, manifest)
            except PoolUnavailable as exc:
                reason = str(exc)
        admission = nullcontext()
        if res_exec is None:
            if spec.queue_for_pool:
                raise ColabError(f"cannot run on the warm pool: {reason}")
            if reason is not None:
                report_pool_fallback(cfg, subcommand, reason, err_out)
            from fleet.colab_pool import dedicated_runtime

            admission = dedicated_runtime(cfg, cli, session, gpu, spec.high_mem, spec.wait_timeout)
        with admission:
            if res_exec is None:
                res_exec = _launch_dedicated_submit(spec, cfg, cli, manifest, tar_path, force_resume=force_resume)
            manifest.update(status="running", launch_output=res_exec.stdout.strip())
            save_manifest(cfg.state_dir, spec.job_id, manifest)
    finally:
        if tmpdir is not None:
            tmpdir.cleanup()

    session = manifest["session"]
    append_ledger(
        cfg.state_dir,
        {
            "event": "resume" if force_resume else "start",
            **({"pool": True} if manifest.get("pool_token") else {}),
            "job": spec.job_id,
            "session": session,
            "attempt": attempt,
            "gpu": gpu,
            "balance": usage.balance_cu,
            "files": len(rel_files),
            "bytes": total_bytes,
        },
    )
    if manifest.get("pool_token"):
        print(f"colab-run {subcommand}: ran on warm pool session {session}", file=err_out, flush=True)
    return manifest


def _remote_job_root(manifest: dict[str, Any]) -> str:
    if token := manifest.get("pool_token"):
        if not re.fullmatch(r"[0-9a-f]{32}", token):
            raise ColabError("invalid pool submission token")
        return f"/content/pool/submit/{token}"
    return "/content"


def _job_template(template: str, manifest: dict[str, Any]) -> str:
    return f"JOB_ROOT = {_remote_job_root(manifest)!r}\n" + template


def watch_job(
    job_id: str,
    cfg: ColabConfig,
    cli: ColabCLI,
    *,
    max_reattach: int = 6,
    deadline: float | None = None,
    auto_resume: bool = True,
    heartbeat_interval_s: int | None = None,
    fetch_every_s: float = 0.0,
    stream: Any = None,
    policy_check: Callable[[ColabCLI, ColabConfig, JobSpec], tuple[UsageInfo, dict[str, Any]]] | None = None,
    file_resolver: Callable[[Path, Sequence[str], ColabConfig], list[str]] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> tuple[bool, int | None]:
    """Stream status & logs until finished; emit periodic heartbeats, reattach on drops, resume on loss."""
    out = stream if stream is not None else sys.stdout
    manifest = load_manifest(cfg.state_dir, job_id)
    if manifest.get("sweep_event") or (manifest.get("pool_released_at") and manifest.get("exit_code") is not None):
        log = job_dir(cfg.state_dir, job_id) / "out" / "run.log"
        if log.is_file():
            with log.open(encoding="utf-8", errors="replace") as fh:
                shutil.copyfileobj(fh, out)
        return manifest.get("exit_code") is not None, manifest.get("exit_code")
    max_restarts = int(manifest.get("max_restarts", cfg.max_restarts)) if auto_resume else 0
    hb_interval = float(
        heartbeat_interval_s
        if heartbeat_interval_s is not None
        else manifest.get("heartbeat_interval_s", cfg.heartbeat_interval_s)
    )
    last_hb_mono = monotonic_fn()
    # Snapshot outputs while the job runs: a reclaimed runtime with no Drive mirror loses everything not yet
    # fetched (11 Dec 2026: a T4 station run was reclaimed at ~40 min and lost all its output).
    last_fetch_mono = last_hb_mono
    last_log_line = ""

    def save_watch_status(status: str, **updates: Any) -> dict[str, Any]:
        with _job_lock(cfg, job_id) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            current = load_manifest(cfg.state_dir, job_id)
            if (current.get("session") == manifest["session"] and current.get("pool_token") == manifest.get("pool_token")
                    and not current.get("pool_released_at") and not current.get("sweep_event")):
                current.update(status=status, updated_at=utc_now_iso(), **updates)
                save_manifest(cfg.state_dir, job_id, current)
            return current

    def _emit_heartbeat(probe: dict[str, Any]) -> None:
        usage_now: UsageInfo | None = None
        try:
            usage_now = cli.usage(timeout=15)
        except Exception:
            usage_now = None
        cu_now = compute_live_cu_spent(manifest, usage_now)
        elapsed_s = elapsed_seconds_from_manifest(manifest)
        alive_val = probe.get("alive")
        gpu_val = probe.get("gpu_util")
        newest_out = probe.get("newest_out")
        newest_ckpt = probe.get("newest_ckpt")
        log_line = str(probe.get("last_log") or last_log_line or "")
        line = format_heartbeat_line(
            job_id,
            elapsed_s=elapsed_s,
            alive=alive_val if isinstance(alive_val, bool) else None,
            gpu_util_pct=float(gpu_val) if isinstance(gpu_val, (int, float)) else None,
            cu_spent=cu_now,
            newest_out=newest_out if isinstance(newest_out, dict) else None,
            newest_ckpt=newest_ckpt if isinstance(newest_ckpt, dict) else None,
            last_log=log_line,
        )
        print(line, file=out, flush=True)
        if not probe:
            # Keep the last successful observation and its timestamp for status and safe stop.
            return
        snap = dict(probe)
        snap.update(
            {
                "job_id": job_id,
                "session": manifest.get("session"),
                "observed_at": utc_now_iso(),
                "observed_epoch": time.time(),
                "elapsed_s": round(elapsed_s, 1),
                "cu_spent": cu_now,
                "last_log": log_line,
            }
        )
        try:
            save_heartbeat(cfg.state_dir, job_id, snap)
        except OSError:
            pass

    while True:
        session = str(manifest["session"])
        poll_s = int(manifest.get("poll_interval_s", cfg.poll_interval_s))
        watch_code = _job_template(REMOTE_WATCH_TEMPLATE, manifest).format(poll_s=max(1, poll_s))
        poll_timeout = max(60.0, float(poll_s) + 30.0)

        session_lost = False
        reattach_failures = 0
        while reattach_failures < max_reattach:
            if deadline is not None:
                current = load_manifest(cfg.state_dir, job_id)
                if current.get("exit_code") is not None:
                    return True, current["exit_code"]
                remaining = deadline - monotonic_fn()
                if remaining <= 0 or current.get("pool_released_at") or current.get("sweep_event"):
                    return False, None
                poll_timeout = min(poll_timeout, remaining)
            saw_poll_alive = False
            poll_probe: dict[str, Any] = {}

            def _on_stdout(chunk: str) -> None:
                nonlocal saw_poll_alive, last_log_line
                for raw_line in chunk.splitlines(keepends=True):
                    stripped = raw_line.strip()
                    if stripped.startswith(HEARTBEAT_PREFIX):
                        payload = stripped[len(HEARTBEAT_PREFIX) :]
                        try:
                            parsed = json.loads(payload)
                            if isinstance(parsed, dict):
                                poll_probe.clear()
                                poll_probe.update(parsed)
                                if parsed.get("last_log"):
                                    last_log_line = str(parsed["last_log"])[:160]
                        except json.JSONDecodeError:
                            pass
                        continue
                    if stripped == WATCH_POLL_ALIVE:
                        saw_poll_alive = True
                        continue
                    out.write(raw_line)
                    out.flush()
                    if stripped and not stripped.startswith("JOB FINISHED "):
                        last_log_line = stripped[:160]

            res = cli.exec_code_stream(
                session,
                watch_code,
                timeout=int(poll_timeout),
                hard_timeout=poll_timeout,
                on_stdout=_on_stdout,
            )
            if res.stderr:
                print(redact_url_queries(res.stderr)[-500:], file=sys.stderr, flush=True)

            if res.timed_out:
                poll_probe.clear()
            if poll_probe:
                snap = dict(poll_probe)
                snap.update(
                    {
                        "job_id": job_id,
                        "session": session,
                        "observed_at": utc_now_iso(),
                        "observed_epoch": time.time(),
                        "elapsed_s": round(elapsed_seconds_from_manifest(manifest), 1),
                    }
                )
                try:
                    save_heartbeat(cfg.state_dir, job_id, snap)
                except OSError:
                    pass

            poll_alive = saw_poll_alive and res.returncode == 0 and not res.timed_out
            if deadline is None:
                m_done = re.search(r"JOB FINISHED exit_code=(\S+)", res.stdout)
            else:
                # Require the final protocol line from a complete watch response.
                output = res.stdout if not res.timed_out and not res.returncode else ""
                m_done = re.search(r"(?m)^JOB FINISHED exit_code=(-?\d+)\s*\Z", output)
            rc = None
            if m_done:
                raw_rc = m_done.group(1)
                rc = int(raw_rc) if raw_rc.lstrip("-").isdigit() else None
            elif deadline is not None and not poll_alive:
                # A dropped stream can advance .watch_offset without delivering
                # the log or exit marker. Keep the lease until status confirms exit.
                rc = _wait_for_exit(job_id, cfg, cli, deadline, sleep_fn, monotonic_fn)
                if rc is None:
                    return False, None
            if m_done or rc is not None:
                current = save_watch_status("finished" if rc == 0 else "failed", exit_code=rc)
                return True, current.get("exit_code")

            if "MISSING_PID" in res.stdout:
                current = save_watch_status("failed")
                return current.get("exit_code") is not None, current.get("exit_code")

            now_m = monotonic_fn()
            if hb_interval > 0 and (now_m - last_hb_mono) >= hb_interval:
                _emit_heartbeat(poll_probe or ({"alive": True} if poll_alive else {}))
                last_hb_mono = now_m

            if poll_alive:
                reattach_failures = 0
            else:
                reattach_failures += 1
                st = cli.status(session, timeout=20)
                combined = (st.stdout + st.stderr).lower()
                if st.returncode != 0 or "not found" in combined or "no active" in combined or "disconnected" in combined:
                    session_lost = True
                    break

            # The files can still be available when the poll's exec times out.
            if fetch_every_s > 0 and (now_m - last_fetch_mono) >= fetch_every_s:
                if not (Path.home() / ".local/state/METERED_LINK").exists():
                    last_fetch_mono = now_m
                    try:
                        if deadline is None:
                            snap = fetch_job(job_id, cfg, cli, pack_timeout_s=SNAPSHOT_PACK_TIMEOUT_S)
                        else:
                            budget = min(SNAPSHOT_PACK_TIMEOUT_S, (deadline - monotonic_fn()) / 2)
                            if budget < 1:
                                continue
                            snap = fetch_job(job_id, cfg, cli, pack_timeout_s=budget, download_timeout_s=budget)
                        print(f"[colab-run] snapshot of outputs saved to {snap}", file=out, flush=True)
                    except (ColabError, OSError, tarfile.TarError) as exc:
                        print(f"[colab-run] snapshot failed (job keeps running): {exc}", file=out, flush=True)
            if poll_alive:
                delay = float(poll_s)
                if deadline is not None:
                    delay = min(delay, deadline - monotonic_fn())
                sleep_fn(max(0.0, delay))

        if not session_lost:
            return False, None

        with _job_lock(cfg, job_id) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            current = load_manifest(cfg.state_dir, job_id)
            if current.get("sweep_event"):
                return current.get("exit_code") is not None, current.get("exit_code")
            if manifest.get("pool_token"):
                from fleet.colab_pool import confirm_submit_lost

                if current.get("pool_token") != manifest["pool_token"]:
                    return False, None
                if current.get("pool_released_at"):
                    if current["status"] != "session_lost":
                        return current.get("exit_code") is not None, current.get("exit_code")
                elif not confirm_submit_lost(cfg, cli, current):
                    return False, None  # A failed watch or status call alone cannot authorize replay.
        # A disconnected attempt must no longer occupy the local admission slot
        # needed by its replacement, including on a one-runtime account.
        save_watch_status("disconnected")
        attempt = int(manifest.get("attempt", 1))
        if attempt > max_restarts:
            print(
                f"colab-run: session {session!r} disconnected and restarts exhausted ({attempt - 1}/{max_restarts})",
                file=sys.stderr,
                flush=True,
            )
            return False, None

        print(
            f"colab-run: session {session!r} disconnected; resuming from Drive checkpoints "
            f"(attempt {attempt + 1}/{max_restarts + 1})",
            file=out,
            flush=True,
        )
        manifest = resume_job(
            job_id,
            cfg,
            cli,
            expected_session=session,
            policy_check=policy_check,
            file_resolver=file_resolver,
        )


def resume_job(
    job_id: str,
    cfg: ColabConfig,
    cli: ColabCLI,
    *,
    expected_session: str | None = None,
    wait_timeout: float = DEFAULT_ADMISSION_TIMEOUT_S,
    policy_check: Callable[[ColabCLI, ColabConfig, JobSpec], tuple[UsageInfo, dict[str, Any]]] | None = None,
    file_resolver: Callable[[Path, Sequence[str], ColabConfig], list[str]] | None = None,
) -> dict[str, Any]:
    """Resume a disconnected job on a fresh runtime using Drive or saved local checkpoints."""
    manifest = load_manifest(cfg.state_dir, job_id)
    if expected_session is not None and manifest["session"] != expected_session:
        raise ColabError(f"job {job_id!r} has already been resumed")
    next_attempt = int(manifest.get("attempt", 1)) + 1
    spec = JobSpec(
        job_id=job_id,
        wait_timeout=wait_timeout,
        command=list(manifest["command"]),
        source_dir=Path(manifest["source_dir"]) if manifest.get("source_dir") else None,
        git_ref=manifest.get("git_ref"),
        repo_dir=Path(manifest["repo_dir"]) if manifest.get("repo_dir") else None,
        allow_paths=list(manifest.get("allow_paths", [])),
        requirements=manifest.get("requirements"),
        pip_packages=list(manifest.get("pip_packages", [])),
        gpu=str(manifest.get("gpu", DEFAULT_GPU)),
        high_mem=bool(manifest.get("high_mem", False)),
        use_drive=bool(manifest.get("use_drive", False)),
        no_drive=bool(manifest.get("no_drive", False)),
        estimated_cu=float(manifest.get("estimated_cu", 0.0)),
        max_restarts=int(manifest.get("max_restarts", cfg.max_restarts)),
        poll_interval_s=int(manifest.get("poll_interval_s", cfg.poll_interval_s)),
        heartbeat_interval_s=int(manifest.get("heartbeat_interval_s", cfg.heartbeat_interval_s)),
    )
    return submit_job(
        spec,
        cfg,
        cli,
        attempt=next_attempt,
        force_resume=True,
        policy_check=policy_check,
        file_resolver=file_resolver,
    )


def parse_sessions_output(raw: str) -> list[dict[str, str]]:
    """Parse ``colab sessions`` lines into structured dicts.

    Matches ``[name] endpoint | Hardware: X | Shape: Y | Variant: Z``.
    Ignores ``[colab] ...`` informational notices.
    """
    sessions: list[dict[str, str]] = []
    for raw_line in raw.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("[colab]"):
            continue
        m = re.match(r"^\[([^\]]+)\]\s+(\S+)\s*\|\s*Hardware:\s*([^|]+)(.*)$", line)
        if not m:
            continue
        name = m.group(1).strip()
        endpoint = m.group(2).strip()
        hw = m.group(3).strip().upper()
        if hw == "NONE":
            hw = "CPU"
        rest = m.group(4) or ""
        shape_m = re.search(r"Shape:\s*([^|]+)", rest)
        var_m = re.search(r"Variant:\s*([^|]+)", rest)
        sessions.append(
            {
                "session": name,
                "endpoint": endpoint,
                "gpu": hw,
                "shape": shape_m.group(1).strip() if shape_m else "",
                "variant": var_m.group(1).strip() if var_m else "",
            }
        )
    return sessions


def parse_probe_output(raw: str) -> dict[str, Any] | None:
    """Extract the JSON probe payload from ``REMOTE_PROBE_TEMPLATE`` or ``REMOTE_WATCH_TEMPLATE`` output."""
    for line in reversed(raw.splitlines()):
        s = line.strip()
        for prefix in (PROBE_PREFIX, HEARTBEAT_PREFIX):
            if s.startswith(prefix):
                try:
                    obj = json.loads(s[len(prefix) :])
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    return obj
    return None


def assess_progress(
    probe: dict[str, Any] | None,
    *,
    window_s: float = PROGRESS_WINDOW_S,
    gpu_util_threshold: float = 10.0,
    now_epoch: float | None = None,
) -> tuple[bool | None, bool, str]:
    """Classify a remote probe as ``(alive, progressing, detail)``.

    A process is progressing when it is alive AND either:
      - log, ``/content/out``, or checkpoint mtime advanced within ``window_s`` (default 15 min), OR
      - GPU utilisation exceeds ``gpu_util_threshold`` (default 10%).
    """
    if not isinstance(probe, dict) or not isinstance(probe.get("alive"), bool):
        return None, False, "unknown"
    if not probe["alive"]:
        rc = probe.get("exit_code")
        return False, False, f"finished(rc={rc})" if rc not in (None, "") else "dead"

    ref_now = probe.get("remote_now_epoch")
    if not isinstance(ref_now, (int, float)):
        ref_now = now_epoch if now_epoch is not None else time.time()
    else:
        ref_now = float(ref_now)

    gpu_util = probe.get("gpu_util")
    gpu_active = isinstance(gpu_util, (int, float)) and float(gpu_util) > gpu_util_threshold

    mtimes: list[float] = []
    if isinstance(probe.get("log_mtime_epoch"), (int, float)):
        mtimes.append(float(probe["log_mtime_epoch"]))
    for key in ("newest_out", "newest_ckpt"):
        sub = probe.get(key)
        if isinstance(sub, dict) and isinstance(sub.get("mtime_epoch"), (int, float)):
            mtimes.append(float(sub["mtime_epoch"]))

    latest_age: float | None = None
    if mtimes:
        latest_age = max(0.0, ref_now - max(mtimes))
    mtime_active = latest_age is not None and latest_age <= window_s

    progressing = bool(gpu_active or mtime_active)
    parts: list[str] = []
    if isinstance(gpu_util, (int, float)):
        parts.append(f"gpu={float(gpu_util):.0f}%")
    if latest_age is not None:
        parts.append(f"out {format_elapsed(latest_age)} ago")
    detail = ", ".join(parts) if parts else ("active" if progressing else "quiet")
    return True, progressing, detail


def _exec_code_bounded(cli: ColabCLI, session: str, code: str, timeout_s: float) -> CmdResult:
    if type(cli).exec_code is ColabCLI.exec_code:
        return cli.exec_code(session, code, timeout=max(1, int(timeout_s)), hard_timeout=timeout_s)
    return cli.exec_code(session, code, timeout=max(1, int(timeout_s)))


def _run_with_deadline(
    fn: Callable[[], Any],
    deadline: float,
) -> tuple[Any, bool, BaseException | None]:
    """Run ``fn`` in a daemon thread and stop waiting once ``deadline`` passes."""
    box: dict[str, Any] = {"done": False, "value": None, "error": None}

    def _target() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # pragma: no cover - defensive
            box["error"] = exc
        finally:
            box["done"] = True

    t = threading.Thread(target=_target, daemon=True)
    t.start()
    rem = max(0.0, deadline - time.monotonic())
    t.join(timeout=rem)
    if not box["done"]:
        return None, True, None
    return box["value"], False, box["error"]


@dataclass
class StatusResult:
    job_id: str
    session: str
    gpu: str
    elapsed_s: float
    remote_output: str
    usage: UsageInfo | None
    cu_spent: float | None
    heartbeat: dict[str, Any] | None
    timed_out: bool
    partial_errors: list[str] = field(default_factory=list)


def status_job(
    job_id: str,
    cfg: ColabConfig,
    cli: ColabCLI,
    *,
    timeout_s: float = DEFAULT_STATUS_TIMEOUT_S,
) -> StatusResult:
    """Fetch remote job status and CU usage under a hard wall-clock deadline."""
    manifest = load_manifest(cfg.state_dir, job_id)
    session = str(manifest["session"])
    gpu = str(manifest.get("gpu", DEFAULT_GPU))
    elapsed_s = elapsed_seconds_from_manifest(manifest)
    heartbeat = load_heartbeat(cfg.state_dir, job_id)
    code = _job_template(REMOTE_STATUS_TEMPLATE, manifest).format(drive_checkpoint_dir=manifest.get("drive_checkpoint_dir"))

    budget = max(0.05, float(timeout_s))
    deadline = time.monotonic() + budget

    exec_box: dict[str, Any] = {"done": False, "res": None, "err": None}
    usage_box: dict[str, Any] = {"done": False, "res": None, "err": None}

    def _do_exec() -> None:
        try:
            rem = max(0.1, deadline - time.monotonic())
            exec_box["res"] = _exec_code_bounded(cli, session, code, rem)
        except Exception as exc:
            exec_box["err"] = str(exc)
        finally:
            exec_box["done"] = True

    def _do_usage() -> None:
        try:
            rem = max(0.1, deadline - time.monotonic())
            usage_box["res"] = cli.usage(timeout=rem)
        except Exception as exc:
            usage_box["err"] = str(exc)
        finally:
            usage_box["done"] = True

    t_exec = threading.Thread(target=_do_exec, daemon=True)
    t_usage = threading.Thread(target=_do_usage, daemon=True)
    t_exec.start()
    t_usage.start()

    for th in (t_exec, t_usage):
        rem = max(0.0, deadline - time.monotonic())
        th.join(timeout=rem)

    timed_out = False
    partial_errors: list[str] = []
    remote_output = ""
    if not exec_box["done"]:
        timed_out = True
        partial_errors.append("remote status probe timed out")
    elif exec_box["err"]:
        partial_errors.append(f"remote status error: {exec_box['err']}")
    elif isinstance(exec_box["res"], CmdResult):
        exec_res: CmdResult = exec_box["res"]
        remote_output = exec_res.stdout or ""
        if exec_res.timed_out:
            timed_out = True
            partial_errors.append("remote status probe timed out")
        elif exec_res.returncode != 0 and exec_res.stderr.strip():
            partial_errors.append(exec_res.stderr.strip())

    usage: UsageInfo | None = None
    if not usage_box["done"]:
        timed_out = True
        partial_errors.append("usage lookup timed out")
    elif usage_box["err"]:
        partial_errors.append(f"usage error: {usage_box['err']}")
    elif isinstance(usage_box["res"], UsageInfo):
        usage = usage_box["res"]

    cu_spent = compute_live_cu_spent(manifest, usage)
    if cu_spent is None and isinstance(heartbeat, dict) and isinstance(heartbeat.get("cu_spent"), (int, float)):
        cu_spent = float(heartbeat["cu_spent"])

    return StatusResult(
        job_id=job_id,
        session=session,
        gpu=gpu,
        elapsed_s=elapsed_s,
        remote_output=remote_output,
        usage=usage,
        cu_spent=cu_spent,
        heartbeat=heartbeat,
        timed_out=timed_out,
        partial_errors=partial_errors,
    )


def _wait_for_exit(
    job_id: str, cfg: ColabConfig, cli: ColabCLI, deadline: float,
    sleep: Callable[[float], None], monotonic: Callable[[], float],
) -> int | None:
    """Recover an interrupted watch without restarting or stopping the job."""
    delay = 2.0
    while True:
        # The pool collector may already have fetched the job and recycled its runtime.
        manifest = load_manifest(cfg.state_dir, job_id)
        if manifest.get("exit_code") is not None:
            return manifest["exit_code"]
        remaining = deadline - monotonic()
        if remaining <= 0 or manifest.get("pool_released_at") or manifest.get("sweep_event"):
            return None
        status = status_job(job_id, cfg, cli, timeout_s=min(DEFAULT_STATUS_TIMEOUT_S, remaining))
        # Only the leading status record is authoritative. The log tail can contain
        # arbitrary text, including output from a different invocation.
        header = status.remote_output.partition("--- run.log tail ---")[0]
        match = re.search(r"(?m)^state=finished exit_code=(-?\d+)\s*$", header)
        if match and not status.timed_out:
            return int(match[1])
        sleep(max(0.0, min(delay, deadline - monotonic())))
        delay = min(30.0, delay * 2)


def format_status_result(res: StatusResult) -> str:
    lines: list[str] = [
        f"job={res.job_id} session={res.session} gpu={res.gpu} elapsed={format_elapsed(res.elapsed_s)}"
    ]
    if res.remote_output.strip():
        lines.append(res.remote_output.strip())
    elif isinstance(res.heartbeat, dict):
        hb = res.heartbeat
        lines.append(
            f"last_heartbeat={hb.get('observed_at', '?')} alive={hb.get('alive')} "
            f"gpu_util={hb.get('gpu_util')} last_log={hb.get('last_log', '')!r}"
        )
    if res.usage is not None:
        cu_part = f" cu_spent={res.cu_spent:.4f}" if isinstance(res.cu_spent, (int, float)) else ""
        lines.append(f"balance={res.usage.balance_cu} CU rate={res.usage.rate_per_hour}/hr{cu_part}")
    elif isinstance(res.cu_spent, (int, float)):
        lines.append(f"cu_spent={res.cu_spent:.4f}")
    if res.timed_out:
        lines.append("status timed out")
    return "\n".join(lines)


def ps_sessions(
    cfg: ColabConfig,
    cli: ColabCLI,
    *,
    timeout_s: float = DEFAULT_PS_TIMEOUT_S,
) -> tuple[list[dict[str, Any]], bool]:
    """List every live Colab session with job, GPU, elapsed, CU spent, and alive/progressing state."""
    budget = max(0.1, float(timeout_s))
    deadline = time.monotonic() + budget
    any_timed_out = False

    manifests = list_jobs(cfg.state_dir)
    by_session: dict[str, dict[str, Any]] = {}
    for mf in manifests:
        sess = str(mf.get("session") or "")
        if sess and sess not in by_session and not mf.get("pool_released_at"):
            by_session[sess] = mf

    # Step 1: fetch active sessions and usage in parallel within the first slice of the deadline.
    discover_deadline = min(deadline, time.monotonic() + max(0.1, budget * 0.4))
    sess_box: dict[str, Any] = {"done": False, "res": None}
    usage_box: dict[str, Any] = {"done": False, "res": None}

    def _get_sessions() -> None:
        try:
            rem = max(0.1, discover_deadline - time.monotonic())
            sess_box["res"] = cli.sessions(timeout=rem)
        except Exception:
            sess_box["res"] = None
        finally:
            sess_box["done"] = True

    def _get_usage() -> None:
        try:
            rem = max(0.1, discover_deadline - time.monotonic())
            usage_box["res"] = cli.usage(timeout=rem)
        except Exception:
            usage_box["res"] = None
        finally:
            usage_box["done"] = True

    t_sess = threading.Thread(target=_get_sessions, daemon=True)
    t_usage = threading.Thread(target=_get_usage, daemon=True)
    t_sess.start()
    t_usage.start()
    for th in (t_sess, t_usage):
        th.join(timeout=max(0.0, discover_deadline - time.monotonic()))

    if not sess_box["done"]:
        any_timed_out = True
    usage: UsageInfo | None = usage_box["res"] if (usage_box["done"] and isinstance(usage_box["res"], UsageInfo)) else None

    targets: list[tuple[str, dict[str, Any] | None, str]] = []
    sess_res = sess_box["res"] if sess_box["done"] else None
    if isinstance(sess_res, CmdResult) and sess_res.returncode == 0 and not sess_res.timed_out:
        parsed = parse_sessions_output(sess_res.stdout)
        seen: set[str] = set()
        for item in parsed:
            sname = item["session"]
            if sname in seen:
                continue
            seen.add(sname)
            mf = by_session.get(sname)
            gpu = str(mf.get("gpu")) if (mf and mf.get("gpu")) else item.get("gpu", "?")
            targets.append((sname, mf, gpu))
    else:
        if isinstance(sess_res, CmdResult) and sess_res.timed_out:
            any_timed_out = True
        for mf in manifests:
            if mf.get("status") == "running" and mf.get("session"):
                sname = str(mf["session"])
                targets.append((sname, mf, str(mf.get("gpu", DEFAULT_GPU))))

    if not targets:
        return [], any_timed_out

    # Step 2: probe every live session in parallel under the remaining deadline.
    probe_results: dict[str, dict[str, Any]] = {}
    threads: list[threading.Thread] = []

    def _probe_one(sname: str, mf: dict[str, Any] | None) -> None:
        slot = {"done": False, "res": None, "err": None}
        probe_results[sname] = slot
        try:
            rem = max(0.1, deadline - time.monotonic())
            code = _job_template(REMOTE_PROBE_TEMPLATE, mf or {}).format(
                drive_checkpoint_dir=mf.get("drive_checkpoint_dir") if mf else None
            )
            slot["res"] = _exec_code_bounded(cli, sname, code, rem)
        except Exception as exc:
            slot["err"] = str(exc)
        finally:
            slot["done"] = True

    for sname, mf, _gpu in targets:
        th = threading.Thread(target=_probe_one, args=(sname, mf), daemon=True)
        threads.append(th)
        th.start()

    for th in threads:
        th.join(timeout=max(0.0, deadline - time.monotonic()))

    rows: list[dict[str, Any]] = []
    for sname, mf, gpu in targets:
        job_name = str(mf.get("job_id")) if mf else sname
        elapsed_s = elapsed_seconds_from_manifest(mf) if mf else 0.0
        cu_spent = compute_live_cu_spent(mf, usage) if mf else None
        hb = load_heartbeat(cfg.state_dir, job_name) if mf else None
        slot = probe_results.get(sname, {"done": False, "res": None, "err": None})

        row_timed_out = False
        probe: dict[str, Any] | None = None
        if not slot["done"]:
            row_timed_out = True
            any_timed_out = True
        elif isinstance(slot["res"], CmdResult):
            pres: CmdResult = slot["res"]
            if pres.timed_out:
                row_timed_out = True
                any_timed_out = True
            else:
                probe = parse_probe_output(pres.stdout)

        if probe is not None:
            alive, progressing, detail = assess_progress(probe)
            if alive is True:
                state = "alive/progressing" if progressing else "alive/quiet"
            elif alive is False:
                state = detail
            else:
                state = "unknown"
        elif row_timed_out:
            alive, progressing = None, False
            state = "timeout"
            detail = f"last hb {hb.get('observed_at')}" if isinstance(hb, dict) and hb.get("observed_at") else "probe timed out"
        else:
            alive, progressing = None, False
            state = "unknown"
            detail = slot.get("err") or "no probe output"

        rows.append(
            {
                "job_id": job_name,
                "session": sname,
                "gpu": gpu,
                "elapsed_s": round(elapsed_s, 1),
                "elapsed": format_elapsed(elapsed_s) if mf else "-",
                "cu_spent": cu_spent,
                "alive": alive,
                "progressing": progressing,
                "state": state,
                "detail": detail,
                "timed_out": row_timed_out,
            }
        )
    return rows, any_timed_out


def format_ps_table(rows: Sequence[dict[str, Any]], *, timed_out: bool = False) -> str:
    if not rows:
        return "no live Colab sessions" + ("\nps timed out" if timed_out else "")
    job_w = max(12, min(36, max(len(str(r.get("job_id", "?"))) for r in rows)))
    header = f"{'JOB':<{job_w}}  {'GPU':<5}  {'ELAPSED':<9}  {'CU_SPENT':<8}  STATE"
    lines = [header]
    for r in rows:
        job_s = str(r.get("job_id", "?"))
        gpu_s = str(r.get("gpu", "?"))
        el_s = str(r.get("elapsed", "-"))
        cu = r.get("cu_spent")
        cu_s = f"{float(cu):.4f}" if isinstance(cu, (int, float)) else "-"
        state_s = str(r.get("state", "unknown"))
        detail_s = str(r.get("detail") or "")
        if detail_s and detail_s != state_s:
            state_col = f"{state_s} ({detail_s})"
        else:
            state_col = state_s
        lines.append(f"{job_s:<{job_w}}  {gpu_s:<5}  {el_s:<9}  {cu_s:<8}  {state_col}")
    if timed_out:
        lines.append("ps timed out")
    return "\n".join(lines)


def fetch_job(
    job_id: str,
    cfg: ColabConfig,
    cli: ColabCLI,
    *,
    pack_timeout_s: float = 600.0,
    download_timeout_s: float = 1800.0,
) -> Path:
    """Download outputs and checkpoints into ``~/.local/state/colab-runs/<job>/``."""
    with _job_lock(cfg, job_id) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _fetch_job_locked(job_id, cfg, cli, pack_timeout_s, download_timeout_s)


class _OutputArchive(gzip.GzipFile):
    """Check the tick budget while tarfile copies each chunk, including inside a large member."""
    def __init__(self, path: Path, deadline: float | None):
        super().__init__(path, "rb")
        self.deadline = deadline

    def read(self, size: int = -1) -> bytes:
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise ColabError("pool tick collection deadline reached while unpacking outputs")
        return super().read(size)


_OUTPUT_TREES = ("out", "checkpoints", "drive_checkpoints")
_OUTPUT_SKIP = (".watch_offset", "child_pid")


def _check_output_destination(path: Path, root: Path) -> None:
    # Only output trees may be written. The manifest alongside them controls the lease.
    resolved = path.resolve()
    if not any(resolved.is_relative_to(root / tree) for tree in _OUTPUT_TREES):
        raise ColabError(f"unsafe output path {str(path)!r}: outside the job outputs")


def _output_path(name: str, root: Path) -> Path | None:
    rel = Path(name)
    if rel.is_absolute() or ".." in rel.parts or not rel.parts or rel.parts[0] not in _OUTPUT_TREES:
        raise ColabError(f"unsafe output path {name!r}")
    if rel.name in _OUTPUT_SKIP:
        return None
    path = root / rel
    _check_output_destination(path, root)
    return path


def _output_member(member: tarfile.TarInfo, destination: str) -> tarfile.TarInfo | None:
    root = Path(destination).resolve()
    path = _output_path(member.name, root)
    if path is None:
        return None
    member = tarfile.data_filter(member, destination)
    if member is None:
        return None
    if member.issym():
        _check_output_destination(path.parent / member.linkname, root)
    elif member.islnk():
        _check_output_destination(root / member.linkname, root)
    return member


def _fetch_output_files(
    cli: ColabCLI, manifest: dict[str, Any], jdir: Path, deadline: float,
) -> bool:
    session = str(manifest["session"])
    remote_root = _remote_job_root(manifest)
    root = jdir.resolve()

    def remaining() -> int:
        seconds = int(deadline - time.monotonic())
        if seconds < 1:
            raise ColabError("output file collection deadline reached")
        return seconds

    def list_entries(remote_dir: str, *, optional: bool = False) -> list[str] | None:
        res = cli.ls(session, remote_dir, timeout=min(60, remaining()))
        if res.returncode or res.timed_out:
            detail = cli_detail(res)
            if optional and not res.timed_out and re.search(
                r"\b(404 client error|404 not found|no such file or directory|directory not found)\b", detail, re.I,
            ):
                return None
            reason = "timed out" if res.timed_out else f"exit {res.returncode}"
            raise ColabError(f"could not list {remote_dir!r} on {session!r}: {detail or reason}")
        return res.stdout.removesuffix("\n").split("\n") if res.stdout else []

    top = list_entries(remote_root) or []
    pending = [
        (f"{remote_root}/{tree}", tree, False)
        for tree in ("out", "checkpoints") if f"{tree}/" in top
    ]
    if remote_root == "/content" and (drive_dir := manifest.get("drive_checkpoint_dir")):
        drive_dir = posixpath.normpath(drive_dir)
        if (posixpath.isabs(drive_dir) and drive_dir != f"{remote_root}/checkpoints"
                and not drive_dir.startswith(f"{remote_root}/out/") and drive_dir != f"{remote_root}/out"):
            local_name = "drive_checkpoints" if "checkpoints/" in top else "checkpoints"
            pending.append((drive_dir, local_name, True))
    pending.reverse()

    has_exit = False
    with tempfile.TemporaryDirectory(prefix=".fetch-", dir=root) as tmp:
        staged_file = Path(tmp) / "download"
        while pending:
            remote_dir, rel_dir, optional = pending.pop()
            entries = list_entries(remote_dir, optional=optional)
            if entries is None:
                continue
            directory = root / rel_dir
            _check_output_destination(directory, root)
            directory.mkdir(parents=True, exist_ok=True)
            for entry in entries:
                name = entry.removesuffix("/")
                if name in ("", ".", "..") or "/" in name or "\x00" in name:
                    raise ColabError(f"unsafe output path {entry!r} in {remote_dir!r}")
                rel = f"{rel_dir}/{name}"
                local_file = _output_path(rel, root)
                if local_file is None:
                    continue
                remote_path = f"{remote_dir}/{name}"
                if entry.endswith("/"):
                    pending.append((remote_path, rel, False))
                    continue
                res = cli.download(session, remote_path, str(staged_file), timeout=remaining())
                if res.returncode or res.timed_out:
                    reason = "timed out" if res.timed_out else f"exit {res.returncode}"
                    raise ColabError(f"download of {remote_path!r} failed: {cli_detail(res) or reason}")
                os.replace(staged_file, local_file)
                if rel == "out/exit_code":
                    has_exit = True
    return has_exit


def _fetch_job_locked(
    job_id: str, cfg: ColabConfig, cli: ColabCLI, pack_timeout_s: float, download_timeout_s: float,
    *, tick_deadline: float | None = None, tick_usage: UsageInfo | None = None,
) -> Path:
    manifest = load_manifest(cfg.state_dir, job_id)
    if manifest.get("sweep_event"):
        if (manifest.get("out_dir") and manifest.get("fetched_at")
                and manifest.get("fetched_exit_code") == manifest.get("exit_code")):
            return Path(manifest["out_dir"])
        raise ColabError(f"runtime for {job_id!r} was stopped before its final outputs could be collected")
    if manifest.get("pool_released_at"):
        if manifest.get("status") == "finished-unfetched":
            raise ColabError(f"job {job_id!r} finished, but its outputs were left uncollected and the runtime was recycled")
        if manifest.get("status") in ("finished", "failed") and manifest.get("fetched_at") and manifest.get("exit_code") is not None:
            return Path(manifest["out_dir"])
        raise ColabError(f"the runtime for job {job_id!r} was recycled (status {manifest['status']})")
    session = str(manifest["session"])
    code = _job_template(REMOTE_PACK_OUT, manifest)
    if tick_deadline is None:
        pack_res = _exec_code_bounded(cli, session, code, pack_timeout_s)
    else:
        # Reserve time for the file fallback within the caller's collection budget.
        pack_timeout_s = min(pack_timeout_s, (tick_deadline - time.monotonic()) / 2)
        pack_res = cli.exec_code(session, code, timeout=pack_timeout_s, hard_timeout=pack_timeout_s)

    jdir = job_dir(cfg.state_dir, job_id)
    jdir.mkdir(parents=True, exist_ok=True)
    if pack_res.returncode or pack_res.timed_out:
        fetch_method = "ls-download"
        deadline = time.monotonic() + download_timeout_s
        if tick_deadline is not None:
            deadline = min(deadline, tick_deadline)
        try:
            has_exit = _fetch_output_files(cli, manifest, jdir, deadline)
        except (ColabError, OSError) as exc:
            reason = f"timed out after {pack_timeout_s:g}s" if pack_res.timed_out else f"exit {pack_res.returncode}"
            detail = cli_detail(pack_res) or reason
            raise ColabError(f"could not pack outputs on {session!r}: {detail}; file fetch failed: {exc}") from exc
    else:
        fetch_method = "tar"
        local_tar = jdir / "out.tar.gz"
        remote_tar = f"{_remote_job_root(manifest)}/out.tar.gz"
        if tick_deadline is not None:
            download_timeout_s = min(download_timeout_s, tick_deadline - time.monotonic())
            if download_timeout_s < 1:
                raise ColabError("pool tick collection deadline reached")
        dl_res = cli.download(session, remote_tar, str(local_tar), timeout=max(1, int(download_timeout_s)))
        if dl_res.returncode != 0:
            raise ColabError(f"download from {session!r} failed: {cli_detail(dl_res)}")

        with _OutputArchive(local_tar, tick_deadline) as archive, tarfile.open(fileobj=archive, mode="r:") as tf:
            tf.extractall(jdir, filter=_output_member)
            has_exit = any(m.name == "out/exit_code" and m.isfile() for m in tf.getmembers())
        try:
            local_tar.unlink()
        except OSError:
            pass

    out_dir = jdir / "out"
    rc_file = out_dir / "exit_code"
    fetched_rc = None
    if has_exit and rc_file.is_file():
        raw_rc = rc_file.read_text(encoding="utf-8", errors="replace").strip()
        if re.fullmatch(r"-?[0-9]{1,10}", raw_rc):
            fetched_rc = int(raw_rc)
    if manifest.get("pool_token") and manifest.get("exit_code") is not None and fetched_rc != manifest["exit_code"]:
        raise ColabError("finished job archive is missing the expected out/exit_code")
    if fetched_rc is not None:
        manifest["exit_code"] = fetched_rc
    manifest["fetched_at"] = utc_now_iso()
    manifest["fetched_exit_code"] = fetched_rc
    manifest["fetch_method"] = fetch_method
    manifest["out_dir"] = str(out_dir)
    save_manifest(cfg.state_dir, job_id, manifest)
    append_ledger(cfg.state_dir, {"event": "fetch", "job": job_id, "session": session, "out_dir": str(out_dir)})
    if manifest.get("pool_token") and manifest.get("exit_code") is not None:
        from fleet.colab_pool import _finish_pool_submit_locked, finish_pool_submit

        if tick_deadline is None:
            finish_pool_submit(cfg, cli, manifest, completed=True)
        else:
            _finish_pool_submit_locked(cfg, cli, manifest, completed=True, usage=tick_usage)
    return out_dir


def stop_job(
    job_id: str,
    cfg: ColabConfig,
    cli: ColabCLI,
    *,
    kill: bool = False,
    check_liveness: bool = True,
    fetch_before_stop: bool = True,
    probe_timeout_s: float = DEFAULT_STOP_PROBE_TIMEOUT_S,
    fetch_timeout_s: float = DEFAULT_STOP_FETCH_TIMEOUT_S,
    warn_stream: Any = None,
) -> dict[str, Any]:
    """Safely stop a Colab runtime: check liveness, fetch outputs/checkpoints, stop, and record CU."""
    err_out = warn_stream if warn_stream is not None else sys.stderr
    manifest = load_manifest(cfg.state_dir, job_id)
    session = str(manifest["session"])

    # 1. Liveness guardrail: refuse to stop a live, progressing job unless --kill is passed.
    if check_liveness and not kill and not manifest.get("pool_released_at"):
        probe_code = _job_template(REMOTE_PROBE_TEMPLATE, manifest).format(
            drive_checkpoint_dir=manifest.get("drive_checkpoint_dir")
        )
        probe_deadline = time.monotonic() + max(0.05, float(probe_timeout_s))
        probe_res, probe_timed_out, _probe_err = _run_with_deadline(
            lambda: _exec_code_bounded(cli, session, probe_code, max(0.1, probe_deadline - time.monotonic())),
            probe_deadline,
        )
        probe: dict[str, Any] | None = None
        if isinstance(probe_res, CmdResult):
            if probe_res.timed_out:
                probe_timed_out = True
            else:
                probe = parse_probe_output(probe_res.stdout)

        if probe is not None:
            alive, progressing, detail = assess_progress(
                probe,
                window_s=PROGRESS_WINDOW_S,
                gpu_util_threshold=10.0,
            )
            if alive is True and progressing:
                raise JobActiveError(
                    f"refusing to stop live progressing job {job_id!r} (session {session!r}): "
                    f"{detail} (activity within {int(PROGRESS_WINDOW_S // 60)}m window or GPU > 10%). "
                    "Pass --kill to force stop (outputs and checkpoints will still be fetched first)."
                )
        elif probe_timed_out:
            hb = load_heartbeat(cfg.state_dir, job_id)
            if isinstance(hb, dict):
                obs_epoch = hb.get("observed_epoch")
                if isinstance(obs_epoch, (int, float)) and (time.time() - float(obs_epoch)) <= PROGRESS_WINDOW_S:
                    hb_alive, hb_prog, hb_detail = assess_progress(
                        hb,
                        window_s=PROGRESS_WINDOW_S,
                        gpu_util_threshold=10.0,
                    )
                    if hb_alive is True and hb_prog:
                        raise JobActiveError(
                            f"refusing to stop job {job_id!r} (session {session!r}): remote probe timed out, "
                            f"but recent local heartbeat ({hb.get('observed_at')}) showed live progressing work "
                            f"({hb_detail}). Pass --kill to force stop."
                        )

    # 2. Always attempt a bounded best-effort fetch of /content/out and checkpoints before stopping.
    fetched_before_stop = False
    fetched_out_dir: str | None = None
    fetch_error: str | None = None
    if fetch_before_stop:
        fetch_budget = max(0.1, float(fetch_timeout_s))
        fetch_deadline = time.monotonic() + fetch_budget
        pack_cap = min(45.0, max(0.1, fetch_budget * 0.4))

        def _do_fetch() -> Path:
            rem_dl = max(0.1, fetch_deadline - time.monotonic())
            return fetch_job(
                job_id,
                cfg,
                cli,
                pack_timeout_s=pack_cap,
                download_timeout_s=rem_dl,
            )

        out_path, fetch_timed_out, fetch_exc = _run_with_deadline(_do_fetch, fetch_deadline)
        if fetch_timed_out:
            fetch_error = f"pre-stop fetch timed out after {fetch_budget:g}s"
            print(f"colab-run stop: warning: {fetch_error}; proceeding to stop {session!r}", file=err_out, flush=True)
        elif fetch_exc is not None:
            fetch_error = str(fetch_exc)
            print(
                f"colab-run stop: warning: pre-stop fetch failed ({fetch_error}); proceeding to stop {session!r}",
                file=err_out,
                flush=True,
            )
        elif isinstance(out_path, Path):
            current = load_manifest(cfg.state_dir, job_id)
            if current.get("pool_token") != manifest.get("pool_token") or current["session"] != session:
                raise ColabError(f"job {job_id!r} has been replaced")
            fetched_before_stop = True
            fetched_out_dir = str(out_path)
            manifest = current

    # 3. Stop runtime and record CU delta.
    from fleet.colab_guard import record_usage  # imported here: colab_guard imports this module

    if manifest.get("pool_token"):
        from fleet.colab_pool import finish_pool_submit

        with _job_lock(cfg, job_id) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            current = load_manifest(cfg.state_dir, job_id)
            if current.get("pool_token") != manifest["pool_token"]:
                raise ColabError(f"job {job_id!r} has been replaced")
            manifest = current
            if (not manifest.get("pool_released_at") and manifest.get("exit_code") is not None
                    and manifest.get("fetched_exit_code") != manifest["exit_code"]):
                manifest["status"] = "finished-unfetched"
            res = finish_pool_submit(cfg, cli, manifest, completed=manifest.get("exit_code") is not None)
        return {
            "job_id": job_id, "session": session, "stop_rc": res.returncode,
            "stdout": res.stdout.strip(), "stderr": res.stderr.strip(),
            "balance_after_cu": manifest.get("balance_end_cu"), "cu_spent": manifest["cu_spent"],
            "fetched_before_stop": fetched_before_stop, "fetched_out_dir": fetched_out_dir,
            "fetch_error": fetch_error,
        }

    before = cli.usage()
    res = cli.stop(session)
    after = cli.usage()
    record_usage(cfg.state_dir, after)

    start_bal = manifest.get("attempt_balance_start_cu")
    end_bal = after.balance_cu if after.balance_cu is not None else before.balance_cu
    delta_cu = 0.0
    if isinstance(start_bal, (int, float)) and isinstance(end_bal, (int, float)):
        delta_cu = round(max(0.0, float(start_bal) - float(end_bal)), 4)

    manifest["balance_end_cu"] = end_bal
    manifest["cu_spent"] = round(float(manifest.get("cu_spent", 0.0)) + delta_cu, 4)
    manifest["stopped_at"] = utc_now_iso()
    if manifest.get("status") == "running":
        manifest["status"] = "stopped"
    save_manifest(cfg.state_dir, job_id, manifest)
    stop_row: dict[str, Any] = {
        "event": "stop",
        "job": job_id,
        "session": session,
        "gpu": manifest.get("gpu", DEFAULT_GPU),
        "balance_before_stop": before.balance_cu,
        "balance_after": after.balance_cu,
        "cu_spent": delta_cu,
        "stop_rc": res.returncode,
        "fetched_before_stop": fetched_before_stop,
        "killed": bool(kill),
    }
    if manifest.get("auto"):
        stop_row["auto"] = True
        stop_row["reason"] = manifest.get("reason", "auto")
        if manifest.get("bytes_uploaded") is not None:
            stop_row["bytes_uploaded"] = manifest["bytes_uploaded"]
        if manifest.get("bytes_downloaded") is not None:
            stop_row["bytes_downloaded"] = manifest["bytes_downloaded"]
    append_ledger(cfg.state_dir, stop_row)
    return {
        "job_id": job_id,
        "session": session,
        "stop_rc": res.returncode,
        "stdout": res.stdout.strip(),
        "stderr": res.stderr.strip(),
        "balance_after_cu": after.balance_cu,
        "cu_spent": manifest["cu_spent"],
        "fetched_before_stop": fetched_before_stop,
        "fetched_out_dir": fetched_out_dir,
        "fetch_error": fetch_error,
    }


def list_jobs(state_dir: Path) -> list[dict[str, Any]]:
    if not state_dir.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    for child in sorted(state_dir.iterdir()):
        mf = child / "manifest.json"
        if mf.is_file():
            try:
                rows.append(json.loads(mf.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                continue
    rows.sort(key=lambda r: str(r.get("created_at", "")), reverse=True)
    return rows


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="colab-run",
        description="Submit, watch, resume, and fetch self-contained jobs on Google Colab.",
    )
    ap.add_argument("--config", type=Path, default=None, help="Path to colab.toml")
    sub = ap.add_subparsers(dest="subcmd", required=True)

    def add_wait_timeout(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--wait-timeout", type=int, metavar="SECONDS",
            help=f"Limit runtime admission to this many seconds (default {DEFAULT_ADMISSION_TIMEOUT_S}). "
                 "For run, an explicit limit also bounds the wait for exit after launch.",
        )

    p_usage = sub.add_parser("usage", help="Print Colab compute-unit balance, burn rate, and budget status")
    p_usage.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_usage.add_argument(
        "--log",
        action="store_true",
        help="Also state where the reading was logged. Every call already appends it to balance.jsonl.",
    )

    p_pace = sub.add_parser("pace", help="Is the credit pool on track to run dry at the refill?")
    p_pace.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_pace.add_argument(
        "--pool-row",
        action="store_true",
        help="Print the Colab row for a token-pool pacer ([pool] pace_hook): left %% of the grant, refill date, verdict",
    )

    p_predict = sub.add_parser(
        "predict",
        help="Predict a job's duration and peak memory from heavy-slot's history (starts nothing)",
    )
    p_predict.add_argument("--json", action="store_true", help="Emit machine-readable JSON")

    for name in ("submit", "start", "run"):
        p = sub.add_parser(
            name,
            help="Submit a job (and watch/fetch/stop when using 'run')",
            description=("Launch an eligible short CPU job on a free warm session, or start a fresh runtime. "
                         "Submit returns after launch. Use the job ID to watch or fetch outputs.")
            if name in ("submit", "start") else None,
        )
        add_wait_timeout(p)
        if name in ("submit", "start"):
            p.add_argument("--no-pool", action="store_true",
                           help="Start a fresh runtime even when a warm CPU pool session can take this job")
        else:
            p.add_argument("--prefer-pool", action="store_true",
                           help="Queue for a warm CPU session. Git refs must provide their own setup.")
            p.add_argument("--pool-fallback", choices=("dedicated",),
                           help="With --prefer-pool, allow a dedicated runtime if none is free")
        p.add_argument("--job", "--session", dest="job_id", default=None, help="Job/session identifier")
        p.add_argument("--dir", dest="source_dir", type=Path, default=None, help="Source directory (default: cwd)")
        p.add_argument("--git-ref", default=None, help="Git ref to export via git archive instead of working dir")
        p.add_argument("--repo", dest="repo_dir", type=Path, default=None, help="Git repository path for --git-ref")
        p.add_argument(
            "--allow",
            action="append",
            default=[],
            help="Relative file or directory to include in upload bundle (repeatable; required)",
        )
        p.add_argument("--allow-file", type=Path, default=None, help="File listing relative allow paths (one per line)")
        p.add_argument("--requirements", default=None, help="Relative path to pip requirements.txt inside bundle")
        p.add_argument("--pip", action="append", default=[], help="Extra pip package to install on Colab (repeatable)")
        p.add_argument(
            "--gpu",
            default=DEFAULT_GPU,
            help="Accelerator type (default: CPU; explicit opt-in required for T4, L4, G4, A100, H100)",
        )
        p.add_argument("--high-mem", action="store_true", help="Request high-RAM runtime shape")
        p.add_argument(
            "--drive",
            action="store_true",
            help=(
                "Mount Google Drive for durable checkpoints via `colab drivemount` "
                f"(enabled automatically when --est-cu >= {DEFAULT_DURABLE_CHECKPOINT_EST_CU:g})"
            ),
        )
        p.add_argument(
            "--no-drive",
            action="store_true",
            help=(
                f"Disable Drive checkpoints even when --est-cu >= {DEFAULT_DURABLE_CHECKPOINT_EST_CU:g} "
                "(not recommended for long jobs)"
            ),
        )
        p.add_argument("--drive-dir", default=None, help="Override Drive subdir under /content/drive (implies --drive)")
        p.add_argument("--max-restarts", type=int, default=None, help="Max auto-resumes on disconnect")
        p.add_argument("--poll", type=int, default=None, help="Watcher poll interval in seconds")
        p.add_argument(
            "--heartbeat",
            type=int,
            default=None,
            help=f"Heartbeat interval in seconds (default: {DEFAULT_HEARTBEAT_INTERVAL_S})",
        )
        p.add_argument("--floor", type=float, default=None, help="Override minimum CU balance floor")
        p.add_argument("--daily-budget", type=float, default=None, help="Override daily CU budget")
        p.add_argument("--est-cu", type=float, default=0.0, help="Estimated CU for pre-flight budget check")
        p.add_argument(
            "--dry-run",
            action="store_true",
            help="Validate allow-list and budget and print what would be uploaded and where it would run",
        )
        p.add_argument("--json", action="store_true", help="Emit JSON output where applicable")

    for name in ("watch", "status", "fetch", "stop", "resume"):
        p = sub.add_parser(name, help=f"{name.capitalize()} an existing Colab job")
        p.add_argument("job_id", help="Job identifier")
        if name == "resume":
            add_wait_timeout(p)
        if name == "watch":
            p.add_argument("--no-auto-resume", action="store_true", help="Do not auto-resume on runtime disconnect")
            p.add_argument(
                "--heartbeat",
                type=int,
                default=None,
                help=f"Heartbeat interval in seconds (default: {DEFAULT_HEARTBEAT_INTERVAL_S})",
            )
            p.add_argument(
                "--fetch-every",
                type=float,
                default=600.0,
                help="Fetch a snapshot of /content/out every N seconds while the job runs, so a reclaimed "
                "runtime loses at most N seconds of output (default 600; 0 turns it off)",
            )
        if name == "status":
            p.add_argument(
                "--timeout",
                type=float,
                default=DEFAULT_STATUS_TIMEOUT_S,
                help=f"Hard deadline in seconds (default: {int(DEFAULT_STATUS_TIMEOUT_S)})",
            )
            p.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
        if name == "stop":
            p.add_argument(
                "--kill",
                action="store_true",
                help="Force stop even if the remote process is alive and progressing",
            )
            p.add_argument(
                "--fetch-timeout",
                type=float,
                default=DEFAULT_STOP_FETCH_TIMEOUT_S,
                help=f"Best-effort fetch timeout in seconds before stopping (default: {int(DEFAULT_STOP_FETCH_TIMEOUT_S)})",
            )

    p_ps = sub.add_parser("ps", help="List every live Colab session with elapsed, CU spent, and liveness")
    p_ps.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_PS_TIMEOUT_S,
        help=f"Hard deadline in seconds (default: {int(DEFAULT_PS_TIMEOUT_S)})",
    )
    p_ps.add_argument("--json", action="store_true", help="Emit machine-readable JSON")

    p_elig = sub.add_parser(
        "eligible",
        help="Check whether a command is eligible for automatic Colab routing (exit 0=yes, 1=no)",
    )
    p_elig.add_argument("--dir", dest="source_dir", type=Path, default=None, help="Working directory (default: cwd)")
    p_elig.add_argument("--now", action="store_true", help="Simulate heavy-slot --now flag")
    p_elig.add_argument("--json", action="store_true", help="Emit JSON output")

    p_pool = sub.add_parser(
        "pool",
        help="Warm Colab sessions: up, status, report, down, or tick (bring the pool up around demand)",
    )
    p_pool.add_argument("action", choices=("up", "status", "report", "down", "tick"))
    add_wait_timeout(p_pool)
    p_pool.add_argument("--days", type=int, default=7, help="report: UTC days including today (default 7)")
    p_pool.add_argument(
        "--size",
        type=int,
        default=None,
        help="Sessions to keep up (default: the cap, at most 2)",
    )
    p_pool.add_argument("--json", action="store_true", help="Emit JSON output")
    p_pool.add_argument(
        "--no-check",
        action="store_true",
        help="status: report the pool's own record without asking Colab which sessions are alive",
    )

    p_auto = sub.add_parser(
        "auto",
        help="Automatically bundle worktree, bootstrap toolchain, run on Colab, stream logs, and sync outputs back",
    )
    p_auto.add_argument("--job", "--session", dest="job_id", default=None, help="Job/session identifier")
    add_wait_timeout(p_auto)
    p_auto.add_argument("--dir", dest="source_dir", type=Path, default=None, help="Working directory (default: cwd)")
    p_auto.add_argument(
        "--gpu",
        default=DEFAULT_GPU,
        help="Accelerator type (default: CPU; explicit opt-in required for T4, L4, G4, A100, H100)",
    )
    p_auto.add_argument("--high-mem", action="store_true", help="Request high-RAM runtime shape")
    p_auto.add_argument(
        "--pull",
        action="append",
        default=[],
        help="Relative path to pull back even if ignored or in a build-output directory (repeatable)",
    )
    p_auto.add_argument("--poll", type=int, default=None, help="Log poll interval in seconds")
    p_auto.add_argument("--floor", type=float, default=None, help="Override minimum CU balance floor")
    p_auto.add_argument("--daily-budget", type=float, default=None, help="Override daily CU budget")
    p_auto.add_argument("--est-cu", type=float, default=0.0, help="Estimated CU for pre-flight budget check")
    p_auto.add_argument("--reason", default="auto", help="Routing reason recorded in the ledger")
    p_auto.add_argument("--dry-run", action="store_true", help="Preview bundle and bootstrap without launching")
    p_auto.add_argument("--json", action="store_true", help="Emit JSON summary where applicable")

    p_list = sub.add_parser("list", help="List tracked Colab jobs in ~/.local/state/colab-runs")
    p_list.add_argument("--json", action="store_true")
    return ap


def _spec_from_args(args: argparse.Namespace, command: list[str], cfg: ColabConfig) -> JobSpec:
    if not command:
        raise ColabError("a command to run is required after '--'")
    allow = list(args.allow or [])
    if args.allow_file:
        allow.extend(read_allow_file(args.allow_file))
    src_dir = args.source_dir
    if src_dir is None and not args.git_ref:
        src_dir = Path.cwd()
    base = src_dir.resolve() if src_dir else (args.repo_dir.resolve() if args.repo_dir else None)
    prefix = base.name if base is not None else ""
    if not any(ch.isalnum() for ch in prefix):
        prefix = "colab"
    job_id = sanitize_job_id(args.job_id) if args.job_id else generate_job_id(prefix)
    no_pool = getattr(args, "no_pool", False)
    prefer_pool = getattr(args, "prefer_pool", False)
    wants_restarts = args.max_restarts is not None and args.max_restarts > 0
    no_pool_reason = "--max-restarts requested" if wants_restarts and not no_pool else "--no-pool"
    return JobSpec(
        job_id=job_id,
        command=command,
        source_dir=src_dir,
        git_ref=args.git_ref,
        repo_dir=args.repo_dir,
        allow_paths=allow,
        requirements=args.requirements,
        pip_packages=list(args.pip or []),
        gpu=(args.gpu or DEFAULT_GPU).upper(),
        high_mem=bool(args.high_mem),
        use_drive=(bool(args.drive) or bool(args.drive_dir)) and not bool(args.no_drive),
        no_drive=bool(args.no_drive),
        drive_subdir=args.drive_dir,
        max_restarts=cfg.max_restarts if args.max_restarts is None else args.max_restarts,
        poll_interval_s=cfg.poll_interval_s if args.poll is None else args.poll,
        heartbeat_interval_s=cfg.heartbeat_interval_s if args.heartbeat is None else args.heartbeat,
        floor_cu=args.floor,
        daily_budget_cu=args.daily_budget,
        no_pool=(args.subcmd == "run" and not prefer_pool) or no_pool or wants_restarts,
        no_pool_reason=None if args.subcmd == "run" and not prefer_pool else no_pool_reason,
        prefer_pool=prefer_pool,
        pool_fallback=getattr(args, "pool_fallback", None),
        wait_timeout=args.wait_timeout or DEFAULT_ADMISSION_TIMEOUT_S,
        estimated_cu=float(args.est_cu or 0.0),
    )


def main(argv: Sequence[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    cmd_tail: list[str] = []
    if "--" in raw_argv:
        idx = raw_argv.index("--")
        raw_argv, cmd_tail = raw_argv[:idx], raw_argv[idx + 1 :]

    ap = build_parser()
    args = ap.parse_args(raw_argv)
    if getattr(args, "wait_timeout", None) is not None and args.wait_timeout <= 0:
        ap.error("--wait-timeout must be positive")
    if getattr(args, "pool_fallback", None) and not args.prefer_pool:
        ap.error("--pool-fallback requires --prefer-pool")
    cfg = ColabConfig.load(args.config)
    if args.subcmd == "pool" and args.action == "report":
        from fleet.colab_pool import format_pool_report, pool_report

        if not 1 <= args.days <= dt.date.today().toordinal():
            ap.error("--days must be a positive number of calendar days")
        payload = pool_report(cfg, days=args.days)
        print(json.dumps(payload, indent=2) if args.json else format_pool_report(payload))
        return 0
    cli = ColabCLI(cfg.resolved_colab_bin(), auth=cfg.auth)
    # Imported here: fleet.colab_guard imports this module.
    from fleet.colab_guard import UploadGuardError

    try:
        if args.subcmd == "usage":
            from fleet.colab_guard import check_budget_and_floor, daily_cu_spent, record_usage
            from fleet.colab_pace import BALANCE_LOG, compute_pace

            u = record_usage(cfg.state_dir, cli.usage())
            spent_today = daily_cu_spent(load_ledger(cfg.state_dir))
            pace = compute_pace(cfg)
            budget_check = check_budget_and_floor(
                u.balance_cu,
                spent_today,
                floor_cu=pace.floor_cu,
                daily_budget_cu=cfg.daily_budget_cu,
            )
            balance_log = cfg.state_dir / BALANCE_LOG
            if args.json:
                print(
                    json.dumps(
                        {
                            "balance_cu": u.balance_cu,
                            "rate_per_hour": u.rate_per_hour,
                            "active_assignments": u.active_assignments,
                            "floor_cu": pace.floor_cu,
                            "daily_budget_cu": cfg.daily_budget_cu,
                            "spent_today_cu": spent_today,
                            "remaining_today_cu": budget_check.remaining_today_cu,
                            "eligible": budget_check.ok,
                            "reason": budget_check.reason,
                            "pace": pace.as_dict(),
                            "balance_log": str(balance_log) if u.balance_cu is not None else None,
                        },
                        indent=2,
                    )
                )
            else:
                print(u.raw_output.strip())
                print(
                    f"Daily budget (UTC): {spent_today:.2f} / {cfg.daily_budget_cu:.2f} CU "
                    f"(remaining {budget_check.remaining_today_cu:.2f} CU; floor {pace.floor_cu:.2f} CU)"
                )
                print(f"Pace: {pace.state}; see `colab-run pace`")
                if args.log:
                    print(f"Logged to {balance_log}" if u.balance_cu is not None else "Not logged: no balance was read")
            return 0 if u.balance_cu is not None else 1

        if args.subcmd == "pool":
            from fleet.colab_pool import format_pool_status, format_pool_tick, pool_down, pool_status, pool_tick, pool_up

            if args.action == "tick":
                from fleet.colab_routing import resolve_decision_log_path
                from fleet.job_size import jobs_log_path

                payload = pool_tick(
                    cfg,
                    cli,
                    routing_log=resolve_decision_log_path(getattr(args, "config", None)),
                    heavy_slot_dir=jobs_log_path().parent,
                    probe_heavy=True,
                )
                if args.json:
                    print(json.dumps(payload, indent=2))
                else:
                    print(format_pool_tick(payload))
                return 0
            if args.action == "up":
                payload = pool_up(cfg, cli, args.size, wait_timeout=args.wait_timeout or DEFAULT_ADMISSION_TIMEOUT_S)
            elif args.action == "down":
                payload = pool_down(cfg, cli)
            else:
                payload = pool_status(cfg, None if args.no_check else cli)
            if args.json:
                print(json.dumps(payload, indent=2))
            else:
                print(format_pool_status(payload))
            return 2 if int(payload.get("cap") or 0) == 0 and args.action == "up" else 0

        if args.subcmd == "pace":
            from fleet.colab_pace import PUSH_GPU_HINT_AFTER_H, compute_pace, format_pace, gpu_shortfall
            from fleet.colab_pool import pace_pool_summary

            pace = compute_pace(cfg)
            ledger = load_ledger(cfg.state_dir)
            if args.pool_row:
                # The row for a token-pool pacer that runs outside this repository: what is
                # left of the plan's monthly grant, as a percentage, and when it refills.
                left = (
                    round(100.0 * (pace.balance_cu - pace.end_floor_cu) / (cfg.grant_cu - pace.end_floor_cu), 1)
                    if cfg.grant_cu is not None and pace.balance_cu is not None and cfg.grant_cu > pace.end_floor_cu
                    else None
                )
                print(
                    json.dumps(
                        {
                            "colab": {
                                "left_pct": left,
                                "balance_cu": pace.balance_cu,
                                "grant_cu": cfg.grant_cu,
                                "end_floor_cu": pace.end_floor_cu,
                                "reset": pace.refill_at,
                                "verdict": pace.state,
                                "hook": cfg.pool_pace_hook or None,
                            }
                        },
                        indent=2,
                    )
                )
                return 0 if left is not None else 2
            gpu_hours = (
                gpu_shortfall(ledger, pace.shortfall_cu, cfg.cu_per_hour_gpu)
                if pace.state == "PUSH" and pace.shortfall_cu is not None
                else []
            )
            payload = pace.as_dict()
            payload["gpu_hours"] = gpu_hours
            payload["gpu_hint"] = bool(
                pace.state == "PUSH" and pace.push_hours is not None and pace.push_hours >= PUSH_GPU_HINT_AFTER_H
            )
            pool = pace_pool_summary(cfg)
            payload["pool"] = pool
            if args.json:
                print(json.dumps(payload, indent=2))
            else:
                text = format_pace(pace, gpu_hours)
                if pool["up"] or pool["desired"] or pool["hours"] > 0 or pool["cu"] > 0:
                    rate = f"{pool['cu_per_hour']:.3g} CU per pool-hour" if pool["cu_per_hour"] is not None else "no pool-hours recorded"
                    text += (
                        f"\nPool: {len(pool['up'])} up, {len(pool['free'])} free, {pool['desired']} wanted; "
                        f"{pool['cu']:.2f} CU over {pool['hours']:.1f} pool-hours ({rate})"
                    )
                if cfg.pool_pace_hook:
                    text += f"\nToken-pool pacer: {cfg.pool_pace_hook} (its Colab row: colab-run pace --pool-row)"
                print(text)
            return 0

        if args.subcmd == "predict":
            from fleet.job_size import predict_size

            pred = predict_size(cmd_tail)
            if args.json:
                print(json.dumps(asdict(pred), indent=2))
            elif not cmd_tail:
                print("usage: colab-run predict -- <command...>")
                return 2
            else:
                what = (
                    f"{pred.predicted_min:g} min" if pred.predicted_min is not None else "duration unknown"
                ) + (f", {pred.predicted_rss_mb:g} MB peak" if pred.predicted_rss_mb is not None else ", memory unknown")
                print(f"signature: {pred.signature}\npredicted:  {what} ({pred.source}, {pred.samples} past run(s))")
            return 0

        if args.subcmd == "list":
            rows = list_jobs(cfg.state_dir)
            if args.json:
                print(json.dumps(rows, indent=2))
            else:
                for r in rows:
                    print(
                        f"{r.get('job_id', '?'):<32} {r.get('status', '?'):<12} "
                        f"{r.get('gpu', '?'):<5} cu={r.get('cu_spent', 0.0):.3f} "
                        f"rc={r.get('exit_code')}"
                    )
            return 0

        if args.subcmd in ("submit", "start"):
            spec = _spec_from_args(args, cmd_tail, cfg)
            if args.dry_run:
                plan = dry_run_plan(spec, cfg, cli, probe_usage=False)
                print(json.dumps(plan, indent=2) if args.json else format_dry_run_plan(plan))
                return 0 if (plan["budget"]["ok"] or plan["budget"]["balance_cu"] is None) else 2
            manifest = submit_job(spec, cfg, cli)
            if args.json:
                print(json.dumps(manifest, indent=2))
            else:
                print(f"job={manifest['job_id']} session={manifest['session']} gpu={manifest['gpu']}")
                if manifest.get("drive_auto_enabled"):
                    print(
                        f"colab-run: auto-enabled Drive checkpoints at {manifest['drive_checkpoint_dir']} "
                        f"(--est-cu={manifest['estimated_cu']:g} >= {DEFAULT_DURABLE_CHECKPOINT_EST_CU:g}; "
                        "pass --no-drive to disable)"
                    )
                if manifest.get("durable_checkpoint_warning"):
                    print(manifest["durable_checkpoint_warning"])
                if manifest.get("launch_output"):
                    print(manifest["launch_output"])
                if not manifest.get("use_drive"):
                    print(
                        f"colab-run: no Drive mirror; a reclaimed runtime loses unfetched output. Keep "
                        f"`colab-run watch {manifest['job_id']}` running in the background (it fetches every 600 s)."
                    )
            return 0

        if args.subcmd == "run":
            spec = _spec_from_args(args, cmd_tail, cfg)
            if args.dry_run:
                plan = dry_run_plan(spec, cfg, cli, probe_usage=False)
                print(json.dumps(plan, indent=2) if args.json else format_dry_run_plan(plan))
                return 0 if (plan["budget"]["ok"] or plan["budget"]["balance_cu"] is None) else 2
            manifest = submit_job(spec, cfg, cli)
            print(f"job={manifest['job_id']} session={manifest['session']} gpu={manifest['gpu']}", flush=True)
            if manifest.get("drive_auto_enabled"):
                print(
                    f"colab-run: auto-enabled Drive checkpoints at {manifest['drive_checkpoint_dir']} "
                    f"(--est-cu={manifest['estimated_cu']:g} >= {DEFAULT_DURABLE_CHECKPOINT_EST_CU:g}; "
                    "pass --no-drive to disable)",
                    flush=True,
                )
            if manifest.get("durable_checkpoint_warning"):
                print(manifest["durable_checkpoint_warning"], flush=True)
            finished = False
            rc: int | None = None
            out_dir: Path | None = None
            stop_info: dict[str, Any] | None = None
            deadline = time.monotonic() + args.wait_timeout if args.wait_timeout else None
            try:
                finished, rc = watch_job(
                    spec.job_id, cfg, cli, fetch_every_s=0.0 if manifest.get("use_drive") else 600.0,
                    deadline=deadline,
                )
                if finished:
                    out_dir = fetch_job(spec.job_id, cfg, cli)
                elif deadline is not None:
                    print(f"colab-run: no confirmed exit for {spec.job_id} within {args.wait_timeout}s, "
                          "leaving the session alone", file=sys.stderr, flush=True)
            finally:
                try:
                    if finished or deadline is None:
                        stop_info = stop_job(
                            spec.job_id,
                            cfg,
                            cli,
                            check_liveness=not finished,
                            fetch_before_stop=not finished,
                        )
                except JobActiveError as exc:
                    print(
                        f"colab-run: leaving live session running ({exc})",
                        file=sys.stderr,
                        flush=True,
                    )
            cu_total = stop_info["cu_spent"] if stop_info is not None else float(manifest.get("cu_spent", 0.0))
            bal_after = stop_info["balance_after_cu"] if stop_info is not None else None
            append_ledger(
                cfg.state_dir,
                {
                    "event": "run_end",
                    "job": spec.job_id,
                    "finished": finished,
                    "exit_code": rc,
                    "cu_spent": cu_total,
                },
            )
            if args.json:
                print(
                    json.dumps(
                        {
                            "job_id": spec.job_id,
                            "finished": finished,
                            "exit_code": rc,
                            "out_dir": str(out_dir) if out_dir else None,
                            "cu_spent": cu_total,
                            "balance_after_cu": bal_after,
                        },
                        indent=2,
                    )
                )
            else:
                print(
                    f"done job={spec.job_id} finished={finished} exit_code={rc} "
                    f"cu_spent={cu_total:.4f} out={out_dir}"
                )
            return 0 if (finished and rc == 0) else (rc if isinstance(rc, int) and rc > 0 else 1)

        if args.subcmd == "watch":
            finished, rc = watch_job(
                args.job_id,
                cfg,
                cli,
                auto_resume=not args.no_auto_resume,
                heartbeat_interval_s=args.heartbeat,
                fetch_every_s=float(args.fetch_every),
            )
            return 0 if (finished and rc == 0) else 1

        if args.subcmd == "status":
            st = status_job(args.job_id, cfg, cli, timeout_s=args.timeout)
            if args.json:
                payload = asdict(st)
                print(json.dumps(payload, indent=2))
            else:
                print(format_status_result(st))
            return 124 if st.timed_out else 0

        if args.subcmd == "ps":
            rows, timed_out = ps_sessions(cfg, cli, timeout_s=args.timeout)
            if args.json:
                print(json.dumps({"sessions": rows, "timed_out": timed_out}, indent=2))
            else:
                print(format_ps_table(rows, timed_out=timed_out))
            return 124 if timed_out else 0

        if args.subcmd == "fetch":
            dest = fetch_job(args.job_id, cfg, cli)
            print(f"outputs in {dest}")
            return 0

        if args.subcmd == "stop":
            info = stop_job(
                args.job_id,
                cfg,
                cli,
                kill=bool(args.kill),
                fetch_timeout_s=args.fetch_timeout,
            )
            print(
                f"stopped job={info['job_id']} session={info['session']} "
                f"cu_spent={info['cu_spent']:.4f} balance={info['balance_after_cu']} "
                f"fetched={info['fetched_before_stop']}"
            )
            return 0 if info["stop_rc"] == 0 else info["stop_rc"]

        if args.subcmd == "eligible":
            from fleet.colab_eligible import classify

            cwd = (args.source_dir or Path.cwd()).resolve()
            elig = classify(cmd_tail, cwd, os.environ, config=cfg, now_flag=bool(args.now))
            if args.json:
                print(
                    json.dumps(
                        {
                            "eligible": elig.eligible,
                            "reason": elig.reason,
                            "toolchain": sorted(elig.toolchain),
                        },
                        indent=2,
                    )
                )
            else:
                if elig.eligible:
                    tc = ", ".join(sorted(elig.toolchain))
                    print(f"eligible: {elig.reason}" + (f" [toolchain: {tc}]" if tc else ""))
                else:
                    print(f"ineligible: {elig.reason}")
            return 0 if elig.eligible else 1

        if args.subcmd == "auto":
            from fleet.colab_auto import dry_run_auto_plan, run_auto_job

            cwd = (args.source_dir or Path.cwd()).resolve()
            if args.dry_run:
                plan = dry_run_auto_plan(
                    cmd_tail,
                    cwd,
                    cfg,
                    gpu=args.gpu,
                    high_mem=True if args.high_mem else None,
                    pull_paths=list(args.pull or []),
                )
                if args.json:
                    print(json.dumps(plan, indent=2))
                else:
                    print(f"dry-run auto: {plan['where']}")
                    print(f"  eligible:  {plan['eligible']} ({plan['eligibility_reason']})")
                    print(f"  root:      {plan['root']} (sub={plan['sub_rel'] or '.'})")
                    print(f"  command:   {' '.join(plan['remote_command'])}")
                    print(f"  bootstrap: {', '.join(plan['bootstrap_steps']) or 'none'}")
                    print(
                        f"  bundle:    {plan['file_count']} file(s), "
                        f"{plan['tar_bytes']} bytes tar ({plan['excluded_count']} excluded)"
                    )
                return 0

            res = run_auto_job(
                cmd_tail,
                cwd,
                cfg,
                cli,
                gpu=args.gpu,
                high_mem=True if args.high_mem else None,
                pull_paths=list(args.pull or []),
                job_id=args.job_id,
                wait_timeout=args.wait_timeout or DEFAULT_ADMISSION_TIMEOUT_S,
                poll_interval_s=(
                    DEFAULT_AUTO_POLL_INTERVAL_S if args.poll is None else int(args.poll)
                ),
                floor_cu=args.floor,
                daily_budget_cu=args.daily_budget,
                estimated_cu=float(args.est_cu or 0.0),
                reason=str(args.reason or "auto"),
            )
            if args.json:
                print(json.dumps(asdict(res), indent=2))
            else:
                print(
                    f"colab-run auto: job={res.job_id} exit={res.exit_code} "
                    f"up={res.bytes_uploaded}B down={res.bytes_downloaded}B "
                    f"returned={len(res.returned_files)} conflicts={len(res.conflicts)} "
                    f"cu={res.cu_spent:.4f}",
                    file=sys.stderr,
                )
            return res.exit_code

        if args.subcmd == "resume":
            manifest = resume_job(args.job_id, cfg, cli, wait_timeout=args.wait_timeout or DEFAULT_ADMISSION_TIMEOUT_S)
            print(f"resumed job={manifest['job_id']} session={manifest['session']} attempt={manifest['attempt']}")
            return 0
    except ColabUnavailableError as exc:
        print(f"colab-run: {exc}", file=sys.stderr)
        return EX_COLAB_UNAVAILABLE
    except UploadGuardError as exc:
        # For `auto`, an upload guard refuses before any session exists: the job is not for
        # Colab, so exit 76 and heavy-slot runs it locally instead of failing it. Any other
        # subcommand keeps exit 2.
        print(f"colab-run: {exc}", file=sys.stderr)
        return EX_COLAB_UNAVAILABLE if args.subcmd == "auto" else 2
    except ColabError as exc:
        print(f"colab-run: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
