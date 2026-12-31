"""Collect this Mac's readings. Other Macs arrive as snapshot files, never over SSH.

The probe reads known state files and, for Syncthing only, localhost REST.
It does not walk the disk with du or find, and it does not open a connection
to another machine. A snapshot older than 3 h is stale; that judgement is
in evaluate, from `collected_at`.
"""
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import time
import tomllib
from datetime import datetime
from pathlib import Path

from fleet import site
from fleet.morning.discover import UNREADABLE, discover
from fleet.morning.snapshot import merge_snapshots, read_snapshots, snapshot_dir

_HOST = __import__("re").compile(r"^[A-Za-z0-9._-]+$")


def collect(config, *, here, now, state=None, run=None, home=None, gather=None, snapshots=None):
    """Digest snapshot: every pushed file, plus this Mac's live readings.

    `state` is the digest directory the caller writes. Freshness comes from
    each snapshot's collected_at, not from a previous summary.
    """
    del state
    run = run or subprocess.run
    home = Path(home or Path.home())
    folder = Path(snapshots) if snapshots else snapshot_dir(home)
    live = collect_local(config, here=here, now=now, home=home, run=run, gather=gather)
    merged = merge_snapshots(read_snapshots(folder), live)
    merged["placement"] = _placement(home, merged.get("hosts") or {}, here)
    merged["cloud"] = _cloud(home, merged.get("hosts") or {}, here)
    merged["coverage"] = _coverage(home, {})
    merged["capacity"] = _capacity(home, config, now, run)
    colab = _colab(merged.get("hosts") or {}, home, config, now, run)
    if colab is not None:
        merged["colab"] = colab
    merged["board"] = _board(home, run)
    merged["agentkit"] = _agentkit(run)
    merged["security_evidence"] = _security_evidence(merged.get("hosts") or {}, home, config)
    review = _security_review(merged.get("hosts") or {}, home, config)
    if review is not None:
        merged["security_review"] = review
    merged["surface_probes"] = _surface_probes(merged.get("hosts") or {}, home, config, now)
    merged["upstream"] = _upstream(home)
    from fleet.ai_usage import read_summary
    merged["ai_usage"] = read_summary(home)
    merged["utilization"] = _read_json(home/".local/state/mac-sync/fleet-morning/utilization.json")
    merged.update(_hub_context(home, config))
    merged["job_reviews"] = job_reviews(
        Path(config.get("registry") or Path(home) / ".local/state/mac-sync/registry"))
    return merged


def _hub_context(home, config):
    """Site facts the evaluator needs beside the readings. Read on the Mac that writes the digest,
    so a snapshot pushed by an older collector is judged by today's registry and targets."""
    context = {"disk_targets": _disk_targets(home, config)}
    registered = _registered_jobs(Path(config.get("registry") or Path(home) / ".local/state/mac-sync/registry"))
    if registered is not None:
        context["registry_jobs"] = registered
    return context


def job_reviews(registry_dir):
    """Each job's project and next review date, from the registry's jobs.tsv.

    Columns are label, home Mac, what it does, project, review date. Older lines carry
    only the first three. None when the file cannot be read.
    """
    try:
        lines = (Path(registry_dir) / "jobs.tsv").read_text().splitlines()
    except OSError:
        return None
    rows = []
    for line in lines:
        if not line.strip() or line.startswith("#"):
            continue
        field = (line.split("\t") + [""] * 5)[:5]
        rows.append({"label": field[0].strip(), "project": field[3].strip(), "review": field[4].strip()})
    return rows


def collect_local(config, *, here, now, home, run=None, gather=None):
    """Readings for this Mac only: disk, backups, jobs, sync, updates, mail, heavy-slot, local git."""
    run = run or subprocess.run
    home = Path(home)
    here = str(here or "")
    if not _HOST.fullmatch(here):
        raise ValueError(f"bad host id: {here}")
    raw = (gather or _default_gather)()
    if not isinstance(raw, dict):
        raw = {}
    registry = _registry(home, config)
    health = _read_json(home / ".local" / "state" / "fleet" / "health.json") or {}
    registered = _registered_jobs(Path(config.get("registry") or home / ".local/state/mac-sync/registry"))
    reading = _host_snapshot(here, raw, registry.get(here) or {}, config, health, now, registered=registered)
    sec = _security_evidence_local(home, config)
    if sec is not None:
        reading["security_evidence"] = sec
    review = _security_review_local(home, config)
    if review is not None:
        reading["security_review"] = review
    probes = _surface_probes_local(home, config, now)
    if probes is not None:
        reading["surface_probes"] = probes
    colab = _colab_local(home, config, now, run)
    if colab is not None:
        reading["colab"] = colab
    return {
        "version": 1,
        "host": here,
        "collected_at": int(now),
        "reading": reading,
        "projects": _projects_here(config, home, here, reading, run, now),
    }


def _evidence_check_path(home, config):
    raw_path = (config.get("security_evidence") or {}).get("check_path")
    if raw_path:
        return Path(str(raw_path)).expanduser()
    return Path(home).parent / "evidence" / "archive" / "check.json"


def _security_evidence_local(home, config):
    """Read the archive host's security-evidence check.json when present."""
    path = _evidence_check_path(home, config)
    if not path.is_file():
        return None
    doc = _read_json(path)
    if isinstance(doc, dict) and isinstance(doc.get("rows"), list):
        return doc
    return {"status": "warn", "generated": int(path.stat().st_mtime), "rows": [], "error": "unreadable"}


def _security_review_local(home, config):
    """The reviewer's digest, beside the archive the check is read from, unless config names a path."""
    raw = (config.get("security_evidence") or {}).get("review_path")
    if raw:
        path = Path(str(raw)).expanduser()
    else:
        check = _evidence_check_path(home, config)
        root = check.parent.parent if check.parent.name == "archive" else check.parent
        path = root / "review" / "digest.json"
    if not path.is_file():
        return None
    doc = _read_json(path)
    if isinstance(doc, dict) and "cases" in doc:
        return doc
    try:
        generated = int(path.stat().st_mtime)
    except OSError:
        generated = 0
    return {"error": "unreadable", "generated": generated, "cases": 0, "verdicts": {}, "open_high": 0, "acks_active": 0, "acks": []}


