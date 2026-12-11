"""Guardrails for the Fleet Colab compute lane.

Enforces four non-negotiable safety boundaries:
  1. Per-day compute-unit budget (UTC day, configurable, default 100 CU/day).
  2. Balance floor refusal (configurable, default 600 CU reserve).
  3. CPU by default: no GPU is ever requested unless explicitly asked for and
     permitted by config.
  4. Strict upload allow-list + private-data & credential refusal: every job
     must name explicit relative paths to upload; private roots, health data,
     learner data, credentials, `.env` files, symlink escapes, and secret
     material inside file contents are unconditionally refused.
"""
from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
import fnmatch
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Sequence

from fleet.colab import (
    ColabCLI,
    ColabConfig,
    ColabError,
    DEFAULT_GPU,
    DEFAULT_STATE_DIR,
    UsageInfo,
    VALID_GPUS,
    load_ledger,
    utc_today,
)


class GuardrailError(ColabError):
    """Raised when a budget, floor, GPU, or upload guardrail refuses an action."""


class BudgetGuardError(GuardrailError):
    """Raised when daily CU budget or balance floor refuses a Colab launch."""


class GpuGuardError(GuardrailError):
    """Raised when an invalid or disallowed GPU type is requested."""


class UploadGuardError(GuardrailError):
    """Raised when an upload bundle violates allow-list or private-data rules."""


@dataclass(frozen=True)
class BudgetCheckResult:
    ok: bool
    reason: str
    balance_cu: float | None
    floor_cu: float
    spent_today_cu: float
    daily_budget_cu: float
    remaining_today_cu: float
    day_utc: str


def daily_cu_spent(ledger_rows: Sequence[dict[str, Any]], day_utc: str | None = None) -> float:
    """Sum positive ``cu_spent`` recorded on ``day_utc`` (YYYY-MM-DD, UTC)."""
    target_day = day_utc or utc_today()
    total = 0.0
    for row in ledger_rows:
        at = str(row.get("at") or "")
        if not at.startswith(target_day):
            continue
        # Count "stop" events (authoritative per-session CU delta) and avoid
        # double-counting "run_end" summaries that echo the same total.
        if row.get("event") == "run_end":
            continue
        val = row.get("cu_spent")
        if isinstance(val, (int, float)) and val > 0:
            total += float(val)
    return round(total, 4)


def check_budget_and_floor(
    balance_cu: float | None,
    spent_today_cu: float,
    *,
    floor_cu: float,
    daily_budget_cu: float,
    estimated_cu: float = 0.0,
    day_utc: str | None = None,
) -> BudgetCheckResult:
    """Pure guardrail check for balance floor and UTC daily CU budget."""
    day = day_utc or utc_today()
    spent = max(0.0, float(spent_today_cu))
    budget = float(daily_budget_cu)
    floor = float(floor_cu)
    est = max(0.0, float(estimated_cu))
    remaining = round(max(0.0, budget - spent), 4)

    if balance_cu is None:
        return BudgetCheckResult(
            ok=False,
            reason="cannot read Colab compute-unit balance; refusing to launch",
            balance_cu=None,
            floor_cu=floor,
            spent_today_cu=spent,
            daily_budget_cu=budget,
            remaining_today_cu=remaining,
            day_utc=day,
        )

    bal = float(balance_cu)
    if bal < floor:
        return BudgetCheckResult(
            ok=False,
            reason=f"Colab balance {bal:.2f} CU is under the floor {floor:.2f} CU; refusing to launch",
            balance_cu=bal,
            floor_cu=floor,
            spent_today_cu=spent,
            daily_budget_cu=budget,
            remaining_today_cu=remaining,
            day_utc=day,
        )

    if budget <= 0:
        return BudgetCheckResult(
            ok=False,
            reason=f"Colab daily CU budget is disabled ({budget:.2f} CU/day)",
            balance_cu=bal,
            floor_cu=floor,
            spent_today_cu=spent,
            daily_budget_cu=budget,
            remaining_today_cu=0.0,
            day_utc=day,
        )

    if spent >= budget:
        return BudgetCheckResult(
            ok=False,
            reason=f"Colab daily budget exhausted ({spent:.2f}/{budget:.2f} CU spent on {day} UTC)",
            balance_cu=bal,
            floor_cu=floor,
            spent_today_cu=spent,
            daily_budget_cu=budget,
            remaining_today_cu=0.0,
            day_utc=day,
        )

    if est > 0 and (spent + est) > budget:
        return BudgetCheckResult(
            ok=False,
            reason=(
                f"estimated cost {est:.2f} CU exceeds remaining daily budget "
                f"({remaining:.2f} CU left of {budget:.2f} CU/day on {day} UTC)"
            ),
            balance_cu=bal,
            floor_cu=floor,
            spent_today_cu=spent,
            daily_budget_cu=budget,
            remaining_today_cu=remaining,
            day_utc=day,
        )

    return BudgetCheckResult(
        ok=True,
        reason=(
            f"ok (balance {bal:.2f} CU >= {floor:.2f} floor; "
            f"today {spent:.2f}/{budget:.2f} CU UTC)"
        ),
        balance_cu=bal,
        floor_cu=floor,
        spent_today_cu=spent,
        daily_budget_cu=budget,
        remaining_today_cu=remaining,
        day_utc=day,
    )


