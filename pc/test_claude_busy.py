"""Tests for claude_busy.py's session bookkeeping. No listener and no state file are touched.
Run with  python test_claude_busy.py"""

import claude_busy as B

T = 1_000_000.0


def test_start_adds_session():
    s = B.update({}, "start", "a", T)
    assert s == {"a": T}
    assert B.busy_seconds(s, T) == B.SESSION_SECONDS


def test_stop_last_session_clears():
    s = B.update({"a": T}, "stop", "a", T + 5)
    assert s == {}
    assert B.busy_seconds(s, T + 5) == 0


def test_other_session_keeps_volt_busy():
    s = B.update({"a": T, "b": T + 10}, "stop", "a", T + 20)
    assert s == {"b": T + 10}
    assert B.busy_seconds(s, T + 20) == B.SESSION_SECONDS - 10


def test_stale_session_dropped():
    s = B.update({"old": T}, "start", "new", T + B.SESSION_SECONDS + 1)
    assert set(s) == {"new"}


def test_stop_unknown_session_is_harmless():
    s = B.update({"a": T}, "stop", "zzz", T + 1)
    assert s == {"a": T}


def test_garbage_state_values_ignored():
    s = B.update({"a": "yesterday", "b": None, "c": T}, "start", "d", T + 1)
    assert set(s) == {"c", "d"}


def test_restart_refreshes_timer():
    s = B.update({"a": T}, "start", "a", T + 100)
    assert s == {"a": T + 100}
    assert B.busy_seconds(s, T + 100) == B.SESSION_SECONDS


if __name__ == "__main__":
    tests = [(n, fn) for n, fn in sorted(globals().items()) if n.startswith("test_")]
    for name, fn in tests:
        fn()
        print("ok  ", name)
    print(f"{len(tests)} passed")