def _security_review(hosts, home, config):
    """Newest review digest: this Mac's file, or a host snapshot that carried one."""
    best = None
    best_gen = -1
    candidates = []
    local = _security_review_local(home, config)
    if isinstance(local, dict):
        candidates.append(local)
    for host in (hosts or {}).values():
        if isinstance(host, dict) and isinstance(host.get("security_review"), dict):
            candidates.append(host["security_review"])
    for doc in candidates:
        try:
            gen = int(doc.get("generated") or 0)
        except (TypeError, ValueError):
            gen = 0
        if best is None or gen >= best_gen:
            best = doc
            best_gen = gen
    return best


def _security_evidence(hosts, home, config):
    best = None
    best_gen = -1
    candidates = []
    local = _security_evidence_local(home, config)
    if isinstance(local, dict):
        candidates.append(local)
    for host in (hosts or {}).values():
        if isinstance(host, dict) and isinstance(host.get("security_evidence"), dict):
            candidates.append(host["security_evidence"])
    for doc in candidates:
        try:
            gen = int(doc.get("generated") or 0)
        except (TypeError, ValueError):
            gen = 0
        if best is None or gen >= best_gen:
            best = doc
            best_gen = gen
    return best


_PROBE_TS = re.compile(r"^\[?(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)\]?")
_HTTP_REJECT = re.compile(r'"(?:GET|POST|PUT|DELETE|HEAD|OPTIONS|PATCH)\s+[^"]*\s+HTTP/1\.[01]"\s+(401|403|404|405|429)\b')
_FRED_REJECT = re.compile(r"\breject\s+(400|404|405|413)\b")
_PROBE_IP = re.compile(r"(?:\bip=|\bfrom=|\bfrom\s+)([0-9a-fA-F.:]{3,45})")
_PROBE_MAX_BYTES = 256 * 1024


def _resolve_log_path(home, raw_path):
    text = str(raw_path or "").strip()
    if not text:
        return None
    if text.startswith("~/"):
        return Path(home) / text[2:]
    return Path(text).expanduser()


def _tail_lines(path: Path):
    with path.open("rb") as fh:
        size = fh.seek(0, os.SEEK_END)
        truncated = size > _PROBE_MAX_BYTES
        fh.seek(max(0, size - _PROBE_MAX_BYTES))
        if truncated:
            fh.readline(_PROBE_MAX_BYTES)
        raw = fh.read(_PROBE_MAX_BYTES)
    return raw.decode("utf-8", errors="replace").splitlines(), truncated


def _extract_probe_rejection(line: str) -> str | None:
    m = _HTTP_REJECT.search(line)
    if m:
        return m.group(1)
    m = _FRED_REJECT.search(line)
    if m:
        return m.group(1)
    if "auth enforce: rejected" in line:
        return "403" if ("=wrong" in line) else "401"
    return None


def _scan_surface_log(path: Path, since: int, until: int) -> dict:
    by_status: dict[str, int] = {}
    ip_counts: dict[str, int] = {}
    total = 0
    try:
        lines, partial = _tail_lines(path)
    except OSError:
        return {"present": False, "error": "unreadable"}
    for line in lines:
        ts_m = _PROBE_TS.match(line)
        if not ts_m:
            continue
        ts = _epoch(ts_m.group(1))
        if ts is not None and ts < since:
            partial = False
        if ts is None or ts < since or ts > until:
            continue
        code = _extract_probe_rejection(line)
        if not code:
            continue
        total += 1
        by_status[code] = by_status.get(code, 0) + 1
        ip_m = _PROBE_IP.search(line)
        if ip_m:
            ip = ip_m.group(1).strip()
            if ip and ip not in ("-", "127.0.0.1", "::1"):
                ip_counts[ip] = ip_counts.get(ip, 0) + 1
    top_ip, top_ip_count = (max(ip_counts.items(), key=lambda kv: (kv[1], kv[0])) if ip_counts else (None, 0))
    return {
        "present": True,
        "partial": partial,
        "total": total,
        "by_status": by_status,
        "unique_ips": len(ip_counts),
        "top_ip": top_ip,
        "top_ip_count": top_ip_count,
    }


def _surface_probes_local(home, config, now):
    cfg = (config or {}).get("surface_probes") or {}
    entries = cfg.get("logs") or []
    if not entries:
        return None
    window_h = max(1, int(cfg.get("window_h", 24) or 24))
    since = int(now) - window_h * 3600
    until = int(now) + 300
    surfaces = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        path = _resolve_log_path(home, entry.get("path"))
        if not name or path is None:
            continue
        if not path.is_file():
            surfaces.append({"name": name, "present": False, "total": 0, "by_status": {}, "unique_ips": 0, "top_ip": None, "top_ip_count": 0})
            continue
        row = _scan_surface_log(path, since, until)
        row["name"] = name
        surfaces.append(row)
    return {"generated": int(now), "window_h": window_h, "surfaces": surfaces} if surfaces else None


def _surface_probes(hosts, home, config, now):
    candidates = []
    local = _surface_probes_local(home, config, now)
    if isinstance(local, dict):
        candidates.append(local)
    for host in (hosts or {}).values():
        if isinstance(host, dict) and isinstance(host.get("surface_probes"), dict):
            candidates.append(host["surface_probes"])
    if not candidates:
        return None
    by_name: dict[str, tuple[tuple[int, int], dict]] = {}
    max_gen = 0
    window_h = 24
    for doc in candidates:
        try:
            gen = int(doc.get("generated") or 0)
        except (TypeError, ValueError):
            gen = 0
        max_gen = max(max_gen, gen)
        window_h = int(doc.get("window_h") or window_h)
        for s in doc.get("surfaces") or []:
            if not isinstance(s, dict) or not s.get("name"):
                continue
            rank = (1 if s.get("present") else 0, gen)
            prev = by_name.get(s["name"])
            if prev is None or rank >= prev[0]:
                by_name[s["name"]] = (rank, s)
    if not by_name:
        return None
    return {"generated": max_gen, "window_h": window_h, "surfaces": [by_name[k][1] for k in sorted(by_name)]}


