"""Free space on a volume, two ways: the one figure every "is there enough room" decision in fleet goes by.

`plain` is what `df` and `os.statvfs` report. `important` is what macOS calls "available for important
usage": that figure plus purgeable content the system deletes on demand when something important needs the
room (iCloud-optimised originals, Messages attachments, caches). System Settings > Storage shows it. Where
most of a disk's room is purgeable the plain figure reads as nearly full, and a Mac that had room was
told it had none.

`free_bytes(path)` returns `(plain, important)`. The second figure comes from `bin/avail-important`
(tools/avail-important/), a small Swift helper. When it is missing, fails or does not answer in 5 s the two
are the same, so a Mac without the binary, or one it cannot run on, keeps the plain figure and loses
nothing. Nothing is cached: every call reads the volume again.

A larger figure only ever relaxes a check, never tightens one: an answer below `plain` is not believed.
That is what lets free-space-guard and the offload autopilot use it: with it they clean up and offload
less, never more.
"""
import os
import subprocess
from pathlib import Path

HELPER = Path(__file__).resolve().parent.parent / "bin" / "avail-important"
TIMEOUT_S = 5


def plain_free_bytes(path):
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize


def _helper_ready(helper):
    try:
        return helper.is_file() and os.access(helper, os.X_OK)
    except OSError:
        return False


def important_free_bytes(path, run=None):
    """Bytes available for important usage on `path`'s volume, or None when the helper gave no usable answer."""
    if not _helper_ready(HELPER):
        return None   # not built on this Mac, or it cannot run here
    try:
        done = (run or subprocess.run)([str(HELPER), str(path)], capture_output=True, text=True, timeout=TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return None   # missing, not executable, or timed out
    if done.returncode != 0:
        return None
    lines = [line.strip() for line in (done.stdout or "").splitlines() if line.strip()]
    if not lines or not lines[-1].isdigit():
        return None
    return int(lines[-1])


def free_bytes(path, run=None):
    """`(plain, important)` free bytes on `path`'s volume. Raises OSError when `path` itself cannot be read."""
    plain = plain_free_bytes(path)
    important = important_free_bytes(path, run=run)
    if important is None or important < plain:
        return plain, plain
    return plain, important
