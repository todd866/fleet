"""Fetch the snapshot of a Mac that may not write to the shared folder.

Every Mac publishes its snapshot in the synced folder. A laptop other people use holds that folder receive-only,
so that nothing changed there can reach the other Macs, and its snapshot then stays on it: from 28 Nov to 31 Dec
2026 the digest showed one laptop's jobs as passing from a snapshot 33 days old. One Mac that can reach the laptop
over ssh asks for its snapshot instead, once an hour, after writing its own. On that one Mac, in
~/.config/fleet/morning.toml:

    [fetch]
    hosts = ["shared"]        # host ids, which are also their ssh names

The answer comes from a Mac that is not trusted with the folder, so it is not kept as sent. A new document is
built from READING below: that Mac's own numbers and flags, and words from fixed sets, each checked. What is not listed is
dropped. That leaves out every section the digest takes from whichever Mac carries it (security evidence and
review, surface probes, the data map, placement, projects, the job queue with its suggested commands) and every
disk but its own, since a drive's readings are pooled over the Macs it was on: this Mac can speak only for itself.
It leaves out every text of its own, names included: agents read the digest, and a sentence written there could be an
instruction. A job or data set is named only when this Mac's own lists have the name.

A listed field of the wrong kind is left out as well, and named in the document's `unfit`. The digest warns about
it, because a row built without that field could look healthy.
"""
import json
import re
import subprocess
import threading
import tomllib
from pathlib import Path
from typing import NamedTuple

from .collect import _registered_jobs
from .snapshot import read_snapshots, snapshot_dir, write_snapshot

MAX_BYTES = 8 * 1024 * 1024
MAX_ITEMS = 3000
FUTURE_S = 300
ANSWER_S = 60
ELSEWHERE = "text kept on that Mac"
UNLISTED = "unlisted-job"
_HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_VERSION = re.compile(r"[0-9a-f]{7,40}|v?\d{1,5}(\.\d{1,5}){1,3}")
_WHEN = re.compile(r"|every \d{1,8}[smhd]|always on|at login|(daily|weekly|yearly) \d{2}:\d{2}Z?|hourly :\d{2}")
_EXIT = re.compile(r"-?\d{1,5}")
# What home-mirror's states begin with. Only that beginning is kept.
_STATES = ("ok", "running", "not run yet", "measuring on this Mac", "preparing", "preflight", "queued", "dry run",
           "waiting for space", "slice used, continues", "deferred: laptop activity, power or network changed",
           "deferred", "skipped: shared laptop is in use", "skipped: on battery", "skipped: metered link",
           "skipped: hub unreachable", "skipped", "not applicable", "failed")


class Unfit(Exception):
    """This value is not of the kind it should be."""


class Known(NamedTuple):
    now: int = 0
    sets: frozenset = frozenset()   # the data sets this Mac's own placement.toml names
    jobs: frozenset = frozenset()   # the jobs this Mac's own registry names


def num(value, _known):
    # The size first: isfinite() raises on an integer too large for a float.
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not -1e16 < value < 1e16:
        raise Unfit
    return value


def epoch(value, known):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= known.now + FUTURE_S:
        raise Unfit
    return int(value)


def flag(value, _known):
    if not isinstance(value, bool):
        raise Unfit
    return value


def _matching(pattern):
    def leaf(value, _known):
        if not isinstance(value, str) or not pattern.fullmatch(value):
            raise Unfit
        return value
    return leaf


def one_of(*words):
    def leaf(value, _known):
        if value not in words:
            raise Unfit
        return value
    return leaf


version, when = _matching(_VERSION), _matching(_WHEN)


def exit_code(value, _known):
    if isinstance(value, bool) or not isinstance(value, (int, str)) or not _EXIT.fullmatch(str(value)):
        raise Unfit
    return value


def state(value, _known):
    found = [s for s in _STATES if isinstance(value, str) and value.startswith(s)]
    if not found:
        raise Unfit
    return max(found, key=len)


