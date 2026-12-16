"""Tests for games.py and Volt's gaming mood. No real registry or tasklist: both are faked.
Run with  python test_games.py"""

import tempfile
import time
from pathlib import Path

import games
import pet as P


class FakeReg:
    """Just enough of winreg: {app id: {"Running": 0/1, "Name": "..."}}."""
    HKEY_CURRENT_USER = "HKCU"

    def __init__(self, apps, missing=False):
        self.apps, self.missing = apps, missing

    class _Key:
        def __init__(self, data):
            self.data = data

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def OpenKey(self, parent, sub):
        if parent == self.HKEY_CURRENT_USER:
            if self.missing:
                raise OSError("no Steam")
            return self._Key(None)
        return self._Key(self.apps[sub])

    def EnumKey(self, key, i):
        keys = list(self.apps)
        if i >= len(keys):
            raise OSError("no more")
        return keys[i]

    def QueryValueEx(self, key, name):
        if name not in key.data:
            raise OSError(name)
        return key.data[name], 4


def test_steam_running_finds_the_running_game():
    reg = FakeReg({"1086940": {"Running": 0, "Name": "Baldur's Gate 3"},
                   "1867240": {"Running": 1, "Name": "WARDOGS"}})
    assert games.steam_running(reg=reg) == "WARDOGS"


def test_steam_running_skips_tools_and_handles_odd_keys():
    reg = FakeReg({"250820": {"Running": 1, "Name": "SteamVR"},
                   "notanid": {"Running": 1, "Name": "x"},
                   "123": {"Running": 1}})           # running, no name
    assert games.steam_running(reg=reg) == "a Steam game"
    reg = FakeReg({"250820": {"Running": 1, "Name": "SteamVR"}, "5": {"Name": "No Running value"}})
    assert games.steam_running(reg=reg) is None
    assert games.steam_running(reg=FakeReg({}, missing=True)) is None
    assert games.steam_running(reg=None) is None
    reg = FakeReg({"777": {"Running": 1, "Name": "Tool"}})
    assert games.steam_running(ignore={777}, reg=reg) is None


def test_match_process_is_case_insensitive():
    listed = {"EscapeFromTarkov.exe": "Tarkov"}
    names = {"explorer.exe", "escapefromtarkov.exe"}
    assert games.match_process(names, listed) == "Tarkov"
    assert games.match_process({"explorer.exe"}, listed) is None
    assert games.match_process(names, {}) is None


def test_watcher_caches_between_polls_and_prefers_steam():
    t = {"now": 1000.0}
    calls = {"steam": 0, "procs": 0}
    state = {"steam": "WARDOGS"}

    def steam(ignore):
        calls["steam"] += 1
        return state["steam"]

    def procs():
        calls["procs"] += 1
        return {"escapefromtarkov.exe"}
    w = games.GameWatcher(processes={"EscapeFromTarkov.exe": "Tarkov"}, clock=lambda: t["now"],
                          procs=procs, steam_check=steam)
    assert w.poll() == "WARDOGS" and calls == {"steam": 1, "procs": 0}
    t["now"] += games.POLL_SECONDS - 1
    state["steam"] = None
    assert w.poll() == "WARDOGS" and calls["steam"] == 1        # cached
    t["now"] += 1
    assert w.poll() == "Tarkov" and calls == {"steam": 2, "procs": 1}
    off = games.GameWatcher(steam=False, processes={}, clock=lambda: t["now"], procs=procs, steam_check=steam)
    assert off.poll() is None and calls["steam"] == 2


def test_watcher_remembers_a_finished_game():
    t = {"now": 1000.0}
    state = {"steam": "WARDOGS"}

    def steam(ignore):
        return state["steam"]

    w = games.GameWatcher(clock=lambda: t["now"], steam_check=steam)
    assert w.poll() == "WARDOGS"
    t["now"] += 3600
    state["steam"] = None
    assert w.poll() is None
    assert w.finished() == {"name": "WARDOGS", "minutes": 60, "ended_at": t["now"]}


