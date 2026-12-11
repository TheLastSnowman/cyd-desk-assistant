"""Answering "Hey Volt" prompts, and showing the conversation on the display.

voice.py hears the prompt; this module asks a local model — Ollama, or a shared
OpenAI-compatible server when one is configured and up — and pushes what is happening
to the display as it happens:

    listening   "Hey Volt" was heard; the XIAO is streaming
    thinking    the PC has the words (q) and is asking the model
    looking     the model asked for a photo; the XIAO's camera is taking it
    answer      the answer so far (a); "done" is true on the last one
    dictate     the model wants to type a message that hasn't been said yet; the XIAO
                records the next thing said (listen mode), which is typed as-is
    idle        nothing to show (woke, but nobody spoke)
    error       something failed; a says what

Dictation: the model calls `dictate` when the person wants words typed into the app open
on the PC ("tell Claude ..."). Only their exact words are typed (verbatim()); a reworded
or missing message starts listen mode instead. It never presses Enter or any other key,
and it refuses, saying why, when the prompt didn't start with "Hey Volt" (a false wake),
a game is running, nothing has focus (a locked PC), the focused window is the listener
itself, or that window runs as admin (Windows blocks typing into it). The dictated text
is never logged or kept in the conversation history.

Messages go to the display by UDP (port UI_PORT), so its loop just checks a socket and
never waits on the PC:

    VOLTUI1 <hmac> <json>     hmac = HMAC-SHA256(token, json), hex
    json = {"seq": n, "state": ..., "q": "...", "a": "...", "done": bool}

Each message carries the whole state, so a lost one is simply replaced by the next.
The display ignores anything whose hmac is wrong or whose seq is older than one it has.
The PC sends to the address the display last called the listener from, or broadcasts
until it knows it.
"""

import base64
import hmac
import json
import logging
import math
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.request

log = logging.getLogger("desk_listener.talk")

UI_PORT = 8768
MAX_ANSWER = 360          # characters; the display fits about this much
PUSH_EVERY = 0.3          # seconds between partial-answer updates
HISTORY_TURNS = 3         # earlier exchanges kept for follow-up questions...
HISTORY_SECONDS = 300     # ...for this long after the last one

SYSTEM = (
    "You are Volt, a small robot dragon who lives on a desk as a desk assistant. "
    "Your reply is shown as text on a tiny 320x240 screen, so answer in one to three short "
    "sentences, at most 300 characters, in plain text: no markdown, lists, headings or emoji. "
    "Get straight to the answer: no greeting, no sign-off, no offer of more help. "
    "Be friendly and direct. The question was spoken and transcribed, so it may have small "
    "mistakes; answer what was most likely meant. It is {now}."
    # Without this the shared model called dictate for under half of "I want to send a
    # message to Claude"-style requests (it opened a page with show, then asked what to
    # say); with it, about three quarters. asks_for_message() catches the rest.
    " When the person wants words typed or sent to an app on the PC (Claude, LangChat, "
    "\"type ...\", \"take a message\", \"send something\"), call the dictate tool instead of "
    "replying: with their exact words if they already said the message, or with no text if "
    "they haven't yet, and you will hear it next. Dictate types into whichever app is already "
    "open in front on the PC; you can't open apps, and show only changes your own screen, so "
    "never use show for this. Never ask them what the message is."
)

# Added to SYSTEM when a camera is connected. Without the last two sentences the model
# skipped the photo for a quarter of the questions that needed one, and once described
# a face it hadn't seen; with them it was 72/72 right, and never looked when it needn't.
CAMERA = (" You have a camera facing the person at your desk, but you see nothing unless you "
          "call the look tool, which takes a photo right now. Whenever the question is about the "
          "person, something they hold, show or wear, or anything around the desk, call look first "
          "instead of guessing or asking them to show you. Never describe what you see without it.")

PHOTO_NOTE = "What your camera sees right now."   # sent with the photo

LOOK_TOOL = {"type": "function", "function": {
    "name": "look",
    "description": "Take a photo with your camera, which faces the person at the desk. Use it "
                   "when answering needs to see something: the person, what they are holding, "
                   "showing, wearing or doing, or the desk and room.",
    "parameters": {"type": "object", "properties": {}}}}