def _default_gather():
    from fleet.morning.probe import _gather
    return _gather()


def _projects_here(config, home, here, reading, run, now=None):
    """Git and CI for repos checked out on this Mac, and the result file of the repo's own
    check when its `.fleet/check` names one. No remote-run, no SSH, and no check is started."""
    projects_root = Path(config.get("projects_dir") or home / "Projects")
    registry_dir = Path(config.get("registry") or home / ".local/state/mac-sync/registry")
    if not registry_dir.is_dir() and not projects_root.is_dir():
        return []
    rows = []
    shaped = {"hosts": {here: reading}}
    for spec in discover(registry_dir, projects_root, home):
        path = spec.path or projects_root / spec.name
        if not (path / ".git").exists():
            continue
        git = _git(path, run) or {"dirty": False, "ahead": 0, "behind": 0, "unpushed": 0, "remote": ""}
        rows.append({
            "name": spec.name,
            "host": here,
            "git": git,
            "ci": _ci(path, git.get("remote") or "", run),
            "jobs": _project_jobs(shaped, spec.name),
            "check_declared": bool(spec.result),
            "check_result": _safe_check_result(spec, path, home, here, now, config),
        })
    return rows


CHECK_STATUSES = ("pass", "warn", "fail")


def _safe_check_result(spec, repo, home, here, now, config):
    """A repo's result file is someone else's data. Whatever is in it, this Mac's snapshot is
    still written: anything unforeseen is a warn row, not a crash of the collector."""
    try:
        return _check_result(spec, repo, home, here, now, config)
    except Exception as error:  # noqa: BLE001 - the hourly snapshot must not die on one repo's file
        return _check_warn(here, "unreadable", "result", f"{spec.result}: {type(error).__name__}: {error}")


def _check_result(spec, repo, home, here, now, config):
    """What the repo's own check last wrote, as the `check_result` the digest reads.

    The file is JSON: `status` (pass, warn or fail), `value`, `datum`, `detail`, and `generated`
    (epoch seconds; the file's mtime when absent). A file this Mac does not have is None: the
    check may run on another Mac, and the digest says so only when no Mac has it. A file that
    cannot be read, that is older than `max_age_h`, or that is dated in the future, is a warn,
    never a pass.
    """
    if not spec.result:
        return None
    if spec.result == UNREADABLE:
        return _check_warn(here, "unreadable", ".fleet/check", f"{repo / '.fleet' / 'check'} does not parse")
    where = (spec.where or "any").strip()
    if where and where != "any":
        target = site.hub() if where == "hub" else site.primary() if where == "primary" else where
        if target != here:
            return None
    path = _result_path(spec.result, repo, home)
    try:
        if not path.is_file():
            return None
        mtime = path.stat().st_mtime
        data = json.loads(path.read_text())
    except (OSError, ValueError) as error:
        return _check_warn(here, "unreadable", "result", f"{spec.result}: {error}")
    if not isinstance(data, dict) or data.get("status") not in CHECK_STATUSES:
        return _check_warn(here, "unreadable", "result", f"{spec.result}: no status of pass, warn or fail")
    if now is None:
        now = time.time()
    generated = data.get("generated")
    if (isinstance(generated, bool) or not isinstance(generated, (int, float))
            or not math.isfinite(generated) or generated <= 0):
        generated = mtime
    if generated > now + FUTURE_SLACK_S:
        # A clock that is ahead can never go stale, so it is not believed.
        return _check_warn(here, "unreadable", "result", f"{spec.result}: dated in the future")
    limit = spec.max_age_h or _positive_float((config.get("projects") or {}).get("check_max_age_h"), 30.0)
    status = data["status"]
    detail = str(data.get("detail") or "")
    if now - generated > limit * 3600:
        age_h = (now - generated) / 3600
        age = f"{age_h:.0f} h" if age_h < 48 else f"{age_h / 24:.0f} d"
        since = datetime.fromtimestamp(generated).astimezone().strftime("%-d %b %H:%M")
        last = f"last result {status}" + (f": {detail}" if detail else "")
        stale = _check_warn(here, "stale", f"since {since}", f"result written {age} ago; limit {limit:g} h; {last}")
        stale["generated"] = int(generated)
        return stale
    return {
        "status": status,
        "value": str(data.get("value") or status),
        "datum": str(data.get("datum") or "check"),
        "detail": detail,
        "generated": int(generated),
        "host": here,
    }


FUTURE_SLACK_S = 300


def _positive_float(value, default):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return float(value) if math.isfinite(value) and value > 0 else default


def _check_warn(here, value, datum, detail):
    return {"status": "warn", "value": value, "datum": datum, "detail": detail, "generated": 0, "host": here}


def _result_path(result, repo, home):
    """`~/…` is under this run's home, a relative path is inside the repo."""
    if result == "~" or result.startswith("~/"):
        return Path(home) / result[2:]
    path = Path(result)
    return path if path.is_absolute() else Path(repo) / path


