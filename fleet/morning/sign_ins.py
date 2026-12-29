"""Whether the AI tools on this Mac are still signed in, noted once an hour with the snapshot.

A Claude Code sign-in ends by itself ("Login reached its time limit"). On 25 Dec 2026 the laptop's did, and
every scheduled Claude job there was passed over for four days before anyone noticed: the picker says "not
signed in" and moves on. Asking is local, takes a tenth of a second and uses no tokens. Over ssh the login
keychain is locked and the answer is always no, so there the last answer from the login session stands."""
import json
import os
import subprocess
import time
from pathlib import Path

REL = ".local/state/fleet/sign-ins.json"


def _ask(home):
    """True or False, or None when the tool is missing or gave no answer."""
    tool = Path(home) / ".local/bin/claude"
    if not tool.exists():
        return None
    try:
        out = subprocess.run([str(tool), "auth", "status"], capture_output=True, text=True, timeout=20).stdout
        answer = json.loads(out).get("loggedIn")
    except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
        return None
    return answer if isinstance(answer, bool) else None


def read(home):
    try:
        got = json.loads((Path(home) / REL).read_text())
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        return {}


def collect(home, ask=_ask, now=None, env=os.environ):
    """Record this hour's answer. `last_in` is when Claude was last seen signed in; it stays when that ends."""
    if env.get("SSH_CONNECTION"):
        return read(home)
    answer = ask(home)
    if answer is None:
        return read(home)
    now, rec = int(now if now is not None else time.time()), read(home)
    old = rec.get("claude") if isinstance(rec.get("claude"), dict) else {}
    rec["claude"] = {"signed_in": answer, "checked": now, "last_in": now if answer else old.get("last_in")}
    path = Path(home) / REL
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec) + "\n")
    tmp.replace(path)
    return rec
