"""Voice link for the XIAO ESP32-S3 Sense: "Hey Volt", then a spoken prompt.

The XIAO listens for the wake phrase itself (ESP-SR, on the board) and only then
streams what it hears to this PC, where Whisper turns it into text. Nothing leaves
the local network, and nothing is sent while nobody has said "Hey Volt".

The XIAO finds this PC the way the display does (UDP discovery, see desk_listener.py),
asks GET /api/voice for the port, and keeps one TCP connection open to it.

Handshake (text lines):
    PC   -> XIAO   VOLT1 <nonce>                 nonce: 32 hex digits
    XIAO -> PC     AUTH <hmac>                   HMAC-SHA256(token, "VOLTAUTH|<nonce>"), hex
    PC   -> XIAO   OK
Then frames both ways: one type byte, a 4-byte big-endian payload length, the payload.

    XIAO -> PC  H  hello, JSON {"fw": version}
                S  an utterance starts, JSON {"wake": phrase, "rate": 16000}; in listen
                   mode {"wake": "", "rate": 16000, "listen": true}
                A  audio: 16-bit little-endian mono PCM at that rate
                E  the utterance ended, JSON {"reason": "silence" | "limit" | "nothing"}
                I  a photo: the request's id (4 bytes, big-endian), then a JPEG; just
                   the id if there is no camera or the shot failed
                F  a presence check, every few seconds: JSON {"faces": n, "score": best,
                   "people": n, "pscore": best, "ms": t} (the frame itself stays on the XIAO)
    PC -> XIAO  T  text, JSON {"kind": "heard" | "error", "text": ...}
                L  listen mode (dictation): JSON {"limit_ms": n, "quiet_ms": n}. The XIAO
                   records the next thing said without "Hey Volt", sending S with
                   "listen": true, until quiet_ms of silence or limit_ms (at most 120000);
                   ignored while it is already streaming
                P  take a photo, JSON {"id": n}; with "view": "face", send the image the
                   face detector runs on instead (debugging presence)
    both        K  keepalive, empty; each side sends one every KEEPALIVE seconds

Audio starts a moment before the wake phrase was recognised, so the first words of the
prompt aren't clipped; the phrase itself is stripped from the transcript here.
"""

import hmac
import json
import logging
import re
import secrets
import socket
import socketserver
import struct
import threading
import time

log = logging.getLogger("desk_listener.voice")

VOICE_PORT = 8767
KEEPALIVE = 15                 # seconds between keepalives; the link drops after 3 missed
MAX_FRAME = 512 * 1024         # a camera frame fits; anything bigger is a broken stream
MAX_UTTERANCE_S = 125          # audio beyond this is dropped (the XIAO stops at 15, or 120 listening)
LISTEN_LIMIT_MS = 60000        # listen mode (dictation): longest message...
LISTEN_QUIET_MS = 2000         # ...and the pause that ends it
RATE = 16000
FRAME_TYPES = set(b"HSAEKTIF")
PHOTO_TIMEOUT = 5              # seconds to wait for the camera

# Whisper hears "Hey Volt" as all of these and more.
_WAKE = re.compile(r"^\W*(?:hey|hay|hi|a)[\s,.!-]*(?:volt|vault|bolt|vote|volts|vaults|bold|walt)\b[\s,.!?-]*",
                   re.IGNORECASE)


class ProtocolError(Exception):
    pass


def new_nonce():
    return secrets.token_hex(16)


def auth_mac(token, nonce):
    return hmac.new(token.encode(), f"VOLTAUTH|{nonce}".encode(), "sha256").hexdigest()


def check_auth(token, nonce, line):
    """True if `line` (bytes, without the newline) is the right AUTH answer for `nonce`."""
    m = re.fullmatch(rb"AUTH ([0-9a-f]{64})", line.strip())
    return bool(m) and hmac.compare_digest(m.group(1).decode(), auth_mac(token, nonce))


def encode_frame(kind, payload=b""):
    if isinstance(kind, str):
        kind = kind.encode()
    if isinstance(payload, (dict, list)):
        payload = json.dumps(payload).encode()
    return kind + struct.pack(">I", len(payload)) + payload