def validate_gpu_request(
    requested_gpu: str | None,
    *,
    allowed_gpus: Sequence[str] = VALID_GPUS,
) -> str:
    """Return normalized accelerator; default is strictly CPU unless GPU is explicitly requested."""
    if requested_gpu is None or not str(requested_gpu).strip():
        return DEFAULT_GPU
    norm = str(requested_gpu).strip().upper()
    if norm == "CPU":
        return "CPU"
    allowed = tuple(str(g).upper() for g in allowed_gpus)
    if norm not in allowed:
        raise GpuGuardError(
            f"GPU type {norm!r} is not allowed (default is CPU; permitted explicit GPUs: {', '.join(allowed) or 'none'})"
        )
    return norm


# --- Usage cache helpers for fast offload-target checks ---

USAGE_CACHE_TTL_S = 900
# After a live usage probe fails, the next one waits this long, so a Mac without the `colab` CLI
# does not pay for a failed process on every eligible job.
USAGE_RETRY_S = 900
_SESSION_LIMIT = re.compile(r"session limit reached \((\d+)/(\d+)")


def session_slots_full(reason: str | None) -> bool:
    """True when an availability ``reason`` says every Colab session slot is taken."""
    return bool(reason) and _SESSION_LIMIT.search(reason) is not None


def write_usage_cache(state_dir: Path, usage: UsageInfo, *, balance_logged: bool = False) -> None:
    if usage.balance_cu is None:
        return
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        cache = state_dir / "usage-cache.json"
        tmp = cache.with_suffix(".tmp")
        payload = {
            "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "ts": int(time.time()),
            "balance_cu": usage.balance_cu,
            "rate_per_hour": usage.rate_per_hour,
            "active_assignments": usage.active_assignments,
            # Set when the reading has its row in balance.jsonl, so a routing decision that
            # reads this cache does not log the same reading twice.
            "balance_logged": bool(balance_logged),
        }
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, cache)
    except OSError:
        pass


def read_usage_cache_payload(state_dir: Path, *, max_age_s: int = USAGE_CACHE_TTL_S) -> dict[str, Any] | None:
    """The freshest cached reading as its payload, or None when there is none within ``max_age_s``."""
    found = _read_cache(state_dir, max_age_s)
    return found[1] if found else None


def _read_cache(state_dir: Path, max_age_s: int) -> tuple[Path, dict[str, Any]] | None:
    now = time.time()
    candidates: list[tuple[Path, int]] = [
        (state_dir / "usage-cache.json", max_age_s),
    ]
    try:
        if state_dir.expanduser().resolve() == DEFAULT_STATE_DIR.expanduser().resolve():
            candidates.append((Path.home() / ".local/state/fleet/colab-usage.json", 3600))
    except OSError:
        pass
    for path, ttl in candidates:
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        ts = data.get("ts") or data.get("checked_at") or path.stat().st_mtime
        try:
            age = now - float(ts)
        except (TypeError, ValueError):
            age = now - path.stat().st_mtime
        if age > ttl:
            continue
        bal: float | None = None
        for key in ("balance_cu", "balance"):
            val = data.get(key)
            if isinstance(val, (int, float)):
                bal = float(val)
                break
        if bal is not None:
            return path, data
    return None