PAGES = ("weather", "radar", "usage", "monitor", "controls", "pet")

SHOW_TOOL = {"type": "function", "function": {
    "name": "show",
    "description": "Open a page on the display when the person asks to see, open or go to it. "
                   "For any weather question (temperature, rain, umbrella, what to wear "
                   "outside), open weather. Open radar only when they say \"radar\". usage is "
                   "Claude usage limits, monitor is CPU/RAM, controls is the PC buttons page, "
                   "pet is Volt's own page. It only shows a page and cannot press buttons.",
    "parameters": {"type": "object",
                   "properties": {"page": {"type": "string", "enum": list(PAGES)}},
                   "required": ["page"]}}}

def pick_page(requested, question):
    """The page to open, or None when there isn't one. "radar" becomes "weather" unless
    the question actually says the word "radar"; anything not in PAGES gives None."""
    if requested not in PAGES:
        return None
    if requested == "radar" and not re.search(r"\bradar\b", question or "", re.I):
        return "weather"
    return requested


def _words(text):
    """Normalised for verbatim(): casefold, punctuation except apostrophes dropped,
    whitespace collapsed."""
    return re.sub(r"[^\w']", " ", text.casefold()).split()


def verbatim(text, question):
    """The dictated text when, after normalising both, text is a non-empty contiguous
    run of whole words inside question — so the model can't type a paraphrase.
    None otherwise (including empty or whitespace-only text, and partial words:
    "rad" is not in "radar")."""
    if not text or not text.strip():
        return None
    tw, qw = _words(text), _words(question or "")
    n = len(tw)
    if not n or not qw:
        return None
    for i in range(len(qw) - n + 1):
        if qw[i:i + n] == tw:
            return text.strip()
    return None


# Weather words that mean the Clock tab's Weather page, even when the model didn't
# call show (it answered from the prompt without opening anything, on hardware).
WEATHER_WORDS = ("weather", "temperature", "temp", "rain", "raining", "rainy",
                 "umbrella", "forecast", "hot", "cold", "warm", "chilly", "snow",
                 "wind", "windy", "sunny", "cloudy", "outside")
_WEATHER_RE = re.compile(r"\b(?:" + "|".join(WEATHER_WORDS) + r")\b", re.I)


def weather_question(question):
    """True when the question is about the weather: one of WEATHER_WORDS as a whole
    word, in any case. "radar" alone is not one (radar stays word-only)."""
    return bool(_WEATHER_RE.search(question or ""))


def show_reply(page):
    """The tool's reply to "show": the model answers once more, without tools."""
    return {"role": "tool", "tool_name": "show",
            "content": f"The {page} page will open on the display when you finish. Now "
                       f"answer the question; if they only asked to see it, say what you "
                       f"opened in a few words."}

DICTATE_TOOL = {"type": "function", "function": {
    "name": "dictate",
    "description": "Type words into the app open on the PC, when the person wants a "
                   "message written, typed or sent somewhere (\"tell Claude ...\", "
                   "\"write this in LangChat\", \"type ...\"). Put their exact words in "
                   "text, without the instruction part. Leave text out when they "
                   "haven't said the message yet. Never use it to answer a question.",
    "parameters": {"type": "object",
                   "properties": {"text": {"type": "string"}},
                   "required": []}}}

WAIT_MSG = "I'm helping LangChat with a task right now. Ask me again in a bit!"
CAMERA_MSG = "I can't use my camera while the GPU is shared. Ask me again later."
SHARED_FAIL_MSG = "Couldn't reach the shared model on the PC."

