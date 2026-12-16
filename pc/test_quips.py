"""Tests for quips.py. Plain functions; run with  python test_quips.py  (or pytest)."""

import sys
import quips as Q


def test_context_normal():
    view = {"mood": "happy", "battery": 85.0, "fun": 70.0}
    ctx = Q.context(view, hour=14)
    assert ctx["mood"] == "happy"
    assert ctx["battery"] == 85.0
    assert ctx["fun"] == 70.0
    assert ctx["part_of_day"] == "afternoon"


def test_context_malformed():
    assert Q.context("not a dict", hour=12) == {}
    assert Q.context({}, hour=12) == {}
    assert Q.context({"battery": 50}, hour=12) == {}


def test_context_missing_keys_omitted():
    view = {"mood": "idle"}
    ctx = Q.context(view, hour=10)
    assert "battery" not in ctx
    assert "fun" not in ctx
    assert "fixed_note" not in ctx
    assert ctx["part_of_day"] == "morning"


def test_context_presence_sitting():
    view = {"mood": "idle"}
    pres = {"sitting_s": 3700}
    ctx = Q.context(view, hour=12, presence=pres)
    assert ctx["sitting_min"] == 61


def test_context_last_game_without_name_omitted():
    view = {"mood": "happy"}
    ctx = Q.context(view, hour=12, last_game={"minutes": 45})
    assert "last_game" not in ctx


def test_part_of_day_boundaries():
    assert Q.part_of_day(5) == "morning"
    assert Q.part_of_day(12) == "afternoon"
    assert Q.part_of_day(17) == "evening"
    assert Q.part_of_day(22) == "night"
    assert Q.part_of_day(0) == "night"


def test_situation_key_empty():
    assert Q.situation_key({}) == ""


def test_situation_key_stable_one_minute_later():
    ctx1 = {"mood": "happy", "part_of_day": "afternoon", "battery": 50, "fun": 60, "sitting_min": 10, "usage_pct": 40}
    ctx2 = {"mood": "happy", "part_of_day": "afternoon", "battery": 50, "fun": 60, "sitting_min": 11, "usage_pct": 45}
    assert Q.situation_key(ctx1) == Q.situation_key(ctx2)


def test_situation_key_mood_change():
    ctx1 = {"mood": "happy", "part_of_day": "afternoon"}
    ctx2 = {"mood": "sad", "part_of_day": "afternoon"}
    assert Q.situation_key(ctx1) != Q.situation_key(ctx2)


def test_situation_key_part_of_day_change():
    ctx1 = {"mood": "happy", "part_of_day": "morning"}
    ctx2 = {"mood": "happy", "part_of_day": "afternoon"}
    assert Q.situation_key(ctx1) != Q.situation_key(ctx2)


def test_situation_key_battery_crossing_20():
    ctx1 = {"mood": "happy", "part_of_day": "afternoon", "battery": 15}
    ctx2 = {"mood": "happy", "part_of_day": "afternoon", "battery": 25}
    assert Q.situation_key(ctx1) != Q.situation_key(ctx2)


def test_situation_key_battery_same_band():
    ctx1 = {"mood": "happy", "part_of_day": "afternoon", "battery": 45}
    ctx2 = {"mood": "happy", "part_of_day": "afternoon", "battery": 48}
    assert Q.situation_key(ctx1) == Q.situation_key(ctx2)


def test_situation_key_fun_crossing_80():
    ctx1 = {"mood": "happy", "part_of_day": "afternoon", "fun": 75}
    ctx2 = {"mood": "happy", "part_of_day": "afternoon", "fun": 85}
    assert Q.situation_key(ctx1) != Q.situation_key(ctx2)


def test_situation_key_last_game_appearing():
    ctx1 = {"mood": "happy", "part_of_day": "afternoon"}
    ctx2 = {"mood": "happy", "part_of_day": "afternoon", "last_game": {"name": "Tarkov", "minutes": 45}}
    assert Q.situation_key(ctx1) != Q.situation_key(ctx2)


def test_situation_key_last_game_minutes_differing():
    ctx1 = {"mood": "happy", "part_of_day": "afternoon", "last_game": {"name": "Tarkov", "minutes": 45}}
    ctx2 = {"mood": "happy", "part_of_day": "afternoon", "last_game": {"name": "Tarkov", "minutes": 60}}
    assert Q.situation_key(ctx1) == Q.situation_key(ctx2)


