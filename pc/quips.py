"""Short notes in Volt's own words, generated in the background and shown on the desk display.

All logic here is pure so it can be tested without a model."""

import talk

MAX_CHARS = 40
RECENT_KEEP = 5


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