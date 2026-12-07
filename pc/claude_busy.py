"""Make Volt work at his laptop while Claude Code is working on a prompt.

Run from Claude Code hooks (see "Claude Code" under "Busy" in the README):

    UserPromptSubmit            -> python pc/claude_busy.py start
    Stop / StopFailure / Interrupt -> python pc/claude_busy.py stop

Claude Code passes the hook's JSON on stdin; only its "session_id" is read. Several
sessions can work at once, so the sessions still working are kept in a small state file
and Volt stops only when the last one finishes. A session that never reports back (the
app was closed mid-turn) drops out after SESSION_SECONDS.

It reads the token and port from desk_config.json beside it and posts to the listener on
this PC (POST /api/busy). It never fails the hook: if the listener isn't running, or
anything else goes wrong, it exits 0 quietly so Claude Code carries on.
"""

import json
import os
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "desk_config.json"
STATE = Path(tempfile.gettempdir()) / "desk_claude_busy.json"
SESSION_SECONDS = 30 * 60   # how long one prompt may keep Volt busy without reporting back
NOTE = "Claude is thinking"


def active_sessions(state, now):
    """The sessions still working: started, not stopped, and not older than SESSION_SECONDS."""
    return {s: t for s, t in state.items()
            if isinstance(t, (int, float)) and now - t < SESSION_SECONDS}


def update(state, action, session, now):
    """Apply start/stop for one session; returns the new state."""
    state = active_sessions(state, now)
    if action == "start":
        state[session] = now
    else:
        state.pop(session, None)
    return state


def busy_seconds(state, now):
    """Seconds Volt should stay busy: until the newest working session would time out."""
    if not state:
        return 0
    return max(1, int(max(state.values()) + SESSION_SECONDS - now))


def load_state():
    try:
        data = json.loads(STATE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.replace(tmp, STATE)


def post_busy(seconds):
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    query = urllib.parse.urlencode({"seconds": seconds, "note": NOTE})
    req = urllib.request.Request(
        f"http://127.0.0.1:{int(cfg.get('port', 8765))}/api/busy?{query}",
        method="POST", headers={"X-Token": cfg["token"]}, data=b"")
    urllib.request.urlopen(req, timeout=2).read()


def main(argv):
    action = argv[1] if len(argv) > 1 else ""
    if action not in ("start", "stop"):
        print("usage: claude_busy.py start|stop  (hook JSON on stdin)", file=sys.stderr)
        return 0
    try:
        hook = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        hook = {}
    session = str(hook.get("session_id") or "unknown")
    now = time.time()
    state = update(load_state(), action, session, now)
    try:
        save_state(state)
    except OSError:
        pass
    try:
        post_busy(busy_seconds(state, now))
    except Exception:
        pass   # listener not running, no config: never get in Claude Code's way
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