DICTATE_MSG = "Go ahead, I'm listening..."          # listen mode: the XIAO records
DICTATE_TIMEOUT = 20                                 # seconds to wait for the message
DICTATE_LONGEST = 125                                # seconds a listen-mode message can run
# Listen mode is given up this long after it started. The XIAO itself ends it sooner when
# nobody speaks (an empty dictation), so this only matters if the XIAO drops out.
DICTATE_WINDOW = DICTATE_TIMEOUT + DICTATE_LONGEST
NO_WAKE_MSG = "I wasn't sure you called me, so I didn't type anything."
NO_GAME_MSG = "You're in {game}, so I won't type."
NO_WINDOW_MSG = "There's no window to type into right now."
ADMIN_MSG = "That window is running as admin, so I can't type into it."
TYPED_MSG = "Typed into {title}. Press Enter to send it."   # title is cut to 40 chars
NO_LISTEN_MSG = "I can't listen again without the XIAO connected."
TYPE_FAIL_MSG = "Couldn't type that."
WEATHER_UNKNOWN = (" You don't know the current weather right now; if asked, say so briefly.")


class ToolCall:
    """What stream_chat yields when the model asks for a tool instead of answering."""
    def __init__(self, name, arguments=None):
        self.name, self.arguments = name, arguments or {}

    def message(self):
        return {"role": "assistant", "content": "",
                "tool_calls": [{"function": {"name": self.name, "arguments": self.arguments}}]}


# ---- pure helpers (tested) -----------------------------------------------------

def encode_ui(token, msg):
    """One display message: b"VOLTUI1 <hmac> <json>"."""
    body = json.dumps(msg, separators=(",", ":"), ensure_ascii=False).encode()
    mac = hmac.new(token.encode(), body, "sha256").hexdigest()
    return b"VOLTUI1 " + mac.encode() + b" " + body


def decode_ui(token, packet):
    """The message in a packet, or None if it is malformed or signed with another token."""
    m = re.fullmatch(rb"VOLTUI1 ([0-9a-f]{64}) (.+)", packet, re.DOTALL)
    if not m:
        return None
    want = hmac.new(token.encode(), m.group(2), "sha256").hexdigest()
    if not hmac.compare_digest(m.group(1).decode(), want):
        return None
    try:
        return json.loads(m.group(2))
    except ValueError:
        return None


_ASCII = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"',
                        "–": "-", "—": " - ", "…": "...", " ": " ",
                        "°": " deg"})


def ascii_safe(text):
    """The display's fonts are ASCII: common punctuation is swapped for its plain
    form, accents are dropped from letters, and anything else is left out."""
    import unicodedata
    text = text.translate(_ASCII)
    text = unicodedata.normalize("NFKD", text)
    return "".join(c for c in text if 32 <= ord(c) < 127)


def weather_line(w, now, max_age=3600):
    """One sentence about the weather the display last reported, or "" when there is
    nothing usable: w is (data, received_at) from POST /api/weather, or None."""
    if not w:
        return ""
    data, received_at = w
    if not isinstance(data, dict) or now - received_at > max_age:
        return ""
    def num(key):
        v = data.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        return v if math.isfinite(v) else None
    temp, hi, lo, rain, hum, wind = (num(k) for k in
                                     ("temp", "hi", "lo", "rain_pct", "humidity", "wind"))
    # A report missing any number, or with an unknown unit, is not usable: guessing
    # °C for a °F report would read 41°F out as 41°C.
    if None in (temp, hi, lo, rain, hum, wind) or data.get("unit") not in ("F", "C"):
        return ""
    wind_unit = data.get("wind_unit")
    if wind_unit not in ("mph", "km/h"):
        return ""
    conds = str(data.get("conditions") or "").strip().lower()
    if not conds:
        return ""
    line = (f"Outside it is {round(temp)}°{data['unit']} and {conds}, humidity {round(hum)}%, "
            f"wind {round(wind)} {wind_unit}. Today: high {round(hi)}°{data['unit']}, "
            f"low {round(lo)}°{data['unit']}, {round(rain)}% chance of rain.")
    rain_line = str(data.get("rain") or "").strip()
    if rain_line:
        line += " " + rain_line
    return line