def said(value, _known):
    """That there is a remark. Its text stays on that Mac."""
    if not isinstance(value, str):
        raise Unfit
    return ELSEWHERE if value else ""


def tally(value, _known):
    """How many remarks there are, without their text."""
    if not isinstance(value, list):
        raise Unfit
    return [ELSEWHERE] * min(len(value), 200)


def set_name(value, known):
    """A data set's name, when this Mac's own placement.toml has it."""
    return value if isinstance(value, str) and value in known.sets else "a set this Mac does not know"


def job_name(value, known):
    """A job's label, when this Mac's own registry has it. A name is text too."""
    return value if isinstance(value, str) and value in known.jobs else UNLISTED


_PASS = dict(state=state, checked_at=epoch, attempt_epoch=epoch, last_success_epoch=epoch, first_success_epoch=epoch,
             planned_bytes=num, required_free_gb=num, shortfall_gb=num, files=num, bytes=num, total_bytes=num)
READING = {
    "ok": flag, "owner_active": flag, "boot_epoch": epoch, "hdd_backup_epoch": epoch, "cool_c": num,
    "disks": [dict(name=one_of("internal"), free_bytes=num, free_important_bytes=num, trend_h24=num, alert=said,
                   mounted=flag, last_seen=epoch)],
    "idrive": dict(last_epoch=epoch, failed=num),
    "home_mirror": dict(_PASS, personal=dict(_PASS, sets=[dict(_PASS, name=set_name)])),
    "agent_bin": dict(at=epoch, held_bytes=num, items=num, trash_bytes=num, trash_measured_at=epoch,
                      keep_days=num, last_purge_epoch=epoch, last_freed_bytes=num),
    "free_space_guard": dict(checked_at=epoch, floor_gb=num, target_gb=num, free_bytes=num, plain_free_bytes=num,
                             freed_today_bytes=num,
                             state=one_of("ok", "below-target", "below-floor", "unconfigured")),
    "mac_setup": dict(checked_at=epoch, packages_checked_at=epoch, role=one_of("follower", "reference"),
                      drift=tally, refused=tally),
    "workarounds": dict(checked_at=epoch, total=num, failed=tally, waiting=tally),
    "diskmap_access": dict(full_disk=flag, checked_at=epoch),
    "signatures": dict(ok=flag, bad=tally),
    "sign_ins": dict(claude=dict(signed_in=flag, checked=epoch, last_in=epoch)),
    "syncthing": dict(errors=num, out_of_sync=num, receive_only_local=num, down=flag),
    "glancebar": dict(behind=num, release=version, origin=version, installed=version, state=one_of(
        "ok", "current", "no-release", "fetch-failed", "install-failed", "local-changes", "not-main")),
    "jobs": [dict(label=job_name, loaded=flag, exit=exit_code, last_epoch=epoch, when=when, runs=num,
                  state=one_of("running", "not running", "waiting", "exited", "spawn scheduled", "spawn failed"),
                  plist=flag, uptime_s=num, utc=flag, retry_pending=flag)],
    "samples": [dict(t=epoch, chipC=num, thermal=one_of("nominal", "moderate", "heavy", "trapping", "sleeping"),
                     cpu=num, load1=num, memFreePct=num, batteryPct=num)],
    "heavy": [dict(start=epoch, end=epoch, waited=num, slot=num, rc=num, maxrss_mb=num)],
    "heavy_queue": dict(waited_s_24h=num, jobs_24h=num, waited_jobs_24h=num, max_waited_s_24h=num, live_waiting=num,
                        observed_at=epoch),
    "mail": [dict(at=epoch, read=flag)],
}