def test_required_word_hungry():
    ctx = {"mood": "hungry"}
    assert Q.required_word(ctx) == "Charge"


def test_required_word_sad():
    ctx = {"mood": "sad"}
    assert Q.required_word(ctx) == "Play"


def test_required_word_stretch_note():
    ctx = {"mood": "idle", "fixed_note": "You've sat 3h: stretch break?"}
    assert Q.required_word(ctx) == "stretch|break"


def test_required_word_other_note():
    ctx = {"mood": "idle", "fixed_note": "Some other note"}
    assert Q.required_word(ctx) is None


def test_required_word_empty_ctx():
    assert Q.required_word({}) is None


def test_build_messages_basic():
    name = "Volt"
    ctx = {"mood": "happy", "battery": 85, "part_of_day": "afternoon"}
    recent = ["I'm doing great!", "Bzzt bzzt!"]
    msgs = Q.build_messages(name, ctx, recent)
    
    assert len(msgs) == 2
    assert msgs[0]["role"] == "system"
    assert name in msgs[0]["content"]
    assert "40" in msgs[0]["content"]
    assert "I'm doing great!" in msgs[0]["content"]
    assert "Bzzt bzzt!" in msgs[0]["content"]
    
    assert msgs[1]["role"] == "user"
    assert "mood: happy" in msgs[1]["content"]


def test_build_messages_with_required_word():
    ctx = {"mood": "hungry"}
    msgs = Q.build_messages("Volt", ctx, [])
    assert "Charge" in msgs[0]["content"]


def test_clean_normal_text():
    ctx = {"mood": "happy"}
    result = Q.clean("I'm doing great!", ctx)
    assert result == "I'm doing great!"


def test_clean_strips_whitespace_and_quotes():
    ctx = {"mood": "happy"}
    assert Q.clean("  hello  ", ctx) == "hello"
    assert Q.clean('"hello"', ctx) == "hello"
    assert Q.clean("' \"hi\" '", ctx) == "hi"


def test_clean_multiline_keeps_first():
    ctx = {"mood": "happy"}
    result = Q.clean("First line\nSecond line", ctx)
    assert result == "First line"


def test_clean_non_ascii():
    ctx = {"mood": "happy"}
    result = Q.clean("volt's café", ctx)
    assert result == "volt's cafe"


def test_clean_empty_string():
    ctx = {"mood": "happy"}
    assert Q.clean("", ctx) is None


def test_clean_whitespace_only():
    ctx = {"mood": "happy"}
    assert Q.clean("   ", ctx) is None


def test_clean_over_length():
    ctx = {"mood": "happy"}
    long_text = "a" * 41
    assert Q.clean(long_text, ctx) is None


def test_clean_exactly_40():
    ctx = {"mood": "happy"}
    text = "a" * 40
    result = Q.clean(text, ctx)
    assert result == text


def test_clean_hungry_missing_charge():
    ctx = {"mood": "hungry"}
    assert Q.clean("I need power", ctx) is None


def test_clean_hungry_with_charge():
    ctx = {"mood": "hungry"}
    result = Q.clean("tap Charge now", ctx)
    assert result == "tap Charge now"


def test_clean_sad_needs_play():
    ctx = {"mood": "sad"}
    assert Q.clean("I'm bored", ctx) is None
    result = Q.clean("Let's Play together", ctx)
    assert result == "Let's Play together"


def test_clean_stretch_note():
    ctx = {"mood": "idle", "fixed_note": "stretch break?"}
    assert Q.clean("Time for a stretch", ctx) == "Time for a stretch"
    assert Q.clean("Take a break now", ctx) == "Take a break now"
    assert Q.clean("Do something else", ctx) is None


def test_clean_recent_quip():
    ctx = {"mood": "happy"}
    recent = ["I'm doing great!", "Bzzt bzzt!"]
    assert Q.clean("I'M DOING GREAT!", ctx, recent=recent) is None
    assert Q.clean("Something new", ctx, recent=recent) == "Something new"


def test_clean_text_none():
    ctx = {"mood": "happy"}
    assert Q.clean(None, ctx) is None


# --- Quipper tests -------------------------------------------------------