def read_cached_usage(state_dir: Path, *, max_age_s: int = USAGE_CACHE_TTL_S) -> UsageInfo | None:
    data = read_usage_cache_payload(state_dir, max_age_s=max_age_s)
    if data is None:
        return None
    rate = data.get("rate_per_hour")
    act = data.get("active_assignments")
    return UsageInfo(
        balance_cu=float(data.get("balance_cu", data.get("balance"))),
        rate_per_hour=float(rate) if isinstance(rate, (int, float)) else None,
        active_assignments=int(act) if isinstance(act, int) else None,
        raw_output="",
    )


def read_cached_balance(state_dir: Path, *, max_age_s: int = USAGE_CACHE_TTL_S) -> float | None:
    cached = read_cached_usage(state_dir, max_age_s=max_age_s)
    return cached.balance_cu if cached is not None else None


def record_usage(state_dir: Path, usage: UsageInfo) -> UsageInfo:
    """Keep one balance reading: refresh the usage cache, add its row to ``balance.jsonl`` (which
    also notes a refill if the balance rose by 500 CU or more), and remember whether the probe worked."""
    from fleet.colab_pace import append_balance

    if usage.balance_cu is not None:
        logged = append_balance(state_dir, usage.balance_cu, usage.rate_per_hour, usage.active_assignments) is not None
    else:
        logged = False
    write_usage_cache(state_dir, usage, balance_logged=logged)
    try:
        (state_dir / "usage-probe.json").write_text(
            json.dumps({"ok": usage.balance_cu is not None, "ts": int(time.time())}), encoding="utf-8"
        )
    except OSError:
        pass
    return usage


def usage_probe_on_hold(state_dir: Path, *, max_age_s: int = USAGE_RETRY_S) -> bool:
    """True when the last live usage probe failed within ``max_age_s``."""
    try:
        data = json.loads((state_dir / "usage-probe.json").read_text(encoding="utf-8"))
        return data.get("ok") is False and (time.time() - float(data.get("ts", 0))) < max_age_s
    except (OSError, ValueError, TypeError):
        return False


def live_usage_probe(cfg: ColabConfig, cli: ColabCLI | None = None) -> UsageInfo:
    """Ask Colab for the balance now and record the reading."""
    runner = cli or ColabCLI(cfg.resolved_colab_bin(), auth=cfg.auth)
    return record_usage(cfg.state_dir, runner.usage(timeout=15))


def log_cached_balance(state_dir: Path, max_age_s: int = USAGE_CACHE_TTL_S) -> UsageInfo | None:
    """A routing decision that takes the balance from the cache logs that reading, once."""
    from fleet.colab_pace import append_balance

    found = _read_cache(state_dir, max_age_s)
    if found is None:
        return None
    path, data = found
    usage = read_cached_usage(state_dir, max_age_s=max_age_s)
    if usage is None or usage.balance_cu is None:
        return None
    if not data.get("balance_logged"):
        data["balance_logged"] = append_balance(
            state_dir, usage.balance_cu, usage.rate_per_hour, usage.active_assignments
        ) is not None
        try:
            path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        except OSError:
            pass
    return usage


def _looks_like_auth_error(raw: str) -> bool:
    low = raw.lower()
    return any(
        tok in low
        for tok in (
            "auth",
            "login",
            "unauthenticated",
            "unauthorized",
            "credential",
            "reauthentication",
            "invalid_grant",
            "token",
            "401",
            "403",
        )
    )


