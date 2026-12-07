"""Answering "Hey Volt" prompts, and showing the conversation on the display.

voice.py hears the prompt; this module asks a local model in Ollama and pushes what is
happening to the display as it happens:

    listening   "Hey Volt" was heard; the XIAO is streaming
    thinking    the PC has the words (q) and is asking the model
    looking     the model asked for a photo; the XIAO's camera is taking it
    answer      the answer so far (a); "done" is true on the last one
    idle        nothing to show (woke, but nobody spoke)
    error       something failed; a says what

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


def system_prompt(now=None, camera=False):
    t = time.localtime(now)
    when = time.strftime("%A, %B %d, %Y, %I:%M %p", t).replace(" 0", " ")
    return SYSTEM.format(now=when) + (CAMERA if camera else "")


def build_messages(history, question, now=None, camera=False):
    """The chat for Ollama: the system prompt, recent exchanges, the new question.
    history is [(question, answer, time)], oldest first."""
    now = time.time() if now is None else now
    msgs = [{"role": "system", "content": system_prompt(now, camera)}]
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
    def __init__(self, token, cfg=None, sender=None, chat=stream_chat, clock=time.time, look=None):
        cfg = cfg if isinstance(cfg, dict) else {}
        self.token = token
        self.model = cfg.get("model", "gemma4:12b")
        self.ollama = cfg.get("ollama", "http://127.0.0.1:11434")
        self.keep_alive = cfg.get("keep_alive", "30m")
        self.ui_port = cfg.get("ui_port", UI_PORT)
        self.display_ip = None          # set by the listener from the display's requests
        self.history = []
        self.chat = chat
        self.clock = clock
        self.look = look                # () -> JPEG bytes or None; the XIAO's camera
        self.camera = lambda: True      # replaced by the listener: is a XIAO connected right now?
        self._seq = 0
        self._lock = threading.Lock()
        self._busy = threading.Lock()   # one answer at a time
        self._cancel = threading.Event()
        self._sock = None
        self._send = sender or self._udp_send
        self.last = None

    # display messages
    def push(self, state, q="", a="", done=False):
        with self._lock:
            self._seq += 1
            msg = {"seq": self._seq, "state": state, "q": ascii_safe(q)[:200], "a": ascii_safe(a),
                   "done": done}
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
        threading.Thread(target=warm_up, args=(self.ollama, self.model, self.keep_alive),
                         name="ollama-warm", daemon=True).start()

    def nothing(self):
        self.push("idle")

    def failed(self, message):
        self.push("error", a=message, done=True)

    def prompt(self, text, seconds=0.0):
        threading.Thread(target=self.answer, args=(text,), name="answer", daemon=True).start()

    def answer(self, question):
        """Ask the model and stream its answer to the display. Returns the answer."""
        with self._busy:
            self._cancel.clear()
            self.push("thinking", q=question)
            t0 = self.clock()
            camera = self.look is not None and self.camera()
            msgs = build_messages(self.history, question, t0, camera)
            tools = [LOOK_TOOL] if camera else None
            text, last_push, first, looked = "", 0.0, None, False
            try:
                pieces = self.chat(self.ollama, self.model, msgs, self.keep_alive, tools=tools)
                while pieces is not None:
                    stream, pieces = pieces, None
                    for piece in stream:
                        if self._cancel.is_set():
                            log.info("talk: answer to %r cut short by a new prompt", question)
                            return None
                        if isinstance(piece, ToolCall):
                            if piece.name != "look" or looked:
                                continue     # unknown tool, or a second look: ignore it
                            looked = True
                            # Answer from the photo alone: with earlier answers in view the
                            # model repeated them over what the new photo showed (8/8 runs).
                            msgs = build_messages([], question, t0, camera)
                            msgs += [piece.message(), self._photo_message(question)]
                            pieces = self.chat(self.ollama, self.model, msgs, self.keep_alive)
                            break            # answer from the photo, with no tools this time
                        text += piece
                        if first is None:
                            first = self.clock() - t0
                        if self.clock() - last_push >= PUSH_EVERY:
                            self.push("answer", q=question, a=tidy(text))
                            last_push = self.clock()
            except (OSError, urllib.error.URLError, RuntimeError, ValueError) as e:
                log.warning("talk: Ollama failed: %s", e)
                self.failed("Couldn't reach the model on the PC. Is Ollama running?")
                return None
            answer = tidy(text) or "Hmm, I've got nothing for that one."
            self.push("answer", q=question, a=answer, done=True)
            now = self.clock()
            self.history = [h for h in self.history if now - h[2] <= HISTORY_SECONDS][-HISTORY_TURNS + 1:]
            self.history.append((question, answer, now))
            log.info("talk: %r -> %r (%sfirst words %.1fs, all %.1fs)", question, answer,
                     "looked, " if looked else "", first or 0, now - t0)
            return answer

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
