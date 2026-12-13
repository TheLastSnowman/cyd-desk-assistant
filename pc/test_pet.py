"""Tests for pet.py. Plain functions; run with  python test_pet.py  (or pytest)."""

import json
import tempfile
import time
from pathlib import Path

import pet as P

NOON = time.mktime((2026, 11, 24, 12, 0, 0, 0, 0, -1))   # local noon
H = 3600


def full(**kw):
    s = {"battery": 100.0, "fun": 100.0, "updated": NOON, "born": NOON, "last_care": 0.0}
    s.update(kw)
    return s


def test_is_night_wraps_midnight():
    assert P.is_night(23) and P.is_night(0) and P.is_night(6)
    assert not P.is_night(7) and not P.is_night(12) and not P.is_night(21)
    assert P.is_night(3, (1, 5)) and not P.is_night(6, (1, 5))


def test_decay_awake_two_hours():
    s = P.decay(full(), NOON + 2 * H)
    assert round(s["battery"]) == 88 and round(s["fun"]) == 84
    assert s["updated"] == NOON + 2 * H


def test_decay_overnight_is_gentle():
    s = P.decay(full(fun=50.0, updated=NOON + 11 * H), NOON + 15 * H)   # 23:00 to 03:00
    assert round(s["fun"]) == 50 and round(s["battery"]) == 92


def test_old_state_with_rest_still_loads():
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "s.json"
        path.write_text(json.dumps(full(rest=12.0, battery=55.0)), encoding="utf-8")
        out = P.Pet(path, clock=lambda: NOON).view()
        assert out["battery"] == 55 and "rest" not in out


def test_decay_clamps_and_caps_catch_up():
    s = P.decay(full(), NOON + 30 * 24 * H)
    assert all(0 <= s[k] <= 100 for k in P.NEEDS)
    assert s["battery"] == 0.0
    # a far-past "updated" only counts the last week, so it finishes quickly
    t = time.time()
    P.decay(full(updated=0.0), NOON)
    assert time.time() - t < 2


def test_decay_no_time_passed_is_unchanged():
    s = P.decay(full(battery=42.0), NOON)
    assert s["battery"] == 42.0


def test_act_charge_play_pet():
    for start in (3.0, 50.0, 97.0):                                   # any charge fills him up
        s, msg = P.act(full(battery=start), "charge", NOON)
        assert s["battery"] == 100.0 and s["last_care"] == NOON and msg == "Charged to 100%! Bzzt!"
    s, msg = P.act(full(battery=99.6), "charge", NOON)
    assert s["battery"] == 99.6 and s["last_care"] == 0.0 and "fully charged" in msg
    s, msg = P.act(full(fun=40.0, battery=50.0), "play", NOON)
    assert (s["fun"], s["battery"]) == (70.0, 40.0)                   # a game costs battery
    s, msg = P.act(full(fun=0.0), "play", NOON, score=3)
    assert s["fun"] == 22.0 and msg == "Caught 3 sparks! Fun +22"
    s, msg = P.act(full(fun=0.0), "play", NOON, score=1)
    assert msg == "Caught 1 spark! Fun +14"
    s, msg = P.act(full(fun=0.0), "play", NOON, score=3, minigame="zap")
    assert s["fun"] == 22.0 and msg == "Zapped 3 glitches! Fun +22"
    s, msg = P.act(full(fun=0.0), "play", NOON, score=1, minigame="zap")
    assert msg == "Zapped 1 glitch! Fun +14"
    assert [P.play_gain(n) for n in (None, 0, 5, 7, 8, 500)] == [30, 10, 30, 38, 40, 40]
    s, msg = P.act(full(fun=10.0, battery=12.0), "play", NOON, score=9)
    assert s["fun"] == 10.0 and s["battery"] == 12.0 and msg == "Too low on power to play: Charge first"
    s, msg = P.act(full(fun=95.0), "pet", NOON)
    assert s["fun"] == 100.0 and s["last_care"] == NOON
    try:
        P.act(full(), "feed", NOON)
        assert False, "unknown action should raise"
    except ValueError:
        pass