def check_colab_availability(
    cfg: ColabConfig,
    *,
    cli: ColabCLI | None = None,
    probe_live: bool = True,
    day_utc: str | None = None,
    estimated_cu: float = 0.0,
    now: dt.datetime | None = None,
) -> tuple[bool, str]:
    """Check whether Colab is within daily CU budget, balance floor, session limit, and auth.

    ``estimated_cu`` is what the job is expected to cost; it is held against the daily budget.
    The floor is the paced one: the mid-cycle guard, lowered toward the end-of-cycle floor in the
    last days before a refill, so the pool can run nearly dry (see ``fleet.colab_pace``)."""
    from fleet.colab_pace import effective_floor_cu

    floor_cu = effective_floor_cu(cfg, now=now)
    spent = daily_cu_spent(load_ledger(cfg.state_dir), day_utc=day_utc)
    # Fast-fail on exhausted daily budget before doing any network probe.
    if cfg.daily_budget_cu <= 0 or spent >= cfg.daily_budget_cu:
        res = check_budget_and_floor(
            balance_cu=cfg.balance_floor_cu,
            spent_today_cu=spent,
            floor_cu=cfg.balance_floor_cu,
            daily_budget_cu=cfg.daily_budget_cu,
            day_utc=day_utc,
        )
        return res.ok, res.reason

    cached = read_cached_usage(cfg.state_dir)
    bal = cached.balance_cu if cached is not None else None
    active_sessions = cached.active_assignments if cached is not None else None
    raw_err = ""
    if bal is None and probe_live and not usage_probe_on_hold(cfg.state_dir):
        # The last live probe failed minutes ago: do not pay for another on every eligible job.
        runner = cli or ColabCLI(cfg.resolved_colab_bin(), auth=cfg.auth)
        usage = runner.usage(timeout=15)
        bal = usage.balance_cu
        active_sessions = usage.active_assignments
        raw_err = usage.raw_output
        record_usage(cfg.state_dir, usage)

    if bal is None and raw_err and _looks_like_auth_error(raw_err):
        return False, "Colab auth failure (cannot authenticate with colab CLI)"

    if (
        cfg.max_active_sessions > 0
        and active_sessions is not None
        and active_sessions >= cfg.max_active_sessions
    ):
        return (
            False,
            f"Colab session limit reached ({active_sessions}/{cfg.max_active_sessions} active sessions)",
        )

    res = check_budget_and_floor(
        balance_cu=bal,
        spent_today_cu=spent,
        floor_cu=floor_cu,
        daily_budget_cu=cfg.daily_budget_cu,
        estimated_cu=estimated_cu,
        day_utc=day_utc,
    )
    return res.ok, res.reason


# --- Upload allow-list & private-data / credential refusal ---

SKIP_WALK_DIRS = frozenset(
    {
        ".git",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".venv",
        "venv",
        "node_modules",
    }
)

FORBIDDEN_EXACT_NAMES = frozenset(
    {
        ".env",
        ".netrc",
        ".npmrc",
        ".git-credentials",
        ".envrc",
        ".ssh",
        ".aws",
        ".gnupg",
        ".kube",
        ".docker",
        ".azure",
        ".gcloud",
        "kubeconfig",
        ".dockercfg",
        ".htpasswd",
        ".pgpass",
        ".my.cnf",
        "terraform.tfstate",
        ".pypirc",
        ".git",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        "authorized_keys",
        "known_hosts",
        "application_default_credentials.json",
        "credentials.json",
        "secrets.json",
        "secrets.yaml",
        "secrets.yml",
        "secrets.toml",
        "cookies.sqlite",
        "cookies.txt",
        "chat.db",
        "messages.db",
    }
)

FORBIDDEN_NAME_GLOBS = (
    ".env.*",
    "*.env",
    "*.tfstate",
    "*.tfstate.*",
    "*.tfvars",
    "*.asc",
    "*.gpg",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    "*.kdbx",
    "*.ovpn",
    "*.mobileprovision",
    "id_rsa.*",
    "id_ed25519.*",
    "id_ecdsa.*",
    "id_dsa.*",
    "service_account*.json",
    "service-account*.json",
    "client_secret*.json",
    "client-secret*.json",
    "oauth*.json",
    "*.anki2",
    "*.apkg",
    "*.mbox",
    "*.eml",
)

CREDENTIAL_TOKENS = frozenset(
    {
        # Credentials & secrets
        "secret",
        "secrets",
        "credential",
        "credentials",
        "creds",
        "password",
        "passwords",
        "passwd",
        "keychain",
        "privatekey",
        "apikey",
        "accesstoken",
        "refreshtoken",
        "authtoken",
        "vault",
    }
)

PRIVATE_DATA_TOKENS = frozenset(
    {
        # Health & medical data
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
        # Learner / student data
        "learner",
        "learners",
        "student",
        "students",
        "gradebook",
        "grades",
        "transcript",
        "transcripts",
        "enrollment",
        "pupil",
        "pupils",
        # Personal / PII / financial
        "pii",
        "personal",
        "private",
        "tax",
        "taxes",
        "banking",
        "finance",
        "financial",
        "diary",
    }
)

FORBIDDEN_TOKENS = CREDENTIAL_TOKENS | PRIVATE_DATA_TOKENS

SECRET_CONTENT_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pem_private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_pat", re.compile(r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("api_secret_key", re.compile(r"\bsk-(?:proj-|ant-|live-)?[A-Za-z0-9_-]{24,}\b")),
    ("oauth_refresh_token", re.compile(r'"refresh_token"\s*:\s*"[^"]{12,}"')),
    ("json_private_key", re.compile(r'"private_key"\s*:\s*"-----BEGIN ')),
)