class FrameReader:
    """Splits a byte stream into (type, payload) frames, however it arrives in pieces."""

    def __init__(self, max_frame=MAX_FRAME):
        self.buf = bytearray()
        self.max_frame = max_frame

    def feed(self, data):
        self.buf += data
        frames = []
        while len(self.buf) >= 5:
            kind = self.buf[0]
            if kind not in FRAME_TYPES:
                raise ProtocolError(f"unknown frame type {kind!r}")
            (size,) = struct.unpack(">I", self.buf[1:5])
            if size > self.max_frame:
                raise ProtocolError(f"frame of {size} bytes is too big")
            if len(self.buf) < 5 + size:
                break
            frames.append((chr(kind), bytes(self.buf[5:5 + size])))
            del self.buf[:5 + size]
        return frames


def parse_json(payload):
    """A frame's JSON payload as a dict; {} if it is empty or not a JSON object."""
    try:
        v = json.loads(payload.decode("utf-8")) if payload else {}
    except (UnicodeDecodeError, ValueError):
        return {}
    return v if isinstance(v, dict) else {}


def strip_wake(text):
    """The prompt without the wake phrase in front, and tidied: "Hey Volt, what's up" ->
    "What's up". Text that doesn't start with the phrase comes back unchanged."""
    rest = _WAKE.sub("", text.strip(), count=1).strip()
    return rest[:1].upper() + rest[1:] if rest else ""


def heard_wake(text):
    """True when the transcript starts with the wake phrase (as Whisper hears it). The
    XIAO sometimes wakes on something else ("Hey, we'll turn it on..."); talk.py then
    still answers, but won't type anything into the PC."""
    return bool(_WAKE.match((text or "").strip()))


def accepts_woke(fn):
    """Whether an on_prompt callback takes the third, woke argument (older ones take
    (text, seconds) only)."""
    import inspect
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    if any(p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD) for p in params):
        return True
    return "woke" in inspect.signature(fn).parameters or len(
        [p for p in params if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]) >= 3


class Utterance:
    """The audio of one prompt, capped at MAX_UTTERANCE_S."""

    def __init__(self, rate=RATE, wake="", listen=False):
        self.rate = rate if isinstance(rate, int) and 8000 <= rate <= 48000 else RATE
        self.wake = wake if isinstance(wake, str) else ""
        self.listen = listen is True     # listen mode: a message to type, not a prompt
        self.pcm = bytearray()
        self.limit = self.rate * 2 * MAX_UTTERANCE_S
        self.started = time.monotonic()

    def add(self, chunk):
        room = self.limit - len(self.pcm)
        if room > 0:
            self.pcm += chunk[:room - (room % 2)]

    @property
    def seconds(self):
        return len(self.pcm) / (2 * self.rate)


class Transcriber:
    """faster-whisper on the CPU (int8), loaded on first use and kept.

    The CPU, not the GPU, on purpose: the GPU is left to Ollama, which needs it far more,
    and faster-whisper's GPU support is NVIDIA-only. A few seconds of speech take well
    under a second with "base".
    """

    def __init__(self, model="base", prompt=""):
        self.model_name = model
        self.prompt = prompt or None
        self._model = None
        self._lock = threading.Lock()

    def _load(self):
        if self._model is None:
            from faster_whisper import WhisperModel   # optional: only needed for voice
            t = time.monotonic()
            self._model = WhisperModel(self.model_name, device="cpu", compute_type="int8")
            log.info("whisper %s loaded in %.1fs", self.model_name, time.monotonic() - t)
        return self._model

    def transcribe(self, pcm, rate=RATE):
        import numpy as np
        audio = np.frombuffer(bytes(pcm), dtype="<i2").astype(np.float32) / 32768.0
        if rate != RATE:   # Whisper wants 16 kHz; the XIAO sends that, but be safe
            n = int(len(audio) * RATE / rate)
            audio = np.interp(np.linspace(0, len(audio) - 1, n), np.arange(len(audio)), audio)
            audio = audio.astype(np.float32)
        with self._lock:
            segments, _ = self._load().transcribe(audio, language="en", vad_filter=True,
                                                  initial_prompt=self.prompt)
            return "".join(s.text for s in segments).strip()