import logging
import threading


class FakeClock:
    """Zero-arg callable returning a settable time, with advance().

    Starts high so that the first ask is not blocked by min_interval (the
    Quipper's _last_call begins at 0.0, mirroring real time.time()).
    """

    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeAsk:
    """Records calls; returns queued responses or raises queued exceptions."""

    def __init__(self, responses=None):
        self.responses = list(responses) if responses else []
        self.calls = 0
        self.block = None  # optional threading.Event to block on

    def __call__(self, messages):
        self.calls += 1
        if self.block is not None:
            self.block.wait()
        if self.responses:
            item = self.responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return "default quip"


class _RecordHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


def _quipper(ask, clock=None, **kw):
    return Q.Quipper(ask, clock=clock or FakeClock(), **kw)


def test_quipper_cached_return():
    ask = FakeAsk(["I'm doing great!"])
    q = _quipper(ask)
    ctx = {"mood": "happy", "part_of_day": "afternoon"}

    assert q.note(ctx, gpu_ok=True) is None  # starts a thread
    q.wait_idle()
    result = q.note(ctx, gpu_ok=True)
    assert result == "I'm doing great!"
    assert ask.calls == 1


def test_quipper_gpu_not_ok():
    ask = FakeAsk(["hello"])
    q = _quipper(ask)
    ctx = {"mood": "happy", "part_of_day": "afternoon"}

    assert q.note(ctx, gpu_ok=False) is None
    q.wait_idle()
    assert ask.calls == 0


def test_quipper_min_interval():
    clock = FakeClock()
    # ctx2 is sad and requires the word "Play".
    ask = FakeAsk(["first quip", "Let's Play now"])
    q = _quipper(ask, clock=clock, min_interval=600)

    ctx1 = {"mood": "happy", "part_of_day": "afternoon"}
    assert q.note(ctx1, gpu_ok=True) is None
    q.wait_idle()
    assert ask.calls == 1

    # Change mood (key change) but stay within min_interval.
    clock.advance(60)
    ctx2 = {"mood": "sad", "part_of_day": "afternoon"}
    assert q.note(ctx2, gpu_ok=True) is None  # blocked by min_interval
    assert ask.calls == 1

    # Advance past min_interval (measured from _last_call) -> new ask happens.
    clock.advance(600)
    assert q.note(ctx2, gpu_ok=True) is None
    q.wait_idle()
    assert ask.calls == 2
    result = q.note(ctx2, gpu_ok=True)
    assert result == "Let's Play now"
    assert ask.calls == 2


def test_quipper_one_request_at_a_time():
    clock = FakeClock()
    block = threading.Event()
    ask = FakeAsk(["the quip"])
    ask.block = block
    q = _quipper(ask, clock=clock)

    ctx = {"mood": "happy", "part_of_day": "afternoon"}
    assert q.note(ctx, gpu_ok=True) is None
    assert q.note(ctx, gpu_ok=True) is None  # thread still alive -> no second ask
    assert ask.calls == 1

    block.set()
    q.wait_idle()
    result = q.note(ctx, gpu_ok=True)
    assert result == "the quip"


def test_quipper_raising_ask():
    clock = FakeClock()
    ask = FakeAsk([RuntimeError("boom")])
    q = _quipper(ask, clock=clock)

    logger = logging.getLogger("quips")
    old_level = logger.level
    handler = _RecordHandler()
    logger.addHandler(handler)
    logger.setLevel(logging.WARNING)
    try:
        ctx = {"mood": "happy", "part_of_day": "afternoon"}
        assert q.note(ctx, gpu_ok=True) is None
        q.wait_idle()

        # Nothing cached; a note with the same ctx does not crash.
        assert q.note(ctx, gpu_ok=True) is None

        # Exactly one WARNING record from the failure.
        assert len(handler.records) == 1
        assert handler.records[0].levelno == logging.WARNING

        # Failure counts toward min_interval: a NEW key within min_interval
        # triggers no second ask.
        clock.advance(60)
        ctx2 = {"mood": "sad", "part_of_day": "afternoon"}
        assert q.note(ctx2, gpu_ok=True) is None
        q.wait_idle()
        assert ask.calls == 1
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)


