"""Tests for langchat_activity.py. Plain functions; run with  python test_langchat_activity.py"""

import json
import tempfile
from datetime import datetime
from pathlib import Path

from langchat_activity import LangChatActivity, STALE_SECONDS

T0 = datetime(2026, 11, 28, 12, 0, 0).timestamp()


def rec(event, tid=1, at=T0, payload=""):
    return json.dumps({"ts": datetime.fromtimestamp(at).isoformat(), "event": event, "id": tid,
                       "payload": payload}) + "\n"


def setup():
    d = tempfile.TemporaryDirectory()
    path = Path(d.name) / "events.jsonl"
    clock = [T0]
    return d, path, clock, LangChatActivity(path, clock=lambda: clock[0])


def append(path, text):
    with open(path, "a", encoding="utf-8") as f:
        f.write(text)


def test_missing_and_empty_file_is_idle():
    d, path, clock, a = setup()
    with d:
        assert a.poll() is None
        path.write_text("")
        assert a.poll() is None


def test_task_lifecycle():
    d, path, clock, a = setup()
    with d:
        append(path, rec("submitted"))
        assert a.poll() is None                                   # queued isn't working
        append(path, rec("started"))
        assert a.poll() == "Working on a LangChat task"
        append(path, rec("tool_start", payload="web_search"))
        assert a.poll() == "LangChat is using web_search"
        append(path, rec("awaiting"))
        assert a.poll() is None                                   # waiting on the user
        append(path, rec("resumed"))
        assert a.poll() == "Working on a LangChat task"
        append(path, rec("done"))
        assert a.poll() is None


def test_two_tasks_newest_wins_and_error_ends_one():
    d, path, clock, a = setup()
    with d:
        append(path, rec("started", 1, T0) + rec("started", 2, T0 + 5) + rec("tool_start", 2, T0 + 6, "code_assistant"))
        assert a.poll() == "LangChat is using code_assistant"
        append(path, rec("error", 2, T0 + 7))
        assert a.poll() == "Working on a LangChat task"
        append(path, rec("done", 1, T0 + 8))
        assert a.poll() is None


def test_stale_task_is_dropped():
    d, path, clock, a = setup()
    with d:
        append(path, rec("started"))
        assert a.poll()
        clock[0] = T0 + STALE_SECONDS + 1
        assert a.poll() is None


def test_truncation_restarts_and_partial_lines_wait():
    d, path, clock, a = setup()
    with d:
        append(path, rec("started", 1) + rec("tool_start", 1, payload="git"))
        assert a.poll() == "LangChat is using git"
        path.write_text("")                                       # LangChat restarted
        assert a.poll() is None and a.offset == 0
        line = rec("started", 3)
        append(path, line[:20])                                   # half-written line
        assert a.poll() is None
        append(path, line[20:])
        assert a.poll() == "Working on a LangChat task"


def test_bad_lines_are_skipped():
    d, path, clock, a = setup()
    with d:
        append(path, "not json\n[1,2]\n" + json.dumps({"event": "started"}) + "\n" + rec("started", 9))
        assert a.poll() == "Working on a LangChat task"
        assert list(a.active) == [9]


if __name__ == "__main__":
    tests = [(n, fn) for n, fn in sorted(globals().items()) if n.startswith("test_")]
    for name, fn in tests:
        fn()
        print("ok  ", name)
    print(f"{len(tests)} passed")