def rebuild(value, spec, known, unfit, path=""):
    """VALUE as SPEC describes it and nothing more. The path of a part of the wrong kind goes into UNFIT."""
    if callable(spec):
        return spec(value, known)
    if isinstance(spec, list):
        if not isinstance(value, list):
            raise Unfit
        out, path = [], path + "[]"
        for item in value[-MAX_ITEMS:]:
            try:
                out.append(rebuild(item, spec[0], known, unfit, path))
            except Unfit:
                unfit.add(path)
        return out
    if not isinstance(value, dict):
        raise Unfit
    out = {}
    for key, inner in spec.items():
        if key not in value:
            continue
        here = f"{path}.{key}" if path else key
        try:   # null is how a probe says "no reading"
            out[key] = None if value[key] is None else rebuild(value[key], inner, known, unfit, here)
        except Unfit:
            unfit.add(here)
    return out


def own_words(host, body, known):
    """HOST's answer as a document that speaks only for HOST. Raises ValueError with the reason when it is none."""
    try:
        sent = json.loads(body)
    except (ValueError, RecursionError):
        raise ValueError("not JSON") from None
    if not isinstance(sent, dict) or sent.get("host") != host or not isinstance(sent.get("reading"), dict):
        raise ValueError("not a snapshot of that Mac")
    at = sent.get("collected_at")
    if isinstance(at, bool) or not isinstance(at, int) or not 0 < at <= known.now + FUTURE_S:
        raise ValueError("no usable time")
    unfit = set()
    reading = rebuild(sent["reading"], READING, known, unfit)
    unfit.discard("disks[].name")   # another drive: not this Mac's to speak for, and nothing amiss
    if isinstance(reading.get("disks"), list):
        reading["disks"] = [disk for disk in reading["disks"] if disk.get("name") == "internal"]
    unlisted = [job for job in reading.get("jobs") or [] if job.get("label") == UNLISTED]
    for n, job in enumerate(unlisted, 1):
        job["label"] = f"{UNLISTED}-{n}"
    reading.update(fetched=True, unfit=sorted(unfit))
    return {"version": 1, "host": host, "collected_at": at, "reading": reading, "projects": []}


def ask(args, limit=MAX_BYTES, seconds=ANSWER_S):
    """Run ARGS and read at most LIMIT bytes, whatever the other side sends. (exit code, bytes); None for too much."""
    child = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    timer = threading.Timer(seconds, child.kill)
    timer.start()
    try:
        body = child.stdout.read(limit + 1)
        if len(body) > limit:
            return None, b""
        return child.wait(), body
    finally:
        timer.cancel()
        if child.poll() is None:
            child.kill()
            child.wait()
        child.stdout.close()


def job_names(home, config):
    folder = Path(config.get("registry") or Path(home) / ".local/state/mac-sync/registry")
    return frozenset(_registered_jobs(folder) or ())


def set_names(home):
    try:
        rows = tomllib.loads((Path(home) / ".config/fleet/placement.toml").read_text()).get("dataset") or []
        return frozenset(str(row.get("name")) for row in rows if isinstance(row, dict))
    except (OSError, ValueError, AttributeError):
        return frozenset()


def fetch(home, config, now, ask=ask):
    """Bring each listed Mac's snapshot when it is newer than the one here. One line for each that was not usable."""
    problems, folder = [], snapshot_dir(home)
    hosts = (config.get("fetch") or {}).get("hosts") or []
    if not hosts:
        return problems
    here, known = read_snapshots(folder), Known(int(now), set_names(home), job_names(home, config))
    for host in hosts:
        if not isinstance(host, str) or not _HOST.fullmatch(host):
            problems.append(f"{str(host)[:40]!r}: not a host id")
            continue
        try:
            code, body = ask(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", host,
                              f'/bin/cat "$HOME/.local/state/mac-sync/fleet-snapshots/{host}.json"'])
            if code is None:
                raise ValueError("too large")
            if code != 0:
                raise ValueError("no answer")
            document = own_words(host, body, known)
        except Exception as exc:   # one Mac's answer, whatever it is, must not keep the next from being asked
            problems.append(f"{host}: {exc if type(exc) is ValueError else type(exc).__name__}")
            continue
        before = (here.get(host) or {}).get("collected_at")
        if not isinstance(before, int) or before < document["collected_at"] or before > now + FUTURE_S:
            write_snapshot(folder, document)
    return problems
