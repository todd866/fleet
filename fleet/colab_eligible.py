"""Eligibility classifier for automatic Google Colab routing.

Pure-function kernel ``classify(cmd, cwd, env) -> (eligible, reason, toolchain)``
that decides whether a command is self-contained compute safe to run on an
ephemeral Colab Linux runtime.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import stat
import subprocess
from typing import Mapping, NamedTuple, Sequence
from urllib.parse import urlparse

from fleet.colab import ColabConfig
from fleet.colab_guard import (
    SKIP_WALK_DIRS,
    check_path_confidential,
    check_path_privacy,
    check_path_private_data,
    is_forbidden_root,
)
from fleet.shell_script import (
    MAX_SCRIPT_BYTES,
    SUB,
    ParsedScript,
    ScriptSyntaxError,
    SimpleCommand,
    parse_shell_script,
)

BUILD_OUTPUT_DIRS = frozenset(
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
        ".venv",
        "venv",
        ".git",
    }
)

MACOS_ONLY_TOOLS = frozenset(
    {
        "xcodebuild",
        "swift",
        "xcrun",
        "codesign",
        "open",
        "osascript",
        "lockf",
        "launchctl",
        "pmset",
        "security",
        "defaults",
        "diskutil",
        "mdfind",
        "sips",
    }
)

# Tools that reach the owner's own services, machines or accounts from Colab.
NETWORK_PUBLISH_TOOLS = frozenset(
    {
        "gh", "ssh", "scp", "rsync", "sftp", "rclone", "gcloud", "gsutil", "aws", "az", "gdrive",
        "kubectl", "helm", "doctl", "terraform", "heroku", "vercel", "netlify", "firebase",
        "wrangler", "surge", "netcat", "nc", "ncat", "socat", "telnet", "ftp", "nmap",
    }
)
DB_CONTAINER_TOOLS = frozenset({"psql", "docker"})

PACKAGE_HOSTS = frozenset(
    {
        "pypi.org",
        "files.pythonhosted.org",
        "registry.npmjs.org",
        "crates.io",
        "static.crates.io",
        "index.crates.io",
        "sh.rustup.rs",
        "static.rust-lang.org",
        "cran.r-project.org",
        "cloud.r-project.org",
        "pkg.julialang.org",
        "julialang-s3.julialang.org",
        "get.pnpm.io",
        "astral.sh",
    }
)

SHELL_GLUE_BUILTINS = frozenset({"cd", "export", "set", "unset"})

# A Python virtual environment's directory, wherever a command names its interpreter.
VENV_DIR_NAMES = frozenset({"venv", ".venv"})

_PYTHON_RE = re.compile(r"^python3?(?:\.\d+)?$")
_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=(.*)$")

_IGNORED_ENV_EXACT = frozenset(
    {
        "HOME",
        "PWD",
        "OLDPWD",
        "SHELL",
        "PATH",
        "FPATH",
        "MANPATH",
        "INFOPATH",
        "TMPDIR",
        "TEMP",
        "TMP",
        "USER",
        "LOGNAME",
        "LANG",
        "SHLVL",
        "_",
        "TERM",
        "TERM_PROGRAM",
        "TERM_PROGRAM_VERSION",
        "TERM_SESSION_ID",
        "COLORTERM",
        "LS_COLORS",
        "LSCOLORS",
        "SSH_AUTH_SOCK",
        "SSH_AGENT_PID",
        "SSH_CLIENT",
        "SSH_CONNECTION",
        "SSH_TTY",
        "XPC_SERVICE_NAME",
        "XPC_FLAGS",
        "SECURITYSESSIONID",
        "LaunchInstanceID",
        "MallocNanoZone",
        "Apple_PubSub_Socket_Render",
        "CARGO_HOME",
        "RUSTUP_HOME",
        "ELAN_HOME",
        "NVM_DIR",
        "NVM_BIN",
        "NVM_INC",
        "NVM_CD_FLAGS",
        "PYENV_ROOT",
        "VIRTUAL_ENV",
        "VIRTUAL_ENV_PROMPT",
        "GOPATH",
        "GOROOT",
        "JAVA_HOME",
        "SDKROOT",
        "DEVELOPER_DIR",
        "ZDOTDIR",
        "HISTFILE",
        "LESSHISTFILE",
        "GNUPGHOME",
        "DOCKER_HOST",
        "QUEUE_STEWARD",
        "FOCUS_GUARD",
        "PKG_CONFIG_PATH",
        "CPPFLAGS",
        "LDFLAGS",
        "CPATH",
        "LIBRARY_PATH",
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
        "EDITOR",
        "VISUAL",
        "PAGER",
        "MAIL",
        "DISPLAY",
        "COMMAND_MODE",
        "__CF_USER_TEXT_ENCODING",
        "__CFBundleIdentifier",
    }
)

_IGNORED_ENV_PREFIXES = (
    "LC_",
    "DBUS_",
    "HOMEBREW_",
    "XDG_",
    "CONDA_",
    "ITERM_",
    "VSCODE_",
    "CURSOR_",
    "CLAUDE",
    "ANTIGRAVITY",
    "AGY_",
    "GEMINI_",
    "CODEX_",
    "HEAVY_SLOT_",
    "OFFLOAD_",
    "COLAB_",
    "GIT_",
    "DYLD_",
    "LD_",
    "__CF",
    "Apple_",
    "PYTEST_",
    "CARGO_",
    "RUST",
    "npm_",
    "PNPM_",
    "UV_",
)

_SAFE_DEV_PATHS = frozenset({"/dev/null", "/dev/stdin", "/dev/stdout", "/dev/stderr"})


class EligibilityResult(NamedTuple):
    eligible: bool
    reason: str
    toolchain: set[str]


def _is_ignored_env_var(key: str) -> bool:
    if key in _IGNORED_ENV_EXACT:
        return True
    if key.endswith(("_SOCKET", "_SOCK")):
        return True
    return any(key.startswith(p) for p in _IGNORED_ENV_PREFIXES)


def home_from_env(env: Mapping[str, str]) -> Path:
    raw = env.get("HOME")
    if raw:
        return Path(raw).expanduser().resolve()
    return Path.home().resolve()


def find_worktree_root(cwd: Path) -> Path | None:
    """Walk upward from ``cwd`` to find a git worktree root (``.git`` dir or file)."""
    cur = cwd.resolve()
    if cur.is_file():
        cur = cur.parent
    while True:
        if (cur / ".git").exists():
            return cur
        if cur.parent == cur:
            return None
        cur = cur.parent


def _list_untracked_unignored(root: Path, under: Path | None = None) -> list[str]:
    """Untracked files git does not ignore (screened for private data, never uploaded).

    ``under`` limits the listing to one directory of the worktree.
    """
    cmd = ["git", "-C", str(root.resolve()), "ls-files", "--others", "--exclude-standard", "-z"]
    if under is not None:
        cmd += ["--", under.resolve().relative_to(root.resolve()).as_posix()]
    proc = subprocess.run(cmd, capture_output=True, check=False)
    if proc.returncode != 0:
        return []
    return [i for i in proc.stdout.decode("utf-8", errors="surrogateescape").split("\x00") if i]


# A project marker names the root of the project a job belongs to.
PROJECT_MARKER_NAMES = (
    "lakefile.lean",
    "lakefile.toml",
    "lean-toolchain",
    "Cargo.toml",
    "pyproject.toml",
    "package.json",
    "requirements.txt",
    "Makefile",
)

STATE_DIR_PARENT = Path(".local") / "state"
SEED_DIR_PARENT = Path("remote-run") / "seed"


@dataclass(frozen=True)
class JobScope:
    """What one job would upload.

    ``root`` is the tree that becomes ``/content/work`` on Colab and ``sub_rel`` is where
    in it the command runs. ``upload_dirs`` are the directories whose files go into it:
    tracked files only for ``kind == "git"``, the whole tree minus build and cache
    directories for ``kind == "state"`` (one job's directory under ``~/.local/state``)
    and ``kind == "plain"`` (a directory outside git, which routing never chooses).
    """

    kind: str
    root: Path
    cwd: Path
    sub_rel: str
    git_root: Path | None
    project_root: Path
    upload_dirs: tuple[Path, ...]
    outer_roots: tuple[Path, ...] = ()

    @property
    def is_git(self) -> bool:
        return self.git_root is not None

    @property
    def noun(self) -> str:
        return "job directory" if self.kind == "state" else "worktree"

    def name_paths(self, path: Path) -> tuple[str, ...]:
        """``path`` as the private-data rules read it.

        A file is checked by its path from the job's worktree root and from any worktree
        that encloses that root, so ``medical/`` or ``peer_review/`` keeps its name even
        when it is, or sits inside, its own repository. The name of the directory the job
        runs in is never matched on its own: by owner policy every application has a
        ``<name>-private`` repository, so a repository's name is not evidence of private
        data (11 Dec 2026). Files inside the directory are.
        """
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        out: list[str] = []
        for base in (self.git_root or self.root, *self.outer_roots):
            for cand in (path, resolved):
                try:
                    rel = cand.relative_to(base).as_posix()
                except ValueError:
                    continue
                if rel not in out:
                    out.append(rel)
                break
        return tuple(out)


def find_project_root(cwd: Path, git_root: Path) -> Path:
    """Nearest directory from ``cwd`` up to ``git_root`` holding a project marker, else ``cwd``."""
    cur = cwd
    while True:
        if any((cur / name).is_file() for name in PROJECT_MARKER_NAMES):
            return cur
        if cur == git_root or cur.parent == cur:
            return cwd
        cur = cur.parent


def find_state_dir(cwd_resolved: Path, home: Path) -> Path | None:
    """The job's directory when ``cwd`` is a direct child of ``~/.local/state``, else None.

    A direct child of ``~/remote-run/seed`` counts too: ``hel-job`` runs batch jobs in these
    verified snapshots, which carry no git history, and they get the same strict checks.
    """
    for parent in (STATE_DIR_PARENT, SEED_DIR_PARENT):
        if cwd_resolved.parent == (home / parent).resolve():
            return cwd_resolved
    return None


def _enclosing_worktree_roots(git_root: Path, home: Path) -> tuple[Path, ...]:
    """Worktree roots above ``git_root`` (nested repositories), stopping at ``home``."""
    out: list[Path] = []
    cur = git_root.parent
    stop = home.resolve()
    while cur != stop:
        if (cur / ".git").exists():
            out.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    return tuple(out)


def _is_under(path: Path, directory: Path) -> bool:
    return path == directory or directory in path.parents


def _named_upload_path(raw: str, *, cwd: Path, home: Path) -> Path | None:
    """The existing path an argument names, or None when it names no file."""
    val = raw.strip()
    # Inline programs (e.g. python -c) are command arguments, not upload paths.
    if not val or "\n" in raw or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", val):
        return None
    expanded = _expand_user_path(val, home)
    cand = Path(expanded) if expanded.startswith("/") else cwd / expanded
    try:
        named = Path(os.path.normpath(cand)).resolve()
        if named.exists() or named.is_symlink():
            return named
    except OSError:
        # A long single-line argument can also exceed the filesystem's name limit.
        return None
    return None


def resolve_job_scope(
    cwd_resolved: Path,
    path_values: Sequence[str] = (),
    *,
    home: Path,
    allow_plain: bool = False,
) -> tuple[JobScope | None, str | None]:
    """Decide what a job in ``cwd_resolved`` uploads, or why it cannot.

    Inside a git worktree the upload is the project's own subtree: the nearest directory
    from ``cwd`` up to the worktree root with a project marker, or ``cwd`` itself. A path
    the command names inside the worktree but outside that subtree is added to it, and
    the bundle root widens only as far as it must to hold both. A direct child of
    ``~/.local/state`` uploads that directory alone.
    """
    git_root = find_worktree_root(cwd_resolved)
    if git_root is not None:
        project_root = find_project_root(cwd_resolved, git_root)
        resolved_root = git_root.resolve()
        extras: list[Path] = []
        for raw in path_values:
            named = _named_upload_path(raw, cwd=cwd_resolved, home=home)
            if named is None:
                continue
            if not _is_under(named, resolved_root):
                continue  # outside the repository: never uploaded
            if _is_under(named, project_root):
                continue  # already inside the project's subtree
            if any(_is_under(named, seen) for seen in extras):
                continue
            extras = [seen for seen in extras if not _is_under(seen, named)]
            extras.append(named)
        root = Path(os.path.commonpath([project_root, *extras])) if extras else project_root
        sub_rel = cwd_resolved.relative_to(root).as_posix()
        scope = JobScope(
            kind="git",
            root=root,
            cwd=cwd_resolved,
            sub_rel="" if sub_rel == "." else sub_rel,
            git_root=git_root,
            project_root=project_root,
            upload_dirs=tuple(dict.fromkeys([project_root, *sorted(extras)])),
            outer_roots=_enclosing_worktree_roots(git_root, home),
        )
        return scope, None

    state_dir = find_state_dir(cwd_resolved, home)
    if state_dir is not None:
        return (
            JobScope(
                kind="state",
                root=state_dir,
                cwd=state_dir,
                sub_rel="",
                git_root=None,
                project_root=state_dir,
                upload_dirs=(state_dir,),
            ),
            None,
        )

    if allow_plain:
        return (
            JobScope(
                kind="plain",
                root=cwd_resolved,
                cwd=cwd_resolved,
                sub_rel="",
                git_root=None,
                project_root=cwd_resolved,
                upload_dirs=(cwd_resolved,),
            ),
            None,
        )
    return (
        None,
        f"cwd {cwd_resolved} is not inside a git worktree or a direct child of ~/.local/state or ~/remote-run/seed "
        "(auto routing uploads a project's tracked files, or one job's state directory)",
    )


def list_scope_files(scope: JobScope) -> list[tuple[Path, str]]:
    """``(file, path relative to the bundle root)`` for everything the job would upload.

    Tracked files under ``upload_dirs`` inside git; the whole tree minus build and cache
    directories elsewhere. Secret-named files are still included: callers decide whether
    to drop or refuse them.
    """
    resolved_root = scope.root.resolve()
    files: set[tuple[Path, str]] = set()
    if scope.git_root is not None:
        proc = subprocess.run(
            # Tracked files only: untracked files are where stray credentials and local data live
            # (security review, 2 Dec 2026). A job that needs a new input must have it committed or staged.
            ["git", "-C", str(scope.git_root.resolve()), "ls-files", "--cached", "-z"],
            capture_output=True,
            check=False,
        )
        if proc.returncode == 0:
            for item in proc.stdout.decode("utf-8", errors="surrogateescape").split("\x00"):
                if not item or any(seg.casefold() == ".git" for seg in Path(item).parts):
                    continue
                fp = scope.git_root / item
                if not any(_is_under(fp, d) for d in scope.upload_dirs):
                    continue
                if not fp.exists() or fp.is_dir():
                    continue
                files.add((fp, fp.relative_to(resolved_root).as_posix()))
    else:
        prune = SKIP_WALK_DIRS | BUILD_OUTPUT_DIRS
        for dirpath, dirnames, filenames in os.walk(resolved_root, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if d not in prune)
            cur = Path(dirpath)
            for fn in filenames:
                fp = cur / fn
                if fp.exists() and not fp.is_dir():
                    files.add((fp, fp.relative_to(resolved_root).as_posix()))
    return sorted(files, key=lambda item: item[1])


def screen_job_scope(scope: JobScope, cfg: ColabConfig) -> EligibilityResult | None:
    """Refuse a job whose upload set breaks a private-data, manuscript or size rule.

    Returns None when nothing is wrong. ``classify`` and ``prepare_auto_bundle`` both call
    this, so what routing approves is what the bundle is allowed to pack.
    """
    deny_patterns = cfg.deny_patterns

    def flagged(path: Path, *, untracked: bool = False) -> str | None:
        for rel in scope.name_paths(path):
            why = check_path_confidential(rel)
            if why:
                return f"upload scope flagged by confidential-manuscript rule ({rel}: {why})"
            why = check_path_private_data(rel, extra_deny_patterns=deny_patterns)
            if why:
                note = "; untracked, so it would not be uploaded, but the whole scope is refused" if untracked else ""
                return f"{scope.noun} flagged by private-data rule ({rel}: {why}{note})"
        return None

    # The private-data screen covers untracked (unignored) files too: a project holding patient
    # or learner data is refused as a whole even though only tracked files would be uploaded.
    if scope.git_root is not None:
        for directory in scope.upload_dirs:
            for rel in _list_untracked_unignored(scope.git_root, under=directory):
                why = flagged(scope.git_root / rel, untracked=True)
                if why:
                    return EligibilityResult(False, why, set())

    max_bytes = int(max(0.0, cfg.auto_max_bundle_mb) * 1024 * 1024)
    total_bytes = 0
    for path, rel in list_scope_files(scope):
        why = flagged(path)
        if why:
            return EligibilityResult(False, why, set())
        # Secret files (e.g. .env) are dropped from git bundles and do not count towards the size.
        secret_why = check_path_privacy(rel, extra_deny_patterns=deny_patterns)
        if secret_why is not None:
            if scope.kind == "state":
                # Nothing vouches for a state directory the way a commit does for tracked
                # files, so a stray credential stops the job instead of being quietly dropped.
                return EligibilityResult(False, f"job directory holds a secret file ({rel}: {secret_why})", set())
            continue
        try:
            total_bytes += path.stat().st_size
        except OSError:
            continue
        if max_bytes > 0 and total_bytes > max_bytes:
            return EligibilityResult(False, f"{scope.noun} bundle exceeds {cfg.auto_max_bundle_mb:g} MB cap", set())
    return None


def colab_deny_dir(scope: JobScope) -> Path | None:
    """Nearest directory from ``cwd`` up to the worktree root holding a ``.colab-deny`` marker."""
    cur = scope.cwd
    while True:
        if (cur / ".colab-deny").exists():
            return cur
        if scope.git_root is None or cur == scope.git_root or cur.parent == cur:
            return None
        cur = cur.parent


def command_path_values(cmd_list: Sequence[str], *, cwd: Path | None = None, home: Path | None = None) -> list[str]:
    """Every command word and shell redirection the path rules look at.

    With ``cwd``, also the paths a script run by path (``bash run.sh``) names in its own
    text, so that routing and packing agree on what the job uploads.
    """
    stripped, _ = _strip_env_prefix(cmd_list)
    _, _, _, extra_paths, _ = _classify_simple_command(
        cmd_list,
        extra_tools=frozenset(),
        deny_tools=frozenset(),
        in_shell=False,
    )
    values = list(stripped) + list(extra_paths)
    if cwd is not None:
        values += script_path_values(cmd_list, cwd.resolve(), home or home_from_env({}))
    return values


# --- Shell scripts run by path (`bash run_study.sh`, `sh x.sh`, `zsh x.sh`) ---

SCRIPT_SHELLS = frozenset({"bash", "sh", "zsh"})
# Shell flags that make the shell read other files before the script. They cannot be read.
_SHELL_RC_FLAGS = frozenset({"i", "l", "s"})
# Shell flags that take the next argument (-o pipefail, -O extglob).
_SHELL_FLAGS_WITH_ARG = frozenset({"o", "O"})
# Tools a script may not run: each runs a command, or a file, that cannot be read here.
SCRIPT_REFUSED_TOOLS = frozenset(
    {
        "eval", "exec", "trap", "xargs", "parallel", "sudo", "doas", "su", "watch", "alias",
        "unalias", "pushd", "popd", "dirs", "tmux", "screen", "pre-commit", "git", "gpg",
        "ssh-agent", "ssh-add", "keychain", "cron", "crontab", "expect", "gdb", "strace",
        "ltrace", "systemctl", "service", "chroot", "mount", "nsenter", "unshare", "xargs",
        "ansible", "ansible-playbook", "vagrant", "docker-compose",
    }
)
# Package installers: they fetch from package hosts and run nothing of the owner's.
INSTALLER_TOOLS = frozenset({"pip", "pip3", "rustup", "elan", "poetry", "conda", "mamba", "corepack", "yarn"})
# Commands whose only job is to run the command that follows, with flags of their own.
_PREFIX_TOOLS = frozenset({"command", "builtin", "timeout", "nohup", "stdbuf"})
_NOT_ALLOWLISTED = re.compile(r"^tool '(?P<tool>[^']*)' is not in the Colab-eligible allow list$")
_SUB_WORD = re.compile(r"^" + re.escape(SUB) + r"(\d+)(/.*)?$")
# `cd "$(dirname "$0")"`: the script's own directory.
_DIRNAME_IDIOM = re.compile(
    r"""^\s*dirname\s+["']?\$\{?(?:0|BASH_SOURCE(?:\[[@*0]\])?|#)\}?["']?\s*$"""
)
# `$VAR`, `$VAR/sub`, `${VAR:-default}`: a directory the script holds in a variable.
_VAR_DIR_REF = re.compile(r"^\$(?:\{([A-Za-z_]\w*)(?:[:-]([^}]*))?(/[^}]*)?\}|([A-Za-z_]\w*)(/.*)?)$")


def _var_ref(word: str) -> tuple[str, str | None, str] | None:
    """``(name, default or None, suffix)`` for ``$VAR``, ``$VAR/sub`` and ``${VAR:-default}/sub``."""
    m = _VAR_DIR_REF.match(word)
    if m is None:
        return None
    if m.group(1) is not None:
        return m.group(1), m.group(2), m.group(3) or ""
    return m.group(4), None, m.group(5) or ""
_ASSIGN_ANYWHERE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\+?=(.*)$")
# A `${VAR:-default}` carries a literal that could become a path argument.
_PARAMETER_DEFAULT = re.compile(r"\$\{[A-Za-z_!*@#][A-Za-z0-9_@#]*(?::?[-+=?])([^{}]*)\}")
_MAX_SOURCE_DEPTH = 4


class _ScriptRefusal(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ScriptInvocation:
    """A command that runs a shell script by path."""

    shell: str
    script: str  # the script path as the command gives it
    refusal: str | None = None


@dataclass
class ScriptReview:
    toolchain: set[str]
    path_values: list[str]
    marker_dirs: list[str]
    label: str
    command_count: int
    # ${VAR:-/abs/python} -> set VAR to python3 on the runtime. The script is not edited.
    env_overrides: dict[str, str] = field(default_factory=dict)
    # NAME=/abs/python, assigned once: rewrite NAME when it still holds that path.
    interpreter_fix: dict[str, str] = field(default_factory=dict)


def script_invocation(cmd_list: Sequence[str]) -> ScriptInvocation | None:
    """The script ``cmd_list`` runs by path, or None when it is not that kind of command.

    ``bash -c "..."`` and ``sh -c "..."`` are None here: they are read as snippets. A shell
    invoked with a flag this cannot account for comes back with ``refusal`` set, so the
    reason is logged.
    """
    stripped, _ = _strip_env_prefix(list(cmd_list))
    if not stripped or Path(stripped[0]).name not in SCRIPT_SHELLS:
        return None
    shell = Path(stripped[0]).name
    args = stripped[1:]
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            i += 1
            break
        if arg.startswith("-") and len(arg) >= 2 and not arg.startswith("--"):
            flags = arg[1:]
            if "c" in flags:
                return None
            for flag in ("l", "i", "s"):
                if flag in flags:
                    return ScriptInvocation(shell, "", f"shell flag -{flag} reads files this cannot read: {arg}")
            if flags[-1] in _SHELL_FLAGS_WITH_ARG:
                i += 2
                continue
            i += 1
            continue
        if arg.startswith("-"):
            return ScriptInvocation(shell, "", f"shell flag this cannot account for: {arg}")
        break
    if i >= len(args) or not args[i]:
        return ScriptInvocation(shell, "", f"shell {shell} names no script file: a path or -c is required")
    return ScriptInvocation(shell, args[i])


def _upload_index(scope: JobScope) -> dict[Path, str]:
    """Real path to bundle-relative path, for everything the job would upload."""
    index: dict[Path, str] = {}
    for fp, rel in list_scope_files(scope):
        try:
            index[fp.resolve()] = rel
        except OSError:
            continue
    return index


def _cd_kind(raw: str, parsed: ParsedScript) -> tuple[str, str]:
    """``("rel", dir)``, ``("script_dir", subdir)``, ``("var", word)`` or ``("abs", path)`` for
    a ``cd`` target.

    ``rel`` is relative to where the script was started. ``var`` is a directory the script
    holds in a variable (``cd "$ROOT"``); ``review_script`` reads every value the script gives
    it. Raises ``_ScriptRefusal`` for a target this cannot follow.
    """
    m = _SUB_WORD.match(raw)
    if m:
        idx = int(m.group(1))
        inner = parsed.subs[idx][1] if idx < len(parsed.subs) else ""
        if _DIRNAME_IDIOM.match(inner):
            return "script_dir", m.group(2) or ""
        raise _ScriptRefusal(f"cd to a path this cannot follow (it runs {inner.strip()[:60]})")
    if "$" in raw or "`" in raw or any(ch in raw for ch in "*?["):
        if raw in ("$HOME", "${HOME}") or raw.startswith(("$HOME/", "${HOME}/")):
            return "abs", raw
        if _VAR_DIR_REF.match(raw) and "`" not in raw:
            return "var", raw
        raise _ScriptRefusal(f"cd to a path this cannot follow: {raw}")
    if raw.startswith(("~", "/")):
        return "abs", raw
    return "rel", raw


def _under(base: str, rest: str) -> str:
    """``rest`` inside ``base``, as a path from where the script was started. ``rest`` may
    start with a slash (``$ROOT/sub``, ``$(dirname "$0")/..``): it is still under ``base``."""
    return os.path.normpath(os.path.join(base, rest.lstrip("/"))) if rest else os.path.normpath(base)


def _assigned_dir(value: str, parsed: ParsedScript, script_dir: str, var_dirs: dict[str, set[str] | None]) -> set[str] | None:
    """The directories (relative to where the script was started) that ``NAME=value`` can hold,
    or None when this cannot follow the value."""
    m = _SUB_WORD.match(value)
    if m:
        idx = int(m.group(1))
        inner = parsed.subs[idx][1] if idx < len(parsed.subs) else ""
        rest = m.group(2) or ""
        base: str | None = None
        if _DIRNAME_IDIOM.match(inner):
            base = script_dir
        else:
            # ROOT="$(cd "$(dirname "$0")/.." && pwd)": the directory of a cd, made absolute
            cmds = parsed.sub_cmds.get(idx, [])
            if not (
                len(cmds) == 2 and cmds[0].words[:1] == ["cd"] and len(cmds[0].words) == 2
                and cmds[1].words == ["pwd"] and not cmds[0].redirects and not cmds[1].redirects
            ):
                return None
            try:
                kind, target = _cd_kind(cmds[0].words[1], parsed)
            except _ScriptRefusal:
                return None
            if kind not in ("rel", "script_dir"):
                return None
            base = _under(script_dir, target) if kind == "script_dir" else os.path.normpath(target)
        return {_under(base, rest)}
    ref = _var_ref(value)
    if ref:
        name, rest = ref[0], ref[2]
        known = var_dirs.get(name)
        if known is None:
            return None
        return {_under(d, rest) for d in known}
    if "$" in value or "`" in value or any(ch in value for ch in "*?[") or value.startswith(("~", "/")):
        return None
    return {os.path.normpath(value)}


_CMD_VAR = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$|^\$([A-Za-z_][A-Za-z0-9_]*)$")
_ONE_ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(\+?)=(.*)$")
_ONE_DEFAULT = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*):?-([^{}$`]+)\}$")


def _abs_python_literal(value: str) -> bool:
    """An absolute path whose last component is python, python3 or python3.X."""
    if not value.startswith("/"):
        return False
    return _PYTHON_RE.match(Path(value).name) is not None


def _path_inside(literal: str, root: Path) -> bool:
    try:
        Path(os.path.normpath(literal)).relative_to(Path(os.path.normpath(str(root))))
    except ValueError:
        return False
    return True


def _assign_info(sc: SimpleCommand) -> tuple[str, str, str | None, bool] | None:
    """``(name, literal, env var or None, resolvable)`` for one assignment command.

    Resolvable means the value is a literal or ``${VAR:-literal}`` / ``${VAR-literal}``.
    ``None`` when the command is not an assignment on its own.
    """
    if len(sc.words) != 1:
        return None
    match = _ONE_ASSIGN.match(sc.words[0])
    if match is None:
        return None
    name, plus, value = match.group(1), match.group(2), match.group(3)
    if plus:
        return name, "", None, False
    default = _ONE_DEFAULT.match(value)
    if default:
        return name, default.group(2), default.group(1), True
    if value and not any(ch in value for ch in "$`*?[{~"):
        return name, value, None, True
    return name, "", None, False


def _merge_assignments(
    commands: list[SimpleCommand],
    bound: dict[str, tuple[int, str, str | None]],
    blocked: set[str],
    used: set[str] | None = None,
) -> None:
    """Fold one file's assignments into ``bound``. A conditional assignment, a second
    assignment, or a value that is not one literal blocks the name.

    ``used`` is command names already resolved in an earlier file. A later assignment of
    one of those makes the name unresolved, so the script is refused.
    """
    seen: dict[str, tuple[int, str, str | None]] = {}
    for index, sc in enumerate(commands):
        info = _assign_info(sc)
        if info is None:
            continue
        name, literal, env_var, resolvable = info
        if not resolvable or sc.conditional or name in blocked or name in bound or name in seen:
            if used and name in used and (name in bound or name in seen):
                raise _ScriptRefusal(f"command name is not a literal: ${name}")
            blocked.add(name)
            bound.pop(name, None)
            seen.pop(name, None)
            continue
        seen[name] = (index, literal, env_var)
    for name, value in seen.items():
        if name not in blocked:
            bound[name] = value


def _bindings_at(
    index: int,
    bound: dict[str, tuple[int, str, str | None]],
    blocked: set[str],
) -> dict[str, tuple[str, str | None]]:
    """Assignments whose command comes before ``index`` and were not blocked."""
    found: dict[str, tuple[str, str | None]] = {}
    for name, (at, literal, env_var) in bound.items():
        if name in blocked or at >= index:
            continue
        found[name] = (literal, env_var)
    return found


def _apply_command_binding(
    stripped: list[str],
    bindings: dict[str, tuple[str, str | None]],
    root: Path | None,
    overrides: dict[str, str],
    fix: dict[str, str],
) -> None:
    """Replace ``$NAME`` with the literal it was assigned, once.

    An absolute python interpreter outside the upload root is ``python3``. ``${VAR:-path}``
    sets ``VAR`` on the runtime; a bare path assignment is recorded for the rewrite trap.
    """
    if not stripped:
        return
    match = _CMD_VAR.match(stripped[0])
    if match is None:
        return
    name = match.group(1) or match.group(2)
    if name not in bindings:
        return
    literal, env_var = bindings[name]
    outside = _abs_python_literal(literal) and (root is None or not _path_inside(literal, root))
    if outside:
        stripped[0] = "python3"
        if env_var:
            overrides[env_var] = "python3"
        else:
            fix[name] = literal
        return
    stripped[0] = literal


def _is_known_tool_name(tool: str, extra_tools: frozenset[str]) -> bool:
    """Is ``tool`` one the classifier has a rule for, as against a program run by path?"""
    return (
        tool in extra_tools
        or _PYTHON_RE.match(tool) is not None
        or tool in _KNOWN_TOOL_NAMES
    )


_KNOWN_TOOL_NAMES = frozenset(
    {
        "cargo", "rustc", "pytest", "uv", "lake", "lean", "node", "npm", "npx", "pnpm", "julia",
        "R", "Rscript", "make", "bash", "sh", "zsh", "git", "curl", "wget", "prisma",
        *MACOS_ONLY_TOOLS,
        *NETWORK_PUBLISH_TOOLS,
        *DB_CONTAINER_TOOLS,
        *INSTALLER_TOOLS,
    }
)


def _review_command(
    sc_words: Sequence[str],
    parsed: ParsedScript,
    *,
    extra_tools: frozenset[str],
    deny_tools: frozenset[str],
    toolchain: set[str],
    bindings: dict[str, tuple[str, str | None]] | None = None,
    scope_root: Path | None = None,
    env_overrides: dict[str, str] | None = None,
    interpreter_fix: dict[str, str] | None = None,
) -> tuple[str | None, str | None]:
    """Classify one command of a script.

    Returns ``(cd target, source target)``, or raises ``_ScriptRefusal`` with the reason.
    ``toolchain`` collects what the compute commands need.
    """
    stripped, _ = _strip_env_prefix(list(sc_words))
    while stripped and Path(stripped[0]).name in _PREFIX_TOOLS:
        name = Path(stripped[0]).name
        stripped = stripped[1:]
        if name == "timeout":
            while stripped and stripped[0].startswith("-") and stripped[0] != "--":
                stripped = stripped[2:] if stripped[0] in ("-s", "-k", "--signal", "--kill-after") else stripped[1:]
            if stripped and re.match(r"^\d+(\.\d+)?[smhd]?$", stripped[0]):
                stripped = stripped[1:]
        elif name == "stdbuf":
            while stripped and stripped[0].startswith("-"):
                stripped = stripped[1:]
        elif stripped and stripped[0].startswith("-"):
            stripped = stripped[1:]
    if not stripped:
        return None, None
    _apply_command_binding(
        stripped, bindings or {}, scope_root, env_overrides if env_overrides is not None else {},
        interpreter_fix if interpreter_fix is not None else {},
    )
    name = stripped[0]
    if SUB in name:
        raise _ScriptRefusal("a command name is a command substitution")
    if name in ("[", "[[", "test"):
        return None, None  # a condition: it runs nothing of its own
    if "$" in name or any(ch in name for ch in "*?["):
        raise _ScriptRefusal(f"command name is not a literal: {name}")
    tool = name.rsplit("/", 1)[-1]  # Path(".").name is ""; "." is the source builtin
    if name != tool and not _is_known_tool_name(tool, extra_tools):
        raise _ScriptRefusal(f"runs a program by path that cannot be read here: {name}")
    if tool == "cd":
        if len(stripped) < 2 or stripped[-1] == "-":
            raise _ScriptRefusal("cd without a directory this can follow")
        return _cd_kind(stripped[-1], parsed), None
    if tool in ("source", "."):
        if len(stripped) < 2:
            raise _ScriptRefusal("source without a file")
        return None, stripped[1]
    if tool in SCRIPT_REFUSED_TOOLS:
        raise _ScriptRefusal(f"{tool!r} runs a command or a file that cannot be read here")
    if tool == "find" and any(a.startswith(("-exec", "-ok")) for a in stripped):
        raise _ScriptRefusal("find -exec runs a command that cannot be read here")

    ok, reason, tc, _assigned, is_compute = _classify_simple_command(
        stripped, extra_tools=extra_tools, deny_tools=deny_tools, in_shell=True
    )
    if is_compute:
        toolchain.update(tc)
        return None, None
    if ok:
        return None, None
    # An installer fetches from package hosts and runs nothing of the owner's.
    sub, _ = _first_subcommand(stripped[1:])
    if tool in INSTALLER_TOOLS or (tool == "uv" and sub not in ("run", "publish")) or (
        tool in ("npm", "pnpm") and sub in ("install", "ci", "i")
    ):
        return None, None
    m = _NOT_ALLOWLISTED.match(reason)
    if m and m.group("tool") == tool and "/" not in name:
        return None, None  # glue: a local utility that none of the rules refuses
    raise _ScriptRefusal(reason)


def review_script(
    inv: ScriptInvocation,
    scope: JobScope,
    cwd: Path,
    home: Path,
    cfg: ColabConfig | None = None,
    *,
    extra_tools: frozenset[str] = frozenset(),
    deny_tools: frozenset[str] = frozenset(),
) -> "EligibilityResult | ScriptReview":
    """Read the script ``inv`` runs and everything it sources, and apply the rules.

    The script and each file it sources must be in what the job uploads, and every command
    in them must pass the rules a ``bash -c`` command passes (network, publishing, database,
    macOS-only, ``deny_tools``). Returns the refusal, or what routing and packing need.
    """
    cfg = cfg or ColabConfig()
    root = scope.root.resolve()
    index = _upload_index(scope)
    try:
        raw_path = Path(_expand_user_path(inv.script, home))
        script_real = Path(os.path.normpath(raw_path if raw_path.is_absolute() else cwd / raw_path)).resolve()
    except OSError as exc:
        return EligibilityResult(False, f"script {inv.script} cannot be read: {exc}", set())
    rel = index.get(script_real)
    why_not: str | None = None
    if rel is None:
        if not _is_under(script_real, root):
            why_not = f"script {inv.script} is outside the upload scope"
        elif scope.is_git:
            why_not = f"script {inv.script} is not tracked, so it would not be uploaded (commit or stage it)"
        else:
            why_not = f"script {inv.script} is in a build or cache directory, so it would not be uploaded"
    elif check_path_privacy(rel, extra_deny_patterns=cfg.deny_patterns) is not None:
        why_not = f"script {inv.script} would be dropped from the upload (secret or private path rule)"
    if why_not is not None:
        return EligibilityResult(False, why_not, set())

    script_dir = os.path.dirname(inv.script)
    base_dirs: list[str] = [""]
    if script_dir and script_dir != ".":
        base_dirs.append(os.path.normpath(script_dir))
    seen: set[Path] = set()
    toolchain: set[str] = set()
    path_values: list[str] = []
    cds: list[tuple[str, str, int]] = []  # (kind, target, line of the cd)
    command_count = 0
    # name -> every directory the script gives it (relative to where it started), or None when
    # a value of it cannot be followed
    var_dirs: dict[str, set[str] | None] = {}
    # Interpreter variables: one unconditional literal assignment, applied only after it.
    bound: dict[str, tuple[int, str, str | None]] = {}
    blocked: set[str] = set()
    used_interp: set[str] = set()
    env_overrides: dict[str, str] = {}
    interpreter_fix: dict[str, str] = {}

    def read(real: Path, display: str, pending_sources: list[str]) -> None:
        """Read one file: classify its commands and leave what it sources in ``pending_sources``."""
        nonlocal command_count
        try:
            if real.stat().st_size > MAX_SCRIPT_BYTES:
                raise _ScriptRefusal(f"{display} is larger than {MAX_SCRIPT_BYTES // 1024} KB")
            text = real.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise _ScriptRefusal(f"{display} cannot be read: {exc}") from exc
        try:
            parsed = parse_shell_script(text, name=display)
        except ScriptSyntaxError as exc:
            raise _ScriptRefusal(f"{display} cannot be parsed: line {exc.line}: {exc.why}") from exc
        # Every directory a variable is given in this file, so that `cd "$VAR"` can be followed
        # wherever the variable is set: in a branch, a loop or after a source.
        assignments: list[tuple[str, str]] = []
        for sc in parsed.commands:
            if len(sc.words) == 1:
                m = _ASSIGN_ANYWHERE.match(sc.words[0])
                if m:
                    assignments.append((sc.words[0].split("=", 1)[0].rstrip("+"), m.group(1)))
        for _ in range(3):  # ROOT=...; SUB="$ROOT/sub": a chain settles in as many rounds
            settled: dict[str, set[str] | None] = {}
            for name, value in assignments:
                dirs = _assigned_dir(value, parsed, script_dir, {**var_dirs, **settled})
                if dirs is None or (name in settled and settled[name] is None):
                    settled[name] = None  # one value this cannot follow is enough
                else:
                    settled[name] = set(settled.get(name) or set()) | dirs
            var_dirs.update(settled)
        _merge_assignments(parsed.commands, bound, blocked, used_interp)
        for index, sc in enumerate(parsed.commands):
            command_count += 1
            for w in sc.words:
                m = _ASSIGN_ANYWHERE.match(w)
                if m and m.group(1):
                    # PATH-like values hold several paths. An absolute python interpreter is
                    # substituted on Colab, so it is not a file the job has to upload.
                    path_values.extend(
                        p for p in m.group(1).split(":") if p and not _abs_python_literal(p)
                    )
                for pm in _PARAMETER_DEFAULT.finditer(w):
                    if pm.group(1) and not _abs_python_literal(pm.group(1)):
                        path_values.append(pm.group(1))
            path_values.extend(sc.redirects)
            if not sc.words:
                continue
            stripped, _ = _strip_env_prefix(list(sc.words))
            if stripped:
                named = _CMD_VAR.match(stripped[0])
                if named:
                    used_interp.add(named.group(1) or named.group(2))
            path_values.extend(w for w in stripped[1:] if SUB not in w and not _abs_python_literal(w))
            cd, source = _review_command(
                sc.words, parsed, extra_tools=extra_tools, deny_tools=deny_tools, toolchain=toolchain,
                bindings=_bindings_at(index, bound, blocked), scope_root=root,
                env_overrides=env_overrides, interpreter_fix=interpreter_fix,
            )
            if cd is not None:
                cds.append((cd[0], cd[1], sc.line))
            if source is not None:
                pending_sources.append(source)
        for name, (at, literal, env_var) in list(bound.items()):
            bound[name] = (-1, literal, env_var)

    try:
        worklist: list[tuple[Path, str, int]] = [(script_real, rel or inv.script, 0)]
        while worklist:
            real, display, depth = worklist.pop(0)
            if real in seen:
                continue
            seen.add(real)
            pending_sources: list[str] = []
            read(real, display, pending_sources)
            for raw in pending_sources:
                if SUB in raw or "$" in raw or any(ch in raw for ch in "*?[`"):
                    raise _ScriptRefusal(f"{display} sources a path this cannot follow: {raw}")
                if raw.startswith(("~", "/")):
                    raise _ScriptRefusal(f"{display} sources a file outside the upload scope: {raw}")
                if depth >= _MAX_SOURCE_DEPTH:
                    raise _ScriptRefusal(f"{display} sources more than {_MAX_SOURCE_DEPTH} files deep")
                found = False
                for base in base_dirs:
                    cand = Path(os.path.normpath(cwd / base / raw)).resolve()
                    if not cand.exists():
                        continue
                    found = True
                    srel = index.get(cand)
                    if srel is None:
                        if not _is_under(cand, root):
                            raise _ScriptRefusal(f"{display} sources a file outside the upload scope: {raw}")
                        kind = "untracked, so it would not be uploaded" if scope.is_git else "in a build or cache directory"
                        raise _ScriptRefusal(f"{display} sources a file outside the upload scope: {raw} ({kind})")
                    if check_path_privacy(srel, extra_deny_patterns=cfg.deny_patterns) is not None:
                        raise _ScriptRefusal(f"{display} sources a file that would be dropped from the upload: {raw}")
                    worklist.append((cand, srel, depth + 1))
                if not found:
                    raise _ScriptRefusal(f"{display} sources a file that is not in the upload scope (not found in it): {raw}")
    except _ScriptRefusal as exc:
        return EligibilityResult(False, f"script {inv.script}: {exc.reason}", set())

    if not toolchain:
        return EligibilityResult(False, f"script {inv.script} contains no eligible compute command", set())
    # Where the script can be when a command runs: where it started, plus every directory it
    # cd's into. A relative path is read from each of them.
    cwd_dirs: list[str] = [""]
    for kind, target, _line in cds:
        if kind == "abs":
            continue
        if kind == "script_dir":
            joined = [_under(script_dir, target)]
        elif kind == "var":
            ref = _var_ref(target)
            known = var_dirs.get(ref[0]) if ref is not None else None
            if ref is None or known is None:
                return EligibilityResult(False, f"script {inv.script}: cd to a path this cannot follow: {target}", set())
            bases = set(known)
            if ref[1] is not None:
                bases.add(os.path.normpath(ref[1]))  # `${VAR:-default}`: the default
            bases.add("")  # unset or empty: `cd ""` leaves the script where it is
            joined = [_under(b, ref[2]) for b in bases]
        else:
            joined = [os.path.normpath(os.path.join(cur, target)) for cur in list(cwd_dirs)]
        for d in joined:
            if d == ".." or d.startswith("../"):
                return EligibilityResult(False, f"script {inv.script}: cd leaves the job's directory ({target})", set())
        cwd_dirs.extend(d for d in joined if d not in cwd_dirs)
    return ScriptReview(
        toolchain=toolchain,
        path_values=path_values + [t for k, t, _line in cds if k == "abs"],
        marker_dirs=cwd_dirs,
        label=rel or inv.script,
        command_count=command_count,
        env_overrides=env_overrides,
        interpreter_fix=interpreter_fix,
    )


def script_runtime_env(
    cmd_list: Sequence[str], cwd: Path, home: Path, cfg: ColabConfig | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """``(env_overrides, interpreter_fix)`` for a script run by path. Both empty otherwise.

    ``env_overrides`` is exported on the runtime (``SIM_DELTA_PYTHON=python3``).
    ``interpreter_fix`` rewrites a variable the script assigns to a macOS python path,
    after that assignment and before the next command. The script file is not edited.
    """
    inv = script_invocation(list(cmd_list))
    if inv is None or inv.refusal:
        return {}, {}
    cwd_path = Path(cwd).expanduser()
    scope, _err = resolve_job_scope(
        cwd_path, command_path_values(list(cmd_list), cwd=cwd_path, home=home), home=home,
    )
    if scope is None:
        return {}, {}
    review = review_script(inv, scope, cwd_path, home, cfg)
    if not isinstance(review, ScriptReview):
        return {}, {}
    return dict(review.env_overrides), dict(review.interpreter_fix)


def script_path_values(cmd_list: Sequence[str], cwd: Path, home: Path, cfg: ColabConfig | None = None) -> list[str]:
    """Every path a script run by path names, for widening the job's scope. Empty when the
    command runs no script, or when the script cannot be read (``classify`` says why)."""
    inv = script_invocation(cmd_list)
    if inv is None or inv.refusal:
        return []
    scope, _err = resolve_job_scope(cwd, command_path_values(cmd_list), home=home)
    if scope is None:
        return []
    review = review_script(inv, scope, cwd, home, cfg)
    return list(review.path_values) if isinstance(review, ScriptReview) else []


def script_marker_dirs(cmd_list: Sequence[str], cwd: Path, home: Path, cfg: ColabConfig | None = None) -> list[str]:
    """Directories relative to the job's directory where a script run by path can be when it
    runs a command: where it started and each ``cd`` target. Bootstrap reads the project
    markers in each. Empty for every other command."""
    inv = script_invocation(cmd_list)
    if inv is None or inv.refusal:
        return []
    scope, _err = resolve_job_scope(cwd, command_path_values(cmd_list), home=home)
    if scope is None:
        return []
    review = review_script(inv, scope, cwd, home, cfg)
    return list(review.marker_dirs) if isinstance(review, ScriptReview) else []


def _is_system_interpreter_path(path: Path, home: Path) -> bool:
    s = str(path)
    if s in _SAFE_DEV_PATHS:
        return True
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path

    allowed_prefixes = (
        Path("/usr/bin"),
        Path("/bin"),
        Path("/usr/local/bin"),
        Path("/opt/homebrew"),
        Path("/Library/Frameworks/Python.framework"),
        Path("/System/Library/Frameworks/Python.framework"),
        home / ".cargo/bin",
        home / ".rustup",
        home / ".elan/bin",
        home / ".local/bin",
        home / ".nvm",
        home / ".pyenv",
        home / ".asdf",
        home / ".mise",
    )
    for cand in (path, resolved):
        for pref in allowed_prefixes:
            try:
                cand.relative_to(pref)
                return True
            except ValueError:
                try:
                    cand.relative_to(pref.resolve())
                    return True
                except (OSError, ValueError):
                    pass
    return False


def _expand_user_path(raw: str, home: Path) -> str:
    if raw == "~":
        return str(home)
    if raw.startswith("~/"):
        return str(home / raw[2:])
    if raw == "$HOME" or raw == "${HOME}":
        return str(home)
    if raw.startswith("$HOME/"):
        return str(home / raw[6:])
    if raw.startswith("${HOME}/"):
        return str(home / raw[8:])
    return raw


def _check_path_value(
    raw: str,
    *,
    worktree_root: Path,
    home: Path,
    label: str,
    allow_system_interpreter: bool = True,
    strict: bool = False,
    outside_noun: str = "worktree",
    cwd: Path | None = None,
) -> str | None:
    """Return refusal reason if ``raw`` points to a forbidden or outside local path.

    ``strict`` (a job's state directory) refuses every path outside the root, existing
    or not: nothing else can be reached from there, so an argument naming elsewhere
    means the job depends on something Colab will not have.
    """
    val = raw.strip()
    if not val:
        return None
    # Skip URLs
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", val):
        return None

    # Check raw markers for iCloud before expansion
    low = val.lower()
    if (
        "mobile documents" in low
        or "com~apple~clouddocs" in low
        or "icloud drive" in low
        or "/icloud/" in low
    ):
        return f"{label} references iCloud path: {raw}"

    expanded_str = _expand_user_path(val, home)
    if not expanded_str.startswith("/"):
        if not (strict and cwd is not None):
            return None
        # A relative path is relative to where the job runs.
        expanded_str = os.path.join(str(cwd), expanded_str)

    # Normalize without requiring existence (lexical normalization + resolve if exists)
    norm_str = os.path.normpath(expanded_str)
    norm_path = Path(norm_str)

    # Check forbidden prefixes even when the path does not exist locally
    forbidden_prefixes: list[tuple[str, Path]] = [
        ("/Volumes", Path("/Volumes")),
        ("~/Desktop", home / "Desktop"),
        ("~/Documents", home / "Documents"),
        ("~/Library", home / "Library"),
    ]
    for name, pref in forbidden_prefixes:
        for cand_p in (norm_path,):
            try:
                cand_p.relative_to(pref)
                return f"{label} references forbidden path ({name}): {raw}"
            except ValueError:
                pass
        # Also check resolved path if it exists (handles symlinks into forbidden roots)
        if norm_path.exists():
            try:
                norm_path.resolve().relative_to(pref.resolve())
                return f"{label} references forbidden path ({name}): {raw}"
            except (OSError, ValueError):
                pass

    # If path resolves inside worktree, it is fine.
    try:
        resolved_wt = worktree_root.resolve()
        if norm_path.exists():
            norm_path.resolve().relative_to(resolved_wt)
            return None
        norm_path.relative_to(resolved_wt)
        return None
    except (OSError, ValueError):
        pass

    # Existing local absolute path outside the worktree (except system interpreters and sockets)
    if norm_path.exists():
        try:
            if stat.S_ISSOCK(norm_path.stat().st_mode):
                return None
        except OSError:
            pass
        if allow_system_interpreter and _is_system_interpreter_path(norm_path, home):
            return None
        if strict:
            return f"{label} points outside the {outside_noun}: {raw}"
        return f"{label} references local path outside {outside_noun}: {raw}"

    if strict:
        if allow_system_interpreter and _is_system_interpreter_path(norm_path, home):
            return None
        return f"{label} points outside the {outside_noun}: {raw}"

    return None


def _extract_path_candidates_from_arg(arg: str) -> list[str]:
    cands = [arg]
    if "=" in arg and not arg.startswith("="):
        _, rhs = arg.split("=", 1)
        if rhs:
            cands.append(rhs)
    return cands


# --- Shell parser for `bash -c` / `sh -c` ---

_REDIR_OPS = frozenset({">", ">>", "<", "2>", "2>>", "1>", "1>>", "&>", "&>>", "<>"})


def _extract_command_substitutions(text: str) -> tuple[list[str], bool]:
    """Extract inner scripts from ``$(...)`` and backticks in ``text`` (outside single quotes)."""
    subs: list[str] = []
    i = 0
    n = len(text)
    in_single = False
    in_double = False
    while i < n:
        ch = text[i]
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if ch == "\\":
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = not in_double
            i += 1
            continue
        if ch == "$" and i + 1 < n and text[i + 1] == "(":
            # Skip arithmetic $(( ... ))
            if i + 2 < n and text[i + 2] == "(":
                i += 3
                continue
            depth = 1
            start = i + 2
            j = start
            s_in_sq = False
            s_in_dq = False
            while j < n and depth > 0:
                c = text[j]
                if s_in_sq:
                    if c == "'":
                        s_in_sq = False
                    j += 1
                    continue
                if c == "\\":
                    j += 2
                    continue
                if c == "'" and not s_in_dq:
                    s_in_sq = True
                elif c == '"':
                    s_in_dq = not s_in_dq
                elif not s_in_dq:
                    if c == "(":
                        depth += 1
                    elif c == ")":
                        depth -= 1
                j += 1
            if depth != 0:
                return [], False
            subs.append(text[start : j - 1])
            i = j
            continue
        if ch == "`":
            start = i + 1
            j = start
            while j < n:
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == "`":
                    break
                j += 1
            if j >= n:
                return [], False
            subs.append(text[start:j])
            i = j + 1
            continue
        i += 1
    if in_single or in_double:
        return [], False
    return subs, True


def _parse_shell_script(script: str) -> tuple[list[list[str]], list[str]] | None:
    """Parse a shell snippet into simple commands and redirection paths.

    Returns ``(commands, redirect_paths)`` or ``None`` if syntax cannot be parsed safely.
    """
    subs, ok = _extract_command_substitutions(script)
    if not ok:
        return None

    commands: list[list[str]] = []
    redirs: list[str] = []

    tokens: list[tuple[str, str]] = []  # (kind: 'word'|'sep'|'redir', value)
    buf: list[str] = []
    i = 0
    n = len(script)
    in_single = False
    in_double = False

    def flush_word() -> None:
        if buf:
            tokens.append(("word", "".join(buf)))
            buf.clear()

    while i < n:
        ch = script[i]
        if in_single:
            if ch == "'":
                in_single = False
            else:
                buf.append(ch)
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n:
                buf.append(script[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
                i += 1
                continue
            buf.append(ch)
            i += 1
            continue

        # Outside quotes
        if ch == "\\" and i + 1 < n:
            buf.append(script[i + 1])
            i += 2
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == "#" and not buf:
            # Comment to end of line
            while i < n and script[i] != "\n":
                i += 1
            continue
        if ch in (" ", "\t", "\r"):
            flush_word()
            i += 1
            continue
        if ch == "\n":
            flush_word()
            tokens.append(("sep", "\n"))
            i += 1
            continue
        if ch == ";":
            flush_word()
            tokens.append(("sep", ";"))
            i += 1
            continue
        if ch == "&":
            if i + 1 < n and script[i + 1] == ">":
                flush_word()
                if i + 2 < n and script[i + 2] == ">":
                    tokens.append(("redir", "&>>"))
                    i += 3
                else:
                    tokens.append(("redir", "&>"))
                    i += 2
                continue
            flush_word()
            if i + 1 < n and script[i + 1] == "&":
                tokens.append(("sep", "&&"))
                i += 2
            else:
                tokens.append(("sep", "&"))
                i += 1
            continue
        if ch == "|":
            flush_word()
            if i + 1 < n and script[i + 1] == "|":
                tokens.append(("sep", "||"))
                i += 2
            else:
                tokens.append(("sep", "|"))
                i += 1
            continue
        if ch in (">", "<"):
            # Handle 2>, 1>, 2>> when buffer is just a single fd digit
            if buf == ["1"] or buf == ["2"]:
                fd_str = buf.pop()
                flush_word()
            else:
                fd_str = ""
                flush_word()
            if i + 1 < n and script[i + 1] == ch:
                tokens.append(("redir", fd_str + ch + ch))
                i += 2
            elif ch == ">" and i + 1 < n and script[i + 1] == "&":
                # fd duplication like 2>&1
                tokens.append(("redir", fd_str + ">&"))
                i += 2
            else:
                tokens.append(("redir", fd_str + ch))
                i += 1
            continue
        if ch in ("(", ")"):
            flush_word()
            tokens.append(("sep", ch))
            i += 1
            continue
        buf.append(ch)
        i += 1

    if in_single or in_double:
        return None
    flush_word()

    cur_cmd: list[str] = []
    idx = 0
    while idx < len(tokens):
        kind, val = tokens[idx]
        if kind == "sep":
            if cur_cmd:
                commands.append(cur_cmd)
                cur_cmd = []
            idx += 1
            continue
        if kind == "redir":
            idx += 1
            if idx < len(tokens) and tokens[idx][0] == "word":
                target = tokens[idx][1]
                # Skip fd targets like 2>&1
                if not val.endswith(">&"):
                    redirs.append(target)
                idx += 1
            continue
        cur_cmd.append(val)
        idx += 1
    if cur_cmd:
        commands.append(cur_cmd)

    # Recursively parse command substitutions so $(open x) is checked too.
    for sub_script in subs:
        parsed_sub = _parse_shell_script(sub_script)
        if parsed_sub is None:
            return None
        sub_cmds, sub_redirs = parsed_sub
        commands.extend(sub_cmds)
        redirs.extend(sub_redirs)

    return commands, redirs


def _extract_curl_wget_hosts(args: Sequence[str]) -> tuple[list[str], bool]:
    """Return ``(hosts, has_non_package_host)`` for curl/wget arguments."""
    hosts: list[str] = []
    skip_next = False
    flags_with_value = frozenset(
        {"-o", "-O", "-H", "-d", "-u", "-A", "-e", "-b", "-c", "-X", "-F", "-T", "--output", "--header", "--data", "--user"}
    )
    for arg in args:
        if skip_next:
            skip_next = False
            continue
        if arg in flags_with_value:
            skip_next = True
            continue
        if arg.startswith("-"):
            continue
        url_cand = arg
        if "://" not in url_cand and "." in url_cand:
            url_cand = "https://" + url_cand
        parsed = urlparse(url_cand)
        if parsed.hostname:
            hosts.append(parsed.hostname.lower())
    if not hosts:
        return [], True
    non_pkg = [h for h in hosts if h not in PACKAGE_HOSTS]
    return hosts, bool(non_pkg)


def _strip_env_prefix(tokens: Sequence[str]) -> tuple[list[str], list[str]]:
    """Strip leading ``KEY=VAL``, ``env [KEY=VAL|-u K]`` and ``nice [-n N]`` prefixes.

    Returns ``(remaining_tokens, assigned_values)``. What follows a stripped ``nice`` is
    classified in full, so the prefix cannot hide a refused command.
    """
    idx = 0
    assigned_vals: list[str] = []
    while idx < len(tokens):
        tok = tokens[idx]
        m = _ASSIGN_RE.match(tok)
        if m:
            assigned_vals.append(m.group(1))
            idx += 1
            continue
        if Path(tok).name == "nice":
            idx += 1
            while idx < len(tokens):
                t2 = tokens[idx]
                if t2 == "--":
                    idx += 1
                    break
                if t2 in ("-n", "-N", "-c") and idx + 1 < len(tokens):
                    idx += 2
                    continue
                if t2.startswith("-"):
                    idx += 1
                    continue
                break
            continue
        if Path(tok).name == "env":
            idx += 1
            while idx < len(tokens):
                t2 = tokens[idx]
                if t2 == "--":
                    idx += 1
                    break
                if t2 in ("-u", "-C", "-S") and idx + 1 < len(tokens):
                    idx += 2
                    continue
                if t2.startswith("-"):
                    idx += 1
                    continue
                assign_m = _ASSIGN_RE.match(t2)
                if assign_m:
                    assigned_vals.append(assign_m.group(1))
                    idx += 1
                    continue
                break
            continue
        break
    return list(tokens[idx:]), assigned_vals


def _first_subcommand(args: Sequence[str], *, flags_with_arg: frozenset[str] = frozenset()) -> tuple[str | None, int]:
    """Return ``(subcommand, index_in_args)`` skipping leading flags."""
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            return (args[i + 1], i + 1) if i + 1 < len(args) else (None, i + 1)
        if a in flags_with_arg:
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        return a, i
    return None, len(args)


def _is_shell_dash_c(args: Sequence[str]) -> str | None:
    """If ``args`` invokes ``-c <script>`` (e.g. ``-c``, ``-lc``, ``-euo pipefail -c``), return script."""
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            return None
        if a == "-o" and i + 1 < len(args):
            i += 2
            continue
        if a.startswith("-") and not a.startswith("--") and len(a) >= 2:
            flags = a[1:]
            if "c" in flags:
                return args[i + 1] if i + 1 < len(args) else ""
            # Handle -euo pipefail
            if flags.endswith("o") and i + 1 < len(args):
                i += 2
                continue
            i += 1
            continue
        return None
    return None


def _classify_simple_command(
    tokens: Sequence[str],
    *,
    extra_tools: frozenset[str],
    deny_tools: frozenset[str],
    in_shell: bool = False,
) -> tuple[bool, str, set[str], list[str], bool]:
    """Classify one simple command.

    Returns ``(ok, reason, toolchains, extra_path_values, is_compute_command)``.
    """
    stripped, assigned_vals = _strip_env_prefix(tokens)
    if not stripped:
        if assigned_vals:
            return True, "env assignment", set(), assigned_vals, False
        return False, "empty command", set(), assigned_vals, False

    exe = stripped[0]
    tool = Path(exe).name
    args = stripped[1:]

    # Shell glue builtins allowed only inside `bash -c` / `sh -c`
    if in_shell and tool in SHELL_GLUE_BUILTINS:
        extra_paths = list(assigned_vals)
        if tool == "cd" and args:
            extra_paths.extend(args)
        elif tool == "export":
            for a in args:
                m = _ASSIGN_RE.match(a)
                if m:
                    extra_paths.append(m.group(1))
        return True, f"shell builtin: {tool}", set(), extra_paths, False

    # Configured deny list
    if tool in deny_tools or tool.lower() in deny_tools:
        return False, f"denied by colab.toml ([auto] deny_tools): {tool}", set(), assigned_vals, False

    # A virtual environment is built on this Mac: its interpreter is not on Colab, so a job
    # that runs it by path would only fail there. `uv run`, or python3 with a requirements
    # file, bootstraps one remotely.
    if any(seg in VENV_DIR_NAMES for seg in Path(exe).parts[:-1]):
        return (
            False,
            f"local virtual-environment interpreter (not on Colab): {exe}; use 'uv run' or 'python3'",
            set(),
            assigned_vals,
            False,
        )

    # macOS-only tools
    if tool in MACOS_ONLY_TOOLS:
        return False, f"macOS-only tool: {tool}", set(), assigned_vals, False

    # Database / container tools
    if tool in DB_CONTAINER_TOOLS:
        return False, f"database/container tool: {tool}", set(), assigned_vals, False

    if tool == "prisma":
        sub, _ = _first_subcommand(args)
        if sub == "migrate":
            return False, "database migration command: prisma migrate", set(), assigned_vals, False
        return False, f"database tool: prisma {sub or ''}".strip(), set(), assigned_vals, False

    # Network / publishing tools
    if tool in NETWORK_PUBLISH_TOOLS:
        return False, f"network/publishing command: {tool}", set(), assigned_vals, False

    if tool == "git":
        sub, _ = _first_subcommand(args, flags_with_arg=frozenset({"-C", "-c", "--git-dir", "--work-tree"}))
        if sub in ("push", "pull", "fetch", "clone", "remote"):
            return False, f"network/publishing command: git {sub}", set(), assigned_vals, False
        return False, f"tool 'git' is not in the Colab-eligible allow list", set(), assigned_vals, False

    if tool in ("curl", "wget"):
        hosts, has_non_pkg = _extract_curl_wget_hosts(args)
        if has_non_pkg:
            bad = next((h for h in hosts if h not in PACKAGE_HOSTS), "unknown")
            return False, f"network command: {tool} to non-package host ({bad})", set(), assigned_vals, False
        if in_shell:
            return True, f"package fetch via {tool}", set(), assigned_vals, False
        return False, f"tool {tool!r} is not a standalone compute command", set(), assigned_vals, False

    # Recursive bash -c / sh -c / zsh -c
    if tool in SCRIPT_SHELLS:
        script = _is_shell_dash_c(args)
        if script is None:
            return False, f"shell execution without -c is not eligible: {tool}", set(), assigned_vals, False
        parsed = _parse_shell_script(script)
        if parsed is None:
            return False, "could not safely parse shell -c command", set(), assigned_vals, False
        sub_cmds, redirs = parsed
        if not sub_cmds:
            return False, "empty shell -c command", set(), assigned_vals, False
        toolchains: set[str] = set()
        extra_paths = list(assigned_vals) + list(redirs)
        has_compute = False
        for sc in sub_cmds:
            sc_ok, sc_reason, sc_tc, sc_paths, sc_is_compute = _classify_simple_command(
                sc,
                extra_tools=extra_tools,
                deny_tools=deny_tools,
                in_shell=True,
            )
            extra_paths.extend(sc_paths)
            # Also collect positional args from subcommand for path checking
            sc_stripped, _ = _strip_env_prefix(sc)
            if len(sc_stripped) > 1:
                extra_paths.extend(sc_stripped[1:])
            if not sc_ok:
                return False, sc_reason, set(), extra_paths, False
            toolchains.update(sc_tc)
            if sc_is_compute:
                has_compute = True
        if not has_compute:
            return False, "shell -c contains no eligible compute command", set(), extra_paths, False
        return True, "eligible shell -c command", toolchains, extra_paths, True

    # Eligible compute tools
    if tool in ("cargo", "rustc"):
        if tool == "cargo":
            sub, _ = _first_subcommand(args, flags_with_arg=frozenset({"-C", "--manifest-path", "--target"}))
            if sub in ("publish", "login", "logout", "yank", "owner"):
                return False, f"network/publishing command: cargo {sub}", set(), assigned_vals, False
        return True, f"eligible tool: {tool}", {"rust"}, assigned_vals, True

    if _PYTHON_RE.match(tool):
        return True, f"eligible tool: {tool}", {"python"}, assigned_vals, True

    if tool == "pytest":
        return True, "eligible tool: pytest", {"python"}, assigned_vals, True

    if tool == "uv":
        sub, idx = _first_subcommand(args, flags_with_arg=frozenset({"--directory", "--project", "-C"}))
        if sub == "publish":
            return False, "network/publishing command: uv publish", set(), assigned_vals, False
        if sub != "run":
            return False, f"only 'uv run' is eligible (got 'uv {sub or ''}')".strip(), set(), assigned_vals, False
        # Inspect inner command after `uv run [flags]`
        inner_args = args[idx + 1 :]
        inner_cmd, inner_idx = _first_subcommand(
            inner_args,
            flags_with_arg=frozenset({"--with", "--python", "-p", "--directory", "--project", "--group", "--extra"}),
        )
        tcs = {"python", "uv"}
        if inner_cmd:
            inner_name = Path(inner_cmd).name
            if inner_name in MACOS_ONLY_TOOLS:
                return False, f"macOS-only tool inside uv run: {inner_name}", set(), assigned_vals, False
            if inner_name in DB_CONTAINER_TOOLS:
                return False, f"database/container tool inside uv run: {inner_name}", set(), assigned_vals, False
            if inner_name in NETWORK_PUBLISH_TOOLS:
                return False, f"network/publishing command inside uv run: {inner_name}", set(), assigned_vals, False
            if inner_name in deny_tools:
                return False, f"denied tool inside uv run: {inner_name}", set(), assigned_vals, False
            if inner_name in ("curl", "wget"):
                _, has_non_pkg = _extract_curl_wget_hosts(inner_args[inner_idx + 1 :])
                if has_non_pkg:
                    return False, f"network command inside uv run: {inner_name}", set(), assigned_vals, False
        return True, "eligible tool: uv run", tcs, assigned_vals, True

    if tool in ("lake", "lean"):
        return True, f"eligible tool: {tool}", {"lean"}, assigned_vals, True

    if tool == "node":
        return True, "eligible tool: node", {"node"}, assigned_vals, True

    if tool in ("npm", "pnpm"):
        sub, idx = _first_subcommand(args, flags_with_arg=frozenset({"--prefix", "-C", "--dir", "--filter"}))
        if sub in ("publish", "login", "adduser", "logout", "unpublish"):
            return False, f"network/publishing command: {tool} {sub}", set(), assigned_vals, False
        if sub not in ("test", "t", "tst", "run", "run-script", "exec"):
            return False, f"only {tool} test/run scripts are eligible (got '{tool} {sub or ''}')".strip(), set(), assigned_vals, False
        rest = args[idx + 1 :]
        if "prisma" in rest and "migrate" in rest:
            return False, "database migration command: prisma migrate", set(), assigned_vals, False
        if sub == "exec" and rest:
            target, tidx = _first_subcommand(rest)
            if target:
                tname = Path(target).name
                if tname in MACOS_ONLY_TOOLS:
                    return False, f"macOS-only tool inside {tool} exec: {tname}", set(), assigned_vals, False
                if tname in DB_CONTAINER_TOOLS:
                    return False, f"database/container tool inside {tool} exec: {tname}", set(), assigned_vals, False
                if tname in NETWORK_PUBLISH_TOOLS:
                    return False, f"network/publishing command inside {tool} exec: {tname}", set(), assigned_vals, False
                if tname == "prisma" and "migrate" in rest[tidx + 1 :]:
                    return False, "database migration command: prisma migrate", set(), assigned_vals, False
        tcs = {"node", "pnpm"} if tool == "pnpm" else {"node"}
        return True, f"eligible tool: {tool} {sub}", tcs, assigned_vals, True

    if tool == "npx":
        target, idx = _first_subcommand(args, flags_with_arg=frozenset({"-p", "--package", "-c", "--call"}))
        if not target:
            return False, "npx missing target command", set(), assigned_vals, False
        tname = Path(target).name
        if tname == "prisma" and "migrate" in args[idx + 1 :]:
            return False, "database migration command: prisma migrate", set(), assigned_vals, False
        if tname in MACOS_ONLY_TOOLS:
            return False, f"macOS-only tool via npx: {tname}", set(), assigned_vals, False
        if tname in DB_CONTAINER_TOOLS:
            return False, f"database/container tool via npx: {tname}", set(), assigned_vals, False
        if tname in NETWORK_PUBLISH_TOOLS:
            return False, f"network/publishing command via npx: {tname}", set(), assigned_vals, False
        if tname in deny_tools:
            return False, f"denied tool via npx: {tname}", set(), assigned_vals, False
        return True, f"eligible tool: npx {tname}", {"node"}, assigned_vals, True

    if tool == "julia":
        return True, "eligible tool: julia", {"julia"}, assigned_vals, True

    if tool in ("R", "Rscript"):
        return True, f"eligible tool: {tool}", {"r"}, assigned_vals, True

    if tool == "make":
        return True, "eligible tool: make", {"make"}, assigned_vals, True

    if tool in extra_tools:
        return True, f"eligible tool (configured extra_tools): {tool}", {tool}, assigned_vals, True

    return False, f"tool {tool!r} is not in the Colab-eligible allow list", set(), assigned_vals, False


def classify(
    cmd: Sequence[str],
    cwd: Path,
    env: Mapping[str, str] | None = None,
    *,
    config: ColabConfig | None = None,
    config_path: Path | None = None,
    now_flag: bool = False,
) -> EligibilityResult:
    """Classify whether ``cmd`` run from ``cwd`` with ``env`` is eligible for auto Colab routing.

    Returns ``EligibilityResult(eligible, reason, toolchain)``, a 3-tuple
    ``(bool, str, set[str])``.
    """
    env_map: Mapping[str, str] = env if env is not None else {}

    cfg = config
    if cfg is None:
        resolved_cfg_path = config_path
        if resolved_cfg_path is None and env_map.get("COLAB_RUN_CONFIG"):
            resolved_cfg_path = Path(env_map["COLAB_RUN_CONFIG"]).expanduser()
        cfg = ColabConfig.load(resolved_cfg_path)

    # 1. Kill switch in colab.toml ([auto] enabled = false)
    if not cfg.auto_enabled:
        return EligibilityResult(
            False,
            "auto Colab routing disabled in colab.toml ([auto] enabled = false)",
            set(),
        )

    # 2. Explicit local/bypass flags and env vars
    cmd_list = list(cmd)
    if now_flag or env_map.get("HEAVY_SLOT_NOW") == "1" or (cmd_list and cmd_list[0] == "--now"):
        return EligibilityResult(False, "--now forces local execution", set())
    if env_map.get("HEAVY_SLOT_LOCAL") == "1":
        return EligibilityResult(False, "HEAVY_SLOT_LOCAL=1 forces local execution", set())
    if env_map.get("REMOTE_RUN") == "1":
        return EligibilityResult(False, "REMOTE_RUN=1 (already running on a remote worker)", set())
    if env_map.get("COLAB_RUN_JOB"):
        return EligibilityResult(False, "already running inside Colab", set())

    if not cmd_list:
        return EligibilityResult(False, "empty command", set())

    # 3. Classify command and extract any nested shell/assignment paths. A script run by path
    #    (`bash run_study.sh`) is read in step 6b, once its scope is known.
    extra_tools = frozenset(cfg.auto_extra_tools)
    deny_tools = frozenset(cfg.auto_deny_tools)
    script_inv = script_invocation(cmd_list)
    if script_inv is not None and script_inv.refusal:
        return EligibilityResult(False, script_inv.refusal, set())
    script_review: ScriptReview | None = None
    if script_inv is None:
        ok, cmd_reason, toolchain, extra_paths, is_compute = _classify_simple_command(
            cmd_list,
            extra_tools=extra_tools,
            deny_tools=deny_tools,
            in_shell=False,
        )
        if not ok or not is_compute:
            return EligibilityResult(False, cmd_reason, set())
    else:
        toolchain = set()

    # 4. Where the job runs decides what it would upload
    home = home_from_env(env_map)
    cwd_path = Path(cwd).expanduser()
    if not cwd_path.exists():
        return EligibilityResult(False, f"cwd does not exist: {cwd_path}", set())
    cwd_resolved = cwd_path.resolve()
    if not cwd_resolved.is_dir():
        return EligibilityResult(False, f"cwd is not a directory: {cwd_path}", set())

    arg_values = command_path_values(cmd_list)
    scope, scope_err = resolve_job_scope(cwd_resolved, arg_values, home=home)
    if scope is None:
        return EligibilityResult(False, scope_err or "cwd is not an uploadable location", set())

    def _scope_refusal(sc: JobScope) -> EligibilityResult | None:
        """5. Protected root and .colab-deny marker."""
        err = is_forbidden_root(sc.root, extra_deny_roots=cfg.deny_roots, home=home)
        if err:
            return EligibilityResult(False, err, set())
        marker = colab_deny_dir(sc)
        if marker is not None:
            return EligibilityResult(False, f"{sc.noun} contains .colab-deny in {marker}", set())
        return None

    refusal = _scope_refusal(scope)
    if refusal is not None:
        return refusal

    # 6. Check command executable, arguments, and shell redirections/assignments for forbidden or local paths
    boundary = scope.git_root or scope.root
    strict = scope.kind == "state"
    for raw_arg in arg_values:
        for cand in _extract_path_candidates_from_arg(raw_arg):
            why = _check_path_value(
                cand,
                worktree_root=boundary,
                home=home,
                label="argument",
                strict=strict,
                outside_noun=scope.noun,
                cwd=cwd_resolved,
            )
            if why:
                return EligibilityResult(False, why, set())

    # 6b. A script run by path: the script and what it sources must be in the upload, and every
    #     command in them must pass the rules a `bash -c` command passes.
    if script_inv is not None and script_review is None:
        assert script_inv.refusal is None
        outcome = review_script(
            script_inv, scope, cwd_resolved, home, cfg, extra_tools=extra_tools, deny_tools=deny_tools
        )
        if isinstance(outcome, EligibilityResult):
            return outcome
        script_review = outcome
        toolchain |= outcome.toolchain
        # 6c. The paths the script names: a relative one counts from each directory the script
        #     can be in when a command runs.
        script_cwds = list(dict.fromkeys(cwd_resolved / d for d in outcome.marker_dirs))
        for raw_arg in outcome.path_values:
            for cand in _extract_path_candidates_from_arg(raw_arg):
                for here in (script_cwds if strict else [cwd_resolved]):
                    why = _check_path_value(
                        cand,
                        worktree_root=boundary,
                        home=home,
                        label=f"script {outcome.label}",
                        strict=strict,
                        outside_noun=scope.noun,
                        cwd=here,
                    )
                    if why:
                        return EligibilityResult(False, why, set())
        # 6d. A path the script names inside the worktree but outside the project's subtree
        #     is uploaded too, so the bundle root widens only as far as it must to hold both.
        scope, scope_err = resolve_job_scope(
            cwd_resolved, arg_values + list(outcome.path_values), home=home
        )
        if scope is None:
            return EligibilityResult(False, scope_err or "cwd is not an uploadable location", set())
        refusal = _scope_refusal(scope)
        if refusal is not None:
            return refusal
        boundary = scope.git_root or scope.root
        strict = scope.kind == "state"

    # 7. Check variables the command itself assigns (KEY=VAL cmd, env KEY=VAL cmd) for forbidden or
    # local outside paths. The ambient shell environment is not scanned: every login shell carries
    # variables pointing at local folders, so scanning it made every job ineligible (2 Dec 2026).
    _, assigned_vals = _strip_env_prefix(cmd_list)
    for val in assigned_vals:
        if not val:
            continue
        for part in val.split(":"):
            why = _check_path_value(
                part,
                worktree_root=boundary,
                home=home,
                label="env assignment",
                strict=strict,
                outside_noun=scope.noun,
                cwd=cwd_resolved,
            )
            if why:
                return EligibilityResult(False, why, set())
    # Inherited variables: refuse only those pointing at forbidden places (/Volumes, Desktop,
    # Documents, Library, iCloud), which a job could read and Colab cannot have.
    for key, val in env_map.items():
        if _is_ignored_env_var(key) or not val:
            continue
        for part in val.split(":"):
            why = _check_path_value(part, worktree_root=boundary, home=home, label=f"env {key}")
            if why and "forbidden path" in why:
                return EligibilityResult(False, why, set())

    # 8. Private-data, confidential-manuscript and size screen of what would be uploaded
    refusal = screen_job_scope(scope, cfg)
    if refusal is not None:
        return refusal

    tc_str = ", ".join(sorted(toolchain))
    if scope.kind == "state":
        scope_note = "state directory"
    else:
        base = scope.git_root or scope.root
        scope_note = f"project subtree {scope.project_root.relative_to(base).as_posix() or '.'}"
    if script_review is not None:
        return EligibilityResult(
            True,
            f"eligible ({tc_str}); script {script_review.label}; scope: {scope_note}",
            toolchain,
        )
    return EligibilityResult(True, f"eligible ({tc_str}); scope: {scope_note}", toolchain)