def test_mood_priorities():
    m = lambda s, hour=12, **kw: P.mood(s, NOON, hour, **kw)[0]
    assert m(full(), hour=23) == "sleepy"
    assert m(full(battery=5.0, fun=5.0), hour=23) == "sleepy"           # night wins over needs
    assert m(full(battery=10.0)) == "hungry"
    assert m(full(battery=10.0, last_care=NOON)) == "hungry"         # care doesn't hide hunger
    assert m(full(fun=10.0, last_care=NOON - 5)) == "happy"
    assert m(full(fun=10.0, last_care=NOON - 60)) == "sad"
    assert m(full(), usage_pct=85) == "nervous"
    assert m(full(), usage_pct=79) == "happy"                         # all needs high
    assert m(full(fun=50.0)) == "idle"
    on = [(NOON - 10, "VR is on!", True)]
    assert P.mood(full(fun=50.0), NOON, 12, events=on) == ("happy", "VR is on!")
    assert P.mood(full(fun=50.0), NOON, 12, events=on, usage_pct=90)[0] == "happy"
    off = [(NOON - 10, "VR is off", False)]
    assert P.mood(full(fun=50.0), NOON, 12, events=off) == ("idle", "VR is off")
    w = "LangChat is using web_search"
    assert P.mood(full(), NOON, 23, work=w) == ("working", w)               # works through the night
    assert P.mood(full(battery=5.0), NOON, 12, work=w)[0] == "working"
    assert P.mood(full(), NOON, 12, work=None)[0] == "happy"
    old = [(NOON - 600, "VR is on!", True)]
    assert P.mood(full(fun=50.0), NOON, 12, events=old) == ("idle", "")


def test_mood_presence():
    mood = lambda s=None, hour=12, **pres: P.mood(s or full(fun=50.0), NOON, hour, presence=pres)
    back = dict(state="present", arrived_at=NOON - 10, sitting_s=10)
    assert mood(**back, away_for=42 * 60) == ("happy", "Welcome back! Away 42 min")
    assert mood(**back, away_for=None) == ("happy", "Hi! Good to see you")   # first sighting
    assert mood(state="present", arrived_at=NOON - 600, sitting_s=600)[0] == "idle"   # greeting over
    assert mood(state="away", away_s=1500) == ("sleepy", "Napping till you're back (25 min)")
    assert mood(state="away", away_s=None) == ("sleepy", "Napping till you're back")
    assert mood(full(battery=5.0), state="away", away_s=60)[0] == "sleepy"   # napping beats hungry
    assert mood(hour=23, state="present", arrived_at=NOON - 10, sitting_s=10) == ("sleepy", "Volt is asleep")
    long = dict(state="present", arrived_at=NOON - 4000, sitting_s=3900, break_after=3600)
    assert mood(**long) == ("idle", "You've sat 1 h 5 min: stretch break?")
    assert mood(full(battery=5.0), **long)[0] == "hungry"                    # needs come first
    assert mood(**dict(long, break_after=7200)) == ("idle", "")
    assert mood(state="unknown")[0] == "idle"                                # no camera: as before
    assert P.mood(full(fun=50.0), NOON, 12, presence=None)[0] == "idle"
    w = "LangChat is using web_search"
    assert P.mood(full(), NOON, 12, work=w, presence={"state": "away"})[0] == "working"


def test_pet_watch_reports_changes_only():
    with tempfile.TemporaryDirectory() as d:
        clock = [NOON]
        pet = P.Pet(Path(d) / "s.json", clock=lambda: clock[0])
        pet.watch([{"id": "vr", "label": "VR", "state": "off"}])
        assert pet.events == []                                       # first sighting
        pet.watch([{"id": "vr", "label": "VR", "state": "unknown"}])
        pet.watch([{"id": "vr", "label": "VR", "state": "busy"}])
        assert pet.events == []
        pet.watch([{"id": "vr", "label": "VR", "state": "on"}])
        assert pet.events == [(NOON, "VR is on!", True)]
        pet.watch([{"id": "vr", "label": "VR", "state": "on"}])
        assert len(pet.events) == 1


def test_pet_persists_and_survives_bad_files():
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "s.json"
        clock = [NOON]
        pet = P.Pet(path, clock=lambda: clock[0])
        out = pet.act("pet")
        assert out["ok"] and out["mood"] == "happy" and out["message"] == "Volt beeps happily"
        assert set(out) >= {"battery", "fun", "mood", "note", "age_days", "name"} and "rest" not in out
        clock[0] = NOON + 2 * 86400
        again = P.Pet(path, clock=lambda: clock[0]).view()
        assert again["age_days"] == 2 and again["battery"] < out["battery"]
        for bad in ["not json", "[]", json.dumps({"battery": "x"}), ""]:
            path.write_text(bad, encoding="utf-8")
            fresh = P.Pet(path, clock=lambda: clock[0]).view()
            assert fresh["battery"] == 80 and fresh["age_days"] == 0


