"""Volt, the desk pet: its needs, its mood, and what it says. Pure logic plus a JSON file.

Two needs run 0..100 and drift with real time, faster while awake than at night:
    battery   food, for a robot. Charge fills it. Play costs a little.
    fun       Play and Pet raise it.

Nothing bad happens at zero: Volt just looks hungry or sad until cared for. He sleeps at
night whatever his needs (there used to be a Rest need; nothing you did could raise it
and it overlapped with Battery, so it went).

While you play a game (games.py) Volt plays along: his fun rises instead of falling,
and every GAME_XP_SECONDS of play earns an XP (inside the daily cap).

The mood the display shows is picked here, highest priority first:
    gaming   you're playing a game (Volt plays too, even past bedtime)
    working  LangChat is busy on a task (Volt types at his computer)
    sleepy   night
    happy    you just came back to the desk (presence.py, the XIAO's camera)
    sleepy   you're away from the desk: Volt naps until you're back
    hungry   battery is low
    happy    cared for in the last few seconds, or something it cares about just turned on
    idle     you've been sitting a long time: the note suggests a break
    nervous  a Claude usage limit is at 80% or more
    sad      fun is low
    happy    every need is comfortably high
    idle     otherwise
"""

import json
import os
import time
from datetime import datetime
from pathlib import Path

from presence import BREAK_AFTER, duration

NEEDS = ("battery", "fun")

# Points per hour. Awake rates apply outside the night hours.
RATES = {
    "awake": {"battery": -6.0, "fun": -8.0},
    "night": {"battery": -2.0, "fun": 0.0},
}
PLAY_BATTERY = 10             # what a game costs
PLAY_MIN_BATTERY = 15         # below this he's too low on power to play
STEP_SECONDS = 300            # decay is applied in steps so night boundaries land right
MAX_CATCH_UP = 7 * 24 * 3600  # after a long time off, only the last week counts
HAPPY_SECONDS = 20            # how long a Charge/Play/Pet keeps Volt happy
EVENT_SECONDS = 90            # how long it reacts to something turning on or off
LOW = 20                      # a need below this sets the mood
NERVOUS_PCT = 80              # a usage dial at or above this makes Volt nervous
GAME_FUN_PER_HOUR = 30        # fun gained per hour of gaming together (on top of decay)
GAME_XP_SECONDS = 20 * 60     # an XP per this much gaming
GAME_MAX_GAP = 120            # longest gap between looks counted as gaming time

PLAY_FUN_MIN = 10              # fun for playing at all, whatever the score
PLAY_FUN_PER_POINT = 4         # fun per spark caught or glitch zapped
FUN_CAP = 40                   # cap for catch-the-sparks, no minigame and unknown names
ZAP_FUN_CAP = 80               # a longer Zap run earns more: same rate, higher cap


def is_night(hour, night=(22, 7)):
    start, end = night
    return (hour >= start or hour < end) if start > end else (start <= hour < end)


def clamp(v):
    return max(0.0, min(100.0, v))


def new_state(now):
    return {"battery": 80.0, "fun": 80.0, "updated": now, "born": now, "last_care": 0.0}


def decay(state, now, night=(22, 7), localtime=time.localtime):
    """Advance the needs from state["updated"] to now. Returns a new state."""
    s = dict(state)
    start = max(float(s.get("updated", now)), now - MAX_CATCH_UP)
    t = start
    while t < now:
        dt = min(STEP_SECONDS, now - t)
        rates = RATES["night" if is_night(localtime(t).tm_hour, night) else "awake"]
        for k in NEEDS:
            s[k] = clamp(float(s.get(k, 50.0)) + rates[k] * dt / 3600)
        t += dt
    s["updated"] = now
    return s