class VoiceHub:
    """What the rest of the listener sees of the voice link: the device that is
    connected (if any) and the prompts it has heard."""

    def __init__(self, transcriber, on_prompt=None):
        self.transcriber = transcriber
        self.on_prompt = on_prompt       # called with (text, seconds[, woke]) from the link's thread
        self.on_listen = None            # "Hey Volt" heard; audio is coming
        self.on_dictation = None         # called with the text of a listen-mode utterance
        self.dictation_transcriber = None   # for listen mode; None: use transcriber
        self.on_idle = None              # woke, but nothing worth answering was said
        self.on_error = None             # called with a message for the display
        self.on_faces = None             # called with the 'F' frame's dict after each presence check
        self.connected = None            # address of the XIAO, or None
        self.last = None                 # {"text", "at", "audio_s", "stt_s"} of the last prompt
        self._send = None
        self._lock = threading.Lock()
        self._photo_id = 0
        self._photo = None               # (id, jpeg) of the last photo that came back
        self._photo_ready = threading.Condition()
        self.rotate = 0                  # degrees clockwise to turn photos, for how the XIAO is mounted

    def attach(self, address, send):
        with self._lock:
            self.connected, self._send = address, send

    def detach(self, send):
        with self._lock:
            if self._send is send:
                self.connected, self._send = None, None

    def send(self, kind, payload=b""):
        """Send a frame to the XIAO; False if none is connected or the send failed."""
        with self._lock:
            send = self._send
        if not send:
            return False
        try:
            send(encode_frame(kind, payload))
            return True
        except OSError:
            return False

    def listen(self, limit_ms=LISTEN_LIMIT_MS, quiet_ms=LISTEN_QUIET_MS):
        """Ask the XIAO to record the next thing said, without "Hey Volt" (an 'L' frame).
        False if no XIAO is connected."""
        return self.send("L", {"limit_ms": int(limit_ms), "quiet_ms": int(quiet_ms)})

    def heard(self, utt):
        """Transcribe a finished utterance and pass the prompt on."""
        if utt.listen:
            return self._dictation(utt)
        if utt.seconds < 0.3:
            self._call(self.on_idle)
            return None
        t = time.monotonic()
        try:
            raw = self.transcriber.transcribe(utt.pcm, utt.rate)
        except Exception as e:   # missing faster-whisper, a bad model name, ...
            log.warning("voice: transcription failed: %s", e)
            self.send("T", {"kind": "error", "text": "Couldn't transcribe that"})
            self._call(self.on_error, "Couldn't make out the words (Whisper failed on the PC).")
            return None
        stt = time.monotonic() - t
        text = strip_wake(raw)
        # Only a word count: a prompt can carry a message to type ("tell Claude ..."),
        # and dictated text is never logged.
        log.info("voice: %.1fs of audio -> %d words%s (%.2fs)", utt.seconds, len(raw.split()),
                 "" if heard_wake(raw) else ", no wake phrase", stt)
        self.last = {"text": text, "at": time.time(), "audio_s": round(utt.seconds, 1),
                     "stt_s": round(stt, 2)}
        self.send("T", {"kind": "heard", "text": text})
        if text:
            if self.on_prompt and accepts_woke(self.on_prompt):
                self._call(self.on_prompt, text, utt.seconds, heard_wake(raw))
            else:
                self._call(self.on_prompt, text, utt.seconds)
        else:
            self._call(self.on_idle)
        return text

    def _dictation(self, utt):
        """A listen-mode utterance: a message to type. Its words are never logged or
        kept here, only how long it was."""
        text = ""
        if utt.seconds >= 0.3:
            t = time.monotonic()
            try:
                stt = self.dictation_transcriber or self.transcriber
                text = stt.transcribe(utt.pcm, utt.rate).strip()
            except Exception as e:
                log.warning("voice: transcription failed: %s", e)
                self._call(self.on_error, "Couldn't make out the words (Whisper failed on the PC).")
                return None
            log.info("voice: %.1fs of dictation -> %d words (%.2fs)", utt.seconds,
                     len(text.split()), time.monotonic() - t)
        self.send("T", {"kind": "heard", "text": f"(dictation, {len(text.split())} words)"})
        self._call(self.on_dictation, text)
        return text

    def snapshot(self, timeout=PHOTO_TIMEOUT, view=None):
        """A photo from the XIAO's camera: JPEG bytes, or None if no XIAO is connected,
        it has no camera, or the photo didn't arrive in time. view="face": instead, the
        image its face detector runs on (upright already), to debug presence."""
        with self._photo_ready:
            self._photo_id = self._photo_id % 0xFFFFFFFF + 1
            want = self._photo_id
        t = time.monotonic()
        if not self.send("P", {"id": want, "view": view} if view else {"id": want}):
            return None
        with self._photo_ready:
            got = self._photo_ready.wait_for(
                lambda: self._photo is not None and self._photo[0] == want, timeout)
            jpeg = self._photo[1] if got else None
        log.info("voice: photo %d: %s in %.2fs", want,
                 f"{len(jpeg)} bytes" if jpeg else "none", time.monotonic() - t)
        if not jpeg:
            return None
        return jpeg if view == "face" else rotate_jpeg(jpeg, self.rotate)

    def photo(self, payload):
        """An 'I' frame arrived: wake whoever asked for it."""
        if len(payload) < 4:
            return
        pid = struct.unpack(">I", payload[:4])[0]
        with self._photo_ready:
            self._photo = (pid, payload[4:])
            self._photo_ready.notify_all()

    def listening(self):
        self._call(self.on_listen)

    def nothing(self):
        self._call(self.on_idle)

    @staticmethod
    def _call(fn, *args):
        if fn:
            try:
                fn(*args)
            except Exception:   # a display or model problem must not drop the voice link
                log.exception("voice: callback failed")

    def view(self):
        return {"ok": True, "connected": self.connected is not None, "last": self.last}


