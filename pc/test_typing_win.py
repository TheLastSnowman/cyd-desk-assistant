import ctypes
import sys
import typing_win


def merged(calls):
    """All SendInput calls as one (count, events), as if sent at once."""
    return sum(c for c, _ in calls), [e for _, es in calls for e in es]


def test_type_text_sends_unicode_pairs():
    calls = []

    def fake_send_input(count, events):
        calls.append((count, list(events)))
        return count

    result = typing_win.type_text("Hi", send_input=fake_send_input, focused=lambda: 1, gap=0)
    assert result is True
    assert len(calls) == 2          # one SendInput call per character
    count, events = merged(calls)
    assert count == 4
    for e in events:
        assert e.type == 1
        assert e.union.ki.wVk == 0
    downs = [e for e in events if e.union.ki.dwFlags == typing_win.KEYEVENTF_UNICODE]
    ups = [e for e in events if e.union.ki.dwFlags == (typing_win.KEYEVENTF_UNICODE | typing_win.KEYEVENTF_KEYUP)]
    assert len(downs) == 2
    assert len(ups) == 2
    wscan_seq = [e.union.ki.wScan for e in events]
    assert wscan_seq == [72, 72, 105, 105]


def test_newlines_become_spaces_never_enter():
    calls = []

    def fake_send_input(count, events):
        calls.append((count, list(events)))
        return count

    result = typing_win.type_text("a\r\nb", send_input=fake_send_input, focused=lambda: 1, gap=0)
    assert result is True
    count, events = merged(calls)
    assert count == 6
    wscan_seq = [e.union.ki.wScan for e in events]
    assert wscan_seq == [97, 97, 32, 32, 98, 98]
    for e in events:
        assert e.union.ki.wScan != 0x0D
        assert e.union.ki.wVk == 0

    calls.clear()
    result = typing_win.type_text("a\nb", send_input=fake_send_input, focused=lambda: 1, gap=0)
    assert result is True
    count2, events2 = merged(calls)
    assert count2 == 6
    wscan_seq2 = [e.union.ki.wScan for e in events2]
    assert wscan_seq2 == [97, 97, 32, 32, 98, 98]


def test_astral_char_surrogate_pair():
    calls = []

    def fake_send_input(count, events):
        calls.append((count, list(events)))
        return count

    result = typing_win.type_text("\U0001F680", send_input=fake_send_input, focused=lambda: 1, gap=0)
    assert result is True
    count, events = merged(calls)
    assert count == 4
    wscan_seq = [e.union.ki.wScan for e in events]
    assert wscan_seq == [0xD83D, 0xD83D, 0xDE80, 0xDE80]


def test_empty_text():
    called = []

    def fake_send_input(count, events):
        called.append(True)
        return count

    result = typing_win.type_text("", send_input=fake_send_input, focused=lambda: 1, gap=0)
    assert result is False
    assert len(called) == 0

    # "\r\n" alone becomes a single space — not empty, so it types one char.
    called.clear()
    result = typing_win.type_text("\r\n", send_input=fake_send_input, focused=lambda: 1, gap=0)
    assert result is True
    assert len(called) == 1


def test_partial_send_fails():
    def zero_send(count, events):
        return 0

    result = typing_win.type_text("x", send_input=zero_send, focused=lambda: 1, gap=0)
    assert result is False

    def short_send(count, events):
        return count - 1

    result = typing_win.type_text("x", send_input=short_send, focused=lambda: 1, gap=0)
    assert result is False


def test_foreground_no_user32():
    saved = typing_win._user32
    try:
        typing_win._user32 = None
        hwnd, title, pid = typing_win.foreground()
        assert hwnd == 0
        assert title == ""
        assert pid == 0
    finally:
        typing_win._user32 = saved


def test_is_elevated_non_windows():
    if sys.platform != "win32":
        result = typing_win.is_elevated(1)
        assert result is False


def test_module_api():
    assert callable(typing_win.type_text)
    assert callable(typing_win.foreground)
    assert callable(typing_win.is_elevated)
    assert typing_win.KEYEVENTF_UNICODE == 0x0004
    assert typing_win.KEYEVENTF_KEYUP == 0x0002


def test_input_struct_size():
    # INPUT is 40 bytes on 64-bit Windows, 28 on 32-bit Windows.
    # On Linux the struct layout differs (LONG is 8 bytes, not 4), so we
    # skip the size assertion there and only check that sizeof works.
    size = ctypes.sizeof(typing_win.INPUT)
    if sys.platform == "win32":
        assert size in (40, 28), f"sizeof(INPUT) is {size}, expected 40 (64-bit) or 28 (32-bit)"
    else:
        # On Linux, just verify sizeof returns a positive integer.
        assert size > 0


def test_default_sender_receives_array_not_list():
    # Replace _user32 with a fake whose SendInput checks its argument type.
    # Never call the real SendInput.
    original_user32 = typing_win._user32
    try:
        class FakeUser32:
            def __init__(self):
                self.received = None

            def SendInput(self, count, events, size):
                self.received = events
                return count

        fake = FakeUser32()
        typing_win._user32 = fake
        # Call _default_send_input directly with a small event list.
        events = [typing_win.INPUT() for _ in range(2)]
        result = typing_win._default_send_input(2, events)
        # The argument passed to SendInput must be a ctypes array, not a list.
        assert isinstance(fake.received, ctypes.Array), (
            f"SendInput received {type(fake.received)}, expected ctypes.Array"
        )
        assert result == 2
    finally:
        typing_win._user32 = original_user32


def test_one_character_per_call_with_a_gap():
    calls, slept = [], []
    def send(count, events):
        calls.append([chr(e.union.ki.wScan) for e in events])
        return count
    assert typing_win.type_text("ab\U0001F680", send_input=send, focused=lambda: 7,
                                gap=0.01, sleep=slept.append)
    assert calls[:2] == [["a", "a"], ["b", "b"]] and len(calls[2]) == 4   # pair stays together
    assert slept == [0.01] * 3
    assert typing_win.CHAR_GAP_S == 0.01


def test_stops_when_the_focused_window_changes():
    calls = []
    def send(count, events):
        calls.append(count)
        return count
    windows = iter([5, 5, 9, 9, 9])   # target, then: still 5, then clicked elsewhere
    assert typing_win.type_text("hello", send_input=send, focused=lambda: next(windows),
                                gap=0) is False
    assert len(calls) == 2


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    count = 0
    for t in tests:
        t()
        count += 1
    print(f"{count} passed")