def test_xp_daily_cap_stages_and_unlocks():
    s = full(fun=50.0)
    assert P.stage_of(0) == 0 and P.stage_of(15) == 1 and P.stage_of(59) == 1 and P.stage_of(10_000) == 3
    assert P.xp_for("pet") == 1 and P.xp_for("play") == 5 and P.xp_for("play", 9) == 5 and P.xp_for("play", 999) == 12
    s, msg = P.act(s, "pet", NOON, day="2026-11-28")
    assert s["xp"] == 1 and msg == "Volt beeps happily"
    for _ in range(3):
        s, msg = P.act(s, "pet", NOON, day="2026-11-28")
    assert s["xp"] == 4
    s, msg = P.act(s, "pet", NOON, day="2026-11-28")
    assert s["xp"] == 5 and msg == "Unlocked: Flower!"
    for _ in range(20):
        s, _ = P.act(s, "pet", NOON, day="2026-11-28")
    assert s["xp"] == 12 and s["xp_today"] == 12                             # capped for the day
    s, msg = P.act(s, "pet", NOON, day="2026-11-29")
    assert s["xp"] == 13 and s["xp_today"] == 1                              # new day
    s["xp"] = 14
    s, msg = P.act(s, "pet", NOON, day="2026-11-29")
    assert msg == "Volt grew! Now: Young"
    full_s, msg = P.act(full(battery=99.8), "charge", NOON, day="d")
    assert full_s.get("xp", 0) == 0                                          # a refused charge earns nothing


def test_wear_and_growth_view():
    s = full(xp=12)
    s, msg = P.wear(s, "neck", "bowtie")
    assert s["wear"]["neck"] == "bowtie" and msg == "Volt is wearing the bow tie"
    s2, msg = P.wear(s, "head", "crown")
    assert "wear" not in s2 or s2["wear"].get("head") is None and msg == "Crown unlocks at 200 XP"
    s, msg = P.wear(s, "neck", "none")
    assert s["wear"]["neck"] is None
    s, msg = P.wear(full(xp=300), "paint", "gold")
    assert s["wear"]["paint"] == "gold" and msg == "Gold paint on!"
    s, msg = P.wear(s, "gear", "knight")
    assert s["wear"]["gear"] == "knight" and msg == "Volt is wearing the knight armor"
    s, msg = P.wear(s, "paint", "steel")
    assert s["wear"]["paint"] == "steel"
    for bad in [("hat", "crown"), ("head", "bowtie"), ("head", "nope")]:
        try:
            P.wear(full(xp=999), *bad)
            assert False, bad
        except ValueError:
            pass
    v = P.growth_view(full(xp=47))
    assert (v["xp"], v["stage"], v["stage_name"], v["next_stage_xp"]) == (47, 1, "Young", 60)
    assert v["next_unlock"] == {"name": "Rose paint", "xp": 55}
    assert v["wear"] == {"head": None, "neck": None, "paint": "steel", "gear": None}
    assert [i["id"] for i in v["items"] if i["unlocked"]] == ["flower", "bowtie", "cobalt", "mint", "sprout", "headphones", "belt", "necktie", "bandana"]
    assert all(len(name) <= 12 for _, _, name, _ in P.ITEMS)               # fits the Style row
    assert [need for *_, need in P.ITEMS] == sorted(need for *_, need in P.ITEMS)
    top = P.growth_view(full(xp=999))
    assert top["next_stage_xp"] is None and top["next_unlock"] is None


def test_count_care_basics():
    s = {}
    s1 = P.count_care(s, "2026-11-24")
    assert s1["streak"] == 1 and s1["streak_day"] == "2026-11-24" and s1["best_streak"] == 1
    assert s == {}                                        # the argument is not modified
    s2 = P.count_care(s1, "2026-11-25")
    assert s2["streak"] == 2 and s2["best_streak"] == 2
    again = P.count_care(s2, "2026-11-25")               # same day: unchanged
    assert again["streak"] == 2 and again["streak_day"] == "2026-11-25"
    back = P.count_care(s2, "2026-11-24")               # clock went back: unchanged
    assert back["streak"] == 2 and back["streak_day"] == "2026-11-25" and back["best_streak"] == 2


def test_count_care_missed_day_and_edges():
    s = full(streak=5, streak_day="2026-11-20", best_streak=5)
    s1 = P.count_care(s, "2026-11-24")                  # a missed day resets, best stays
    assert s1["streak"] == 1 and s1["best_streak"] == 5 and s1["streak_day"] == "2026-11-24"
    assert P.count_care(s, "") is s                    # empty day: unchanged
    assert P.count_care(s, "nope") is s                # garbage day: unchanged
    bad = full(streak=2, streak_day="not-a-day", best_streak=2)
    assert P.count_care(bad, "2026-11-24")["streak"] == 1     # garbage streak_day: reset
    assert P.count_care(full(), "2026-11-24")["streak"] == 1  # no streak_day at all