# Volt's own reply asking for a message ("What would you like me to type?", "What should
# I tell Claude?"): the model understood a dictation request but asked instead of calling
# dictate. Matched on the model's reply, not on what the person said.
_ASKS_MESSAGE = re.compile(
    r"\bwhat\b[^?.!]{0,60}?\b(type|write|send|dictate|message|say to|me to say|I say|tell (?!you\b|me\b|us\b))"
    r"[^?.!]{0,40}\?"
    # ... or invites it: "Go ahead and tell me what to send", "I'm ready when you are."
    r"|\bgo ahead\b[^?.!]{0,40}\b(tell|say|send|type)\b|\bready when you are\b"
    r"|\btell me (\w+ )?(what|the message)\b[^?.!]{0,40}\b(say|send|type|write)\b"   # Gemma's wording
    r"|\bi'?m (ready|listening)\b[^?.!]{0,40}\b(type|send|message|go ahead)\b", re.I)


def said(text):
    """What the log records of something the person said: only how long it was. A prompt
    can be a message to type ("tell Claude ..."), and that is only known after the model
    has answered, so no prompt text is ever logged."""
    return f"<{len((text or '').split())} words>"


def asks_for_message(answer):
    """True when the model's reply asks the person what message to type or send."""
    return bool(_ASKS_MESSAGE.search(answer or ""))


def system_prompt(now=None, camera=False, weather=""):
    t = time.localtime(now)
    when = time.strftime("%A, %B %d, %Y, %I:%M %p", t).replace(" 0", " ")
    return SYSTEM.format(now=when) + (CAMERA if camera else "") + (weather or WEATHER_UNKNOWN)


def build_messages(history, question, now=None, camera=False, weather=""):
    """The chat for Ollama: the system prompt, recent exchanges, the new question.
    history is [(question, answer, time)], oldest first."""
    now = time.time() if now is None else now
    msgs = [{"role": "system", "content": system_prompt(now, camera, weather)}]
    recent = [h for h in history if now - h[2] <= HISTORY_SECONDS][-HISTORY_TURNS:]
    for q, a, _ in recent:
        msgs += [{"role": "user", "content": q}, {"role": "assistant", "content": a}]
    msgs.append({"role": "user", "content": question})
    return msgs


_MD = [(re.compile(r"<\|?[a-z_]*\|>"), ""),    # chat-template tokens that leak (gemma4: "<channel|>")
       (re.compile(r"\*\*|__|`+|^#+\s*|^\s*[-*•]\s+", re.M), ""),
       (re.compile(r"\s+"), " ")]


def tidy(text, limit=MAX_ANSWER):
    """Plain text that fits the display: markdown stripped, whitespace collapsed, and
    if too long, cut at the last sentence end (or word) before the limit, with "..."."""
    for pat, rep in _MD:
        text = pat.sub(rep, text)
    text = text.strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    if end >= limit // 2:
        return cut[:end + 1]
    return cut[:cut.rfind(" ")].rstrip(",;:") + "..."


def stream_openai(url, model, messages, tools=None, timeout=120):
    """Yield text pieces or a ToolCall from an OpenAI-compatible streaming endpoint."""
    body = {"messages": messages, "stream": True,
            "chat_template_kwargs": {"enable_thinking": False}}
    if model:
        body["model"] = model
    if tools:
        body["tools"] = tools
    data = json.dumps(body).encode()
    req = urllib.request.Request(url.rstrip("/") + "/chat/completions", data,
                                 {"Content-Type": "application/json"})
    names, args = {}, {}
    with urllib.request.urlopen(req, timeout=timeout) as r:
        for raw in r:
            line = raw.decode("utf-8").strip()
            if not line or line.startswith(":"):
                continue
            if not line.startswith("data: "):
                continue
            payload = line[6:]
            if payload == "[DONE]":
                break
            chunk = json.loads(payload)
            if chunk.get("error"):
                raise RuntimeError(chunk["error"])
            delta = (chunk.get("choices") or [{}])[0].get("delta", {})
            content = delta.get("content")
            if content:
                yield content
            for tc in delta.get("tool_calls") or []:
                idx = tc.get("index", 0)
                if idx not in names:
                    names[idx] = ""
                    args[idx] = ""
                fn = tc.get("function", {})
                if "name" in fn:
                    names[idx] = fn["name"]
                if "arguments" in fn:
                    args[idx] += fn["arguments"]
    for idx in sorted(names):
        try:
            parsed = json.loads(args[idx]) if args[idx] else {}
        except (json.JSONDecodeError, ValueError):
            parsed = {}
        if not isinstance(parsed, dict):
            parsed = {}
        yield ToolCall(names[idx], parsed)