def _host_snapshot(name, raw, registry_host, config, health, now, registered=None):
    health_host = ((health.get("hosts") or {}).get(name) or {}) if isinstance(health, dict) else {}
    disks = raw.get("disks")
    if not disks and not raw.get("disks_authoritative"):
        disks = _disks_from_summary((health_host.get("diskmap") or {}))
    row = {"ok": True, "disks": disks or [], "owner_active": bool(raw.get("owner_active"))}
    if str(raw.get("boot_epoch")).isdigit():
        row["boot_epoch"] = int(raw["boot_epoch"])
    if not row["disks"] and raw.get("disk_error"):
        row["disk_error"] = raw["disk_error"]
    backups = config.get("backups") or {}
    idrive = raw.get("idrive_epoch")
    if idrive is None and "idrive" not in raw:
        latest = ((health_host.get("idrive") or {}).get("latest") or {})
        if latest.get("observed_mtime"):
            idrive = int(latest["observed_mtime"])
    if "idrive" in raw or name in (backups.get("idrive_hosts") or []) or idrive is not None or _has_kind(health_host, "idrive"):
        row["idrive"] = raw.get("idrive") if "idrive" in raw else (None if idrive is None else {"last_epoch": idrive})
    for key in ("idrive_ingest", "server_health", "lulu_audit", "data_map", "signatures", "home_mirror", "box_mirror", "ai_transcripts", "ai_transcripts_web", "offload_queue", "agent_bin", "free_space_guard", "mac_setup", "placement", "unclaimed", "cloud", "diskmap_access", "gdrive_backup", "vpn_gateway", "sign_ins", "tailscale"):
        if isinstance(raw.get(key), dict) and raw[key]:
            row[key] = raw[key]
    if isinstance(raw.get("placement_datasets"), list) and raw["placement_datasets"]:
        row["placement_datasets"] = raw["placement_datasets"]
    if name in (backups.get("mirror_hosts") or []):
        row["drive_mirror_epoch"] = raw.get("drive_mirror_epoch")
    hdd = raw.get("hdd_backup_epoch")
    if hdd is None:
        stamps = list((health_host.get("backup_stamps") or {}).values())
        hdd = max(stamps) if stamps else None
    if name in (backups.get("hdd_hosts") or []) or hdd is not None:
        row["hdd_backup_epoch"] = hdd
    icloud = raw.get("icloud")
    if icloud is None and name in (backups.get("icloud_hosts") or []):
        live = health_host.get("cloud_live") or {}
        if live:
            icloud = {
                "pending_upload": live.get("pending_upload_records") or 0,
                "last_sync_epoch": None,
            }
        else:
            icloud = None
            row["icloud"] = None
    if icloud is not None:
        row["icloud"] = icloud
    if raw.get("syncthing") is not None or name in (backups.get("syncthing_hosts") or []):
        if raw.get("syncthing") is not None:
            row["syncthing"] = raw["syncthing"]
    glance = _glancebar(raw.get("glancebar"))
    row["glancebar"] = glance or {"behind": None, "release": None, "installed": None}
    row["jobs"] = _merge_jobs(registry_host.get("jobs") or {}, raw.get("jobs") or [], registered=registered, here=name)
    if raw.get("cool_c") is not None:
        row["cool_c"] = raw["cool_c"]
    if raw.get("queue") is not None:
        row["queue"] = raw["queue"]
    if raw.get("samples"):
        row["samples"] = raw["samples"]
    if raw.get("heavy"):
        row["heavy"] = raw["heavy"]
    if isinstance(raw.get("heavy_queue"), dict) and raw["heavy_queue"]:
        row["heavy_queue"] = raw["heavy_queue"]
    if raw.get("mail") is not None:
        row["mail"] = raw["mail"]
    return row


def local_host_id(home, local_name=None):
    """Fleet id for this Mac: diskmap summary, then the host map in diskmap's config.

    A Mac in neither is known by its LocalHostName. The ids themselves are site values.
    """
    home = Path(home)
    summary = _read_json(home / ".local/state/diskmap/summary.json")
    if isinstance(summary, dict) and summary.get("host_id"):
        return str(summary["host_id"])
    cfg = _read_json(home / ".config/diskmap/config.json") or {}
    name = local_name if local_name is not None else _local_name()
    mapped = ((cfg.get("hosts") or {}).get(name) or {}).get("id")
    if mapped:
        return str(mapped)
    return name or "local"


