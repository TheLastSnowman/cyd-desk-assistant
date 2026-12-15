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