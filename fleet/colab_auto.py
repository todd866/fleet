"""Automatic bundle, toolchain bootstrap, and return-path sync for ``colab-run auto``.

Packs a worktree (tracked + untracked-not-ignored files under git, or cwd tree
outside git) minus ``colab_guard`` secret/private patterns and ``.git``, runs
the secret-content scan, bootstraps the project's toolchain on Colab, streams
logs live, returns the job's exit code, and syncs new/changed non-build outputs
back into the local worktree without clobbering locally modified files.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import fnmatch
import hashlib
import json
import os
import posixpath
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from typing import Any, Callable, Mapping, Sequence

from fleet.colab import (
    ColabCLI,
    ColabConfig,
    ColabError,
    ColabUnavailableError,
    DEFAULT_ADMISSION_TIMEOUT_S,
    DEFAULT_AUTO_POLL_INTERVAL_S,
    DEFAULT_GPU,
    UsageInfo,
    cli_detail,
    redact_url_queries,
    report_pool_fallback,
    append_ledger,
    generate_job_id,
    job_dir,
    load_ledger,
    pack_files_to_tarball,
    sanitize_job_id,
    save_manifest,
    stop_job,
    utc_now_iso,
)
from fleet.colab_eligible import (
    BUILD_OUTPUT_DIRS,
    colab_deny_dir,
    classify,
    command_path_values,
    home_from_env,
    list_scope_files,
    resolve_job_scope,
    review_script,
    screen_job_scope,
    script_invocation,
    script_marker_dirs,
    script_runtime_env,
    ScriptReview,
    EligibilityResult,
)
from fleet.colab_guard import (
    BudgetGuardError,
    UploadGuardError,
    check_budget_and_floor,
    check_colab_availability,
    check_path_privacy,
    daily_cu_spent,
    is_forbidden_root,
    scan_file_for_secrets,
    validate_gpu_request,
    write_usage_cache,
    record_usage,
)
from fleet.colab_pace import effective_floor_cu
from fleet.colab_pool import Claim, PoolUnavailable, dedicated_runtime, release

def _is_dotgit_segment(seg: str) -> bool:
    """True if ``seg`` could name the repo's .git on this volume.

    Folds case and Unicode normalisation and drops default-ignorable code points (HFS+ ignores
    them, so ".g\u200bit" is ".git"), mirroring git's own is_hfs_dotgit check. Any segment that
    is not plain ASCII after that and still folds to .git is refused too.
    """
    import unicodedata

    folded = unicodedata.normalize("NFKD", seg).casefold()
    folded = "".join(
        ch
        for ch in folded
        if unicodedata.category(ch) not in ("Cf", "Mn", "Cc", "Zs") and ch not in "\u034f\u115f\u1160\u3164\uffa0"
    )
    return folded.rstrip(". ") == ".git" or folded == ".git"


def _safe_return_dir(dest_dir: Path, root: Path) -> bool:
    """True if ``dest_dir`` is a safe place to write a returned file.

    Checked on the nearest existing ancestor BEFORE any directory is created, so nothing is
    made through a symlink. Safe means: its resolved path lies inside ``root``; it does not lie
    inside ``root/.git`` by resolved path; and neither it nor any resolved ancestor up to
    ``root`` is the same directory as ``root/.git`` by device and inode (catches case,
    Unicode and symlink aliasing that string comparison misses).
    """
    existing = dest_dir
    while not existing.exists():
        if existing.parent == existing:
            return False
        existing = existing.parent
    try:
        real = existing.resolve(strict=True)
        real.relative_to(root)
    except (OSError, ValueError):
        return False
    git_dir = root / ".git"
    try:
        real.relative_to(git_dir.resolve())
        return False
    except (OSError, ValueError):
        pass
    try:
        git_st = os.stat(git_dir)
    except OSError:
        return True  # no .git to protect (e.g. a worktree's .git file is checked by name)
    cur = real
    while True:
        try:
            st = os.lstat(cur)
            if (st.st_dev, st.st_ino) == (git_st.st_dev, git_st.st_ino):
                return False
        except OSError:
            return False
        if cur == root or cur.parent == cur:
            return True
        cur = cur.parent


RETURN_EXCLUDE_DIRS = frozenset(
    {
        "target",
        "node_modules",
        ".lake",
        "__pycache__",
        "dist",
        "build",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".git",
    }
)

AUTO_EXIT_SENTINEL = "__COLAB_AUTO_EXIT_CODE__="
AUTO_WATCH_MAC_SLICE_S = 900
AUTO_WATCH_REMOTE_SLICE_MARGIN_S = 120
AUTO_WATCH_REMOTE_SLICE_MIN_S = 30


def remote_auto_watch_slice_s(mac_slice_s: int = AUTO_WATCH_MAC_SLICE_S) -> int:
    """Remote kernel loop budget; ends before the Mac-side ``exec`` hard limit."""
    return max(AUTO_WATCH_REMOTE_SLICE_MIN_S, int(mac_slice_s) - AUTO_WATCH_REMOTE_SLICE_MARGIN_S)


def format_remote_auto_watch(
    *,
    poll_s: int,
    out_dir: str,
    watch_token: str,
    mac_slice_s: int = AUTO_WATCH_MAC_SLICE_S,
) -> str:
    return REMOTE_AUTO_WATCH_TEMPLATE.format(
        poll_s=max(1, int(poll_s)),
        slice_s=remote_auto_watch_slice_s(mac_slice_s),
        sentinel=AUTO_EXIT_SENTINEL,
        out_dir=out_dir,
        watch_token=watch_token,
    )


def stream_auto_watch(
    cli: ColabCLI,
    session: str,
    *,
    out_dir: str,
    poll_interval_s: int,
    out: Any,
    err: Any,
    mac_slice_s: int,
    session_still_usable: Callable[[], bool],
) -> tuple[bool, int | None, bool]:
    """Stream automatic-job logs in bounded slices until the exit sentinel or session loss.

    Returns ``(finished, exit_code, session_lost)``.
    """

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
    dead_checks = 0
    while dead_checks < 3:
        watch_token = secrets.token_hex(16)
        watch_code = format_remote_auto_watch(
            poll_s=poll_interval_s,
            out_dir=out_dir,
            watch_token=watch_token,
            mac_slice_s=mac_slice_s,
        )
        res_w = cli.exec_code_stream(
            session, watch_code, timeout=0, hard_timeout=mac_slice_s, on_stdout=_emit_line
        )
        if res_w.stderr:
            from fleet.colab import redact_url_queries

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
        if session_still_usable():
            dead_checks = 0
            continue
        dead_checks += 1
        if dead_checks >= 3:
            session_lost = True
    return finished, rc, session_lost
# Directories a pool session never empties between jobs: what makes it warm.
POOL_KEEP_DIRS = frozenset({".venv", "venv", ".tox", ".cache", ".uv", ".lake", "target", "node_modules"})


@dataclass
class AutoBundle:
    root: Path
    cwd: Path
    sub_rel: str
    is_git: bool
    kind: str  # JobScope.kind: "git" (tracked files of a project subtree), "state", or "plain"
    project_rel: str  # the job's project root inside the bundle ("" when it is the root)
    files: list[str]
    excluded_files: list[str]
    raw_bytes: int
    tar_bytes: int
    tar_path: Path
    pre_manifest: dict[str, dict[str, Any]]
    local_baseline: dict[str, dict[str, Any]]
    pre_manifest_path: Path
    tmpdir: tempfile.TemporaryDirectory[str]
    # A delta pack for a pool session (``prepare_auto_bundle(delta_from=...)``).
    removed: list[str] = field(default_factory=list)
    delta_from_sync: bool = False
    packed: list[str] = field(default_factory=list)  # what the tar holds: every file, or the delta
    git_root: Path | None = None  # the worktree the job's repository lives in

    def cleanup(self) -> None:
        self.tmpdir.cleanup()


@dataclass
class AutoRunResult:
    job_id: str
    session: str
    gpu: str
    exit_code: int
    finished: bool
    reason: str
    bytes_uploaded: int
    bytes_downloaded: int
    returned_files: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    cu_spent: float = 0.0
    balance_after_cu: float | None = None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def build_file_manifest(root: Path, rel_files: Sequence[str]) -> dict[str, dict[str, Any]]:
    manifest: dict[str, dict[str, Any]] = {}
    for rel in sorted(set(rel_files)):
        fp = root / rel
        try:
            st = fp.stat()
            digest = sha256_file(fp)
        except OSError:
            continue
        manifest[rel] = {"size": st.st_size, "sha256": digest}
    return manifest


def _normalize_pull_paths(pull_paths: Sequence[str]) -> list[str]:
    out: list[str] = []
    for raw in pull_paths:
        p = str(raw).strip().strip("/")
        if not p:
            continue
        if Path(p).is_absolute() or ".." in Path(p).parts:
            raise UploadGuardError(f"--pull path must be relative inside the worktree: {raw!r}")
        out.append(Path(p).as_posix())
    return sorted(set(out))


def _is_covered_by_pull(rel_posix: str, pull_paths: Sequence[str]) -> bool:
    for p in pull_paths:
        if rel_posix == p or rel_posix.startswith(p + "/"):
            return True
    return False


def prepare_auto_bundle(
    cwd: Path,
    cfg: ColabConfig,
    *,
    pull_paths: Sequence[str] = (),
    command: Sequence[str] = (),
    home: Path | None = None,
    delta_from: Mapping[str, dict[str, Any]] | None = None,
) -> AutoBundle:
    """Collect, filter, scan, manifest, and pack a job's upload scope for ``colab-run auto``.

    The scope is the one ``classify`` approved for the same command (``resolve_job_scope``)
    and it passes the same private-data and size screen, so routing and packing agree.

    ``delta_from`` is the manifest a pool session's tree was last synced to: only the files
    that differ from it are packed (``removed`` names the rest), and ``pre_manifest`` stays
    the whole upload set.
    """
    cwd_resolved = cwd.resolve()
    resolved_home = home or Path.home().resolve()
    cmd_list = list(command or ())
    base_values = command_path_values(cmd_list)
    scope, scope_err = resolve_job_scope(cwd_resolved, base_values, home=resolved_home, allow_plain=True)
    if scope is None:
        raise UploadGuardError(f"refusing upload: {scope_err}")

    # A script run by path must be in the upload and passes the same rules as in routing; a path
    # it names inside the worktree widens the scope exactly as routing widened it.
    inv = script_invocation(cmd_list)
    if inv is not None and inv.refusal is None:
        outcome = review_script(
            inv, scope, cwd_resolved, resolved_home, cfg,
            extra_tools=frozenset(cfg.auto_extra_tools), deny_tools=frozenset(cfg.auto_deny_tools),
        )
        if not isinstance(outcome, ScriptReview):
            raise UploadGuardError(f"refusing upload: {outcome.reason}")
        widened, _ = resolve_job_scope(
            cwd_resolved, base_values + list(outcome.path_values), home=resolved_home, allow_plain=True
        )
        if widened is not None:
            scope = widened

    root = scope.root
    is_git = scope.is_git

    root_err = is_forbidden_root(root, extra_deny_roots=cfg.deny_roots, home=resolved_home)
    if root_err:
        raise UploadGuardError(root_err)
    deny_dir = colab_deny_dir(scope)
    if deny_dir is not None:
        raise UploadGuardError(f"refusing upload: {scope.noun} contains .colab-deny in {deny_dir}")
    refusal = screen_job_scope(scope, cfg)
    if refusal is not None:
        raise UploadGuardError(f"refusing upload: {refusal.reason}")

    norm_pulls = _normalize_pull_paths(pull_paths)

    included: list[str] = []
    excluded: list[str] = []
    raw_bytes = 0
    max_bytes = int(max(0.0, cfg.auto_max_bundle_mb) * 1024 * 1024)

    for fp, rel in list_scope_files(scope):
        if any(_is_dotgit_segment(seg) for seg in Path(rel).parts):
            excluded.append(rel)
            continue
        try:
            real_target = fp.resolve(strict=True)
            real_target.relative_to(root)
        except (OSError, ValueError):
            excluded.append(rel)
            continue
        if not real_target.is_file():
            continue
        real_rel = real_target.relative_to(root).as_posix()

        # Exclude colab_guard secret & private patterns automatically
        if (
            check_path_privacy(rel, extra_deny_patterns=cfg.deny_patterns) is not None
            or check_path_privacy(real_rel, extra_deny_patterns=cfg.deny_patterns) is not None
        ):
            excluded.append(rel)
            continue

        # Secret content scan still refuses embedded credentials in source files
        rule = scan_file_for_secrets(real_target)
        if rule:
            raise UploadGuardError(
                f"refusing upload: {rel!r} matched secret content rule {rule!r}"
            )

        try:
            st_size = real_target.stat().st_size
        except OSError:
            continue
        raw_bytes += st_size
        if max_bytes > 0 and raw_bytes > max_bytes:
            raise UploadGuardError(
                f"refusing upload: bundle size exceeds {cfg.auto_max_bundle_mb:g} MB cap"
            )
        included.append(rel)

    if not included:
        raise UploadGuardError("auto bundle matched zero files to upload")

    pre_manifest = build_file_manifest(root, included)
    local_baseline = dict(pre_manifest)

    # Also record pre-upload baseline for any existing local files under --pull
    for p_rel in norm_pulls:
        target = root / p_rel
        if target.is_file():
            try:
                local_baseline.setdefault(
                    p_rel,
                    {"size": target.stat().st_size, "sha256": sha256_file(target)},
                )
            except OSError:
                pass
        elif target.is_dir():
            for child in target.rglob("*"):
                if child.is_file():
                    try:
                        c_rel = child.relative_to(root).as_posix()
                        local_baseline.setdefault(
                            c_rel,
                            {"size": child.stat().st_size, "sha256": sha256_file(child)},
                        )
                    except OSError:
                        pass

    tmpdir = tempfile.TemporaryDirectory(prefix="colab_auto_")
    tmp_path = Path(tmpdir.name)
    to_pack = included
    removed: list[str] = []
    if delta_from:
        to_pack = [rel for rel in included if delta_from.get(rel) != pre_manifest.get(rel)]
        removed = sorted(set(delta_from) - set(included))
    try:
        tar_path = tmp_path / "job.tar.gz"
        pack_files_to_tarball(root, to_pack, tar_path)
        tar_bytes = tar_path.stat().st_size
        pre_manifest_path = tmp_path / "pre_manifest.json"
        pre_manifest_path.write_text(
            json.dumps(pre_manifest, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return AutoBundle(
            root=root,
            cwd=cwd_resolved,
            sub_rel=scope.sub_rel,
            is_git=is_git,
            kind=scope.kind,
            project_rel=scope.project_root.relative_to(root).as_posix()
            if scope.project_root != root
            else "",
            files=included,
            excluded_files=excluded,
            raw_bytes=raw_bytes,
            tar_bytes=tar_bytes,
            tar_path=tar_path,
            pre_manifest=pre_manifest,
            local_baseline=local_baseline,
            pre_manifest_path=pre_manifest_path,
            tmpdir=tmpdir,
            removed=removed,
            delta_from_sync=delta_from is not None,
            packed=list(to_pack),
            git_root=scope.git_root,
        )
    except Exception:
        tmpdir.cleanup()
        raise


def _script_bootstrap_args(
    cmd_list: Sequence[str], cwd: Path, env: Mapping[str, str], cfg: ColabConfig, sub_rel: str
) -> dict[str, Any]:
    """For a command that runs a script by path: its shell, and the directories it can be in
    when it runs a command (relative to the bundle root). Empty for every other command."""
    inv = script_invocation(cmd_list)
    if inv is None or inv.refusal is not None:
        return {}
    dirs = script_marker_dirs(cmd_list, cwd.resolve(), home_from_env(env), cfg)
    rel_dirs = [
        posixpath.normpath(posixpath.join(sub_rel, d)) if sub_rel else posixpath.normpath(d) or "."
        for d in dirs
    ]
    return {"script_dirs": [d for d in rel_dirs if d and d != "."], "shell": inv.shell}


def normalize_remote_command(cmd: Sequence[str]) -> list[str]:
    """Rewrite macOS-specific absolute tool paths in ``cmd[0]`` to Linux-portable tool names."""
    if not cmd:
        return []
    out = list(cmd)
    exe = out[0]
    if not exe.startswith("/"):
        return out
    home_str = str(Path.home().resolve())
    macos_prefixes = (
        "/opt/homebrew/",
        "/usr/local/",
        "/Library/Frameworks/",
        f"{home_str}/.cargo/bin/",
        f"{home_str}/.elan/bin/",
        f"{home_str}/.local/bin/",
        f"{home_str}/.nvm/",
        f"{home_str}/.pyenv/",
    )
    if any(exe.startswith(pref) for pref in macos_prefixes):
        name = Path(exe).name
        if re.match(r"^python3\.\d+$", name):
            name = "python3"
        out[0] = name
    return out


POOL_LAKE_ARTIFACT_CACHE_DIR = "/content/pool/lake-cache"
ONE_SHOT_LAKE_ARTIFACT_CACHE_DIR = "/content/lake-cache"


def is_development_lean_command(cmd: Sequence[str]) -> bool:
    """True when the job command is itself a Lean build (first word ``lake`` or ``lean``)."""
    if not cmd:
        return False
    return normalize_remote_command(cmd)[0] in ("lake", "lean")


def lake_artifact_env_overrides(cmd: Sequence[str], cfg: ColabConfig, *, pool: bool) -> tuple[dict[str, str], bool]:
    """Per-job Lake cache variables for the Colab supervisor. Returns ``(env, artifact_cache)``."""
    use_cache = bool(cfg.lean_dev_artifact_cache and is_development_lean_command(cmd))
    if use_cache:
        return (
            {
                "LAKE_ARTIFACT_CACHE": "true",
                "LAKE_CACHE_DIR": POOL_LAKE_ARTIFACT_CACHE_DIR if pool else ONE_SHOT_LAKE_ARTIFACT_CACHE_DIR,
            },
            True,
        )
    return {"LAKE_ARTIFACT_CACHE": "false"}, False


def merge_lake_artifact_env(
    base: Mapping[str, str], cmd: Sequence[str], cfg: ColabConfig, *, pool: bool,
) -> tuple[dict[str, str], bool]:
    """Merge Lake cache overrides into ``base``; non-development jobs clear ``LAKE_CACHE_DIR``."""
    merged = dict(base)
    overrides, use_cache = lake_artifact_env_overrides(cmd, cfg, pool=pool)
    merged.update(overrides)
    if not use_cache:
        merged.pop("LAKE_CACHE_DIR", None)
    return merged, use_cache


def lake_cache_max_bytes(cfg: ColabConfig) -> int:
    return max(0, int(cfg.lean_dev_artifact_cache_max_gb * (1024**3)))


def _uses_mathlib(root: Path, lake_dir: str, included: set[str] | None) -> bool:
    for name in ("lake-manifest.json", "lakefile.toml", "lakefile.lean"):
        rel = Path(lake_dir) / name
        if included is not None and rel.as_posix() not in included:
            continue
        try:
            source = (root / rel).read_text(encoding="utf-8")
            if name == "lake-manifest.json":
                deps = json.loads(source).get("packages", [])
            elif name == "lakefile.toml":
                deps = tomllib.loads(source).get("require", [])
            else:
                return bool(re.search(r'^\s*require\s+(?:"[^"]+"\s*/\s*)?"?mathlib\b', source, re.M))
            if any(isinstance(dep, dict) and dep.get("name") == "mathlib" for dep in deps):
                return True
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return False


def detect_bootstrap_steps(
    root: Path,
    sub_rel: str,
    toolchain: set[str],
    project_rel: str = "",
    *,
    script_dirs: Sequence[str] = (),
    shell: str | None = None,
    included: set[str] | None = None,
    require_mathlib_cache: bool = False,
) -> list[dict[str, str]]:
    """Return ordered remote bootstrap steps from repo markers and classified toolchain.

    Each step is ``{"name": str, "cwd": rel_dir_str, "script": bash_snippet}``. Markers are
    read from the job's directory (``sub_rel``) first, then its project root
    (``project_rel``), then the bundle root, then each directory in ``script_dirs``: where a
    script run by path can be when it runs a command. ``shell`` is that script's shell.
    """
    steps: list[dict[str, str]] = []
    search_dirs: list[tuple[str, Path]] = [("", root)]
    for rel_dir in (project_rel, sub_rel, *script_dirs):
        if rel_dir and not any(seen == rel_dir for seen, _ in search_dirs):
            search_dirs.append((rel_dir, root / rel_dir))

    def find_marker(names: Sequence[str]) -> tuple[str, Path] | None:
        # Prefer the job's directory, then its project root, then the bundle root
        for rel_dir, dpath in reversed(search_dirs):
            for nm in names:
                cand = dpath / nm
                if (included is None or cand.relative_to(root).as_posix() in included) and cand.is_file():
                    return rel_dir, cand
        return None

    # 1. Rust (Cargo.toml or rust toolchain)
    cargo_hit = find_marker(("Cargo.toml",))
    if cargo_hit is not None or "rust" in toolchain:
        steps.append(
            {
                "name": "rustup-minimal",
                "cwd": "",
                "script": (
                    'export PATH="$HOME/.cargo/bin:$PATH"; '
                    'if ! command -v cargo >/dev/null 2>&1; then '
                    "curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs "
                    "| sh -s -- -y --profile minimal --default-toolchain stable --no-modify-path; "
                    "fi"
                ),
            }
        )

    # 2. Lean / Lake (lakefile.lean, lakefile.toml, lean-toolchain, or lean toolchain)
    lean_hit = find_marker(("lakefile.lean", "lakefile.toml", "lean-toolchain"))
    tc_hit = find_marker(("lean-toolchain",))
    if lean_hit is not None or "lean" in toolchain:
        tc_install = ""
        if tc_hit is not None:
            rel_tc = (Path(tc_hit[0]) / "lean-toolchain").as_posix() if tc_hit[0] else "lean-toolchain"
            tc_install = (
                f'tc=$(tr -d "[:space:]" < {shlex.quote(rel_tc)}); '
                'if [ -n "$tc" ]; then elan toolchain install "$tc"; elan default "$tc"; fi; '
            )
        # Mathlib projects: fetch the prebuilt Mathlib oleans instead of compiling Mathlib from
        # source (hours on a Colab CPU; a 4 Dec 2026 test spent 50 min and was still building).
        lake_dir = lean_hit[0] if lean_hit is not None else ""
        if _uses_mathlib(root, lake_dir, included):
            tc_install += f"( cd {shlex.quote('./' + lake_dir)} && lake exe cache get )"
            if not require_mathlib_cache:
                tc_install += " || echo 'colab-run: mathlib cache get failed; lake will build from source'"
            tc_install += "; "
        steps.append(
            {
                "name": "elan-lean",
                "cwd": "",
                "script": (
                    'set -eo pipefail; export PATH="$HOME/.elan/bin:$PATH"; '
                    'if ! command -v elan >/dev/null 2>&1; then '
                    "curl -sSf https://raw.githubusercontent.com/leanprover/elan/master/elan-init.sh "
                    "| sh -s -- -y --no-modify-path --default-toolchain none; "
                    "fi; "
                    + tc_install
                ),
            }
        )

    # 3. Python (uv, requirements.txt, pyproject.toml)
    req_hit = find_marker(("requirements.txt",))
    pyproj_hit = find_marker(("pyproject.toml",))
    if "uv" in toolchain:
        steps.append(
            {
                "name": "uv-install",
                "cwd": "",
                "script": (
                    'if ! command -v uv >/dev/null 2>&1; then '
                    "python3 -m pip install -q uv; "
                    "fi"
                ),
            }
        )
    if req_hit is not None:
        rel_dir, _ = req_hit
        req_rel = (Path(rel_dir) / "requirements.txt").as_posix() if rel_dir else "requirements.txt"
        if "uv" in toolchain:
            cmd_str = f"uv pip install --system -q -r /content/work/{req_rel}"
        else:
            cmd_str = f"python3 -m pip install -q -r /content/work/{req_rel}"
        steps.append({"name": "python-requirements", "cwd": rel_dir, "script": cmd_str})
    elif pyproj_hit is not None and "uv" not in toolchain:
        rel_dir, pp = pyproj_hit
        try:
            txt = pp.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            txt = ""
        if "[project]" in txt or "[build-system]" in txt:
            target_dir = f"/content/work/{rel_dir}" if rel_dir else "/content/work"
            steps.append(
                {
                    "name": "python-pyproject",
                    "cwd": rel_dir,
                    "script": f"python3 -m pip install -q -e {target_dir}",
                }
            )

    # 4. Node / pnpm
    pnpm_hit = find_marker(("pnpm-lock.yaml",))
    npm_hit = find_marker(("package-lock.json",))
    if pnpm_hit is not None or "pnpm" in toolchain:
        rel_dir = pnpm_hit[0] if pnpm_hit is not None else sub_rel
        install_cmd = "pnpm install --frozen-lockfile" if pnpm_hit is not None else "true"
        steps.append(
            {
                "name": "pnpm-install",
                "cwd": rel_dir,
                "script": (
                    'if ! command -v pnpm >/dev/null 2>&1; then '
                    "npm install -g pnpm --no-audit --no-fund; "
                    f"fi && {install_cmd}"
                ),
            }
        )
    elif npm_hit is not None:
        steps.append(
            {
                "name": "npm-ci",
                "cwd": npm_hit[0],
                "script": "npm ci --no-audit --no-fund",
            }
        )

    # 5. Project-specific .colab-run-setup
    if (root / ".colab-run-setup").is_file():
        steps.append(
            {
                "name": "colab-run-setup",
                "cwd": "",
                "script": "bash /content/work/.colab-run-setup",
            }
        )

    # 6. A script run with zsh needs zsh; the Colab image has bash and sh only.
    if shell == "zsh":
        steps.append(
            {
                "name": "zsh-install",
                "cwd": "",
                "script": "if ! command -v zsh >/dev/null 2>&1; then apt-get install -y -qq zsh; fi",
            }
        )

    return steps


REMOTE_AUTO_SUPERVISOR_SRC = r'''import json, os, shutil, subprocess, sys

# One-shot jobs start with no argument and use /content/work and /content/out. A pool session
# (fleet.colab_pool) names its own job file, work tree and output directory.
cfg = json.load(open(sys.argv[1] if len(sys.argv) > 1 else "/content/_colab_auto_cfg.json", encoding="utf-8"))
work_root = cfg.get("work_root") or "/content/work"
out_dir = cfg.get("out_dir") or "/content/out"
log_path = os.path.join(out_dir, "run.log")
rc_path = os.path.join(out_dir, "exit_code")

env = dict(os.environ)
home = env.get("HOME", "/root")
extra_bins = [
    os.path.join(home, ".cargo", "bin"),
    os.path.join(home, ".elan", "bin"),
    os.path.join(home, ".local", "bin"),
]
env["PATH"] = ":".join(extra_bins + [env.get("PATH", "/usr/bin:/bin")])
env["PYTHONUNBUFFERED"] = "1"
env["COLAB_RUN_JOB"] = cfg["job_id"]
env["COLAB_RUN_OUT"] = out_dir
env["COLAB_RUN_GPU"] = "1" if cfg.get("has_gpu") else "0"

def _lake_cache_bytes(path):
    total = 0
    for dirpath, _, filenames in os.walk(path):
        for fn in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, fn))
            except OSError:
                pass
    return total


def _enforce_lake_artifact_cache(env, cfg):
    if env.get("LAKE_ARTIFACT_CACHE") == "true":
        cache_dir = env.get("LAKE_CACHE_DIR")
        max_b = int(cfg.get("lake_cache_max_bytes") or 0)
        if cache_dir and max_b > 0 and os.path.isdir(cache_dir):
            size = _lake_cache_bytes(cache_dir)
            if size > max_b:
                shutil.rmtree(cache_dir, ignore_errors=True)
                print(f"[colab-auto] removed Lake artifact cache at {cache_dir} ({size} bytes > {max_b})", flush=True)
        return
    env["LAKE_ARTIFACT_CACHE"] = "false"
    env.pop("LAKE_CACHE_DIR", None)


def _apply_colab_env(env, cfg, out_dir):
    """Export interpreter overrides and write the rewrite trap. The script file is not edited.

    Returns the trap path, or "" when the script assigns no macOS python path. The trap runs
    before each command and rewrites a variable only while it still holds that path.
    """
    for key, value in (cfg.get("env_overrides") or {}).items():
        if isinstance(key, str) and key and isinstance(value, str):
            env[key] = value
    _enforce_lake_artifact_cache(env, cfg)
    fix = cfg.get("interpreter_fix") or {}
    lines = ["_colab_interpreter_fix() {"]
    for name, path in fix.items():
        if not isinstance(name, str) or not name.replace("_", "A").isalnum():
            continue
        if not isinstance(path, str) or not path.startswith("/"):
            continue
        quoted = "'" + path.replace("'", "'\\''") + "'"
        lines.append('  if [ "${%s-}" = %s ]; then %s=python3; fi' % (name, quoted, name))
    if len(lines) == 1:
        return ""
    lines.append("  return 0")
    lines.append("}")
    lines.append("trap _colab_interpreter_fix DEBUG")
    path = os.path.join(out_dir, "interpreter-fix.sh")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return path

rc = 0
with open(log_path, "a", encoding="utf-8", buffering=1) as log:
    for step in cfg.get("bootstrap_steps", []):
        step_name = step["name"]
        step_rel = step.get("cwd") or ""
        step_cwd = os.path.join(work_root, step_rel) if step_rel else work_root
        log.write(f"[colab-auto] bootstrap: {step_name}\n")
        log.flush()
        proc = subprocess.Popen(
            ["bash", "-c", step["script"]],
            cwd=step_cwd,
            stdout=log,
            stderr=subprocess.STDOUT,
            env=env,
        )
        rc = proc.wait()
        if rc != 0:
            log.write(f"[colab-auto] bootstrap {step_name} failed (exit {rc})\n")
            log.flush()
            break

    if rc == 0:
        bash_env = _apply_colab_env(env, cfg, out_dir)
        if bash_env:
            env["BASH_ENV"] = bash_env
        sub_rel = cfg.get("sub_rel") or ""
        work_cwd = os.path.join(work_root, sub_rel) if sub_rel else work_root
        try:
            proc = subprocess.Popen(
                cfg["cmd"],
                cwd=work_cwd,
                stdout=log,
                stderr=subprocess.STDOUT,
                env=env,
            )
        except OSError as exc:
            print(exc, file=log)
            rc = 127 if isinstance(exc, FileNotFoundError) else 126
        else:
            with open(os.path.join(out_dir, "child_pid"), "w", encoding="utf-8") as pf:
                pf.write(str(proc.pid))
            rc = proc.wait()

if cfg.get("submit_root"):
    # Only the allow-listed input tree is disposable. Outputs, checkpoints and the
    # shared build cache belong to their respective job and repository.
    for name in ("work", "out", "checkpoints"):
        alias = os.path.join("/content", name)
        if os.path.islink(alias) and os.readlink(alias) == os.path.join(cfg["submit_root"], name):
            os.unlink(alias)
    shutil.rmtree(work_root, ignore_errors=True)

tmp_rc = rc_path + ".tmp"
with open(tmp_rc, "w", encoding="utf-8") as rf:
    rf.write(str(rc) + "\n")
os.replace(tmp_rc, rc_path)
sys.exit(rc)
'''


REMOTE_AUTO_LAUNCH_TEMPLATE = r'''
import json, os, shutil, subprocess, sys, tarfile

CFG = {cfg_json!r}
SUP_SRC = {sup_src!r}

shutil.rmtree("/content/work", ignore_errors=True)
os.makedirs("/content/work", exist_ok=True)
os.makedirs("/content/out", exist_ok=True)
with tarfile.open("/content/job.tar.gz", "r:gz") as tf:
    tf.extractall("/content/work", filter="data")

has_gpu = shutil.which("nvidia-smi") is not None and subprocess.run(
    ["nvidia-smi"], capture_output=True
).returncode == 0

cfg_obj = json.loads(CFG)
cfg_obj["has_gpu"] = has_gpu
with open("/content/_colab_auto_cfg.json", "w", encoding="utf-8") as cf:
    json.dump(cfg_obj, cf)

with open("/content/_colab_auto_supervisor.py", "w", encoding="utf-8") as sf:
    sf.write(SUP_SRC)

for stale in ("/content/out/exit_code", "/content/out/.watch_offset", "/content/out/run.log"):
    try:
        os.unlink(stale)
    except OSError:
        pass

sup = subprocess.Popen(
    [sys.executable, "/content/_colab_auto_supervisor.py"],
    cwd="/content/work",
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    start_new_session=True,
)
with open("/content/out/pid", "w", encoding="utf-8") as pf:
    pf.write(str(sup.pid))
print(f"started pid={{sup.pid}} gpu={{int(has_gpu)}}")
'''


REMOTE_AUTO_WATCH_TEMPLATE = r'''
import os, sys, time
POLL_S = {poll_s!r}
SLICE_S = {slice_s!r}
SENTINEL = {sentinel!r}
OUT_DIR = {out_dir!r}
WATCH_TOKEN = {watch_token!r}
pid_path = os.path.join(OUT_DIR, "pid")
log_path = os.path.join(OUT_DIR, "run.log")
rc_path = os.path.join(OUT_DIR, "exit_code")
off_path = os.path.join(OUT_DIR, ".watch_offset")
token_path = os.path.join(OUT_DIR, ".watch_token")

if not os.path.exists(pid_path):
    print("MISSING_PID", flush=True)
    raise SystemExit(2)

pid = open(pid_path, encoding="utf-8").read().strip()

def alive(p):
    try:
        stat_txt = open(f"/proc/{{p}}/stat", encoding="utf-8").read()
        state = stat_txt.split(")")[-1].split()[0]
        return state not in ("Z", "X")
    except OSError:
        return False

def token_ok():
    try:
        return open(token_path, encoding="utf-8").read().strip() == WATCH_TOKEN
    except OSError:
        return False

with open(token_path, "w", encoding="utf-8") as tf:
    tf.write(WATCH_TOKEN)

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
    txt = chunk.decode("utf-8", errors="replace")
    if txt:
        sys.stdout.write(txt)
        sys.stdout.flush()
    with open(off_path, "w", encoding="utf-8") as of:
        of.write(str(size))
    return size, True

deadline = time.monotonic() + float(SLICE_S)
while alive(pid) and time.monotonic() < deadline:
    if not token_ok():
        raise SystemExit(0)
    offset, _ = flush_new_log(offset)
    time.sleep(POLL_S)

if not token_ok():
    raise SystemExit(0)

if alive(pid):
    flush_new_log(offset)
    raise SystemExit(0)

offset, _ = flush_new_log(offset)
rc = open(rc_path, encoding="utf-8").read().strip() if os.path.exists(rc_path) else "unknown"
sys.stdout.write(f"\n{{SENTINEL}}{{rc}}\n")
sys.stdout.flush()
'''


REMOTE_AUTO_PACK_RETURN_TEMPLATE = r'''
import fnmatch, hashlib, json, os, tarfile

EXCLUDE_DIRS = set({exclude_dirs!r})
PULL_PATHS = list({pull_paths!r})
WORK_ROOT = {work_root!r}
MANIFEST_PATH = {manifest_path!r}
# A pool session returns its tree to the synced state: files the job left outside the build
# directories go once they are packed.
CLEANUP = {cleanup!r}
KEEP_DIRS = set({keep_dirs!r})

pre = json.load(open(MANIFEST_PATH, encoding="utf-8"))

def is_pulled(rel):
    for p in PULL_PATHS:
        if rel == p or rel.startswith(p + "/"):
            return True
    return False

def pull_needs_dir(rel_dir):
    for p in PULL_PATHS:
        if p == rel_dir or p.startswith(rel_dir + "/") or rel_dir.startswith(p + "/"):
            return True
    return False

gitignore_pats = []
gi_path = os.path.join(WORK_ROOT, ".gitignore")
if os.path.isfile(gi_path):
    for raw in open(gi_path, encoding="utf-8", errors="ignore"):
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("!"):
            continue
        gitignore_pats.append(line.rstrip("/"))

def ignored_by_gitignore(rel):
    parts = rel.split("/")
    for pat in gitignore_pats:
        p = pat.lstrip("/")
        if "/" in p:
            if fnmatch.fnmatch(rel, p) or rel.startswith(p + "/"):
                return True
        else:
            if any(fnmatch.fnmatch(seg, p) for seg in parts):
                return True
    return False

def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            b = fh.read(65536)
            if not b:
                break
            h.update(b)
    return h.hexdigest()

changed = []
work_root = WORK_ROOT
for dirpath, dirnames, filenames in os.walk(work_root, followlinks=False):
    rel_dir = os.path.relpath(dirpath, work_root).replace(os.sep, "/")
    if rel_dir == ".":
        rel_dir = ""
    kept_dirs = []
    for d in sorted(dirnames):
        child_rel = f"{{rel_dir}}/{{d}}" if rel_dir else d
        if d in EXCLUDE_DIRS and not pull_needs_dir(child_rel):
            continue
        kept_dirs.append(d)
    dirnames[:] = kept_dirs

    for fn in sorted(filenames):
        fp = os.path.join(dirpath, fn)
        if os.path.islink(fp) or not os.path.isfile(fp):
            continue
        rel = f"{{rel_dir}}/{{fn}}" if rel_dir else fn
        pulled = is_pulled(rel)
        if not pulled:
            if any(seg in EXCLUDE_DIRS for seg in rel.split("/")[:-1]):
                continue
            if ignored_by_gitignore(rel):
                continue
        st = os.stat(fp)
        prev = pre.get(rel)
        same = prev is not None and prev.get("size") == st.st_size and prev.get("sha256") == file_sha256(fp)
        if same:
            continue
        if CLEANUP and not any(seg in KEEP_DIRS for seg in rel.split("/")[:-1]):
            os.unlink(fp)
            continue
        changed.append((rel, fp))

tar_out = "/content/return.tar.gz"
with tarfile.open(tar_out, "w:gz") as tf:
    for rel, fp in changed:
        tf.add(fp, arcname=rel, recursive=False)

sz = os.path.getsize(tar_out)
print(f"RETURN_PACKED count={{len(changed)}} bytes={{sz}}")
'''


def pack_return_code(
    *, pull_paths: Sequence[str], work_root: str, manifest_path: str, cleanup: bool = False
) -> str:
    """The remote code that packs the job's new and changed files.

    ``cleanup`` (a pool session) also removes what the job left outside the build directories
    once it is packed, so the tree returns to the state it was synced to.
    """
    return REMOTE_AUTO_PACK_RETURN_TEMPLATE.format(
        exclude_dirs=sorted(RETURN_EXCLUDE_DIRS),
        pull_paths=list(pull_paths),
        work_root=work_root,
        manifest_path=manifest_path,
        cleanup=bool(cleanup),
        keep_dirs=sorted(RETURN_EXCLUDE_DIRS | POOL_KEEP_DIRS),
    )


def _filter_git_ignored(root: Path, rel_paths: Sequence[str]) -> set[str]:
    """Return the subset of ``rel_paths`` ignored by git in ``root``."""
    if not rel_paths:
        return set()
    payload = ("\x00".join(rel_paths) + "\x00").encode("utf-8", errors="surrogateescape")
    proc = subprocess.run(
        ["git", "-C", str(root), "check-ignore", "--stdin", "-z"],
        input=payload,
        capture_output=True,
        check=False,
    )
    if proc.returncode not in (0, 1):
        return set()
    ignored = {
        item
        for item in proc.stdout.decode("utf-8", errors="surrogateescape").split("\x00")
        if item
    }
    return ignored


def unpack_auto_return(
    tar_path: Path,
    root: Path,
    local_baseline: dict[str, dict[str, Any]],
    *,
    is_git: bool,
    pull_paths: Sequence[str] = (),
    warn_stream: Any = None,
) -> tuple[list[str], list[str]]:
    """Unpack changed/new files from ``tar_path`` into ``root``.

    Excludes build-output directories and git-ignored paths unless named in ``pull_paths``.
    Never overwrites a local file that changed locally since upload: writes ``<file>.colab``
    and warns instead.

    Returns ``(written_paths, conflict_paths)``.
    """
    err = warn_stream if warn_stream is not None else sys.stderr
    resolved_root = root.resolve()
    norm_pulls = _normalize_pull_paths(pull_paths)

    entries: list[tuple[str, bytes, int]] = []
    with tarfile.open(tar_path, "r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            raw_name = member.name
            while raw_name.startswith("./"):
                raw_name = raw_name[2:]
            raw_name = raw_name.lstrip("/")
            if not raw_name:
                continue
            p_rel = Path(raw_name)
            if p_rel.is_absolute() or ".." in p_rel.parts:
                continue
            rel = p_rel.as_posix()
            pulled = _is_covered_by_pull(rel, norm_pulls)
            # Never write into .git, in any letter case (macOS volumes ignore case, so ".GIT/hooks"
            # is ".git/hooks"), whether or not the path was pulled: a returned hook would run locally.
            if any(_is_dotgit_segment(seg) for seg in p_rel.parts):
                continue
            if not pulled and any(seg.casefold() in RETURN_EXCLUDE_DIRS for seg in p_rel.parts[:-1]):
                continue
            fh = tf.extractfile(member)
            if fh is None:
                continue
            data = fh.read()
            entries.append((rel, data, member.mode))

    if not entries:
        return [], []

    # Authoritative local .gitignore filtering for non-pulled paths
    ignored_set: set[str] = set()
    if is_git:
        to_check = [rel for rel, _, _ in entries if not _is_covered_by_pull(rel, norm_pulls)]
        ignored_set = _filter_git_ignored(resolved_root, to_check)

    written: list[str] = []
    conflicts: list[str] = []

    for rel, data, mode in entries:
        if rel in ignored_set and not _is_covered_by_pull(rel, norm_pulls):
            continue
        dest = resolved_root / rel
        # Ensure destination resolves inside worktree (even if intermediate dir is a symlink)
        # Check before creating anything, then again once the directories exist.
        if not _safe_return_dir(dest.parent, resolved_root):
            continue
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        if not _safe_return_dir(dest.parent, resolved_root):
            continue
        if dest.is_symlink():
            continue  # never write through a symlinked file

        local_changed = False
        if rel in local_baseline:
            base = local_baseline[rel]
            if not dest.exists():
                local_changed = True
            else:
                try:
                    cur_size = dest.stat().st_size
                    cur_sha = sha256_file(dest)
                    if cur_size != base.get("size") or cur_sha != base.get("sha256"):
                        local_changed = True
                except OSError:
                    local_changed = True
        elif dest.exists():
            try:
                if dest.read_bytes() != data:
                    local_changed = True
                else:
                    # Identical content already present locally
                    continue
            except OSError:
                local_changed = True

        # The remote cannot grant the executable bit: keep it only where it already was locally
        # or where the caller explicitly pulled the path.
        locally_exec = dest.exists() and os.access(dest, os.X_OK)
        file_mode = 0o755 if (mode & 0o111) and (locally_exec or _is_covered_by_pull(rel, norm_pulls)) else 0o644
        if local_changed:
            conflict_dest = Path(str(dest) + ".colab")
            tmp_p = conflict_dest.with_name(conflict_dest.name + ".tmp")
            tmp_p.write_bytes(data)
            os.chmod(tmp_p, file_mode)
            os.replace(tmp_p, conflict_dest)
            conflict_rel = rel + ".colab"
            conflicts.append(conflict_rel)
            print(
                f"colab-run auto: local file changed since upload; wrote {conflict_rel} instead of overwriting {rel}",
                file=err,
                flush=True,
            )
        else:
            tmp_p = dest.with_name(dest.name + ".colab-tmp")
            tmp_p.write_bytes(data)
            os.chmod(tmp_p, file_mode)
            os.replace(tmp_p, dest)
            written.append(rel)

    return written, conflicts


def _check_auto_availability(
    cli: ColabCLI,
    cfg: ColabConfig,
    *,
    job_id: str,
    gpu: str,
    floor_cu: float | None = None,
    daily_budget_cu: float | None = None,
    estimated_cu: float = 0.0,
    reason: str = "auto",
) -> UsageInfo:
    """Verify GPU opt-in, live usage/auth, session limit, floor, and daily CU budget."""
    validate_gpu_request(gpu, allowed_gpus=cfg.allowed_gpus)
    usage = record_usage(cfg.state_dir, cli.usage())

    if usage.balance_cu is None:
        raw_low = usage.raw_output.lower()
        if any(tok in raw_low for tok in ("auth", "login", "credential", "unauthorized", "401", "403")):
            msg = "Colab auth failure (cannot authenticate with colab CLI)"
        else:
            msg = "cannot read Colab compute-unit balance; Colab unavailable"
        append_ledger(
            cfg.state_dir,
            {
                "event": "refused",
                "auto": True,
                "job": job_id,
                "gpu": gpu,
                "reason": msg,
                "route_reason": reason,
            },
        )
        raise ColabUnavailableError(msg)

    if (
        cfg.max_active_sessions > 0
        and usage.active_assignments is not None
        and usage.active_assignments >= cfg.max_active_sessions
    ):
        msg = (
            f"Colab session limit reached "
            f"({usage.active_assignments}/{cfg.max_active_sessions} active sessions)"
        )
        append_ledger(
            cfg.state_dir,
            {
                "event": "refused",
                "auto": True,
                "job": job_id,
                "gpu": gpu,
                "balance": usage.balance_cu,
                "reason": msg,
                "route_reason": reason,
            },
        )
        raise ColabUnavailableError(msg)

    # No explicit floor: the paced one, which comes down to the end-of-cycle floor near a refill.
    floor = (effective_floor_cu(cfg) if floor_cu is None else floor_cu)
    daily_budget = cfg.daily_budget_cu if daily_budget_cu is None else daily_budget_cu
    spent_today = daily_cu_spent(load_ledger(cfg.state_dir))
    check = check_budget_and_floor(
        usage.balance_cu,
        spent_today,
        floor_cu=floor,
        daily_budget_cu=daily_budget,
        estimated_cu=estimated_cu,
    )
    if not check.ok:
        append_ledger(
            cfg.state_dir,
            {
                "event": "refused",
                "auto": True,
                "job": job_id,
                "gpu": gpu,
                "balance": usage.balance_cu,
                "spent_today_cu": spent_today,
                "daily_budget_cu": daily_budget,
                "floor_cu": floor,
                "reason": check.reason,
                "route_reason": reason,
            },
        )
        raise ColabUnavailableError(check.reason)
    return usage


def resolve_auto_fresh_high_mem(cfg: ColabConfig, gpu: str, *, high_mem: bool | None) -> bool:
    """High-memory shape for a one-shot automatic runtime (not the warm pool path)."""
    if high_mem is True:
        return True
    if gpu.upper() != "CPU":
        return False
    if cfg.auto_high_mem is not None:
        return cfg.auto_high_mem
    return cfg.pool_high_mem


def dry_run_auto_plan(
    command: Sequence[str],
    cwd: Path,
    cfg: ColabConfig,
    *,
    gpu: str = DEFAULT_GPU,
    high_mem: bool | None = None,
    pull_paths: Sequence[str] = (),
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Preview what ``colab-run auto`` would bundle and bootstrap without calling Colab."""
    cmd_list = list(command)
    if not cmd_list:
        raise ColabError("a command to run is required after '--'")
    norm_gpu = validate_gpu_request(gpu, allowed_gpus=cfg.allowed_gpus)
    effective_high_mem = resolve_auto_fresh_high_mem(cfg, norm_gpu, high_mem=high_mem)
    norm_pulls = _normalize_pull_paths(pull_paths)
    env_map = dict(os.environ if env is None else env)
    elig = classify(cmd_list, cwd, env_map, config=cfg)
    bundle = prepare_auto_bundle(
        cwd, cfg, pull_paths=norm_pulls, command=cmd_list, home=home_from_env(env_map)
    )
    try:
        steps = detect_bootstrap_steps(
            bundle.root, bundle.sub_rel, set(elig.toolchain), bundle.project_rel,
            **_script_bootstrap_args(cmd_list, cwd, env_map, cfg, bundle.sub_rel),
        )
        return {
            "dry_run": True,
            "auto": True,
            "where": f"colab ({norm_gpu}{' high-mem' if effective_high_mem else ''})",
            "eligible": elig.eligible,
            "eligibility_reason": elig.reason,
            "toolchain": sorted(elig.toolchain),
            "scope_kind": bundle.kind,
            "project_rel": bundle.project_rel,
            "root": str(bundle.root),
            "sub_rel": bundle.sub_rel,
            "command": cmd_list,
            "remote_command": normalize_remote_command(cmd_list),
            "bootstrap_steps": [s["name"] for s in steps],
            "pull_paths": norm_pulls,
            "files": bundle.files,
            "file_count": len(bundle.files),
            "excluded_count": len(bundle.excluded_files),
            "raw_bytes": bundle.raw_bytes,
            "tar_bytes": bundle.tar_bytes,
        }
    finally:
        bundle.cleanup()


