"""Predict a job's duration and peak memory from the jobs that ran before it.

``heavy-slot`` writes one line to ``~/.local/state/heavy-slot/jobs.jsonl`` for every job that
ends: ``start``, ``end``, ``maxrss_mb``, ``tree_rss_mb``, ``label``, ``cmd``. This module groups
those lines by a *command signature* (the executable and the script or target it names, with
numeric and output-path arguments removed) and takes the largest recent past run.

Owner, 11 Dec 2026: "often it's like, oh, the Mac's not busy, so we'll send it to the Mac. But
then subsequently the Mac is busy. So once the job is bigger than a certain size, it should
probably bias towards going there anyway."
"""
from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
import json
import os
from pathlib import Path
import re
import statistics
from typing import Any, Sequence

DEFAULT_JOBS_LOG = Path.home() / ".local/state/heavy-slot/jobs.jsonl"
# How far back a past run still describes the job, and how many runs are read at most.
MAX_AGE_DAYS = 90
MAX_SAMPLES = 20
MAX_SIGNATURE_CHARS = 200
# ``heavy-slot`` truncates the logged command line to this many bytes.
MAX_CMD_BYTES = 300

_NUMBER = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?(?:[kmgt]?i?b?|%)?$", re.IGNORECASE)
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# `--seed=7` and `-j8` keep their flag and lose the value.
_FLAG_VALUE = re.compile(r"^(--?[A-Za-z][\w-]*=).+$")
_SHORT_FLAG_NUMBER = re.compile(r"^(-[A-Za-z])\d+(?:\.\d+)?$")
# A file that holds results or data rather than code: what a run writes or reads, not what it is.
_DATA_EXT = frozenset(
    """
    json jsonl jsonc ndjson csv tsv txt log parquet feather npy npz pkl pickle pt pth bin dat data
    h5 hdf5 h5ad arrow db sqlite sqlite3 zip tar tgz gz bz2 xz zst 7z wav mp3 flac ogg m4a mp4 mkv
    mov avi png jpg jpeg gif webp heic svg pdf model safetensors onnx gguf mlmodel egg whl
    """
    .split()
)
_CODE_EXT = frozenset(
    """
    py pyw pyi rs sh bash zsh fish ts tsx js jsx mjs cjs mts cts lean h c cc cpp cxx hpp hh cs go
    rb php pl pm lua jl r R ipynb java kt kts scala swift m mm s asm sql toml yaml yml xml html htm
    css scss sass vue svelte tex bib proto thrift cud cu cl map
    """
    .split()
)
_PREFIX_WORDS = frozenset({"nice", "env", "command", "exec"})
_PYTHON = re.compile(r"^python(?:\d+(?:\.\d+)*)?$")


def split_command(cmd: Sequence[str] | str) -> list[str]:
    """Tokens of a command line as ``heavy-slot`` logs it: ``args.join(" ")`` cut to 300 bytes.
    A live argv is joined and cut the same way, so the two always agree."""
    text = " ".join(cmd) if not isinstance(cmd, str) else cmd
    return text.encode("utf-8")[:MAX_CMD_BYTES].decode("utf-8", errors="ignore").split()


def command_signature(cmd: Sequence[str] | str) -> str:
    """Signature that matches a job across runs that differ only in numbers and output paths.

    ``surrogate.py 0 out.jsonl 640`` and ``surrogate.py 0.2 other.jsonl 640`` both give
    ``surrogate.py``. What is kept: the executable (by basename), scripts and code files (by
    basename), flags, named targets (``cargo build --release``, ``pytest test_x.py -k slow``).
    What goes: numbers, ``flag=value`` values, files with a data extension (inputs and outputs
    alike; a run cannot tell them apart), directories and other paths that are not code,
    environment assignments and a ``nice`` prefix.
    """
    out: list[str] = []
    for raw in split_command(cmd):
        tok = raw.strip("\"'")
        if not tok or _ASSIGNMENT.match(tok):
            continue
        if not out:
            # `nice -n 10 python x.py` and `FOO=1 uv run x.py`: the prefix is not the job, and
            # neither are its options; the executable is the first word that is none of these.
            if tok in _PREFIX_WORDS or tok.startswith("-") or _NUMBER.match(tok):
                continue
            name = os.path.basename(tok.rstrip("/"))
            out.append("python" if _PYTHON.match(name.lower()) else name)
            continue
        if tok.startswith("-"):
            # `--seed=7` and `-j8` keep their flag and lose the value, so `--seed=1 --seed=2`
            # is one flag. `--with numpy --with scipy` keeps each value it names.
            m = _FLAG_VALUE.match(tok) or _SHORT_FLAG_NUMBER.match(tok)
            tok = m.group(1) if m else tok
            if out and out[-1] == tok:
                continue
            out.append(tok)
            continue
        if _NUMBER.match(tok):
            continue
        base = tok.rstrip("/").rsplit("/", 1)[-1]
        ext = base.rsplit(".", 1)[-1].lower() if "." in base else ""
        if ext and ext in _DATA_EXT:
            continue
        if ext and ext in _CODE_EXT:
            tok = base  # `src/run.py`, `./tests.sh`: the script, not where it sits
        elif "/" in tok or tok.startswith("~"):
            continue  # a directory or file that is not code: an input, an output, a worktree
        out.append(tok)
    return " ".join(out)[:MAX_SIGNATURE_CHARS]