def server_up(url, timeout=1.0):
    """True when *url* is reachable and its /models endpoint returns 200."""
    try:
        req = urllib.request.Request(url.rstrip("/") + "/models")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def route(shared_url, up, busy):
    """Decide which backend to use: "ollama", "wait", or "shared"."""
    if not shared_url or not up:
        return "ollama"
    if busy:
        return "wait"
    return "shared"


# ---- Ollama -------------------------------------------------------------------

def stream_chat(url, model, messages, keep_alive, tools=None, timeout=120):
    """Yield the answer's text in pieces as Ollama writes it, or a ToolCall if the model
    asks for one of `tools` instead."""
    body = {"model": model, "messages": messages, "stream": True, "think": False,
            "keep_alive": keep_alive}
    if tools:
        body["tools"] = tools
    body = json.dumps(body).encode()
    req = urllib.request.Request(url.rstrip("/") + "/api/chat", body,
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        for line in r:
            if not line.strip():
                continue
            d = json.loads(line)
            if d.get("error"):
                raise RuntimeError(d["error"])
            msg = d.get("message", {})
            for call in msg.get("tool_calls") or []:
                fn = call.get("function", {})
                yield ToolCall(fn.get("name", ""), fn.get("arguments"))
            piece = msg.get("content", "")
            if piece:
                yield piece
            if d.get("done"):
                return


def warm_up(url, model, keep_alive):
    """Load the model into memory without asking anything, so the answer starts sooner."""
    body = json.dumps({"model": model, "keep_alive": keep_alive}).encode()
    req = urllib.request.Request(url.rstrip("/") + "/api/generate", body,
                                 {"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=120).read()
    except (OSError, ValueError) as e:
        log.info("talk: warm-up failed: %s", e)


# ---- the conversation ------------------------------------------------------------

class Talk:
    def __init__(self, token, cfg=None, sender=None, chat=stream_chat, clock=time.time, look=None,
                 shared_chat=stream_openai, up=server_up):
        cfg = cfg if isinstance(cfg, dict) else {}
        self.token = token
        self.model = cfg.get("model", "gemma4:12b")
        self.ollama = cfg.get("ollama", "http://127.0.0.1:11434")
        self.keep_alive = cfg.get("keep_alive", "30m")
        shared = cfg.get("shared")
        if not isinstance(shared, dict) or not shared.get("url"):
            shared = {}
        self.shared_url = shared.get("url", "")
        self.shared_model = shared.get("model", "")
        self.ui_port = cfg.get("ui_port", UI_PORT)
        self.display_ip = None          # set by the listener from the display's requests
        self.history = []
        self.weather = lambda: None
        # Dictation: the listener replaces these with the real helpers.
        self.typer = None                  # (text) -> bool; types text into the focused window
        self.window = lambda: (0, "", 0)  # the focused window: (hwnd, title, pid)
        self.elevated = lambda pid: False # is that window running as admin?
        self.game = lambda: None          # the running game's name, or None
        self.listen = None                # () -> bool; starts the XIAO's listen mode
        self.chat = chat
        self.clock = clock
        self.look = look                # () -> JPEG bytes or None; the XIAO's camera
        self.camera = lambda: True      # replaced by the listener: is a XIAO connected right now?
        self.shared_chat = shared_chat   # OpenAI-style model call; the listener may replace it
        self.up = up                     # url -> bool; the listener may replace it
        self.langchat_busy = lambda: False   # replaced by the listener: is LangChat working?
        self._seq = 0
        self._lock = threading.Lock()
        self._busy = threading.Lock()   # one answer at a time
        self._cancel = threading.Event()
        self._dictating = None          # when listen mode started, or None
        self._sock = None
        self._send = sender or self._udp_send
        self.last = None

    # display messages
    def push(self, state, q="", a="", done=False, **extra):
        with self._lock:
            self._seq += 1
            msg = {"seq": self._seq, "state": state, "q": ascii_safe(q)[:200], "a": ascii_safe(a),
                   "done": done}
            msg.update(extra)
        self.last = msg
        try:
            self._send(encode_ui(self.token, msg))
        except OSError as e:
            log.debug("talk: push failed: %s", e)

    def _udp_send(self, packet):
        if self._sock is None:
            self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        if self.display_ip:
            self._sock.sendto(packet, (self.display_ip, self.ui_port))
        else:   # don't know the display yet: every device on the network gets it, only it can read it
            self._sock.sendto(packet, ("255.255.255.255", self.ui_port))

    # events from voice.py
    def listening(self):
        self._cancel.set()       # a new prompt replaces one still being answered
        self.push("listening")
        def warm():
            # Loading gemma4:12b next to the shared model is the problem being fixed:
            # warm Ollama only when that is the route.
            if route(self.shared_url, self.up(self.shared_url) if self.shared_url else False,
                     self.langchat_busy()) == "ollama":
                warm_up(self.ollama, self.model, self.keep_alive)
        threading.Thread(target=warm, name="ollama-warm", daemon=True).start()

    def nothing(self):
        self.push("idle")

    def failed(self, message):
        self.push("error", a=message, done=True)

    def prompt(self, text, seconds=0.0, woke=True):
        threading.Thread(target=self.answer, args=(text, woke), name="answer", daemon=True).start()

    def answer(self, question, woke=True):
        """Ask the model and stream its answer to the display. Returns the answer.
        woke=False means the transcript didn't start with the wake phrase."""
        with self._busy:
            self._cancel.clear()
            with self._lock:
                self._dictating = None   # a new "Hey Volt" abandons a listen mode still waiting
            self.push("thinking", q=question)
            t0 = self.clock()
            camera = self.look is not None and self.camera()
            try:
                wx = weather_line(self.weather(), t0)
            except Exception:
                # A malformed report must never stop the answer: fall back to "unknown".
                log.warning("talk: weather report unusable", exc_info=True)
                wx = ""
            where = route(self.shared_url, self.up(self.shared_url) if self.shared_url else False,
                          self.langchat_busy())
            if where == "wait":
                log.info("talk: %s -> waiting for LangChat", said(question))
                self.push("answer", q=question, a=WAIT_MSG, done=True)
                return None
            shared = where == "shared"
            def ask(msgs, tools=None):
                if shared:
                    return self.shared_chat(self.shared_url, self.shared_model, msgs, tools=tools)
                return self.chat(self.ollama, self.model, msgs, self.keep_alive, tools=tools)
            text, last_push, first, looked, page = "", 0.0, None, False, None
            show_asked = photo_asked = retried = False
            dictate_call = None
            try:
                tools = ([LOOK_TOOL] if camera else []) + [SHOW_TOOL, DICTATE_TOOL]
                pieces = ask(build_messages(self.history, question, t0, camera, wx),
                             tools or None)
                while pieces is not None:
                    stream, pieces = pieces, None
                    for piece in stream:
                        if self._cancel.is_set():
                            log.info("talk: answer to %s cut short by a new prompt", said(question))
                            return None
                        if isinstance(piece, ToolCall):
                            if piece.name == "show":
                                # First page wins; repeats are ignored. The model is asked
                                # once more, without tools, so the answer and the page both
                                # happen.
                                if page is None:
                                    page = pick_page(piece.arguments.get("page"), question)
                                continue
                            if piece.name == "dictate":
                                # Recorded and acted on after the stream ends, with no
                                # second model call. Never log or store the text.
                                dictate_call = piece.arguments
                                continue
                            if piece.name != "look" or looked:
                                continue     # unknown tool, or a second look: ignore it
                            if shared:
                                # The shared model can't see images: no photo, no history.
                                log.info("talk: %s -> asked for the camera on the shared route",
                                         said(question))
                                self.push("answer", q=question, a=CAMERA_MSG, done=True)
                                return None
                            looked = True
                            # Answer from the photo alone: with earlier answers in view the
                            # model repeated them over what the new photo showed (8/8 runs).
                            # The stream may still carry a show call, so the photo ask
                            # waits until the stream ends (see below).
                            look_msg, photo = piece.message(), self._photo_message(question)
                            continue
                        # (a show ToolCall arriving in the same stream after look is
                        # folded in by the ask-once-more below, which re-sends the photo.)
                        text += piece
                        if first is None:
                            first = self.clock() - t0
                        if self.clock() - last_push >= PUSH_EVERY:
                            self.push("answer", q=question, a=tidy(text))
                            last_push = self.clock()
                    if dictate_call is not None:
                        break        # dictation takes over: no photo or show follow-up
                    if pieces is None and looked and not photo_asked and not text.strip():
                        # look: answer from the photo. A show call in the same stream
                        # joins the photo's messages, so the answer covers both.
                        # Asked once: an empty photo answer (Gemma does it) must not
                        # start the ask again.
                        photo_asked = True
                        msgs = build_messages([], question, t0, camera, wx)
                        msgs += [look_msg, photo]
                        if page is not None:
                            msgs += [{"role": "assistant", "content": "",
                                      "tool_calls": [{"function": {"name": "show",
                                                                   "arguments": {"page": page}}}]}]
                            msgs.append(show_reply(page))
                        pieces = ask(msgs)
                    elif pieces is None and page is not None and not show_asked and not text.strip():
                        # show without a look and without an answer: ask once more,
                        # without tools, so the page opens with a spoken confirmation.
                        show_asked = True
                        msgs = build_messages(self.history, question, t0, camera, wx)
                        msgs.append({"role": "assistant", "content": "",
                                     "tool_calls": [{"function": {"name": "show",
                                                                  "arguments": {"page": page}}}]})
                        msgs.append(show_reply(page))
                        pieces = ask(msgs)
                    elif (pieces is None and not retried and not looked and page is None
                          and not tidy(text)):
                        # Nothing at all: no words, no tool. Gemma does this now and then
                        # (about one in ten dictation requests); asking again usually works.
                        retried = True
                        log.info("talk: empty answer to %s; asking again", said(question))
                        text = ""
                        pieces = ask(build_messages(self.history, question, t0, camera, wx),
                                     tools or None)
            except (OSError, urllib.error.URLError, RuntimeError, ValueError) as e:
                log.warning("talk: %s failed: %s", where, e)
                self.failed(SHARED_FAIL_MSG if shared else
                            "Couldn't reach the model on the PC. Is Ollama running?")
                return None
            if dictate_call is None and asks_for_message(text):
                log.info("talk: the reply asked for a message; starting listen mode")
                dictate_call = {}
            if dictate_call is not None:
                return self._dictate(question, dictate_call, woke)
            answer = tidy(text) or "Hmm, I've got nothing for that one."
            if page is None and weather_question(question):
                # Safety net: the model answered a weather question from the prompt
                # without calling show, so the Weather page never opened.
                page = "weather"
            now = self.clock()
            self.history = [h for h in self.history if now - h[2] <= HISTORY_SECONDS][-HISTORY_TURNS + 1:]
            self.history.append((question, answer, now))
            # Only the final message carries the page; the display opens it after the
            # answer has been read (or the hold ends).
            self.push("answer", q=question, a=answer, done=True, **({"show": page} if page else {}))
            log.info("talk: %s -> %r (%s%s%s, first words %.1fs, all %.1fs)", said(question), answer,
                     where, ", looked" if looked else "", ", show " + page if page else "",
                     first or 0, now - t0)
            return answer

    # dictation: never log or keep the text, only its word count and the window

    def _dictate(self, question, args, woke):
        """Act on the model's dictate call: type the person's own words, or start listen
        mode when they haven't said the message yet. Returns what the display shows, or
        None while listening."""
        if not woke:
            log.info("talk: dictation refused: no wake phrase (false wake?)")
            self.push("answer", q=question, a=NO_WAKE_MSG, done=True)
            return NO_WAKE_MSG
        raw = args.get("text") if isinstance(args, dict) else None
        words = verbatim(raw, question) if isinstance(raw, str) else None
        if words:
            return self._type(words, question)
        # Not said yet, or the model reworded it: record the next thing they say.
        self.push("dictate", q=question, a=DICTATE_MSG)
        try:
            ok = bool(self.listen and self.listen())
        except Exception as e:   # the XIAO link must never take the answer down
            log.warning("talk: listen mode failed: %s", e)
            ok = False
        if not ok:
            log.info("talk: dictation: no XIAO to listen with")
            self.failed(NO_LISTEN_MSG)
            return None
        with self._lock:
            self._dictating = self.clock()
        log.info("talk: dictation: listening for the message")
        return None

    def dictated(self, text):
        """A listen-mode utterance from the voice link: type it if listen mode is still
        waiting, else ignore it. Returns what the display shows, or None. The timeout
        counts to when the XIAO started recording, so a long message still counts."""
        with self._lock:
            started, self._dictating = self._dictating, None
        if started is None or self.clock() - started > DICTATE_WINDOW:
            log.info("talk: dictation arrived with no listen mode waiting; ignored")
            return None
        import voice   # here, not at the top: voice.py stays importable on its own
        words = " ".join(voice.strip_wake(text or "").split()) if text else ""
        with self._busy:
            if not words:
                self.push("answer", q="Dictation", a="I didn't hear anything to type.", done=True)
                return None
            return self._type(words, "Dictation")

    def dictate_timed_out(self):
        """Called every second by the listener: give up on a listen mode nobody used."""
        with self._lock:
            started = self._dictating
            if started is None or self.clock() - started <= DICTATE_WINDOW:
                return False
            self._dictating = None
        log.info("talk: dictation: nothing arrived in %ds; stopped listening", DICTATE_WINDOW)
        self.push("idle")
        return True

    def _type(self, words, question):
        """Type words into the focused window unless something says not to. Every
        outcome ends the conversation on the display."""
        words = " ".join(words.split())        # no newlines: nothing can press Enter
        msg, title = None, ""
        try:
            game = self.game()
        except Exception:
            game = None
        if game:
            msg, why = NO_GAME_MSG.format(game=game), f"a game is running ({game})"
        else:
            try:
                hwnd, title, pid = self.window()
            except Exception:
                hwnd, title, pid = 0, "", 0
            title = title or ""
            if not hwnd:
                msg, why = NO_WINDOW_MSG, "no foreground window"
            elif pid == os.getpid():
                msg, why = NO_WINDOW_MSG, "the foreground window is the listener's own"
            elif self._safe(self.elevated, pid):
                msg, why = ADMIN_MSG, "the window runs as admin"
            elif self.typer is None:
                msg, why = NO_WINDOW_MSG, "no typer wired"
        if msg is None:
            ok = self._safe(self.typer, words)
            n = len(words.split())
            if ok:
                msg = TYPED_MSG.format(title=title[:40])
                log.info("talk: dictated %d words into %r", n, title[:40])
            else:
                msg = TYPE_FAIL_MSG
                log.warning("talk: typing %d words into %r failed", n, title[:40])
        else:
            log.info("talk: dictation refused: %s", why)
        self.push("answer", q=question, a=msg, done=True)
        return msg

    @staticmethod
    def _safe(fn, *args):
        try:
            return bool(fn(*args))
        except Exception as e:
            log.warning("talk: %s failed: %s", getattr(fn, "__name__", "dictation helper"), e)
            return False

    def _photo_message(self, question):
        """The tool's reply to "look": the photo, or why there isn't one. The photo is
        only sent to the model; it isn't saved or kept for later questions."""
        self.push("looking", q=question)
        try:
            jpeg = self.look()
        except Exception as e:   # the camera must never take the answer down with it
            log.warning("talk: look failed: %s", e)
            jpeg = None
        if not jpeg:
            return {"role": "tool", "tool_name": "look",
                    "content": "The camera didn't work just now, so you can't see anything. Say so."}
        return {"role": "tool", "tool_name": "look", "content": PHOTO_NOTE,
                "images": [base64.b64encode(jpeg).decode()]}