def classify_explicit_job(
    cmd_list: Sequence[str], cwd: Path, cfg: ColabConfig, env: Mapping[str, str] | None = None,
) -> tuple[dict[str, str], EligibilityResult]:
    """Apply the auto classifier to an explicit Colab request."""
    clean_env = dict(os.environ if env is None else env)
    for k in ("HEAVY_SLOT_LOCAL", "HEAVY_SLOT_NOW", "REMOTE_RUN"):
        clean_env.pop(k, None)
    elig = classify(cmd_list, cwd, clean_env, config=cfg)
    return clean_env, elig


def _claim_pool(
    cfg: ColabConfig, cmd_list: Sequence[str], cwd: Path, env: Mapping[str, str], elig: EligibilityResult,
    *, wait_cli: ColabCLI | None = None, wait_timeout: float = DEFAULT_ADMISSION_TIMEOUT_S,
) -> Claim:
    """Claim a warm session or explain why the job needs its own runtime."""
    from fleet.colab_pool import claim_session, wait_for_pool

    if not elig.eligible:
        raise PoolUnavailable(f"not Colab-eligible ({elig.reason})")
    try:
        scope, _ = resolve_job_scope(cwd.resolve(), command_path_values(cmd_list), home=home_from_env(env))
        if scope is None or not scope.is_git:
            raise PoolUnavailable("not inside a git work tree")
        if wait_cli is not None:
            return wait_for_pool(cfg, wait_cli, wait_timeout)
        claim = claim_session(cfg)
    except ColabError:
        raise
    except Exception as exc:
        raise PoolUnavailable(f"no free pool session ({exc})") from exc
    if claim is None:
        raise PoolUnavailable("no free pool session")
    return claim