def jobs_log_path(heavy_slot_dir: Path | None = None) -> Path:
    base = heavy_slot_dir or Path(
        os.environ.get("HEAVY_SLOT_DIR") or (Path.home() / ".local/state/heavy-slot")
    )
    return base / "jobs.jsonl"


def load_jobs(path: Path) -> list[dict[str, Any]]:
    """Finished-job rows, oldest first. A torn last line (a job logging while this reads) is skipped."""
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


def _median(values: Sequence[float]) -> float | None:
    return round(float(statistics.median(values)), 1) if values else None


def _upper(values: Sequence[float]) -> float | None:
    # The largest recent run, not the median: one signature covers runs whose size is set by
    # stripped numeric arguments (8 patches vs 640), and with an unspent credit pool a job
    # wrongly sent to Colab costs little while a big job wrongly kept local stalls the Mac.
    return round(float(max(values)), 1) if values else None


@dataclass(frozen=True)
class SizePrediction:
    signature: str | None = None
    predicted_min: float | None = None
    predicted_rss_mb: float | None = None
    samples: int = 0
    # ``history`` (largest recent past run), ``est_min`` (the caller's HEAVY_SLOT_EST_MIN) or ``unknown``.
    source: str = "unknown"


def predict_from_history(
    cmd: Sequence[str] | str,
    rows: Sequence[dict[str, Any]],
    *,
    now: dt.datetime | None = None,
    max_age_days: int = MAX_AGE_DAYS,
) -> SizePrediction:
    """Largest duration and peak memory among recent past runs of the same signature.

    A run counts when it ended normally (``0 <= rc < 128``): a job killed by a signal ran for
    only part of its size, and a lost job (``rc == -1``) has no measured end. ``tree_rss_mb``, the
    peak of the whole process tree, is used when any run recorded it; otherwise ``maxrss_mb``, the
    top process alone, which for a multiprocessing job is one worker's share.
    """
    sig = command_signature(cmd)
    if not sig:
        return SizePrediction(source="unknown")
    ref = now or dt.datetime.now(dt.timezone.utc)
    cutoff = ref - dt.timedelta(days=max_age_days)
    durations: list[float] = []
    tree: list[float] = []
    top: list[float] = []
    matched: list[tuple[float, float, dict[str, Any]]] = []  # (minutes, start, row)
    for row in rows[-4000:]:
        try:
            start = float(row.get("start"))
            end = float(row.get("end"))
            rc = int(row.get("rc"))
        except (TypeError, ValueError):
            continue
        if start > end or rc < 0 or rc >= 128:
            continue
        started = dt.datetime.fromtimestamp(start, dt.timezone.utc)
        if started < cutoff or started > ref + dt.timedelta(hours=1):
            continue
        if command_signature(str(row.get("cmd") or "")) == sig:
            matched.append(((end - start) / 60.0, start, row))
    matched.sort(key=lambda item: item[1])
    matched = matched[-MAX_SAMPLES:]  # the most recent runs
    durations = [minutes for minutes, _start, _row in matched]
    for _minutes, _start, row in matched:
        for key, sink in (("tree_rss_mb", tree), ("maxrss_mb", top)):
            val = row.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
                sink.append(float(val))
    pred_min = _upper(durations)
    if pred_min is None:
        return SizePrediction(signature=sig, source="unknown")
    rss = _upper(tree if tree else top)
    return SizePrediction(
        signature=sig,
        predicted_min=pred_min,
        predicted_rss_mb=rss,
        samples=len(durations),
        source="history",
    )


def predict_size(
    cmd: Sequence[str] | str | None,
    jobs_path: Path | None = None,
    *,
    est_min: float | None = None,
    rows: Sequence[dict[str, Any]] | None = None,
    now: dt.datetime | None = None,
) -> SizePrediction:
    """Prediction for ``cmd``: past runs, else the caller's estimate, else unknown."""
    if not cmd:
        return SizePrediction(source="unknown")
    sig = command_signature(cmd)
    history = predict_from_history(cmd, load_jobs(jobs_path or jobs_log_path()) if rows is None else rows, now=now)
    if history.predicted_min is not None:
        return history
    if est_min is not None and est_min > 0:
        return SizePrediction(signature=sig, predicted_min=round(float(est_min), 1), source="est_min")
    return SizePrediction(signature=sig, source="unknown")