# ---- growth and cosmetics ------------------------------------------------------
# XP comes from looking after Volt, at most DAILY_XP_CAP a day (local date), so growing
# up takes days of care rather than a minute of tapping. It never goes down.
STAGES = [(0, "Hatchling"), (15, "Young"), (60, "Grown"), (250, "Champion")]
DAILY_XP_CAP = 12
# (id, slot, name, xp needed), in unlock order. "steel" paint is the default look. Names stay
# within 12 characters: the Style screen has room for about that between its arrows. The
# last few come after Champion, so there is still something to grow towards.
ITEMS = [
    ("flower", "head", "Flower", 5),
    ("bowtie", "neck", "Bow tie", 10),
    ("cobalt", "paint", "Cobalt paint", 15),
    ("mint", "paint", "Mint paint", 20),
    ("sprout", "head", "Sprout", 25),
    ("headphones", "head", "Headphones", 30),
    ("belt", "gear", "Tool belt", 35),
    ("necktie", "neck", "Necktie", 38),
    ("bandana", "neck", "Bandana", 45),
    ("rose", "paint", "Rose paint", 55),
    ("propeller", "head", "Propeller", 65),
    ("chainmail", "gear", "Chainmail", 70),
    ("sunset", "paint", "Sunset paint", 80),
    ("lei", "neck", "Flower lei", 95),
    ("ruby", "paint", "Ruby paint", 105),
    ("wingguards", "gear", "Wing guards", 110),
    ("medal", "neck", "Medal", 120),
    ("halo", "head", "Halo", 140),
    ("knight", "gear", "Knight armor", 150),
    ("bell", "neck", "Bell collar", 160),
    ("moss", "paint", "Moss paint", 180),
    ("cape", "gear", "Hero cape", 190),
    ("crown", "head", "Crown", 200),
    ("viking", "head", "Viking helm", 225),
    ("gold", "paint", "Gold paint", 250),
    ("goldarmor", "gear", "Gold armor", 260),
    ("pendant", "neck", "Gem pendant", 275),
    ("night", "paint", "Night paint", 300),
    ("prism", "paint", "Prism paint", 350),
]
SLOTS = ("head", "neck", "paint", "gear")   # gear: on the body, so no holiday hat hides it


def stage_of(xp):
    return max(i for i, (need, _) in enumerate(STAGES) if xp >= need)