def rotate_jpeg(jpeg, degrees):
    """The photo turned `degrees` clockwise (a multiple of 90). Needs Pillow; without
    it, or if the JPEG won't decode, the photo comes back as it was."""
    degrees = degrees % 360 if isinstance(degrees, int) else 0
    if degrees not in (90, 180, 270):
        return jpeg
    try:
        import io
        from PIL import Image
        img = Image.open(io.BytesIO(jpeg))
        out = io.BytesIO()
        img.rotate(-degrees, expand=True).save(out, "JPEG", quality=90)
        return out.getvalue()
    except Exception as e:   # ImportError, or a damaged JPEG
        log.warning("voice: couldn't rotate the photo: %s", e)
        return jpeg


def make_voice_handler(token, hub):
    class VoiceHandler(socketserver.BaseRequestHandler):
        def handle(self):
            sock = self.request
            who = "%s:%d" % self.client_address[:2]   # the port tells reconnects apart
            sock.settimeout(5)
            nonce = new_nonce()
            try:
                sock.sendall(f"VOLT1 {nonce}\n".encode())
                line = _read_line(sock)
            except OSError:
                return
            if not check_auth(token, nonce, line):
                log.warning("voice: bad auth from %s", who)
                return
            sock.sendall(b"OK\n")
            send_lock = threading.Lock()

            def send(data):
                with send_lock:
                    sock.sendall(data)

            hub.attach(self.client_address[0], send)
            log.info("voice: XIAO connected from %s", who)
            sock.settimeout(KEEPALIVE)
            reader, utt, quiet, last_ka = FrameReader(), None, 0, time.monotonic()
            seen_faces = None
            try:
                while True:
                    if time.monotonic() - last_ka >= KEEPALIVE:
                        send(encode_frame("K"))
                        last_ka = time.monotonic()
                    try:
                        data = sock.recv(8192)
                    except socket.timeout:
                        quiet += 1
                        if quiet >= 3:
                            log.info("voice: %s went quiet", who)
                            return
                        continue
                    if not data:
                        return
                    quiet = 0
                    for kind, payload in reader.feed(data):
                        if kind == "H":
                            log.info("voice: hello %s", parse_json(payload))
                        elif kind == "S":
                            info = parse_json(payload)
                            utt = Utterance(info.get("rate", RATE), info.get("wake", ""),
                                            info.get("listen") is True)
                            if not utt.listen:   # listen mode already shows "Go ahead"
                                hub.listening()
                        elif kind == "I":
                            hub.photo(payload)
                        elif kind == "F":
                            info = parse_json(payload)
                            if isinstance(info.get("faces"), int):
                                now_seen = (info["faces"], info.get("people"))
                                if now_seen != seen_faces:
                                    log.info("voice: faces %d (%.2f), people %s (%.2f) [%s ms]",
                                             info["faces"], info.get("score", 0), info.get("people"),
                                             info.get("pscore", 0), info.get("ms"))
                                    seen_faces = now_seen
                                hub._call(hub.on_faces, info)
                        elif kind == "A" and utt is not None:
                            utt.add(payload)
                        elif kind == "E" and utt is not None:
                            reason = parse_json(payload).get("reason", "?")
                            done, utt = utt, None
                            if reason == "nothing" and done.listen:
                                log.info("voice: listen mode, but nothing was said")
                                hub._call(hub.on_dictation, "")
                                continue
                            if reason == "nothing":
                                log.info("voice: woke but heard nothing")
                                hub.nothing()
                                continue
                            hub.heard(done)
            except (OSError, ProtocolError) as e:
                log.info("voice: link from %s closed: %s", who, e)
            finally:
                hub.detach(send)

    return VoiceHandler