def _local_name():
    try:
        result = subprocess.run(
            ["scutil", "--get", "LocalHostName"], capture_output=True, text=True, timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if result.returncode != 0:
        return ""
    return (result.stdout or "").strip()


def _capacity_number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _capacity(home, config, now, run):
    binary = shutil.which("ai-capacity") or str(home / ".local/bin/ai-capacity")
    if not Path(binary).is_file() and shutil.which("ai-capacity") is None:
        return None
    unread = {"pools": [{"engine": "capacity", "pool": "read", "remaining_pct": None,
                         "jobs_left": None, "reset_epoch": None, "stale": True}]}
    try:
        result = run([binary, "--json"], capture_output=True, text=True, timeout=20)
        if getattr(result, "returncode", 0):
            return unread
        document = json.loads(result.stdout or "")
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return unread
    if not isinstance(document, dict):
        return unread
    stale_h = float((config.get("capacity") or {}).get("stale_h") or 3)
    paused = set()
    paused_file = home / ".config/agentkit/paused-providers"
    if paused_file.is_file():
        try:
            for line in paused_file.read_text(errors="replace").splitlines():
                token = line.split("#", 1)[0].strip().lower()
                if token:
                    paused.add(token)
        except OSError:
            pass
    pools = []
    services = document.get("services") or {}
    if not isinstance(services, dict):
        return unread
    for engine, service in services.items():
        if not isinstance(service, dict) or not isinstance(service.get("pools"), list):
            continue
        is_paused = str(engine).lower() in paused
        for pool in service["pools"]:
            if not isinstance(pool, dict):
                continue
            observed = pool.get("asOf", pool.get("as_of"))
            as_of = _epoch(observed)
            freshness = pool.get("freshness")
            stale = (bool(pool.get("stale")) or freshness not in (None, "fresh", "none")
                     or (observed not in (None, "") and as_of is None)
                     or (as_of is not None and not -300 <= now - as_of <= stale_h * 3600))
            estimate = pool.get("estimate")
            jobs = pool.get("jobsLeft", pool.get("jobs_left"))
            if jobs is None and isinstance(estimate, dict):
                jobs = estimate.get("jobsLeft")
            reset = pool.get("resetAt", pool.get("reset_at", pool.get("reset")))
            reset_epoch = _epoch(reset)
            if reset not in (None, "") and reset_epoch is None:
                stale = True
            entry = {
                "engine": engine,
                "pool": pool.get("pool") or "",
                "remaining_pct": _capacity_number(pool.get("remainingPct", pool.get("remaining_pct"))),
                "jobs_left": _capacity_number(jobs),
                "reset_epoch": reset_epoch,
                "stale": stale,
                "absent": pool.get("freshness") == "none",
            }
            if is_paused:
                entry["paused"] = True
            pools.append(entry)
    if not pools:
        return unread
    out = {"pools": pools}
    if paused:
        out["paused"] = sorted(paused)
    return out


_COLAB_BALANCE = re.compile(r"Current balance:\s*([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)
_COLAB_RATE = re.compile(r"Usage rate:\s*([0-9]+(?:\.[0-9]+)?)\s*/\s*hr", re.IGNORECASE)
_COLAB_ACTIVE = re.compile(r"Active assignments:\s*(\d+)", re.IGNORECASE)


def _parse_colab_usage(text):
    """Parse balance (CU), burn rate (CU/hr), and active assignments from JSON or text colab usage output."""
    raw = (text or "").strip()
    if raw.startswith("{"):
        try:
            doc = json.loads(raw)
        except ValueError:
            doc = None
        if isinstance(doc, dict) and doc.get("balance_cu") is not None and not isinstance(doc.get("balance_cu"), bool):
            try:
                bal = round(float(doc["balance_cu"]), 2)
            except (TypeError, ValueError):
                bal = None
            if bal is not None:
                rate_val = doc.get("rate_per_hour", doc.get("rate_per_hr"))
                active_val = doc.get("active_assignments")
                rate = (
                    round(float(rate_val), 2)
                    if isinstance(rate_val, (int, float)) and not isinstance(rate_val, bool)
                    else None
                )
                active = (
                    int(active_val)
                    if isinstance(active_val, int) and not isinstance(active_val, bool)
                    else None
                )
                return {
                    "balance_cu": bal,
                    "rate_per_hr": rate,
                    "active_assignments": active,
                }
    bal_m = _COLAB_BALANCE.search(text or "")
    if not bal_m:
        return None
    rate_m = _COLAB_RATE.search(text or "")
    active_m = _COLAB_ACTIVE.search(text or "")
    return {
        "balance_cu": round(float(bal_m.group(1)), 2),
        "rate_per_hr": round(float(rate_m.group(1)), 2) if rate_m else None,
        "active_assignments": int(active_m.group(1)) if active_m else None,
    }


def _resolve_colab_cmd(raw_cmd, home):
    """Resolve `~/` arguments and executable path; return None if unconfigured or script absent."""
    if isinstance(raw_cmd, str):
        parts = shlex.split(raw_cmd)
    elif isinstance(raw_cmd, list):
        parts = [str(p) for p in raw_cmd if str(p).strip()]
    else:
        return None
    if not parts:
        return None
    exe = parts[0]
    if exe.startswith("~/"):
        cand = Path(home) / exe[2:]
        if not cand.is_file():
            return None
        exe = str(cand)
    elif exe.startswith("/"):
        if not Path(exe).is_file():
            return None
    elif "/" not in exe:
        local_cand = Path(home) / ".local" / "bin" / exe
        found = str(local_cand) if local_cand.is_file() else shutil.which(exe)
        if not found:
            for prefix in ("/opt/homebrew/bin", "/usr/local/bin"):
                cand = Path(prefix) / exe
                if cand.is_file():
                    found = str(cand)
                    break
        if not found:
            return None
        exe = found
    resolved = [exe]
    for arg in parts[1:]:
        if arg.startswith("~/"):
            full = Path(home) / arg[2:]
            if not full.exists():
                return None
            resolved.append(str(full))
        else:
            if arg.startswith("/") and not Path(arg).exists():
                return None
            resolved.append(arg)
    return resolved


def _colab_local(home, config, now, run):
    """Read Colab CU balance & rate, cached on disk so the command runs at most once per cache window."""
    cfg = (config or {}).get("compute") or {}
    cmd = _resolve_colab_cmd(cfg.get("colab_usage_cmd"), home)
    if not cmd:
        return None
    cache_s = max(60, int(cfg.get("colab_cache_s", 3600) or 3600))
    cache_path = Path(home) / ".local" / "state" / "fleet" / "colab-usage.json"
    cached = _read_json(cache_path)
    if isinstance(cached, dict) and cached.get("balance_cu") is not None:
        checked = cached.get("checked_at")
        if isinstance(checked, (int, float)) and not isinstance(checked, bool):
            age = int(now) - int(checked)
            if 0 <= age < cache_s:
                return dict(cached)
    error = None
    try:
        result = run(cmd, capture_output=True, text=True, timeout=25)
    except subprocess.TimeoutExpired:
        error = "colab usage timed out"
    except OSError as exc:
        error = f"colab usage failed: {exc}"
    else:
        if result.returncode == 0:
            parsed = _parse_colab_usage(result.stdout or "")
            if parsed is not None:
                doc = {**parsed, "checked_at": int(now)}
                try:
                    cache_path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = cache_path.with_suffix(".tmp")
                    tmp.write_text(json.dumps(doc, indent=2) + "\n")
                    os.replace(tmp, cache_path)
                except OSError:
                    pass
                return doc
            error = "could not parse colab usage output"
        else:
            err_line = ((result.stderr or result.stdout or "").strip().splitlines() or [""])[0][:120]
            error = f"colab usage exited {result.returncode}" + (f": {err_line}" if err_line else "")
    if isinstance(cached, dict) and cached.get("balance_cu") is not None:
        return {**cached, "error": error}
    return {"checked_at": int(now), "error": error}


def _colab(hosts, home, config, now, run):
    """Newest Colab reading from this Mac or any pushed host snapshot."""
    candidates = []
    local = _colab_local(home, config, now, run)
    if isinstance(local, dict):
        candidates.append(local)
    for host in (hosts or {}).values():
        if isinstance(host, dict) and isinstance(host.get("colab"), dict):
            candidates.append(host["colab"])
    if not candidates:
        return None

    def rank(doc):
        has_bal = 1 if doc.get("balance_cu") is not None else 0
        try:
            ts = int(doc.get("checked_at") or 0)
        except (TypeError, ValueError):
            ts = 0
        return (has_bal, ts)

    return max(candidates, key=rank)


def _board(home, run):
    state = os.environ.get("COWORK_STATE")
    candidates = []
    if state:
        candidates.append(Path(state) / "board.json")
    candidates.append(home / ".local/state/cowork/board.json")
    for path in candidates:
        document = _read_json(path)
        if isinstance(document, dict) and ("claims" in document or "presence" in document):
            return document
    taskhub = home / ".local/state/taskhub/board.json"
    document = _read_json(taskhub)
    if isinstance(document, dict):
        return document
    binary = shutil.which("taskhub")
    if not binary:
        return None
    try:
        result = run([binary, "json"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    try:
        document = json.loads(result.stdout or "")
    except ValueError:
        return None
    return document if isinstance(document, dict) else None


def _agentkit(run):
    binary = shutil.which("agentkit")
    if not binary:
        return {"absent": True}
    try:
        result = run([binary, "doctor", "--json"], capture_output=True, text=True, timeout=45)
    except (OSError, subprocess.TimeoutExpired):
        return {"ok": False, "issues": ["doctor timed out"]}
    try:
        document = json.loads(result.stdout or "")
    except ValueError:
        if result.returncode == 0:
            return {"ok": True, "issues": []}
        return {"ok": False, "issues": ["doctor failed"]}
    if isinstance(document, dict):
        return document
    return {"absent": True}


def _git(path, run):
    if not (path / ".git").exists():
        return None
    dirty = _git_out(run, path, "status", "--porcelain", "--untracked-files=no")
    ahead = _git_count(run, path, "@{u}..HEAD")
    behind = _git_count(run, path, "HEAD..@{u}")
    remote = _git_out(run, path, "remote", "get-url", "origin") or ""
    return {
        "dirty": bool(dirty.strip()) if dirty is not None else False,
        "ahead": ahead,
        "behind": behind,
        "unpushed": ahead,
        "remote": remote.strip(),
    }


# Keys a repo's own config may hold and still be read. Anything else (filters, fsmonitor, textconv, helpers,
# includes, aliases, any *command/*program) means the repo is skipped: its name came from a synced file.
# (section name, key) pairs; a subsection (a branch or remote name) may be anything. core.hookspath is allowed
# because _git_out overrides it on the command line, which beats the repo's config.
_SAFE = {
    "core": {"repositoryformatversion", "filemode", "bare", "logallrefupdates", "ignorecase", "precomposeunicode",
             "symlinks", "autocrlf", "eol", "abbrev", "hookspath"},
    "remote": {"url", "pushurl", "fetch", "push", "tagopt", "prune", "mirror"},
    "branch": {"remote", "merge", "rebase", "pushremote", "description", "vscode-merge-base"},
    "user": {"name", "email"}, "pull": {"rebase", "ff"}, "push": {"default", "autosetupremote"},
    "init": {"defaultbranch"}, "fetch": {"prune"}, "gc": {"auto"}, "lfs": {"repositoryformatversion"},
    "extensions": {"objectformat", "refstorage", "worktreeconfig"},
}


def _config_is_safe(cfg):
    """git itself parses the file (reading a config file runs nothing; includes are not followed), so there is no
    parser differential; every `section[.subsection].key` must be on the allow-list."""
    try:
        r = subprocess.run(["git", "config", "--no-includes", "--file", str(cfg), "--null", "--name-only", "--list"],
                           capture_output=True, timeout=5,
                           env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1",
                                "GIT_CONFIG_GLOBAL": "/dev/null"})
    except (OSError, subprocess.TimeoutExpired):
        return False
    if r.returncode != 0:
        return False
    for name in r.stdout.decode("utf-8", "replace").split("\0"):
        if not name:
            continue
        parts = name.lower().split(".")
        if len(parts) < 2 or parts[-1] not in _SAFE.get(parts[0], ()):
            return False
    return True


def _config_runs_programs(path):
    """True (skip the repo) unless its git dir is a plain .git folder whose one config file holds only safe keys.
    Fails closed: a .git file (worktree/submodule), commondir, a per-worktree config, or an unreadable config."""
    git = Path(path) / ".git"
    if not git.is_dir() or git.is_symlink():
        return True
    if (git / "commondir").exists():
        return True
    if not ((git / "HEAD").is_file() and (git / "objects").is_dir() and (git / "refs").is_dir()):
        return True                                # not a plain git dir: git might go looking elsewhere
    for name in ("config", "config.worktree"):
        f = git / name
        if name == "config.worktree" and not f.exists():
            continue
        if not f.is_file() or f.is_symlink() or not _config_is_safe(f):
            return True
    return False


def _git_out(run, path, *args):
    if _config_runs_programs(path):
        return None
    try:
        # A project folder is named by a synced registry file, so its repo config is not trusted: no fsmonitor or
        # hook program may run from it (security review 21 Nov 2026: core.fsmonitor ran under `git status`).
        # Repo-config programs are refused above; also no optional index locks/refresh, and the repo's own
        # .gitattributes cannot pick a filter because none may be defined.
        # git is pinned to exactly the .git folder checked above (no discovery), with no attributes file of ours.
        result = run(["git", "--no-optional-locks", "--git-dir", str(Path(path) / ".git"), "--work-tree", str(path),
                      "-c", "core.fsmonitor=", "-c", "core.hooksPath=/dev/null", "-c", "core.untrackedCache=false",
                      "-c", "core.attributesFile=/dev/null", *args],
                     capture_output=True, text=True, timeout=8)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout or ""


def _git_count(run, path, spec):
    text = _git_out(run, path, "rev-list", "--count", spec)
    try:
        return int((text or "0").strip() or 0)
    except ValueError:
        return 0


def _ci(path, remote, run):
    if not remote or "github.com" not in remote or not path.is_dir():
        return None
    if shutil.which("gh") is None:
        return None
    # The project is judged on its default branch: a red run on somebody's side branch is that branch's business.
    head = (_git_out(run, path, "symbolic-ref", "--short", "refs/remotes/origin/HEAD") or "").strip()
    branch = head.partition("/")[2]
    try:
        result = run(
            ["gh", "run", "list", "--limit", "20", "--json", "conclusion,status,workflowName,headSha",
             *(["--branch", branch] if branch else [])],
            cwd=str(path), capture_output=True, text=True, timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    try:
        rows = [row for row in json.loads(result.stdout or "") if isinstance(row, dict)]
    except (TypeError, ValueError):
        return None
    if not rows:
        return None
    # Newest first. Every workflow of the newest commit counts, each by its latest run: the last one to end may be
    # green while another is red.
    latest = {}
    for row in rows:
        if row.get("headSha") == rows[0].get("headSha"):
            latest.setdefault(row.get("workflowName"), row)
    worst = next((row for row in latest.values() if row.get("conclusion") in ("failure", "failed", "cancelled")), rows[0])
    return {"conclusion": worst.get("conclusion"), "status": worst.get("status")}


def _project_jobs(snapshot, name):
    found = []
    needle = name.lower()
    for host in (snapshot.get("hosts") or {}).values():
        if not isinstance(host, dict):
            continue
        for job in host.get("jobs") or []:
            label = str(job.get("label") or "")
            cmd = str(job.get("cmd") or "")
            if needle in label.lower() or f"/{name}" in cmd or f"Projects/{name}" in cmd:
                found.append(job)
    return found


def _merge_jobs(registry_jobs, probe_jobs, registered=None, here=None):
    """Jobs the registry recorded for this Mac, overlaid with what launchd says now.

    `registered` is jobs.tsv (label → home Macs). A job with no plist here that jobs.tsv does not
    place on this Mac has been retired: the host record that still lists it is only out of date.
    """
    seen = {job.get("label") for job in probe_jobs or [] if isinstance(job, dict)}
    by_label = {}
    for label, job in (registry_jobs or {}).items():
        if not isinstance(job, dict):
            continue
        if registered is not None and label not in seen and not _homed(registered, label, here):
            continue
        exit_code = job.get("status")
        if exit_code in ("", "-"):
            exit_code = 0
        by_label[label] = {
            "label": label,
            "loaded": bool(job.get("loaded")),
            "exit": exit_code,
            "last_epoch": job.get("last_epoch"),
            "when": job.get("when") or "",
            "cmd": job.get("cmd") or "",
        }
    for job in probe_jobs or []:
        label = job.get("label")
        if not label:
            continue
        current = by_label.get(label, {"label": label, "when": "", "cmd": ""})
        current["loaded"] = job.get("loaded", current.get("loaded", False))
        if job.get("exit") is not None:
            current["exit"] = job.get("exit")
        if "runs" in job:
            current["runs"] = job.get("runs")
        if job.get("state"):
            current["state"] = job["state"]
        if job.get("uptime_s") is not None:
            current["uptime_s"] = job["uptime_s"]
        if job.get("last_epoch"):
            current["last_epoch"] = job["last_epoch"]
        if job.get("when"):
            current["when"] = job["when"]
        if job.get("cmd"):
            current["cmd"] = job["cmd"]
        for flag in ("utc", "retry_pending"):
            if job.get(flag):
                current[flag] = True
        current["plist"] = True
        current["label"] = label
        by_label[label] = current
    return list(by_label.values())


def _homed(registered, label, here):
    homes = registered.get(label)
    return bool(homes) and ("all" in homes or here in homes)


def _registered_jobs(registry_dir):
    """jobs.tsv as label → list of home Macs ("all" for every Mac). None when there is no file."""
    try:
        lines = (Path(registry_dir) / "jobs.tsv").read_text().splitlines()
    except OSError:
        return None
    found = {}
    for line in lines:
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 2 or not parts[0].strip():
            continue
        found[parts[0].strip()] = [home.strip() for home in parts[1].split(",") if home.strip()]
    return found


def _disk_targets(home, config):
    """Per-Mac free-space lines for the internal disk, from the site's targets file.

    Columns: host, target_empty, target_with_purgeable, floor_empty, note (GB, tab-separated).
    Below the target is a warning; below the floor is a failure. A Mac with no row keeps
    `disk.floor_gb`. The path is `disk.targets_file` in morning.toml.
    """
    configured = (config.get("disk") or {}).get("targets_file")
    path = Path(configured).expanduser() if configured else Path(home) / ".local/state/mac-sync/storage-audit/free-targets.tsv"
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return {}
    found = {}
    for line in lines:
        if not line.strip() or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split("\t")]
        try:
            target, purgeable, floor = (float(part) for part in parts[1:4])
        except ValueError:
            continue
        if parts[0]:
            found[parts[0]] = {"target_gb": target, "with_purgeable_gb": purgeable, "floor_gb": floor}
    return found


def _glancebar(document):
    if not isinstance(document, dict):
        return None
    return {
        "behind": document.get("behind", document.get("commits_behind")),
        "release": document.get("release", document.get("latest")),
        "origin": document.get("origin"),
        "installed": document.get("installed", document.get("version")),
        "state": document.get("state") or "",
        "detail": document.get("detail") or "",
    }


def _placement(home, hosts, here=None):
    """The newest placement status, plus the newest unclaimed-folder reading.

    `placement status` runs hourly on the Mac that holds the peer caches; its snapshot brings
    the result to the Mac that writes the digest. A status that read no other Mac (anyone can run
    `placement status` anywhere) is used only when there is no better one from the last day: to it,
    everything on the other Macs is missing or misplaced. The same job writes `unclaimed.json`
    (`placement-unclaimed --write`). `source` names the Mac the status came from. Each file
    is chosen on its own `generated` time, so a fresh unclaimed reading is not hidden by an
    older status, and the reverse.
    """
    status = _newest_doc(home, hosts, here, "status.json", "placement", prefer=_saw_peers)
    unclaimed = _newest_doc(home, hosts, here, "unclaimed.json", "unclaimed")
    if status is None and unclaimed is None:
        return None
    if status is None:
        doc = {"measured_only": True, "source": unclaimed.get("source", "")}
    else:
        doc = status
        datasets = _placement_datasets(home, hosts, doc.get("source"))
        if datasets:
            doc["datasets"] = datasets
        gdrive = _placement_gdrive(home, hosts, here)
        if gdrive:
            doc["gdrive"] = gdrive
    if unclaimed:
        doc["unclaimed"] = {key: value for key, value in unclaimed.items() if key != "source"}
    return doc


def _placement_datasets(home, hosts, preferred=None):
    """Dataset definitions for placement evaluation: prefer the host that produced status.json,
    then any other host snapshot that sent them, then this Mac's own placement.toml."""
    if preferred and isinstance((hosts or {}).get(preferred), dict):
        rows = hosts[preferred].get("placement_datasets")
        if isinstance(rows, list) and rows:
            return rows
    for reading in (hosts or {}).values():
        if isinstance(reading, dict):
            rows = reading.get("placement_datasets")
            if isinstance(rows, list) and rows:
                return rows
    from fleet.morning.probe import _placement_datasets as read_local
    return read_local(home) or []


def _placement_gdrive(home, hosts, here=None):
    """Per-host Google Drive backup receipts and source specs from snapshots plus this Mac."""
    found = {}
    for name, reading in (hosts or {}).items():
        if not isinstance(reading, dict):
            continue
        gd = reading.get("gdrive_backup")
        if isinstance(gd, dict) and gd:
            found[str(name)] = gd
    if here and str(here) not in found:
        from fleet.morning.probe import _gdrive_backup as read_local
        local = read_local(home)
        if isinstance(local, dict) and local:
            found[str(here)] = local
    return found


def _cloud(home, hosts, here=None):
    """Newest cloud inventory, with this Mac's dataset claims attached for the morning rows."""
    doc = _newest_doc(home, hosts, here, "cloud.json", "cloud")
    if not doc:
        return None
    doc["claims"] = _dataset_claims(Path(home) / ".config/fleet/placement.toml")
    return doc


def _dataset_claims(path):
    """Dataset `offsite` values and paths. Sync folders are not claims."""
    try:
        cfg = tomllib.loads(Path(path).read_text())
    except (OSError, ValueError):
        return []
    claims = []
    for dataset in cfg.get("dataset") or []:
        if not isinstance(dataset, dict):
            continue
        offsite = str(dataset.get("offsite") or "").strip().strip("/")
        if offsite:
            claims.append(offsite)
        for item in dataset.get("paths") or []:
            if isinstance(item, str) and item.strip():
                claims.append(item.strip().strip("/"))
    return claims


def _saw_peers(doc):
    return bool(doc.get("peers"))


def _newest_doc(home, hosts, here, filename, snapshot_key, prefer=None):
    """The newest reading; with `prefer`, the newest that passes it unless that is a day behind."""
    found = []
    local = _read_json(Path(home) / ".local/state/placement" / filename)
    if isinstance(local, dict) and local:
        found.append((str(here or ""), local))
    for name, reading in (hosts or {}).items():
        if not isinstance(reading, dict):
            continue
        doc = reading.get(snapshot_key)
        if isinstance(doc, dict) and doc:
            found.append((str(name), doc))
    if not found:
        return None

    def generated(item):
        try:
            return int(item[1].get("generated") or 0)
        except (TypeError, ValueError):
            return 0

    newest = max(found, key=generated)
    better = [item for item in found if prefer and prefer(item[1]) and generated(newest) - generated(item) < 86400]
    source, doc = max(better, key=generated) if better else newest
    return {**doc, "source": source}


def _upstream(home):
    from fleet.upstream import statuses
    try:
        return statuses(home) or None
    except Exception:  # a bad upstream.toml is not a reason to lose the digest
        return [{"name": "config", "state": {"error": "upstream.toml unreadable", "new": []}}]


def _coverage(home, probed):
    local = _read_json(site.drives_project(home) / "coverage.json")
    if isinstance(local, dict):
        return local
    for raw in probed.values():
        if isinstance(raw.get("coverage"), dict):
            return raw["coverage"]
    return None


def _disks_from_summary(summary):
    rows = []
    for loc in (summary or {}).get("locations") or []:
        if not isinstance(loc, dict) or loc.get("kind") not in (None, "volume"):
            continue
        trend = loc.get("trend_bytes") or {}
        rows.append({
            "name": loc.get("name") or "disk",
            "free_bytes": loc.get("free_bytes"),
            "trend_h24": trend.get("h24"),
        })
    return rows


def _has_kind(health_host, kind):
    for loc in ((health_host.get("diskmap") or {}).get("locations") or []):
        if isinstance(loc, dict) and loc.get("kind") == kind:
            return True
    return False


def _host_list(config, home, here):
    names = list(config.get("hosts") or [])
    if names:
        return names
    found = []
    for path in (home / ".config/agent-mail/hosts", home / ".config/remote-run/hosts"):
        try:
            lines = path.read_text().splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.split("#", 1)[0].strip().split()
            if line and line[0] not in found:
                found.append(line[0])
    if here and here not in found:
        found.insert(0, here)
    return found


def _registry(home, config):
    root = Path(config.get("registry") or home / ".local/state/mac-sync/registry")
    hosts = {}
    folder = root / "hosts"
    if not folder.is_dir():
        return hosts
    for path in sorted(folder.glob("*.json")):
        document = _read_json(path)
        if isinstance(document, dict):
            hosts[path.stem] = document
    return hosts


def _epoch(value):
    if value is None or value == "":
        return None
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            datetime.fromtimestamp(value)  # reject non-finite or out-of-range epochs
            return int(value)
        text = str(value).replace("Z", "+00:00")
        return int(datetime.fromisoformat(text).timestamp())
    except (OSError, OverflowError, ValueError):
        return None


def _read_json(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError, TypeError):
        return None
