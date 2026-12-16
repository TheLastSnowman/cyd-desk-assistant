"""Short notes in Volt's own words, generated in the background and shown on the desk display.

All logic here is pure so it can be tested without a model."""

import logging
import re
import threading
import time

import talk

MAX_CHARS = 40
RECENT_KEEP = 5
QUIP_TTL_S = 1800  # a quip expires after 30 minutes

log = logging.getLogger("quips")


def part_of_day(hour):
    """Return 'morning' (5-11), 'afternoon' (12-16), 'evening' (17-21), or 'night' (22-4)."""
    if 5 <= hour <= 11:
        return "morning"
    if 12 <= hour <= 16:
        return "afternoon"
    if 17 <= hour <= 21:
        return "evening"
    return "night"


def context(view, *, hour, game=None, last_game=None, presence=None, usage_pct=None):
    """Build a dict of facts a quip may use from the view that Pet.view() returns.

    Returns {} when view is not a dict or has no 'mood' key.
    Only includes keys whose values are present / not None.
    `game` is accepted but unused for now (kept for signature stability).
    """
    if not isinstance(view, dict) or "mood" not in view:
        return {}

    ctx = {}
    ctx["mood"] = str(view["mood"])

    if view.get("battery") is not None:
        ctx["battery"] = view["battery"]
    if view.get("fun") is not None:
        ctx["fun"] = view["fun"]

    ctx["part_of_day"] = part_of_day(hour)

    if isinstance(presence, dict):
        sitting_s = presence.get("sitting_s")
        if sitting_s is not None and isinstance(sitting_s, (int, float)):
            ctx["sitting_min"] = int(sitting_s // 60)

    if usage_pct is not None:
        ctx["usage_pct"] = usage_pct

    if isinstance(last_game, dict) and "name" in last_game:
        ctx["last_game"] = last_game

    note = view.get("note")
    if isinstance(note, str) and note:
        ctx["fixed_note"] = note

    return ctx


def _band(v):
    """0 if v < 20, 1 if < 50, 2 if < 80, else 3."""
    if v < 20:
        return 0
    if v < 50:
        return 1
    if v < 80:
        return 2
    return 3


def situation_key(ctx):
    """Cache key. Stable while a minute passes and while a need drifts within its band."""
    if not ctx:
        return ""

    parts = []
    parts.append(str(ctx.get("mood", "")))
    parts.append(str(ctx.get("part_of_day", "")))

    battery = ctx.get("battery")
    if battery is not None:
        parts.append(str(_band(battery)))

    fun = ctx.get("fun")
    if fun is not None:
        parts.append(str(_band(fun)))

    parts.append("g1" if "last_game" in ctx else "g0")

    note = ctx.get("fixed_note", "")
    if isinstance(note, str) and note:
        # Strip numbers, durations and punctuation so "You've sat 59m: stretch
        # break?" and "You've sat 1h 0m: stretch break?" give the same key.
        stripped = re.sub(r"\d+[hms]?", "", note)
        stripped = re.sub(r"[^A-Za-z ]", "", stripped)
        parts.append(re.sub(r"\s+", " ", stripped).strip().casefold())

    return "|".join(parts)


def required_word(ctx):
    """Return the word a quip must contain, or None."""
    mood = ctx.get("mood", "")
    if mood == "hungry":
        return "Charge"
    if mood == "sad":
        return "Play"

    note = ctx.get("fixed_note", "")
    if isinstance(note, str):
        lower = note.casefold()
        if "stretch" in lower or "break" in lower:
            return "stretch|break"

    return None


def build_messages(name, ctx, recent):
    """Build an OpenAI-style message list for the model."""
    # System prompt
    rules = [
        f"You are {name}, a small cheerful robot dragon. Talk about yourself in first person (I).",
        "Rules:",
        "- One line only.",
        f"- At most {MAX_CHARS} characters.",
        "- ASCII letters only, no emoji.",
        "- No quotation marks.",
    ]

    if recent:
        rules.append("- Do not repeat anything from this list:")
        for q in recent:
            rules.append(f"  * {q}")

    rw = required_word(ctx)
    if rw:
        words = rw.split("|")
        word_str = " or ".join(words)
        rules.append(f'- Must contain the word "{word_str}".')

    system_content = "\n".join(rules)

    # User message: plain "key: value" lines for every entry in ctx
    user_lines = []
    for k, v in ctx.items():
        if k == "last_game" and isinstance(v, dict):
            gname = v.get("name", "")
            minutes = v.get("minutes")
            if minutes is not None:
                user_lines.append(f"last_game: {gname} ({minutes} minutes)")
            else:
                user_lines.append(f"last_game: {gname}")
        else:
            user_lines.append(f"{k}: {v}")

    user_content = "\n".join(user_lines)

    return [
        {"role": "system", "content": system_content},
        {"role": "user", "content": user_content},
    ]


_QUOTES = "'\"'\u2018\u2019\u201c\u201d"


def clean(text, ctx, limit=40, recent=()):
    """Clean a raw model response. Returns the cleaned string or None if unusable."""
    if not isinstance(text, str):
        return None

    # Take only the first line
    text = text.split("\n")[0]

    # Strip whitespace and surrounding quote characters (loop so ' "hi" ' also cleans)
    text = text.strip()
    while len(text) >= 2 and text[0] in _QUOTES and text[-1] in _QUOTES:
        text = text[1:-1].strip()

    # ASCII-safe
    text = talk.ascii_safe(text)
    text = text.strip()

    if not text:
        return None
    if len(text) > limit:
        return None

    # Required word check
    rw = required_word(ctx)
    if rw:
        words = [w.lower() for w in rw.split("|")]
        lower_text = text.lower()
        if not any(w in lower_text for w in words):
            return None

    # Recent quips check (case-insensitive)
    lower_text = text.casefold()
    for q in recent:
        if isinstance(q, str) and lower_text == q.casefold():
            return None

    return text


class Quipper:
    """Thread-safe background quip generator with caching and throttling.

    Generates short notes in Volt's voice via a model callback, caches them per
    situation key, and rate-limits generation. All shared state is guarded by a
    single lock; the model is only ever called from a worker thread so note()
    never blocks on it.
    """

    def __init__(self, ask, clock=time.time, min_interval=600, enabled=True, name="Volt"):
        """ask(messages) calls the model and raises on failure. clock() returns seconds."""
        self._ask = ask
        self._clock = clock
        self._min_interval = min_interval
        self._enabled = enabled
        self._name = name

        self._lock = threading.Lock()
        self._key = None          # current cache key or None
        self._quip = None         # cached text or None
        self._quip_at = 0.0       # clock time the quip was cached
        self._recent = []         # accepted quip strings, newest last (max RECENT_KEEP)
        self._last_call = 0.0     # clock time of the last ask attempt
        self._thread = None       # worker thread or None

    def note(self, ctx, *, gpu_ok):
        """Return a cached quip for ctx, or None while one is being generated.

        Never calls the model directly: it starts a background thread when a fresh
        quip is needed and returns None until that thread has stored a result. A
        change of situation key drops the old quip immediately so it can never be
        shown under a different key.
        """
        if not self._enabled:
            return None

        key = situation_key(ctx)
        if not key:
            return None

        with self._lock:
            # A key change expires the old quip right away.
            if self._key != key:
                self._key = key
                self._quip = None
            elif self._quip is not None and self._clock() - self._quip_at < QUIP_TTL_S:
                return self._quip  # cached hit
            elif self._quip is not None:
                self._quip = None  # expired

            messages = build_messages(self._name, ctx, list(self._recent))

            if not gpu_ok:
                return None
            if self._thread is not None and self._thread.is_alive():
                return None  # one request at a time
            now = self._clock()
            if now - self._last_call < self._min_interval:
                return None

            self._last_call = now  # a failure or rejected quip still counts
            self._thread = threading.Thread(
                target=self._run, args=(messages, ctx, key), daemon=True)
            self._thread.start()
            return None

    def _run(self, messages, ctx, key):
        """Worker: call the model, clean the result, store it under the lock."""
        try:
            raw = self._ask(messages)
        except Exception as exc:
            log.warning("quip generation failed: %s", exc)
            return

        with self._lock:
            quip = clean(raw, ctx, recent=tuple(self._recent))
            if quip is None:
                log.info("quip rejected for key %s", key)
                return
            if self._key != key:
                return  # situation changed while the model was answering
            self._key = key
            self._quip = quip
            self._quip_at = self._clock()
            self._recent.append(quip)
            del self._recent[:-RECENT_KEEP]

    def wait_idle(self, timeout=5.0):
        """Test hook: block until the current worker thread finishes."""
        t = self._thread
        if t is not None:
            t.join(timeout)