def _rebuild_pool_quietly(cfg: ColabConfig, cli: ColabCLI, err: Any) -> None:
    """After a pool job: replace a session that was lost, so the pool stays at its size."""
    from fleet.colab_pool import rebuild_after

    try:
        for note in rebuild_after(cfg, cli, err) or []:
            print(f"colab-run: {note}", file=err, flush=True)
    except Exception as exc:  # the job is done; the pool's own state is the next `pool status`
        print(f"colab-run: could not rebuild the pool ({exc})", file=err, flush=True)


def _run_on_pool(
    cfg: ColabConfig,
    cli: ColabCLI,
    claim: Any,
    *,
    cmd_list: Sequence[str],
    cwd: Path,
    clean_env: Mapping[str, str],
    toolchain: set[str],
    norm_pulls: Sequence[str],
    job_id: str,
    poll_interval_s: int,
    reason: str,
    usage: UsageInfo,
    out: Any,
    err: Any,
) -> AutoRunResult:
    from fleet.colab_pool import run_pool_job

    home = home_from_env(clean_env)
    scope, _ = resolve_job_scope(cwd.resolve(), command_path_values(cmd_list), home=home)
    res = run_pool_job(
        claim,
        command=cmd_list,
        cwd=cwd,
        cfg=cfg,
        cli=cli,
        remote_cmd=normalize_remote_command(cmd_list),
        pull_paths=norm_pulls,
        git_root=scope.git_root if scope is not None else None,
        home=home,
        toolchain=toolchain,
        job_id=job_id,
        poll_interval_s=poll_interval_s,
        reason=reason,
        usage_start=usage,
        out=out,
        err=err,
    )
    print(f"colab-run auto: ran on warm pool session {claim.session_id}, which stays up", file=err, flush=True)
    return AutoRunResult(
        job_id=job_id,
        session=claim.session_id,
        gpu=DEFAULT_GPU,
        exit_code=res["exit_code"],
        finished=res["finished"],
        reason=reason,
        bytes_uploaded=res["bytes_uploaded"],
        bytes_downloaded=res["bytes_downloaded"],
        returned_files=res["returned_files"],
        conflicts=res["conflicts"],
        cu_spent=res["cu_spent"],
        balance_after_cu=res["balance_after_cu"],
    )


