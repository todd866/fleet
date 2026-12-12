"""The board of record is the hub. This Mac queues when the hub is away.

`observe` and `hook` never call this on the request path. `flush` does,
in another process.
"""
import fcntl
import shlex
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

from cowork.store import default_state_dir, load_config

# With no config file the hub is the ssh alias `hub` (and `hub-lan`): example names. A site
# names its own in ~/.config/cowork/config.json: {"hub": "...", "hub_aliases": ["...", "..."]}.
FLEET_HUB = {"hub": "hub", "hub_aliases": ["hub", "hub-lan"]}
MUTATIONS = {
    "claim", "heartbeat", "note", "release", "handoff", "done",
    "join", "leave", "child", "update", "item",
}
HOST_COMMANDS = MUTATIONS | {"mine", "context", "observe"}


def config_is_explicit():
    if os.environ.get("COWORK_CONFIG"):
        return True
    return (Path.home() / ".config" / "cowork" / "config.json").is_file()


def effective_config():
    cfg = dict(load_config())
    if config_is_explicit():
        return cfg
    if cfg.get("hub"):
        return cfg
    merged = {"hub": FLEET_HUB["hub"], "hub_aliases": list(FLEET_HUB["hub_aliases"])}
    merged.update(cfg)
    return merged


def hub_targets(config):
    ordered = []
    for name in [config.get("hub"), *(config.get("hub_aliases") or [])]:
        if name and name not in ordered:
            ordered.append(name)
    return ordered


def should_forward(config, host_id):
    if os.environ.get("COWORK_LOCAL") == "1":
        return False
    targets = hub_targets(config)
    if not targets or host_id in targets:
        return False
    return True


def with_host(argv, host, command):
    if command not in HOST_COMMANDS or "--host" in argv or not host:
        return list(argv)
    return [*argv, "--host", host]


def ssh_cowork(host, argv, stdin="", timeout=2):
    cmd = [
        "ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={timeout}",
        host, "env", "COWORK_LOCAL=1", "PATH=$HOME/.local/bin:/opt/homebrew/bin:/usr/bin:/bin", "$HOME/.local/bin/cowork", *[shlex.quote(a) for a in argv],
    ]
    try:
        return subprocess.run(
            cmd, input=stdin or None, capture_output=True, text=True, timeout=timeout + 15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def forward(argv, config, stdin=""):
    """(delivered, result). delivered is false when every alias is away."""
    for host in hub_targets(config):
        result = ssh_cowork(host, argv, stdin=stdin)
        if result is None or result.returncode == 255:
            continue
        return True, result
    return False, None


def queue_path(root=None):
    return (Path(root) if root else default_state_dir()) / "queue.jsonl"


@contextmanager
def _queue_lock(path):
    # Hold for local file operations only. Hooks must never wait on ssh.
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def enqueue(argv, root=None, stdin=""):
    path = queue_path(root)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    item = {"argv": list(argv)}
    if stdin:
        item["stdin"] = stdin
    with _queue_lock(path):
        with path.open("ab+") as handle:
            os.fchmod(handle.fileno(), 0o600)
            if handle.tell():
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) != b"\n":
                    handle.write(b"\n")  # isolate a partial record from the next claim
            handle.write(json.dumps(item, sort_keys=True).encode() + b"\n")


def spawn_flush():
    if os.environ.get("COWORK_FLUSH") == "0":
        return
    env = os.environ.copy()
    env["COWORK_LOCAL"] = "1"
    env["COWORK_FLUSH"] = "0"
    subprocess.Popen(
        [sys.executable, "-P", "-m", "cowork", "flush"],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def flush(config=None, root=None):
    path = queue_path(root)
    if not path.is_file():
        return 0
    config = config if config is not None else effective_config()
    # A second background flush must not send the same batch. The owner
    # picks up claims appended while it was away, without locking out writers.
    with path.with_suffix(".flush.lock").open("a") as owner:
        try:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        while True:
            with _queue_lock(path):
                if not path.exists():
                    return 0
                batch = path.read_bytes()
            consumed = 0
            rc = 0
            for line in batch.splitlines(keepends=True):
                if line.strip():
                    try:
                        item = json.loads(line)
                        argv = item["argv"]
                        stdin = item.get("stdin", "")
                        if (not isinstance(argv, list) or not argv or
                                not all(isinstance(a, str) for a in argv) or not isinstance(stdin, str)):
                            raise ValueError
                    except (KeyError, TypeError, ValueError):
                        print(f"cowork: malformed record retained in {path}", file=sys.stderr)
                        rc = 65
                        break
                    delivered, result = forward(argv, config, stdin=stdin)
                    if not delivered:
                        rc = 75
                        break
                    if result.returncode:
                        print(f"cowork: hub rejected queued command (exit {result.returncode}), "
                              f"retained in {path}", file=sys.stderr)
                        rc = result.returncode
                        break
                consumed += len(line)
            with _queue_lock(path):
                current = path.read_bytes()
                if not current.startswith(batch):
                    print(f"cowork: queue changed during delivery: {path}", file=sys.stderr)
                    return 75
                remaining = current[consumed:]
                if remaining and consumed:
                    temp = path.with_suffix(".tmp")
                    with temp.open("wb") as handle:
                        os.fchmod(handle.fileno(), 0o600)
                        handle.write(remaining)
                    temp.replace(path)
                elif not remaining:
                    path.unlink()
                if rc or not remaining:
                    fcntl.flock(owner, fcntl.LOCK_UN)
                    return rc