def _read_line(sock, limit=200):
    buf = bytearray()
    while not buf.endswith(b"\n"):
        c = sock.recv(1)
        if not c or len(buf) > limit:
            break
        buf += c
    return bytes(buf).rstrip(b"\r\n")


def _preload(*transcribers):
    try:
        for t in transcribers:
            t._load()
    except Exception as e:   # faster-whisper missing: say so once, at startup
        log.warning("voice: Whisper unavailable (%s); prompts won't be transcribed", e)


class VoiceServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = False

    def server_bind(self):
        import os
        if os.name == "nt":   # same reason as desk_listener.ListenerServer
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def start(token, cfg):
    """Start the voice link from the "voice" section of desk_config.json. Returns the
    VoiceHub, or None if it is turned off or its port is taken."""
    if cfg is False:
        return None
    cfg = cfg if isinstance(cfg, dict) else {}
    port = cfg.get("port", VOICE_PORT)
    words = ["Volt"] + [w for w in cfg.get("words", []) if isinstance(w, str)]
    prompt = cfg.get("prompt") or f"Hey Volt. Words you may hear: {', '.join(words)}."
    hub = VoiceHub(Transcriber(cfg.get("whisper_model", "base"), prompt))
    # Dictation is longer, free speech where base garbles names ("rain view or" for
    # RainViewer); small got a 10 s test message word-perfect in ~1.8 s on the CPU.
    # No "Hey Volt" in its prompt: listen mode has no wake phrase.
    hub.dictation_transcriber = Transcriber(cfg.get("dictation_whisper_model", "small"),
                                            f"Words you may hear: {', '.join(words)}.")
    try:
        server = VoiceServer(("0.0.0.0", port), make_voice_handler(token, hub))
    except OSError as e:
        log.warning("voice: port %d busy (%s); voice link off", port, e)
        return None
    hub.port = port
    hub.rotate = cfg.get("camera_rotate", 90)   # 90: how the Volt case holds the XIAO
    # Load Whisper now, not on the first prompt (that one took ~10 s to answer otherwise).
    threading.Thread(target=_preload, args=(hub.transcriber, hub.dictation_transcriber),
                     name="whisper-load", daemon=True).start()
    threading.Thread(target=server.serve_forever, name="voice", daemon=True).start()
    log.info("voice link on TCP %d (whisper %s, dictation %s)", port, hub.transcriber.model_name,
             hub.dictation_transcriber.model_name)
    return hub