def test_count_care_month_end_and_leap_day():
    s = P.count_care(full(), "2026-01-31")
    s = P.count_care(s, "2026-02-01")
    assert s["streak"] == 2
    s = P.count_care(full(), "2028-02-28")
    s = P.count_care(s, "2028-02-29")
    s = P.count_care(s, "2028-03-01")
    assert s["streak"] == 3 and s["best_streak"] == 3


def test_streak_view():
    s = {"streak": 5, "streak_day": "2026-11-24", "best_streak": 5}
    assert P.streak_view(s, "2026-11-24") == 5          # same day
    assert P.streak_view(s, "2026-11-25") == 5          # not broken yet
    assert P.streak_view(s, "2026-11-26") == 0          # broken
    assert P.streak_view(full(), "2026-11-24") == 0     # old save, no fields
    assert P.streak_view(s, "") == 0 and P.streak_view(s, "junk") == 0


def test_act_streak():
    s, _ = P.act(full(battery=100.0), "charge", NOON, day="2026-11-28")
    assert s.get("streak", 0) == 0 and s.get("last_care") == 0.0        # no-op: no count
    s, _ = P.act(full(battery=10.0, fun=50.0), "play", NOON, day="2026-11-28")
    assert s.get("streak", 0) == 0 and s.get("last_care") == 0.0
    s, msg = P.act(full(fun=50.0), "pet", NOON, day="2026-11-28")
    assert s["streak"] == 1 and s["streak_day"] == "2026-11-28" and msg == "Volt beeps happily"
    s = full(fun=50.0, streak=6, streak_day="2026-11-27", best_streak=6)
    s, msg = P.act(s, "pet", NOON, day="2026-11-28")
    assert s["streak"] == 7 and msg == "7 days in a row! Volt loves it"
    s = full(fun=50.0, xp=14, streak=6, streak_day="2026-11-27", best_streak=6)
    s, msg = P.act(s, "pet", NOON, day="2026-11-28")
    assert s["streak"] == 7 and msg == "Volt grew! Now: Young"          # XP news wins


def test_old_save_loads_with_streak_zero():
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "s.json"
        path.write_text(json.dumps(full(battery=55.0)), encoding="utf-8")
        out = P.Pet(path, clock=lambda: NOON).view()
        assert out["battery"] == 55 and out["streak"] == 0 and out["best_streak"] == 0


def test_play_gain_caps():
    # zap: higher cap (80)
    assert P.play_gain(0, "zap") == 10
    assert P.play_gain(1, "zap") == 14
    assert P.play_gain(8, "zap") == 42
    assert P.play_gain(17, "zap") == 78
    assert P.play_gain(100, "zap") == 80
    # sparks: capped at 40
    assert P.play_gain(0, "sparks") == 10
    assert P.play_gain(1, "sparks") == 14
    assert P.play_gain(8, "sparks") == 40
    assert P.play_gain(17, "sparks") == 40
    assert P.play_gain(100, "sparks") == 40
    # no minigame (older firmware): capped at 40
    assert P.play_gain(0) == 10
    assert P.play_gain(1) == 14
    assert P.play_gain(8) == 40
    assert P.play_gain(17) == 40
    assert P.play_gain(100) == 40
    # unknown name: capped at 40
    assert P.play_gain(0, "wobble") == 10
    assert P.play_gain(1, "wobble") == 14
    assert P.play_gain(8, "wobble") == 40
    assert P.play_gain(17, "wobble") == 40
    assert P.play_gain(100, "wobble") == 40
    # score None unchanged
    assert P.play_gain(None) == 30
    assert P.play_gain(None, "zap") == 30


def test_act_zap_fun_cap():
    # Start with xp=340 so awarding 7 XP (from score=15) doesn't unlock anything or change stage
    s, msg = P.act(full(fun=10.0, xp=340), "play", NOON, score=15, day="", minigame="zap")
    assert s["fun"] == 80.0
    assert msg == "Zapped 15 glitches! Fun +70"


if __name__ == "__main__":
    tests = [(n, fn) for n, fn in sorted(globals().items()) if n.startswith("test_")]
    for name, fn in tests:
        fn()
        print("ok  ", name)
    print(f"{len(tests)} passed")