def _default_forbidden_roots(home: Path | None = None) -> tuple[Path, ...]:
    h = (home or Path.home()).resolve()
    return (
        h,
        (h / "Desktop").resolve(),
        (h / "Documents").resolve(),
        (h / "Library").resolve(),
        (h / "Pictures").resolve(),
        (h / "Movies").resolve(),
        (h / "Music").resolve(),
        (h / "Downloads").resolve(),
        (h / ".ssh").resolve(),
        (h / ".gnupg").resolve(),
        (h / ".aws").resolve(),
        (h / ".config").resolve(),
        Path("/etc").resolve(),
        Path("/Volumes").resolve(),
    )


def is_forbidden_root(
    root: Path,
    extra_deny_roots: Sequence[str] = (),
    *,
    home: Path | None = None,
) -> str | None:
    resolved = root.resolve()
    h = (home or Path.home()).resolve()
    if resolved == h:
        return f"refusing upload from home directory {resolved}"
    for bad in _default_forbidden_roots(home=h):
        if bad == h:
            continue
        try:
            resolved.relative_to(bad)
            return f"refusing upload from protected directory {bad}"
        except ValueError:
            pass
    for raw in extra_deny_roots:
        bad = Path(raw).expanduser().resolve()
        try:
            resolved.relative_to(bad)
            return f"refusing upload from configured denied root {bad}"
        except ValueError:
            pass
    return None


_is_forbidden_root = is_forbidden_root


def _tokens_of_segment(segment: str) -> set[str]:
    lower = segment.lower()
    # Split on non-alphanumeric separators (keep compound words too by stripping _ / -)
    parts = [p for p in re.split(r"[^a-z0-9]+", lower) if p]
    tokens = set(parts)
    if len(parts) >= 2:
        tokens.add("".join(parts))
    return tokens


def check_path_privacy(rel_posix: str, extra_deny_patterns: Sequence[str] = ()) -> str | None:
    """Return a refusal reason if ``rel_posix`` matches any private/credential rule, else None."""
    parts = Path(rel_posix).parts
    for seg in parts:
        low = seg.lower()
        if low in FORBIDDEN_EXACT_NAMES:
            return f"forbidden file/dir name {seg!r}"
        for pat in FORBIDDEN_NAME_GLOBS:
            if fnmatch.fnmatch(low, pat):
                return f"matched forbidden pattern {pat!r}"
        toks = _tokens_of_segment(seg)
        hit = sorted(toks & FORBIDDEN_TOKENS)
        if hit:
            return f"matched private/sensitive keyword {hit[0]!r} in {seg!r}"
    for pat in extra_deny_patterns:
        if fnmatch.fnmatch(rel_posix, pat) or fnmatch.fnmatch(Path(rel_posix).name, pat):
            return f"matched configured deny pattern {pat!r}"
    return None


# Manuscripts under peer review (``peer_review``, ``peer-review``, ``PeerReview``) are
# confidential: no path containing them is ever uploaded, whatever the files are called.
CONFIDENTIAL_NAME_TOKENS = frozenset({"peerreview"})


def check_path_confidential(rel_posix: str) -> str | None:
    """Return a refusal reason if ``rel_posix`` names a confidential manuscript folder."""
    for seg in Path(rel_posix).parts:
        hit = sorted(_tokens_of_segment(seg) & CONFIDENTIAL_NAME_TOKENS)
        if hit:
            return f"matched confidential-manuscript keyword {hit[0]!r} in {seg!r}"
    return None


def check_path_private_data(rel_posix: str, extra_deny_patterns: Sequence[str] = ()) -> str | None:
    """Return a refusal reason if ``rel_posix`` matches private-data rules (health, patient, learner, financial, etc.)."""
    parts = Path(rel_posix).parts
    for seg in parts:
        toks = _tokens_of_segment(seg)
        hit = sorted(toks & PRIVATE_DATA_TOKENS)
        if hit:
            return f"matched private-data keyword {hit[0]!r} in {seg!r}"
    for pat in extra_deny_patterns:
        if fnmatch.fnmatch(rel_posix, pat) or fnmatch.fnmatch(Path(rel_posix).name, pat):
            return f"matched configured deny pattern {pat!r}"
    return None