def run_auto_job(
    command: Sequence[str],
    cwd: Path,
    cfg: ColabConfig,
    cli: ColabCLI,
    *,
    gpu: str = DEFAULT_GPU,
    high_mem: bool | None = None,
    pull_paths: Sequence[str] = (),
    job_id: str | None = None,
    wait_timeout: float = DEFAULT_ADMISSION_TIMEOUT_S,
    poll_interval_s: int = DEFAULT_AUTO_POLL_INTERVAL_S,
    floor_cu: float | None = None,
    daily_budget_cu: float | None = None,
    estimated_cu: float = 0.0,
    reason: str = "auto",
    stream: Any = None,
    warn_stream: Any = None,
    env: dict[str, str] | None = None,
) -> AutoRunResult:
    """Run ``command`` automatically on Colab, streaming output and syncing changed files back."""
    out = stream if stream is not None else sys.stdout
    err = warn_stream if warn_stream is not None else sys.stderr
    cmd_list = list(command)
    if not cmd_list:
        raise ColabError("a command to run is required after '--'")

    norm_gpu = validate_gpu_request(gpu, allowed_gpus=cfg.allowed_gpus)
    norm_pulls = _normalize_pull_paths(pull_paths)

    clean_env, elig = classify_explicit_job(cmd_list, cwd, cfg, env)
    toolchain = set(elig.toolchain)

    # A warm pool session that is free runs the job and stays up (fleet.colab_pool). Only a
    # CPU job inside a git worktree, with no session name of its own, goes to the pool; the
    # rest, and any job the pool cannot take, run the one-shot path below.
    try:
        if norm_gpu != "CPU":
            raise PoolUnavailable("GPU requested")
        if job_id:
            raise PoolUnavailable("named session requested")
        claim = _claim_pool(cfg, cmd_list, cwd, clean_env, elig)
    except PoolUnavailable as exc:
        fallback_reason = str(exc)
    else:
        pool_job_id = generate_job_id(f"pool-{claim.session_id}")
        try:
            usage = _check_auto_availability(
                cli,
                cfg,
                job_id=pool_job_id,
                gpu=norm_gpu,
                floor_cu=floor_cu,
                daily_budget_cu=daily_budget_cu,
                estimated_cu=estimated_cu,
                reason=reason,
            )
            return _run_on_pool(
                cfg, cli, claim,
                cmd_list=cmd_list, cwd=cwd, clean_env=clean_env, toolchain=toolchain,
                norm_pulls=norm_pulls, job_id=pool_job_id, poll_interval_s=poll_interval_s,
                reason=reason, usage=usage, out=out, err=err,
            )
        except PoolUnavailable as exc:
            fallback_reason = f"upload or launch failed ({exc})"
        finally:
            release(claim)
            _rebuild_pool_quietly(cfg, cli, err)

    bundle = prepare_auto_bundle(
        cwd, cfg, pull_paths=norm_pulls, command=cmd_list, home=home_from_env(clean_env)
    )
    session_created = False
    resolved_job_id = (
        sanitize_job_id(job_id)
        if job_id
        else generate_job_id(bundle.root.name if any(c.isalnum() for c in bundle.root.name) else "auto")
    )
    session = resolved_job_id

    warm_ready = None
    try:
        usage = _check_auto_availability(
            cli,
            cfg,
            job_id=resolved_job_id,
            gpu=norm_gpu,
            floor_cu=floor_cu,
            daily_budget_cu=daily_budget_cu,
            estimated_cu=estimated_cu,
            reason=reason,
        )
        # The job in hand stays on the one-shot path. When no pool session is free or
        # booting, start one in the background for the jobs that follow. It waits until
        # this attempt has finished its own Colab calls, and this function does not join it.
        if norm_gpu == "CPU":
            import threading

            from fleet.colab_pool import spawn_pool_if_cold

            warm_ready = threading.Event()
            spawn_pool_if_cold(cfg, cli, warm_ready)

        bootstrap_steps = detect_bootstrap_steps(
            bundle.root, bundle.sub_rel, toolchain, bundle.project_rel,
            **_script_bootstrap_args(cmd_list, cwd, clean_env, cfg, bundle.sub_rel),
        )
        remote_cmd = normalize_remote_command(cmd_list)
        effective_high_mem = resolve_auto_fresh_high_mem(cfg, norm_gpu, high_mem=high_mem)
        env_overrides, interpreter_fix = script_runtime_env(
            cmd_list, cwd, home_from_env(clean_env), cfg,
        )
        env_overrides, artifact_cache = merge_lake_artifact_env(
            env_overrides, cmd_list, cfg, pool=False,
        )

        report_pool_fallback(cfg, "auto", fallback_reason, err)
        manifest: dict[str, Any] = {
            "job_id": resolved_job_id,
            "session": session,
            "attempt": 1,
            "auto": True,
            "watcher_pid": os.getpid(),
            "reason": reason,
            "status": "launching",
            "created_at": utc_now_iso(),
            "updated_at": utc_now_iso(),
            "command": cmd_list,
            "remote_command": remote_cmd,
            "source_dir": str(bundle.root),
            "sub_rel": bundle.sub_rel,
            "uploaded_files": bundle.files,
            "bundle_bytes": bundle.raw_bytes,
            "bytes_uploaded": bundle.tar_bytes,
            "bootstrap_steps": [s["name"] for s in bootstrap_steps],
            "pull_paths": norm_pulls,
            "gpu": norm_gpu,
            "high_mem": effective_high_mem,
            "use_drive": False,
            "max_restarts": 0,
            "poll_interval_s": poll_interval_s,
            "balance_start_cu": usage.balance_cu,
            "attempt_balance_start_cu": usage.balance_cu,
            "exit_code": None,
            "cu_spent": 0.0,
            "artifact_cache": artifact_cache,
        }
        with dedicated_runtime(cfg, cli, session, norm_gpu, effective_high_mem, wait_timeout):
            session_created = True
            save_manifest(cfg.state_dir, resolved_job_id, manifest)

        res_up = cli.upload(session, str(bundle.tar_path), "/content/job.tar.gz")
        if res_up.returncode != 0:
            raise ColabError(
                f"upload to {session!r} failed: {cli_detail(res_up)}"
            )

        res_mf = cli.upload(session, str(bundle.pre_manifest_path), "/content/pre_manifest.json")
        if res_mf.returncode != 0:
            raise ColabError(
                f"manifest upload to {session!r} failed: {cli_detail(res_mf)}"
            )

        cfg_payload = {
            "job_id": resolved_job_id,
            "cmd": remote_cmd,
            "sub_rel": bundle.sub_rel,
            "bootstrap_steps": bootstrap_steps,
            "env_overrides": env_overrides,
            "interpreter_fix": interpreter_fix,
            "lake_cache_max_bytes": lake_cache_max_bytes(cfg),
        }
        launch_code = REMOTE_AUTO_LAUNCH_TEMPLATE.format(
            cfg_json=json.dumps(cfg_payload),
            sup_src=REMOTE_AUTO_SUPERVISOR_SRC,
        )
        res_launch = cli.exec_code(session, launch_code, timeout=600)
        if res_launch.returncode != 0:
            raise ColabError(
                f"remote launch failed on {session!r}: {cli_detail(res_launch)}"
            )

        manifest.update(status="running", updated_at=utc_now_iso())
        save_manifest(cfg.state_dir, resolved_job_id, manifest)
        append_ledger(
            cfg.state_dir,
            {
                "event": "start",
                "auto": True,
                "reason": reason,
                "job": resolved_job_id,
                "session": session,
                "gpu": norm_gpu,
                "balance": usage.balance_cu,
                "files": len(bundle.files),
                "bytes": bundle.tar_bytes,
                "bytes_uploaded": bundle.tar_bytes,
            },
        )

        def _session_still_usable() -> bool:
            st = cli.status(session)
            combined = (st.stdout + st.stderr).lower()
            return (
                st.returncode == 0
                and "not found" not in combined
                and "no active" not in combined
                and "disconnected" not in combined
            )

        # Each watch is bounded on Colab and on the Mac: the remote loop ends before the Mac
        # hard limit so the kernel is free for the next slice (16 Dec 2026: a 15 min Mac slice
        # without a remote deadline left the first watch running and starved later slices).
        finished, rc, _session_lost = stream_auto_watch(
            cli,
            session,
            out_dir="/content/out",
            poll_interval_s=poll_interval_s,
            out=out,
            err=err,
            mac_slice_s=AUTO_WATCH_MAC_SLICE_S,
            session_still_usable=_session_still_usable,
        )

        # Pack and return new/changed files into local worktree
        bytes_downloaded = 0
        written_files: list[str] = []
        conflicts: list[str] = []
        if finished:
            pack_code = pack_return_code(
                pull_paths=norm_pulls, work_root="/content/work", manifest_path="/content/pre_manifest.json"
            )
            res_pack = cli.exec_code(session, pack_code, timeout=600)
            if res_pack.returncode == 0:
                ret_tar = Path(bundle.tmpdir.name) / "return.tar.gz"
                res_dl = cli.download(session, "/content/return.tar.gz", str(ret_tar), timeout=1800)
                if res_dl.returncode == 0 and ret_tar.is_file():
                    bytes_downloaded = ret_tar.stat().st_size
                    written_files, conflicts = unpack_auto_return(
                        ret_tar,
                        bundle.root,
                        bundle.local_baseline,
                        is_git=bundle.is_git,
                        pull_paths=norm_pulls,
                        warn_stream=err,
                    )
                else:
                    print(
                        f"colab-run auto: warning: return download failed: {cli_detail(res_dl)}",
                        file=err,
                        flush=True,
                    )
            else:
                print(
                    f"colab-run auto: warning: return pack failed: {cli_detail(res_pack)}",
                    file=err,
                    flush=True,
                )

        exit_code = rc if isinstance(rc, int) else 1
        manifest["status"] = "finished" if (finished and exit_code == 0) else "failed"
        manifest["exit_code"] = exit_code
        manifest["bytes_downloaded"] = bytes_downloaded
        manifest["returned_files"] = written_files
        manifest["conflicts"] = conflicts
        manifest["updated_at"] = utc_now_iso()
        save_manifest(cfg.state_dir, resolved_job_id, manifest)

        stop_info = stop_job(
            resolved_job_id,
            cfg,
            cli,
            check_liveness=False,
            fetch_before_stop=False,
        )
        session_created = False

        append_ledger(
            cfg.state_dir,
            {
                "event": "run_end",
                "auto": True,
                "reason": reason,
                "job": resolved_job_id,
                "finished": finished,
                "exit_code": exit_code,
                "bytes_uploaded": bundle.tar_bytes,
                "bytes_downloaded": bytes_downloaded,
                "returned_files": len(written_files),
                "conflicts": len(conflicts),
                "cu_spent": stop_info["cu_spent"],
            },
        )
        return AutoRunResult(
            job_id=resolved_job_id,
            session=session,
            gpu=norm_gpu,
            exit_code=exit_code,
            finished=finished,
            reason=reason,
            bytes_uploaded=bundle.tar_bytes,
            bytes_downloaded=bytes_downloaded,
            returned_files=written_files,
            conflicts=conflicts,
            cu_spent=stop_info["cu_spent"],
            balance_after_cu=stop_info["balance_after_cu"],
        )
    finally:
        if warm_ready is not None:
            warm_ready.set()
        if session_created:
            try:
                jdir = job_dir(cfg.state_dir, resolved_job_id)
                if (jdir / "manifest.json").is_file():
                    stop_job(
                        resolved_job_id,
                        cfg,
                        cli,
                        kill=True,
                        check_liveness=False,
                        fetch_before_stop=False,
                    )
                else:
                    cli.stop(session)
            except Exception:
                try:
                    cli.stop(session)
                except Exception:
                    pass
        bundle.cleanup()