def test_quipper_rejected_quip():
    clock = FakeClock()
    # hungry ctx requires the word "Charge"; response lacks it.
    ask = FakeAsk(["I'm feeling great!"])
    q = _quipper(ask, clock=clock)

    logger = logging.getLogger("quips")
    old_level = logger.level
    handler = _RecordHandler()
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        ctx = {"mood": "hungry", "part_of_day": "afternoon"}
        assert q.note(ctx, gpu_ok=True) is None
        q.wait_idle()

        infos = [r for r in handler.records if r.levelno == logging.INFO]
        assert len(infos) == 1

        # Cache empty: a note with the same ctx returns None (blocked by interval).
        assert q.note(ctx, gpu_ok=True) is None
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)


def test_quipper_expiry():
    clock = FakeClock()
    ask = FakeAsk(["first quip", "fresh quip"])
    # min_interval larger than TTL so we can pass TTL without passing the interval.
    q = _quipper(ask, clock=clock, min_interval=Q.QUIP_TTL_S + 600)

    ctx = {"mood": "happy", "part_of_day": "afternoon"}
    assert q.note(ctx, gpu_ok=True) is None
    q.wait_idle()
    assert q.note(ctx, gpu_ok=True) == "first quip"

    # Advance past TTL but NOT past min_interval: regeneration blocked, and the
    # stale quip must never be returned.
    clock.advance(Q.QUIP_TTL_S + 60)
    assert q.note(ctx, gpu_ok=True) is None  # expired + interval-blocked -> None

    # Now advance past min_interval with a fresh response: a new ask happens and
    # the SAME ctx returns the fresh quip, not the stale one.
    clock.advance(Q.QUIP_TTL_S + 600)
    assert q.note(ctx, gpu_ok=True) is None
    q.wait_idle()
    result = q.note(ctx, gpu_ok=True)
    assert result == "fresh quip"
    assert ask.calls == 2


def test_quipper_key_change():
    clock = FakeClock()
    ask = FakeAsk(["happy quip", "Let's Play together"])
    q = _quipper(ask, clock=clock, min_interval=0)

    happy = {"mood": "happy", "part_of_day": "afternoon"}
    assert q.note(happy, gpu_ok=True) is None
    q.wait_idle()
    assert q.note(happy, gpu_ok=True) == "happy quip"

    sad = {"mood": "sad", "part_of_day": "afternoon"}
    # Key change drops the happy quip; returns None and starts a new ask.
    assert q.note(sad, gpu_ok=True) is None
    q.wait_idle()
    result = q.note(sad, gpu_ok=True)
    assert result == "Let's Play together"
    assert "Play" in result


def test_quipper_disabled():
    ask = FakeAsk(["nope"])
    q = _quipper(ask, enabled=False)
    ctx = {"mood": "happy", "part_of_day": "afternoon"}

    assert q.note(ctx, gpu_ok=True) is None
    q.wait_idle()
    assert ask.calls == 0
    assert q._thread is None


def test_situation_key_fixed_note_stability():
    """fixed_note with different durations gives the same situation_key."""
    ctx1 = {"mood": "happy", "part_of_day": "afternoon",
            "fixed_note": "You've sat 59m: stretch break?"}
    ctx2 = {"mood": "happy", "part_of_day": "afternoon",
            "fixed_note": "You've sat 1h 0m: stretch break?"}
    assert Q.situation_key(ctx1) == Q.situation_key(ctx2)


def test_situation_key_fixed_note_changes_key():
    """A different fixed_note (stretch vs none) changes the situation_key."""
    ctx_idle = {"mood": "happy", "part_of_day": "afternoon"}
    ctx_stretch = {"mood": "happy", "part_of_day": "afternoon",
                   "fixed_note": "You've sat 1h 5m: stretch break?"}
    assert Q.situation_key(ctx_idle) != Q.situation_key(ctx_stretch)


if __name__ == "__main__":
    tests = [(n, fn) for n, fn in sorted(globals().items()) if n.startswith("test_")]
    failed = []
    for name, fn in tests:
        try:
            fn()
            print("ok  ", name)
        except AssertionError as e:
            print(f"FAIL {name}: {e}")
            failed.append(name)
    
    if failed:
        print(f"\n{len(failed)} test(s) failed")
        sys.exit(1)
    else:
        print(f"\n{len(tests)} tests passed")