def xp_for(action, score=None):
    if action == "play":
        return 2 + (3 if score is None else min(score, 30) // 3)
    return 1


def award_xp(state, gain, day):
    """Add up to `gain` XP within today's cap. Returns (state, message or "")."""
    s = dict(state)
    if s.get("xp_day") != day:
        s["xp_day"], s["xp_today"] = day, 0
    gain = max(0, min(gain, DAILY_XP_CAP - s.get("xp_today", 0)))
    before = s.get("xp", 0)
    s["xp"] = before + gain
    s["xp_today"] = s.get("xp_today", 0) + gain
    if stage_of(s["xp"]) > stage_of(before):
        return s, f"Volt grew! Now: {STAGES[stage_of(s['xp'])][1]}"
    unlocked = [name for _, _, name, need in ITEMS if before < need <= s["xp"]]
    return s, (f"Unlocked: {unlocked[-1]}!" if unlocked else "")


def wear(state, slot, item):
    """Put an unlocked item on (or "none" off) in a slot. Returns (state, message)."""
    s = dict(state)
    w = dict(s.get("wear") or {})
    if slot not in SLOTS:
        raise ValueError(slot)
    if item == "none" or (slot == "paint" and item == "steel"):
        w[slot] = None if slot != "paint" else "steel"
        s["wear"] = w
        return s, "Back to plain steel" if slot == "paint" else f"Took off the {slot} item"
    match = next((i for i in ITEMS if i[0] == item and i[1] == slot), None)
    if match is None:
        raise ValueError(item)
    if s.get("xp", 0) < match[3]:
        return s, f"{match[2]} unlocks at {match[3]} XP"
    w[slot] = item
    s["wear"] = w
    return s, f"Volt is wearing the {match[2].lower()}" if slot != "paint" else f"{match[2]} on!"


def growth_view(state):
    """The growth/closet part of /api/pet."""
    xp = state.get("xp", 0)
    st = stage_of(xp)
    nxt = next(((name, need) for _, _, name, need in ITEMS if need > xp), None)
    w = state.get("wear") or {}
    return {
        "xp": int(xp), "stage": st, "stage_name": STAGES[st][1],
        "next_stage_xp": STAGES[st + 1][0] if st + 1 < len(STAGES) else None,
        "next_unlock": {"name": nxt[0], "xp": nxt[1]} if nxt else None,
        "wear": {"head": w.get("head"), "neck": w.get("neck"), "paint": w.get("paint") or "steel",
                 "gear": w.get("gear")},
        "items": [{"id": i, "slot": sl, "name": n, "xp": need, "unlocked": xp >= need} for i, sl, n, need in ITEMS],
    }


# ---- care streak ---------------------------------------------------------------
# Days in a row with at least one care that did something. Old save files have no
# streak fields; they read as 0 / "" / 0 via .get, so new_state and _load stay as they are.

def _parse_day(day):
    """datetime.date for a "YYYY-MM-DD" day, or None if empty or malformed."""
    try:
        return datetime.strptime(day, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def count_care(state, day):
    """Count today's care toward the streak. Returns a new state; the argument is not
    modified. Care counts once a day: the same day again, an empty or malformed day,
    or a clock that went back all leave the streak unchanged. A missed day (or no
    usable streak_day) starts a new streak of 1."""
    today = _parse_day(day)
    if today is None:
        return state
    last = _parse_day(state.get("streak_day", ""))
    if last == today:
        return state                      # already counted today
    if last is not None and (today - last).days == 1:
        streak = state.get("streak", 0) + 1
    elif last is not None and (today - last).days < 0:
        return state                      # the clock went back: neither count nor reset
    else:
        streak = 1                        # missed day, no streak_day, or a malformed one
    s = dict(state)
    s["streak"] = streak
    s["streak_day"] = day
    s["best_streak"] = max(state.get("best_streak", 0), streak)
    return s


def streak_view(state, day):
    """The streak to show on `day`: the stored one when care counted today or yesterday
    (it hasn't broken yet), else 0. An invalid day or streak_day shows 0."""
    today = _parse_day(day)
    last = _parse_day(state.get("streak_day", ""))
    if today is None or last is None:
        return 0
    gap = (today - last).days
    return state.get("streak", 0) if gap in (0, 1) else 0


def game_time(state, seconds, day):
    """Credit `seconds` of gaming together: fun up, and XP per GAME_XP_SECONDS.
    Returns (state, message or "")."""
    s = dict(state)
    s["fun"] = clamp(s["fun"] + GAME_FUN_PER_HOUR * seconds / 3600)
    s["game_s"] = s.get("game_s", 0.0) + seconds
    xp = int(s["game_s"] // GAME_XP_SECONDS)
    if not xp:
        return s, ""
    s["game_s"] -= xp * GAME_XP_SECONDS
    return award_xp(s, xp, day)


def play_gain(score, minigame=None):
    """Fun from a mini-game: 10 for playing, 4 per spark caught or glitch zapped.
    Zap-the-glitches pays up to ZAP_FUN_CAP (80) so a longer run earns more;
    everything else (catch-the-sparks, no minigame — older firmware — and unknown
    names) keeps the FUN_CAP (40) cap. No score (the old one-tap Play) still
    counts as a middling game."""
    if score is None:
        return 30
    cap = ZAP_FUN_CAP if minigame == "zap" else FUN_CAP
    return int(max(PLAY_FUN_MIN, min(cap, PLAY_FUN_MIN + PLAY_FUN_PER_POINT * score)))


def act(state, action, now, score=None, day="", minigame=None):
    """Apply Charge, Play or Pet. Returns (new state, message for the display).
    Care that does something also earns XP (day = local date, for the daily cap); growing
    up or unlocking an item replaces the message. minigame names the mini-game behind a
    score ("zap" for zap-the-glitches), which only changes the message. The care also
    counts toward the care streak; every 7th day in a row gets its own message, below
    the XP news."""
    s = dict(state)
    if action == "charge":
        if s["battery"] >= 99.5:          # shows as 100%
            return s, "Volt is fully charged"
        s["battery"] = 100.0              # a charge always fills him up
        msg = "Charged to 100%! Bzzt!"
    elif action == "play":
        if s["battery"] < PLAY_MIN_BATTERY:
            return s, "Too low on power to play: Charge first"
        gain = play_gain(score, minigame)
        s["fun"] = clamp(s["fun"] + gain)
        s["battery"] = clamp(s["battery"] - PLAY_BATTERY)
        if score is None:
            msg = "Volt had fun!"
        elif minigame == "zap":
            msg = f"Zapped {score} glitch{'' if score == 1 else 'es'}! Fun +{gain}"
        else:
            msg = f"Caught {score} spark{'' if score == 1 else 's'}! Fun +{gain}"
    elif action == "pet":
        s["fun"] = clamp(s["fun"] + 8)
        msg = "Volt beeps happily"
    else:
        raise ValueError(action)
    s["last_care"] = now
    before = s.get("streak", 0)
    s = count_care(s, day)
    streak_msg = ""
    if s.get("streak", 0) > before and s["streak"] % 7 == 0:
        streak_msg = f"{s['streak']} days in a row! Volt loves it"
    s, news = award_xp(s, xp_for(action, score), day)
    return s, news or streak_msg or msg


def mood(state, now, hour, events=(), usage_pct=None, night=(22, 7), work=None, game=None,
         presence=None):
    """(mood, note) for the display. events: [(at, text, turned_on)] newest last.
    work: a note while LangChat is busy (Volt works at his computer), else None.
    game: the name of the game you're playing, else None.
    presence: presence.Presence.view(), or None without a camera."""
    if game:
        return "gaming", f"Playing {game} with you"
    if work:
        return "working", work
    recent = [e for e in events if now - e[0] < EVENT_SECONDS]
    if is_night(hour, night):
        return "sleepy", "Volt is asleep"
    pres = presence if isinstance(presence, dict) else {}
    here = pres.get("state") == "present"
    arrived = pres.get("arrived_at")
    if here and arrived is not None and now - arrived < EVENT_SECONDS:
        away = pres.get("away_for")
        return "happy", f"Welcome back! Away {duration(away)}" if away else "Hi! Good to see you"
    if pres.get("state") == "away":
        away = pres.get("away_s")
        return "sleepy", "Napping till you're back" + (f" ({duration(away)})" if away else "")
    if state["battery"] < LOW:
        return "hungry", "Battery low: tap Charge"
    if now - state.get("last_care", 0) < HAPPY_SECONDS:
        return "happy", ""
    if recent and recent[-1][2]:
        return "happy", recent[-1][1]
    if here and pres.get("sitting_s", 0) >= pres.get("break_after", BREAK_AFTER):
        return "idle", f"You've sat {duration(pres['sitting_s'])}: stretch break?"
    if usage_pct is not None and usage_pct >= NERVOUS_PCT:
        return "nervous", f"Claude usage at {usage_pct}%"
    if state["fun"] < LOW:
        return "sad", "Volt is bored: tap Play"
    if recent:
        return "idle", recent[-1][1]
    if all(state[k] >= 70 for k in NEEDS):
        return "happy", ""
    return "idle", ""


class Pet:
    """Volt's state on disk, plus the button transitions it reacts to."""

    def __init__(self, path, name="Volt", night=(22, 7), clock=time.time, localtime=time.localtime):
        self.path = Path(path)
        self.name = name
        self.night = tuple(night)
        self.clock = clock
        self.localtime = localtime
        self.events = []        # [(at, text, turned_on)]
        self.seen = {}          # button id -> last on/off state
        self.state = self._load()
        self.gamed_at = None    # when the last look saw a game running

    def _load(self):
        try:
            s = json.loads(self.path.read_text(encoding="utf-8"))
            if all(isinstance(s.get(k), (int, float)) for k in NEEDS + ("updated",)):
                s.setdefault("born", s["updated"])
                s.setdefault("last_care", 0.0)
                return s
        except (OSError, ValueError, AttributeError):
            pass
        return new_state(self.clock())

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state), encoding="utf-8")
        os.replace(tmp, self.path)

    def watch(self, buttons):
        """Note buttons that turned on or off since the last look ([{id, label, state}])."""
        now = self.clock()
        for b in buttons:
            st = b.get("state")
            if st not in ("on", "off"):
                continue
            before = self.seen.get(b["id"])
            self.seen[b["id"]] = st
            if before is not None and before != st:
                text = f"{b['label']} is on!" if st == "on" else f"{b['label']} is off"
                self.events.append((now, text, st == "on"))
        self.events = self.events[-5:]

    def view(self, usage_pct=None, message="", work=None, game=None, presence=None):
        now = self.clock()
        self.state = decay(self.state, now, self.night, self.localtime)
        if game and self.gamed_at is not None:
            day = time.strftime("%Y-%m-%d", self.localtime(now))
            self.state, news = game_time(self.state, min(now - self.gamed_at, GAME_MAX_GAP), day)
            message = message or news
        self.gamed_at = now if game else None
        self._save()
        m, note = mood(self.state, now, self.localtime(now).tm_hour, self.events, usage_pct,
                       self.night, work, game, presence)
        out = {"ok": True, "name": self.name, "mood": m, "note": note,
               "age_days": int((now - self.state["born"]) // 86400)}
        out.update({k: round(self.state[k]) for k in NEEDS})
        out.update(growth_view(self.state))
        day = time.strftime("%Y-%m-%d", self.localtime(now))
        out["streak"] = streak_view(self.state, day)
        out["best_streak"] = int(self.state.get("best_streak", 0))
        if message:
            out["message"] = message
        return out

    def act(self, action, usage_pct=None, score=None, work=None, game=None, presence=None,
            minigame=None):
        """minigame: "zap" or "sparks", the mini-game behind a score (not `game`, which
        means a PC game is running)."""
        now = self.clock()
        self.state = decay(self.state, now, self.night, self.localtime)
        day = time.strftime("%Y-%m-%d", self.localtime(now))
        self.state, msg = act(self.state, action, now, score, day, minigame)
        return self.view(usage_pct, msg, work, game, presence)

    def wear(self, slot, item, usage_pct=None, work=None, game=None, presence=None):
        self.state, msg = wear(self.state, slot, item)
        return self.view(usage_pct, msg, work, game, presence)