def test_last_game_expires_after_15_minutes():
    t = {"now": 1000.0}
    state = {"steam": "WARDOGS"}

    def steam(ignore):
        return state["steam"]

    w = games.GameWatcher(clock=lambda: t["now"], steam_check=steam)
    assert w.poll() == "WARDOGS"
    t["now"] += 3600
    state["steam"] = None
    assert w.poll() is None
    # still set at +899 seconds after it ended
    t["now"] += 899
    assert w.finished() is not None
    # expires after 901 seconds total (advance 2 more)
    t["now"] += 2
    assert w.finished() is None


def test_short_game_is_ignored():
    t = {"now": 1000.0}
    state = {"steam": "WARDOGS"}

    def steam(ignore):
        return state["steam"]

    # 599 seconds: too short
    w = games.GameWatcher(clock=lambda: t["now"], steam_check=steam)
    assert w.poll() == "WARDOGS"
    t["now"] += 599
    state["steam"] = None
    assert w.poll() is None
    assert w.finished() is None

    # exactly 600 seconds: counts as 10 minutes
    t2 = {"now": 2000.0}
    state2 = {"steam": "WARDOGS"}

    def steam2(ignore):
        return state2["steam"]

    w2 = games.GameWatcher(clock=lambda: t2["now"], steam_check=steam2)
    assert w2.poll() == "WARDOGS"
    t2["now"] += 600
    state2["steam"] = None
    assert w2.poll() is None
    fg = w2.finished()
    assert fg is not None and fg["minutes"] == 10


def test_gaming_tops_the_mood_even_at_night():
    s = P.new_state(0)
    s["battery"] = 5
    assert P.mood(s, 100, 2, game="WARDOGS") == ("gaming", "Playing WARDOGS with you")
    assert P.mood(s, 100, 2, game="WARDOGS", work="Working on a task")[0] == "gaming"
    assert P.mood(s, 100, 2)[0] == "sleepy"


def test_game_time_raises_fun_and_earns_xp():
    s = P.new_state(0)
    s["fun"] = 50
    s, msg = P.game_time(s, 3600, "2026-11-30")
    assert s["fun"] == 50 + P.GAME_FUN_PER_HOUR
    assert s["xp"] == 3600 // P.GAME_XP_SECONDS and s["game_s"] == 3600 % P.GAME_XP_SECONDS
    s, _ = P.game_time(s, 60, "2026-11-30")
    assert s["xp"] == 3                                          # not a full 20 minutes yet
    s["fun"] = 99
    s, _ = P.game_time(s, 3600, "2026-11-30")
    assert s["fun"] == 100


def test_pet_view_counts_gaming_time_between_looks_capped():
    noon = time.mktime((2026, 11, 30, 12, 0, 0, 0, 0, -1))
    t = {"now": noon}
    with tempfile.TemporaryDirectory() as d:
        p = P.Pet(Path(d) / "pet.json", clock=lambda: t["now"])
        p.state["fun"] = 50
        v = p.view(game="WARDOGS")                               # first look: nothing to credit yet
        assert v["mood"] == "gaming" and v["fun"] == 50
        t["now"] += 60
        fun_before = p.state["fun"]
        p.view(game="WARDOGS")
        decay = P.RATES["awake"]["fun"] * 60 / 3600
        assert abs(p.state["fun"] - (fun_before + decay + P.GAME_FUN_PER_HOUR * 60 / 3600)) < 1e-6
        t["now"] += 3600                                         # a long gap counts as GAME_MAX_GAP only
        g0 = p.state["game_s"]
        p.view(game="WARDOGS")
        assert abs(p.state["game_s"] - (g0 + P.GAME_MAX_GAP)) < 1e-6
        p.view()                                                 # game closed
        assert p.gamed_at is None
        t["now"] += 60
        g1 = p.state["game_s"]
        p.view(game="WARDOGS")                                   # restart: the gap isn't credited
        assert p.state["game_s"] == g1


if __name__ == "__main__":
    tests = [(n, fn) for n, fn in sorted(globals().items()) if n.startswith("test_")]
    for name, fn in tests:
        fn()
        print("ok  ", name)
    print(f"{len(tests)} passed")