def scan_file_for_secrets(path: Path, max_bytes: int = 64 * 1024 * 1024) -> str | None:
    """Return matched rule name if file content looks like a secret/credential, else None.

    Scans the whole file. A text file larger than ``max_bytes`` cannot be scanned and is
    refused (fail closed); an unreadable file is refused too.
    """
    try:
        with path.open("rb") as fh:
            chunk = fh.read(max_bytes + 1)
    except OSError:
        return "unreadable file (cannot scan)"
    if b"\x00" in chunk[:8192]:
        return None  # binary file
    if len(chunk) > max_bytes:
        return f"text file larger than {max_bytes // (1024 * 1024)} MB (cannot scan; fail closed)"
    text = chunk.decode("utf-8", errors="ignore")
    for rule_name, rx in SECRET_CONTENT_RULES:
        if rx.search(text):
            return rule_name
    return None


def resolve_upload_files(
    root: Path,
    allow_paths: Sequence[str],
    *,
    extra_deny_patterns: Sequence[str] = (),
    extra_deny_roots: Sequence[str] = (),
    scan_content: bool = True,
) -> list[str]:
    """Validate explicit ``allow_paths`` under ``root`` and return sorted safe relative paths."""
    if not allow_paths or not any(str(p).strip() for p in allow_paths):
        raise UploadGuardError(
            "explicit --allow paths are required per job; implicit full-directory upload is refused"
        )

    resolved_root = root.resolve()
    root_err = _is_forbidden_root(resolved_root, extra_deny_roots=extra_deny_roots)
    if root_err:
        raise UploadGuardError(root_err)

    collected: list[str] = []

    def _validate_file(file_path: Path, rel_posix: str) -> None:
        # Symlink escape check
        try:
            real_target = file_path.resolve(strict=True)
            real_target.relative_to(resolved_root)
        except (OSError, ValueError) as exc:
            raise UploadGuardError(
                f"refusing upload: {rel_posix!r} resolves outside source root"
            ) from exc
        real_rel = real_target.relative_to(resolved_root).as_posix()
        for check_rel in (rel_posix, real_rel):
            why = check_path_confidential(check_rel)
            if why:
                raise UploadGuardError(f"refusing confidential-manuscript path {check_rel!r}: {why}")
            why = check_path_privacy(check_rel, extra_deny_patterns=extra_deny_patterns)
            if why:
                raise UploadGuardError(f"refusing private/sensitive path {check_rel!r}: {why}")
        if scan_content:
            rule = scan_file_for_secrets(real_target)
            if rule:
                raise UploadGuardError(
                    f"refusing upload: {rel_posix!r} matched secret content rule {rule!r}"
                )
        collected.append(rel_posix)

    for raw in allow_paths:
        item = str(raw).strip()
        if not item:
            continue
        p_rel = Path(item)
        if p_rel.is_absolute():
            raise UploadGuardError(f"allow path must be relative to source root: {item!r}")
        if ".." in p_rel.parts:
            raise UploadGuardError(f"allow path must not contain '..': {item!r}")

        # Refuse even before touching disk if the requested allow path itself is sensitive.
        pre_why = check_path_confidential(p_rel.as_posix()) or check_path_privacy(
            p_rel.as_posix(), extra_deny_patterns=extra_deny_patterns
        )
        if pre_why:
            raise UploadGuardError(f"refusing private/sensitive allow path {item!r}: {pre_why}")

        candidate = resolved_root / p_rel
        if not candidate.exists() and not candidate.is_symlink():
            raise UploadGuardError(f"allow path does not exist: {item!r}")

        try:
            real_cand = candidate.resolve(strict=True)
            real_cand.relative_to(resolved_root)
        except (OSError, ValueError) as exc:
            raise UploadGuardError(
                f"refusing upload: allow path {item!r} escapes source root"
            ) from exc

        if real_cand.is_file():
            _validate_file(candidate, p_rel.as_posix())
        elif real_cand.is_dir():
            for dirpath, dirnames, filenames in os.walk(real_cand, followlinks=False):
                # Prune standard cache/vcs dirs when walking an allow-listed dir
                dirnames[:] = sorted(d for d in dirnames if d not in SKIP_WALK_DIRS)
                cur = Path(dirpath)
                for fn in sorted(filenames):
                    fp = cur / fn
                    rel_posix = fp.relative_to(resolved_root).as_posix()
                    _validate_file(fp, rel_posix)

    result = sorted(set(collected))
    if not result:
        raise UploadGuardError("allow-list matched zero files to upload")
    return result
