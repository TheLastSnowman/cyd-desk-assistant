"""Desk listener: serves the CYD desk assistant's Controls buttons and runs their commands.

The display only ever sends a button id. What each id runs is defined here, in
desk_config.json next to this file (copy desk_config.example.json), so nothing on the
network can make this PC run an arbitrary command.

    python desk_listener.py              run in the foreground
    pythonw desk_listener.py             run with no window (for the Startup folder)
    python desk_listener.py --check      print every button's state once and exit

API (every /api call needs the header  X-Token: <token from desk_config.json>):
    GET  /api/buttons         -> {"buttons": [{"id", "label", "state", "confirm"}]}
    POST /api/press/<id>      -> {"ok": bool, "message": str}
    GET  /api/usage           -> {"ok", "source", "age", "stale",
                                  "session": {"pct", "resets_in"} | null, "week": {...} | null,
                                  "note"?: str}   note: e.g. the sign-in expired; shown under the dials
                                 Claude usage limits; see "Claude usage" below
    GET  /api/pet             -> {"ok", "name", "mood", "note", "battery", "fun", "rest", "age_days",
                                  "streak", "best_streak"}
    POST /api/pet/<action>    -> the same plus "message"; action is charge | play | pet,
                                 and play may add ?score=N (sparks caught or glitches zapped
                                 in the mini-game), optionally &game=zap|sparks
    POST /api/pet/wear/<slot>/<item>  slot head | neck | paint | gear; item an unlocked id, or "none"
                                 /api/pet also carries xp, stage, stage_name, next_stage_xp,
                                 next_unlock, wear and the items list (see pet.ITEMS)
                                 Volt the desk pet; see pet.py. "pet": false in the config
                                 turns it off, {"name": ..., "night": [22, 7]} adjusts it
    GET  /api/stats           -> {"ok", "cpu", "cores", "history": [cpu %...], "uptime",
                                  "ram": {"pct", "used_gb", "total_gb"} | null, "disk": {...} | null,
                                  "gpu": {"pct", "vram_used_gb", "vram_total_gb"} | null}
                                 this PC's load, for the display's PC > Monitor tab (sysstats.py)
    GET  /api/radar?lat=&lon=&view=local|regional
                              -> {"ok", "view", "frames": [{"time"}]}   the last hour of radar
    GET  /api/radar/<time>.jpg?lat=&lon=&view=   -> image/jpeg, 320x178 (radar.py)
                                 for the display's Clock > Radar tab. Needs Pillow
    POST /api/busy?seconds=N&note=text   -> {"ok", "until"}  Volt works at his computer for N
                                 seconds (default 120, at most 3600; 0 stops), showing the note
                                 (default "Working on something"). For any script or tool that
                                 wants him to look busy while it runs; see "Busy" in the README
    POST /api/weather   {...}                      -> {"ok"}  the display's weather report
                                 (the object itself, no wrapper); talk.weather_line() turns
                                 the latest one into a system-prompt sentence (stale after an
                                 hour, then he says he doesn't know)
    POST /api/boot      {...}                      -> {"ok"}  the display's restart report
                                 (why it restarted, what it was doing; logged, and the last
                                 one kept in LAST_BOOT). No personal data.
    GET  /api/voice           -> {"ok", "port", "connected", "last": {"text", "at", "audio_s", "stt_s"} | null}
    GET  /api/voice/photo     -> a JPEG from the XIAO's camera, taken now (503 if none);
                                 ?view=face: what its face detector sees, for checking presence
    GET  /api/presence        -> {"ok", "state": present|away|unknown, "sitting_s" | "away_s",
                                  "arrived_at", "away_for", "seen_pct", "face_pct", "person_pct",
                                  "checks"}; ?since=<unix time> adds "scores": [[face, person], ...],
                                  the raw scores of each check since then (last 10 min at most)
                                 the XIAO's voice link (voice.py): it asks here for the TCP port,
                                 then streams "Hey Volt" prompts to it. "voice": false turns it off
    GET  /health              -> {"ok": true}   (no token; for a quick reachability test)

Discovery (so the display never needs this PC's IP address): the display broadcasts
    DESKQ1 <nonce>                          UDP to port 8766 (DISCOVERY_PORT)
and this listener answers the sender with
    DESKA1 <http port> <hmac>               hmac = HMAC-SHA256(token, "DESKA1|<nonce>|<port>"), hex
The display only trusts an answer whose hmac checks out, so another device on the
network can't pose as this PC to collect the token.

Button kinds
    toggle  "status" + "on" + "off"   state is on/off; a press runs whichever flips it
    action  "run"                     one-shot; state is "action"

Status checks (a toggle's "status"; first key present wins)
    {"service": "OVRService"}                 Windows service is RUNNING
    {"http": "http://127.0.0.1:7860"}         URL answers at all (any HTTP status)
    {"process": "langchat_console\\.py"}      a running process's command line matches the regex

Commands are argv lists. "{projects}" expands to the folder holding this project
(the parent of this repo) and "{here}" to this file's folder.

After a press the button reads "busy" until its status changes or "settle_seconds"
(default 20) passes, because most commands here only *start* something: the VR scripts
(the VR scripts in examples/, say) re-launch themselves elevated and return at once.
"""

import hmac
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECTS = HERE.parent.parent
CONFIG_PATH = HERE / "desk_config.json"
LOG_PATH = HERE / "desk_listener.log"
STATUS_CACHE_SECONDS = 2.0
CREATE_NO_WINDOW = 0x08000000

log = logging.getLogger("desk")


# ---- config -----------------------------------------------------------------

class ConfigError(Exception):
    pass


def expand(arg):
    return str(arg).replace("{projects}", str(PROJECTS)).replace("{here}", str(HERE))


def load_config(path=CONFIG_PATH):
    """Read and validate desk_config.json. Raises ConfigError with a readable message."""
    try:
        cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"{path} not found - copy desk_config.example.json to it and edit it")
    except json.JSONDecodeError as e:
        raise ConfigError(f"{path} is not valid JSON: {e}")
    if not isinstance(cfg, dict):
        raise ConfigError("config must be a JSON object")

    token = cfg.get("token")
    if not isinstance(token, str) or len(token) < 12 or token.startswith("change-me"):
        raise ConfigError('set "token" to a random string of 12+ characters (and the same in secrets.h)')
    port = cfg.get("port", 8765)
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise ConfigError('"port" must be a number from 1 to 65535')

    buttons = cfg.get("buttons")
    if not isinstance(buttons, list):
        raise ConfigError('"buttons" must be a list')
    seen = set()
    for i, b in enumerate(buttons):
        where = f"buttons[{i}]"
        if not isinstance(b, dict):
            raise ConfigError(f"{where} must be an object")
        bid = b.get("id")
        if not isinstance(bid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,23}", bid):
            raise ConfigError(f"{where}: id must be 1-23 letters, digits, _ or -")
        if bid in seen:
            raise ConfigError(f"{where}: duplicate id {bid!r}")
        seen.add(bid)
        if not isinstance(b.get("label"), str) or not b["label"]:
            raise ConfigError(f"{where}: needs a label")
        if "run" in b:
            _check_argv(b["run"], f"{where}.run")
        else:
            for key in ("on", "off"):
                _check_argv(b.get(key), f"{where}.{key}")
            status = b.get("status")
            if not isinstance(status, dict) or not any(k in status for k in ("service", "http", "process")):
                raise ConfigError(f'{where}: a toggle needs "status" with service, http or process')
    account = cfg.get("account_usage", True)
    if not isinstance(account, bool):
        raise ConfigError('"account_usage" must be true or false')
    pet = cfg.get("pet", {})
    if pet is not False:
        night = pet.get("night", [22, 7]) if isinstance(pet, dict) else None
        if (not isinstance(pet, dict) or not isinstance(pet.get("name", "Volt"), str)
                or not (isinstance(night, list) and len(night) == 2
                        and all(isinstance(h, int) and 0 <= h <= 23 for h in night))):
            raise ConfigError('"pet" must be false or {"name": "...", "night": [start hour, end hour]}')
        if not isinstance(pet.get("langchat_events", ""), str):
            raise ConfigError('"pet.langchat_events" must be the path to LangChat events.jsonl')
        quips_cfg = pet.get("quips", {})
        if quips_cfg is not False and not (
                isinstance(quips_cfg, dict)
                and isinstance(quips_cfg.get("enabled", False), bool)
                and isinstance(quips_cfg.get("min_interval_s", 600), (int, float))
                and not isinstance(quips_cfg.get("min_interval_s", 600), bool)
                and quips_cfg.get("min_interval_s", 600) >= 0):
            raise ConfigError('"pet.quips" must be false or {"enabled": true/false, "min_interval_s": seconds}')
        games = pet.get("games", {})
        if games is not False and not (
                isinstance(games, dict)
                and isinstance(games.get("steam", True), bool)
                and isinstance(games.get("processes", {}), dict)
                and all(isinstance(k, str) and isinstance(v, str) and k and v
                        for k, v in games.get("processes", {}).items())
                and isinstance(games.get("ignore_steam_apps", []), list)
                and all(isinstance(a, int) for a in games.get("ignore_steam_apps", []))):
            raise ConfigError('"pet.games" must be false or {"steam": true/false, '
                              '"processes": {"Game.exe": "Name"}, "ignore_steam_apps": [app ids]}')
    # Sections main() passes straight to their own modules, which take their defaults
    # from it: each may be false (turned off) or an object.
    sections = {}
    for key in ("voice", "radar", "presence"):
        v = cfg.get(key, {})
        if v is not False and not isinstance(v, dict):
            raise ConfigError(f'"{key}" must be false or an object')
        sections[key] = v
    return {"token": token, "port": port, "buttons": buttons, "account_usage": account, "pet": pet,
            **sections}


def _check_argv(argv, where):
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv):
        raise ConfigError(f"{where} must be a non-empty list of strings (program and arguments)")


# ---- weather report validation (POST /api/weather) ---------------------------

WEATHER_NUMBERS = ("temp", "hi", "lo", "rain_pct", "humidity", "wind")
WEATHER_STRINGS = ("conditions", "rain")


def weather_error(data):
    """None when *data* is a valid weather report for POST /api/weather, else why not.
    Numbers must be finite; unit is F or C, wind_unit mph or km/h; the strings are
    stripped to printable ASCII, at most 60 characters. Conditions is required and
    must not be empty (the sentence reads "and <conditions>"); rain may be missing."""
    import math
    if not isinstance(data, dict):
        return "need a weather object"
    for key in WEATHER_NUMBERS:
        v = data.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            return f"{key} must be a finite number"
    if data.get("unit") not in ("F", "C"):
        return "unit must be F or C"
    if data.get("wind_unit") not in ("mph", "km/h"):
        return "wind_unit must be mph or km/h"
    for key in WEATHER_STRINGS:
        s = data.get(key)
        if s is None:
            if key == "conditions":
                return "conditions is required"
            continue
        if not isinstance(s, str):
            return f"{key} must be a string"
        s = "".join(c for c in s if 32 <= ord(c) < 127).strip()
        if len(s) > 60:
            return f"{key} must be at most 60 characters"
        if key == "conditions" and not s:
            return "conditions must not be empty"
    return None


def clean_weather(data):
    """The report with its strings stripped to printable ASCII, for storing."""
    out = dict(data)
    for key in WEATHER_STRINGS:
        if isinstance(out.get(key), str):
            out[key] = "".join(c for c in out[key] if 32 <= ord(c) < 127).strip()
    return out


# ---- boot report validation (POST /api/boot) --------------------------------

BOOT_REASONS = ("power on", "software", "panic", "task watchdog", "interrupt watchdog",
                "other watchdog", "brownout", "deep sleep", "external", "unknown")
_BOOT_STAGE_RE = re.compile(r"[a-z0-9_ -]{1,23}")


def boot_error(data):
    """None when *data* is a valid boot report for POST /api/boot, else why not.
    reason is required and one of BOOT_REASONS; up_s/heap_min are non-negative ints
    (bools rejected); stage is 1-23 chars of [a-z0-9_ -], or "" when not known; fw at
    most 16 chars. Unknown extra keys are ignored."""
    if not isinstance(data, dict):
        return "need a boot object"
    reason = data.get("reason")
    if not isinstance(reason, str) or reason not in BOOT_REASONS:
        return "reason must be one of: " + ", ".join(BOOT_REASONS)
    for key in ("up_s", "heap_min"):
        if key in data:
            v = data[key]
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                return f"{key} must be a non-negative integer"
    if "stage" in data:
        stage = data["stage"]
        if not isinstance(stage, str) or (stage and not _BOOT_STAGE_RE.fullmatch(stage)):
            return 'stage must be "" or 1-23 chars of [a-z0-9_ -]'
    if "fw" in data:
        fw = data["fw"]
        if not isinstance(fw, str) or len(fw) > 16:
            return "fw must be a string of at most 16 characters"
    return None


def _fmt_uptime(s):
    """Seconds as a short uptime string: 42 -> '42s', 500 -> '8m', 18734 -> '5h12m'."""
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    return f"{s // 3600}h{s % 3600 // 60:02d}m"


def boot_line(data):
    """The log line for a valid boot report (already validated by boot_error)."""
    reason = data["reason"]
    stage = data.get("stage") or ""
    if reason in ("power on", "external", "software") and not stage:
        line = f"display started ({reason})"
        if data.get("fw"):
            line += f" [fw {data['fw']}]"
        return line
    head = f"display restarted: {reason}"
    if stage:
        head += f" during {stage}"
    if data.get("up_s") is not None:
        head += f" after {_fmt_uptime(data['up_s'])} up"
    if data.get("heap_min") is not None:
        head += f", lowest free heap {data['heap_min'] // 1024} KB"
    if data.get("fw"):
        head += f" [fw {data['fw']}]"
    return head


# ---- status checks ----------------------------------------------------------

def service_running(name):
    try:
        out = subprocess.run(["sc", "query", name], capture_output=True, text=True,
                             timeout=5, creationflags=CREATE_NO_WINDOW).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    if "FAILED 1060" in out:  # service not installed
        return False
    m = re.search(r"STATE\s*:\s*\d+\s+(\w+)", out)
    return None if not m else m.group(1) == "RUNNING"


def http_up(url):
    try:
        urllib.request.urlopen(url, timeout=1.5).close()
        return True
    except urllib.error.HTTPError:
        return True  # it answered
    except (urllib.error.URLError, OSError, ValueError):
        return False


def process_running(pattern):
    script = ("$p = Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match $env:DESK_PATTERN };"
              "if ($p) { 'yes' } else { 'no' }")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                             capture_output=True, text=True, timeout=10,
                             creationflags=CREATE_NO_WINDOW,
                             env={**os.environ, "DESK_PATTERN": pattern}).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return None
    return {"yes": True, "no": False}.get(out)


def check_status(status):
    """True / False, or None when it can't be determined."""
    if "service" in status:
        return service_running(status["service"])
    if "http" in status:
        return http_up(status["http"])
    if "process" in status:
        return process_running(status["process"])
    return None


def log_finished(proc, cmd):
    """Wait for a launched command and log its exit code and output (WARNING if it failed)."""
    raw, _ = proc.communicate()
    out = (raw or b"").decode("utf-8", "replace").strip()
    level = logging.INFO if proc.returncode == 0 else logging.WARNING
    log.log(level, "exit %s: %s%s", proc.returncode, cmd,
            "\n" + out if out else "")


# ---- button state -----------------------------------------------------------

class Desk:
    def __init__(self, cfg, checker=check_status, launcher=None, clock=time.monotonic):
        self.cfg = cfg
        self.checker = checker
        self.launcher = launcher or self._launch
        self.clock = clock
        self.lock = threading.Lock()
        self.pending = {}  # id -> {"until": t, "from": state before the press}
        self.cache = (0.0, {})
        self.refreshing = False   # a background status check is under way (buttons(wait=False))

    def _launch(self, argv):
        argv = [expand(a) for a in argv]
        cmd = subprocess.list2cmdline(argv)
        log.info("run: %s", cmd)
        proc = subprocess.Popen(argv, cwd=str(HERE), creationflags=CREATE_NO_WINDOW,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT)
        # The press is answered at once; this thread waits for the command and logs
        # how it ended, so a script that fails is visible in the log, not silent.
        threading.Thread(target=log_finished, args=(proc, cmd), daemon=True).start()

    def _toggles(self):
        return [b for b in self.cfg["buttons"] if "run" not in b]

    def _raw_states(self):
        now = self.clock()
        stamp, states = self.cache
        if now - stamp < STATUS_CACHE_SECONDS:
            return states
        toggles = self._toggles()
        results = {}

        def one(b):
            try:
                results[b["id"]] = self.checker(b["status"])
            except Exception:
                log.exception("status check failed for %s", b["id"])
                results[b["id"]] = None

        threads = [threading.Thread(target=one, args=(b,)) for b in toggles]
        for t in threads:
            t.start()
        for t in threads:
            t.join(15)
        states = {bid: {True: "on", False: "off"}.get(v, "unknown") for bid, v in results.items()}
        self.cache = (now, states)
        return states

    def _cached_states(self):
        """The last status reading, however old, with a fresh one started in the
        background if it's stale: for callers that can't wait the ~1.5 s checks take."""
        stamp, states = self.cache
        if self.clock() - stamp >= STATUS_CACHE_SECONDS:
            with self.lock:
                start, self.refreshing = not self.refreshing, True
            if start:
                def run():
                    try:
                        self._raw_states()
                    finally:
                        self.refreshing = False
                threading.Thread(target=run, daemon=True).start()
        return states

    def buttons(self, wait=True):
        """[{id, label, state, confirm}]. wait=False answers from the last reading at once
        (the pet uses that: the display's idle screen gives /api/pet only 1.5 s)."""
        raw = self._raw_states() if wait else self._cached_states()
        now = self.clock()
        out = []
        with self.lock:
            for b in self.cfg["buttons"]:
                bid = b["id"]
                if "run" in b:
                    state = "action"
                else:
                    state = raw.get(bid, "unknown")
                p = self.pending.get(bid)
                if p:
                    if now >= p["until"] or (state != p["from"] and state != "unknown"):
                        del self.pending[bid]
                    else:
                        state = "busy"
                out.append({"id": bid, "label": b["label"], "state": state,
                            "confirm": bool(b.get("confirm", False))})
        return out

    def press(self, bid):
        b = next((b for b in self.cfg["buttons"] if b["id"] == bid), None)
        if b is None:
            return 404, {"ok": False, "message": f"No button {bid!r}"}
        now = self.clock()
        with self.lock:
            p = self.pending.get(bid)
            if p and now < p["until"]:
                return 409, {"ok": False, "message": f"{b['label']} is still working"}
        if "run" in b:
            argv, before, verb = b["run"], "action", "Running"
        else:
            self.cache = (0.0, {})  # decide from a fresh reading
            before = self._raw_states().get(bid, "unknown")
            if before == "unknown":
                return 409, {"ok": False, "message": f"Can't tell if {b['label']} is on or off"}
            turning_on = before == "off"
            argv, verb = (b["on"], "Turning on") if turning_on else (b["off"], "Turning off")
        try:
            self.launcher(argv)
        except OSError as e:
            log.error("press %s failed: %s", bid, e)
            return 500, {"ok": False, "message": f"Couldn't start: {e.strerror or e}"[:60]}
        with self.lock:
            self.pending[bid] = {"until": now + float(b.get("settle_seconds", 20)), "from": before}
        self.cache = (0.0, {})
        return 200, {"ok": True, "message": f"{verb} {b['label']}"[:60]}


# ---- HTTP -------------------------------------------------------------------

PET_LOCK = threading.Lock()
LANGCHAT = None   # LangChatActivity watching LangChat's events.jsonl, if configured; set by main()
BUSY_DEFAULT_SECONDS = 120
BUSY_MAX_SECONDS = 3600
BUSY_NOTE = "Working on something"


class Busy:
    """Volt works while something has said it's busy (POST /api/busy), until it runs out."""

    def __init__(self, clock=time.time):
        self.clock = clock
        self.until = 0.0
        self.note = ""

    def set(self, query):
        """Apply a /api/busy query string. Returns (ok, message or seconds left)."""
        q = urllib.parse.parse_qs(query)
        try:
            seconds = int(q.get("seconds", [BUSY_DEFAULT_SECONDS])[0])
        except ValueError:
            return False, "seconds must be a whole number"
        if not 0 <= seconds <= BUSY_MAX_SECONDS:
            return False, f"seconds must be 0 to {BUSY_MAX_SECONDS}"
        note = "".join(c for c in q.get("note", [""])[0] if " " <= c <= "~").strip()[:40]
        self.note = note or BUSY_NOTE
        self.until = self.clock() + seconds
        return True, seconds

    def poll(self):
        return self.note if self.clock() < self.until else None


BUSY = Busy()
GAMES = None      # GameWatcher (games.py); set by main()
QUIPPER = None    # quips.Quipper; set by main() only when pet.quips.enabled
QUIP_ASK_TIMEOUT = 60        # seconds a quip model call may take


def usage_peak():
    """The higher of the two Claude usage dials, if either is fresh; else None."""
    try:
        u = read_usage()
    except Exception:
        log.exception("usage read for the pet failed")
        return None
    pcts = [d["pct"] for d in (u.get("session"), u.get("week")) if d and not d["stale"]]
    return max(pcts) if pcts else None


def make_quip_ask(talk_obj):
    """ask(messages) -> str for Quipper: one blocking model call through talk.py's
    backend choice. Runs on the Quipper worker thread, so server_up()/route() checks
    here never delay a request. Raises on failure; Quipper logs and backs off."""
    def ask(messages):
        up = talk.server_up(talk_obj.shared_url) if talk_obj.shared_url else False
        if talk_obj.shared_url and not up:
            raise RuntimeError("shared server configured but not up")
        where = talk.route(talk_obj.shared_url, up, talk_obj.langchat_busy())
        if where == "wait":
            raise RuntimeError("GPU busy; quip skipped")
        if where == "shared":
            for piece in talk.stream_openai(talk_obj.shared_url, talk_obj.shared_model, messages,
                                            timeout=QUIP_ASK_TIMEOUT):
                if isinstance(piece, str):
                    yield piece
        else:
            # No shared server configured: Ollama. (One that is down raised above, so a quip
            # never loads a second model unasked.)
            for piece in talk.stream_chat(talk_obj.ollama, talk_obj.model, messages,
                                          talk_obj.keep_alive, timeout=QUIP_ASK_TIMEOUT):
                if isinstance(piece, str):
                    yield piece
    def call(messages):
        return "".join(ask(messages))
    return call


def start_quips(pet_cfg, voice_cfg):
    """Build the Quipper when pet.quips is enabled; None otherwise. Call after the
    voice setup in main() so TALK exists and the quip model is the configured one."""
    global QUIPPER
    quips_cfg = pet_cfg.get("quips", {}) if isinstance(pet_cfg, dict) else {}
    if quips_cfg is False or not quips_cfg.get("enabled"):
        return None
    talk_obj = TALK
    if talk_obj is None:
        talk_obj = talk.Talk("quip-only", voice_cfg if isinstance(voice_cfg, dict) else {})
        talk_obj.langchat_busy = lambda: LANGCHAT is not None and LANGCHAT.poll() is not None
    QUIPPER = quips.Quipper(make_quip_ask(talk_obj),
                            min_interval=quips_cfg.get("min_interval_s", 600),
                            name=pet_cfg.get("name", "Volt"))
    return QUIPPER


def pet_view(desk, pet, action=None, score=None, wear=None, minigame=None):
    """What /api/pet returns, after an optional Charge/Play/Pet (Play may carry a game
    score, and minigame which one) or a change of clothes (wear = (slot, item))."""
    if pet is None:
        return {"ok": False, "message": "The pet is turned off in desk_config.json"}
    buttons = desk.buttons(wait=False)   # it only looks for on/off changes; never wait
    peak = usage_peak()
    with PET_LOCK:
        work = (LANGCHAT.poll() if LANGCHAT else None) or BUSY.poll()
        game = GAMES.poll() if GAMES else None
        seen = PRESENCE.view() if PRESENCE else None
        pet.watch(buttons)
        if wear:
            return pet.wear(*wear, usage_pct=peak, work=work, game=game, presence=seen)
        if action:
            return pet.act(action, peak, score, work, game, presence=seen, minigame=minigame)
        out = pet.view(peak, work=work, game=game, presence=seen)
        # "nervous" is the usage warning: a quip would hide its percentage.
        if QUIPPER is not None and out.get("mood") not in ("gaming", "sleepy", "nervous"):
            try:
                hour = time.localtime().tm_hour
                ctx = quips.context(out, hour=hour, game=game, last_game=GAMES.finished() if GAMES else None,
                                    presence=seen, usage_pct=peak)
                quip = QUIPPER.note(ctx, gpu_ok=(game is None and not is_night(hour, pet.night)))
                if quip:
                    out["note"] = quip
            except Exception:
                log.exception("quip failed")
        return out


def make_handler(desk, token, pet=None):
    class Handler(BaseHTTPRequestHandler):
        server_version = "DeskListener/1"

        def log_message(self, fmt, *args):
            log.debug("%s %s", self.address_string(), fmt % args)

        def _send(self, code, body):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _send_jpeg(self, data):
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _radar(self, path, query):
            where = radar.parse_query(urllib.parse.parse_qs(query))
            if where is None:
                return self._send(400, {"ok": False, "message": "bad lat/lon/view"})
            if RADAR is None:
                return self._send(200, {"ok": False, "message": "Radar is off on the PC"})
            if path == "/api/radar":
                return self._send(200, RADAR.index(*where))
            m = re.fullmatch(r"/api/radar/(\d{1,12})\.jpg", path)
            if not m:
                return self._send(404, {"ok": False, "message": "not found"})
            try:
                data = RADAR.image(int(m.group(1)), *where)
            except (OSError, ValueError) as e:
                log.warning("radar frame %s failed: %s", m.group(1), e)
                return self._send(502, {"ok": False, "message": "radar fetch failed"})
            if data is None:
                return self._send(404, {"ok": False, "message": "no such frame"})
            self._send_jpeg(data)

        def _weather(self):
            """POST /api/weather, body the weather object itself (no wrapper).
            Every field is validated; anything wrong is a 400 and the last good report
            stays in place. Reports arriving are logged, rejections with the reason."""
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            except ValueError:
                log.warning("weather: rejected: body must be JSON")
                return self._send(400, {"ok": False, "message": "body must be JSON"})
            data = body
            err = weather_error(data)
            if err:
                log.warning("weather: rejected: %s", err)
                return self._send(400, {"ok": False, "message": err})
            cleaned = clean_weather(data)
            log.info("weather: %s%s, %s (%s)", cleaned["temp"], cleaned["unit"],
                     cleaned["conditions"],
                     "rain: " + cleaned["rain"] if cleaned.get("rain") else "no rain line")
            global WEATHER
            WEATHER = (cleaned, time.time())
            return self._send(200, {"ok": True})

        def _boot(self):
            """POST /api/boot, body the boot report itself. Validated; anything wrong is a
            400 and LAST_BOOT stays in place. Reports are logged (WARNING for crashes),
            rejections with the reason."""
            raw_len = self.headers.get("Content-Length") or "0"
            if not raw_len.isascii() or not raw_len.isdigit() or int(raw_len) > 1024:
                log.warning("boot: rejected: bad Content-Length")
                return self._send(400, {"ok": False, "message": "bad Content-Length"})
            len_body = int(raw_len)
            try:
                data = json.loads(self.rfile.read(len_body) or b"{}")
            except ValueError:
                log.warning("boot: rejected: body must be JSON")
                return self._send(400, {"ok": False, "message": "body must be JSON"})
            err = boot_error(data)
            if err:
                log.warning("boot: rejected: %s", err)
                return self._send(400, {"ok": False, "message": err})
            level = logging.WARNING if data["reason"] in ("panic", "task watchdog", "interrupt watchdog",
                                                           "other watchdog", "brownout", "unknown") else logging.INFO
            log.log(level, "%s", boot_line(data))
            global LAST_BOOT
            LAST_BOOT = (data, time.time())
            return self._send(200, {"ok": True})

        def _authorized(self):
            given = self.headers.get("X-Token", "")
            if hmac.compare_digest(given.encode(), token.encode()):
                if TALK and not self.path.startswith("/api/voice"):   # that one is the XIAO
                    TALK.display_ip = self.client_address[0]
                return True
            log.warning("bad token from %s", self.address_string())
            self._send(401, {"ok": False, "message": "bad token"})
            return False

        def do_GET(self):
            if self.path == "/health":
                return self._send(200, {"ok": True})
            if self.path == "/api/buttons":
                if self._authorized():
                    self._send(200, {"buttons": desk.buttons()})
                return
            if self.path == "/api/usage":
                if self._authorized():
                    self._send(200, read_usage())
                return
            if self.path == "/api/pet":
                if self._authorized():
                    self._send(200, pet_view(desk, pet))
                return
            path, _, query = self.path.partition("?")
            if path == "/api/radar" or path.startswith("/api/radar/"):
                if self._authorized():
                    self._radar(path, query)
                return
            if self.path == "/api/voice":
                if self._authorized():
                    self._send(200, dict(VOICE.view(), port=VOICE.port) if VOICE
                               else {"ok": False, "message": "Voice is off on the PC"})
                return
            if path == "/api/presence":   # ?since=<unix time>: add the raw scores since then
                if self._authorized():
                    since = urllib.parse.parse_qs(query).get("since", [None])[0]
                    try:
                        since = float(since) if since is not None else None
                    except ValueError:
                        since = None
                    self._send(200, PRESENCE.view(since=since) if PRESENCE
                               else {"ok": False, "message": "No presence: needs the XIAO (voice on)"})
                return
            if path == "/api/voice/photo":   # a photo from the XIAO's camera, to check it
                if self._authorized():
                    view = "face" if query == "view=face" else None   # what the face detector sees
                    jpeg = VOICE.snapshot(view=view) if VOICE else None
                    if jpeg:
                        self._send_jpeg(jpeg)
                    else:
                        self._send(503, {"ok": False, "message": "No photo: is the XIAO connected, with its camera?"})
                return
            if self.path == "/api/stats":
                if self._authorized():
                    self._send(200, STATS.view() if STATS else {"ok": False, "message": "no stats"})
                return
            self._send(404, {"ok": False, "message": "not found"})

        def do_POST(self):
            m = re.fullmatch(r"/api/pet/wear/(head|neck|paint|gear)/([a-z]{1,16})", self.path)
            if m:
                if self._authorized():
                    try:
                        body = pet_view(desk, pet, wear=(m.group(1), m.group(2)))
                    except ValueError:
                        return self._send(404, {"ok": False, "message": "No such item"})
                    log.info("pet wear %s %s -> %s", m.group(1), m.group(2), body.get("message", ""))
                    self._send(200, body)
                return
            m = re.fullmatch(r"/api/pet/(charge|pet|play)(?:\?score=(\d{1,3})(?:&game=(zap|sparks))?)?",
                             self.path)
            if m and (m.group(2) is None or m.group(1) == "play"):
                if self._authorized():
                    score = int(m.group(2)) if m.group(2) is not None else None
                    body = pet_view(desk, pet, action=m.group(1), score=score,
                                    minigame=m.group(3))
                    log.info("pet %s -> %s", m.group(1), body.get("message", ""))
                    self._send(200, body)
                return
            path, _, query = self.path.partition("?")
            if path == "/api/weather":
                if self._authorized():
                    return self._weather()
                return
            if path == "/api/boot":
                if self._authorized():
                    return self._boot()
                return
            if path == "/api/busy":
                if self._authorized():
                    ok, info = BUSY.set(query)
                    self._send(200 if ok else 400, {"ok": True, "until": int(BUSY.until)} if ok
                               else {"ok": False, "message": info})
                return
            m = re.fullmatch(r"/api/press/([A-Za-z0-9_-]{1,23})", self.path)
            if not m:
                return self._send(404, {"ok": False, "message": "not found"})
            if self._authorized():
                code, body = desk.press(m.group(1))
                log.info("press %s -> %s %s", m.group(1), code, body["message"])
                self._send(code, body)

    return Handler


# ---- Claude usage -----------------------------------------------------------
# Sources, freshest wins per dial:
#   0. Live from the Claude account (claude_oauth.py): the numbers /usage shows,
#      polled every minute with Claude Code's sign-in token. Turn off with
#      "account_usage": false in desk_config.json. The rest need no credentials:
#   1. Claude Code's status-line payload. ~/.claude/statusline-command.sh saves the
#      JSON Claude Code pipes to it; rate_limits.five_hour / seven_day carry
#      used_percentage and resets_at. Live while Claude Code (the CLI) is running.
#   2. Claude Desktop's Local Storage (LevelDB): a five-hour record
#      {"utilization": fraction, "resetsAt": s, "observedAt": s}, rewritten as the
#      app is used and deleted when there is no current window.
#   3. Claude Desktop's plan-usage-history.json: occasional samples of both
#      percentages (fh, sd), no reset times.
# Each dial (session = five-hour, week = seven-day) takes the freshest source that
# has it, and is marked stale after USAGE_STALE_SECONDS.

import datetime
import glob

import leveldb_lite
from langchat_activity import LangChatActivity
from games import GameWatcher
from pet import Pet
from sysstats import SysMonitor
import radar
import voice
import presence
import talk
import quips
from pet import is_night

STATS = None      # SysMonitor, started by main()
RADAR = None      # radar.Radar unless "radar": false in the config
VOICE = None      # voice.VoiceHub unless "voice": false (or its port is taken)
TALK = None       # talk.Talk: answers voice prompts and shows them on the display
PRESENCE = None   # presence.Presence: are you at the desk? (the XIAO's camera)
WEATHER = None    # (data, received_at) from POST /api/weather; talk.weather_line() reads it
LAST_BOOT = None  # (data, received_at) from POST /api/boot; the display's restart report

USAGE_STALE_SECONDS = 1800
STATUSLINE_PAYLOAD = Path.home() / ".claude" / "statusline-payload.json"
DESKTOP_USAGE_KEY = b"ochre_heron_tide"   # stable part of the obfuscated Local Storage key
EPOCH_MIN, EPOCH_MAX = 1_577_836_800, 4_102_444_800   # 2020..2100: rejects junk timestamps


def desktop_dirs():
    """Claude Desktop data folders: the Store build's Claude-Data, its packaged
    Roaming copy, and the classic Claude folder under APPDATA."""
    local = os.environ.get("LOCALAPPDATA", "")
    roaming = os.environ.get("APPDATA", "")
    return (glob.glob(os.path.join(local, "Claude-Data", "*"))
            + glob.glob(os.path.join(local, "Packages", "Claude_*", "LocalCache", "Roaming", "Claude"))
            + [os.path.join(roaming, "Claude")])


def _num(v):
    return None if isinstance(v, bool) or not isinstance(v, (int, float)) else float(v)


def _pct(v):
    if isinstance(v, bool):
        return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if 0 <= v <= 1000 else None  # may pass 100 when over a limit


def _epoch(v):
    """resets_at as epoch seconds: accepts seconds, milliseconds or an ISO-8601 string."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v) / 1000 if v > 1e11 else float(v)
    if isinstance(v, str):
        try:
            d = datetime.datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
        if d.tzinfo is None:
            d = d.replace(tzinfo=datetime.timezone.utc)
        return d.timestamp()
    return None


def _reading(source, at, pct, resets_at=None):
    return {"source": source, "at": at, "pct": pct, "resets_at": resets_at}


def readings_from_statusline(payload, mtime):
    """{'session': reading|None, 'week': reading|None} from a status-line payload."""
    limits = payload.get("rate_limits") if isinstance(payload, dict) else None
    out = {}
    for name, key in (("session", "five_hour"), ("week", "seven_day")):
        w = limits.get(key) if isinstance(limits, dict) else None
        pct = _pct(w.get("used_percentage")) if isinstance(w, dict) else None
        out[name] = None if pct is None else _reading("Claude Code", mtime, pct, _epoch(w.get("resets_at")))
    return out


def readings_from_history(history):
    """Both windows from plan-usage-history.json's newest valid sample."""
    samples = history.get("samples") if isinstance(history, dict) else None
    best = None
    for s in samples if isinstance(samples, list) else []:
        if isinstance(s, dict) and _num(s.get("t")) is not None and isinstance(s.get("u"), dict):
            if best is None or s["t"] > best["t"]:
                best = s
    if best is None:
        return {"session": None, "week": None}
    at = best["t"] / 1000
    fh, sd = _pct(best["u"].get("fh")), _pct(best["u"].get("sd"))
    return {"session": None if fh is None else _reading("Claude Desktop", at, fh),
            "week": None if sd is None else _reading("Claude Desktop", at, sd)}


def reading_from_local_storage(values):
    """The five-hour reading from Local Storage values ({key: raw bytes}), or None.
    Chromium frames each value as one prefix byte (0 = UTF-16-LE, else 8-bit) then text."""
    best = None
    for raw in values.values():
        if not raw:
            continue
        try:
            rec = json.loads(raw[1:].decode("utf-16-le" if raw[0] == 0 else "utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        if not isinstance(rec, dict):
            continue
        at, util = _num(rec.get("observedAt")), _num(rec.get("utilization"))
        if at is None or util is None or not EPOCH_MIN <= at <= EPOCH_MAX or not 0 <= util <= 10:
            continue
        if best is None or at > best["at"]:
            best = _reading("Claude Desktop", at, util * 100, _epoch(rec.get("resetsAt")))
    return best


def _read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8")), os.path.getmtime(path)
    except (OSError, ValueError):
        return None, None


class AccountPoller:
    """Polls the live usage endpoint (claude_oauth) in the background, so /api/usage
    never waits on the network. Holds the last good reply and the last error."""

    def __init__(self, every=60, fetch=None):
        import claude_oauth
        self.every = every
        self.fetch = fetch or claude_oauth.fetch_usage
        self.errors = (claude_oauth.UsageError,)
        self.lock = threading.Lock()
        self.result = None   # (fetched_at, parsed usage)
        self.error = None
        self.signin = False  # the last error needs a fresh sign-in (claude, then /login)
        self.signin_errors = (claude_oauth.SignInError,)
        self.signin_msg = claude_oauth.SIGN_IN_MSG

    def poll_once(self, now=None):
        now = time.time() if now is None else now
        try:
            usage = self.fetch()
        except self.errors as e:
            with self.lock:
                if str(e) != self.error:
                    log.warning("account usage: %s", e)
                self.error = str(e)
                self.signin = isinstance(e, self.signin_errors)
            return
        with self.lock:
            if self.error:
                log.info("account usage working again")
            self.result, self.error, self.signin = (now, usage), None, False

    def note(self):
        """What the Usage tab should say under the dials, or None."""
        with self.lock:
            return self.signin_msg if self.signin else None

    def run(self):
        while True:
            self.poll_once()
            time.sleep(self.every)

    def readings(self):
        with self.lock:
            if not self.result:
                return {}
            at, usage = self.result
        return {k: _reading("Claude account", at, w["pct"], _epoch(w["resets_at"]))
                for k, w in usage.items() if w}


def gather_readings(payload_path=None, dirs=None, account=None):
    found = {"session": [], "week": []}

    def add(r):
        for k in found:
            if r.get(k):
                found[k].append(r[k])

    if account is not None:
        add(account.readings())
    payload, mtime = _read_json(payload_path or STATUSLINE_PAYLOAD)
    if payload is not None:
        add(readings_from_statusline(payload, mtime))
    for d in desktop_dirs() if dirs is None else dirs:
        hist, _ = _read_json(os.path.join(d, "plan-usage-history.json"))
        if hist is not None:
            add(readings_from_history(hist))
        values = leveldb_lite.newest_values(os.path.join(d, "Local Storage", "leveldb"),
                                            lambda k: DESKTOP_USAGE_KEY in k)
        r = reading_from_local_storage(values)
        if r:
            found["session"].append(r)
    return found


ACCOUNT = None   # the AccountPoller started by main(); None in tests and --check


def wire_dictation(t, typing=None, games=lambda: GAMES, start_timer=True):
    """Give Volt's dictate tool its hands: typing into the focused window (typing_win),
    the checks that refuse it (a game running, an admin window), and a once-a-second
    timer that ends a listen mode nobody used. main() adds t.listen (the XIAO's listen
    frame) once the voice link is up."""
    if typing is None:
        import typing_win as typing
    t.typer = typing.type_text
    t.window = typing.foreground
    t.elevated = typing.is_elevated
    t.game = lambda: games().poll() if games() else None
    if start_timer:
        def tick():
            while True:
                time.sleep(1)
                try:
                    t.dictate_timed_out()
                except Exception:
                    log.exception("dictation timer failed")
        threading.Thread(target=tick, name="dictation-timer", daemon=True).start()


def read_usage(now=None, payload_path=None, dirs=None, account=None):
    """What /api/usage returns. Reset times go out as seconds from now."""
    now = time.time() if now is None else now
    account = account if account is not None else ACCOUNT
    found = gather_readings(payload_path, dirs, account)
    note = account.note() if account is not None else None

    def dial(readings):
        if not readings:
            return None
        r = max(readings, key=lambda r: r["at"])   # ties: the first listed (status line) wins
        pct, resets_in = r["pct"], None
        if r["resets_at"] is not None:
            resets_in = int(r["resets_at"] - now)
            if resets_in <= 0:             # that window has ended; a new one starts empty
                pct, resets_in = 0, None
        age = max(0, int(now - r["at"]))
        return {"pct": round(pct), "resets_in": resets_in, "age": age,
                "stale": age > USAGE_STALE_SECONDS, "source": r["source"]}

    session, week = dial(found["session"]), dial(found["week"])
    if session is None and week is None:
        return {"ok": False, "message": note or "No Claude usage found yet"}
    out = {"ok": True, "session": session, "week": week}
    if note:
        out["note"] = note   # e.g. the sign-in expired: the dials are going stale
    return out


# ---- discovery --------------------------------------------------------------

DISCOVERY_PORT = 8766
_QUERY = re.compile(rb"DESKQ1 ([0-9a-f]{16,64})")


def discovery_reply(token, http_port, packet):
    """Answer to a discovery packet, or None if it isn't a well-formed query."""
    m = _QUERY.fullmatch(packet.strip())
    if not m:
        return None
    nonce = m.group(1).decode()
    mac = hmac.new(token.encode(), f"DESKA1|{nonce}|{http_port}".encode(), "sha256").hexdigest()
    return f"DESKA1 {http_port} {mac}".encode()


def serve_discovery(token, http_port, port=DISCOVERY_PORT, ready=None):
    import socket
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", port))
    if ready:
        ready(sock)
    while True:
        try:
            packet, addr = sock.recvfrom(256)
        except OSError:
            return  # socket closed
        reply = discovery_reply(token, http_port, packet)
        if reply:
            log.info("discovery from %s", addr[0])
            sock.sendto(reply, addr)


class ListenerServer(ThreadingHTTPServer):
    """Takes the port exclusively, so a second copy fails to start.

    Python sets SO_REUSEADDR, which on Windows lets another process bind the same
    port and take some of its requests. The watchdog task starts the listener
    every few minutes and relies on the bind failing when one is already running.
    """
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt":
            import socket
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


_FAULT_FILE = None  # faulthandler needs the file kept open


def install_crash_logging():
    """Send uncaught exceptions and hard crashes to the log.

    pythonw has no console, so without this a crash leaves no trace at all.
    """
    import faulthandler
    global _FAULT_FILE

    def on_main(exc_type, exc, tb):
        if not issubclass(exc_type, KeyboardInterrupt):
            log.critical("uncaught exception, listener stopping", exc_info=(exc_type, exc, tb))

    def on_thread(args):
        if args.exc_type is not SystemExit:
            name = args.thread.name if args.thread else "?"
            log.critical("uncaught exception in thread %s", name,
                         exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    sys.excepthook = on_main
    threading.excepthook = on_thread
    _FAULT_FILE = open(LOG_PATH, "a", encoding="utf-8")
    faulthandler.enable(_FAULT_FILE)


def main(argv):
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(LOG_PATH, encoding="utf-8")]
        + ([logging.StreamHandler()] if sys.stderr else []))
    install_crash_logging()
    try:
        cfg = load_config()
    except ConfigError as e:
        log.error("config: %s", e)
        return 2
    desk = Desk(cfg)
    if "--check" in argv:
        for b in desk.buttons():
            print(f"{b['id']:<16} {b['state']:<8} {b['label']}")
        g = cfg["pet"].get("games", {}) if cfg["pet"] else False
        print("game running:", (GameWatcher(processes=g.get("processes", {})).poll() if g else None) or "none")
        mon = SysMonitor()
        mon.step(); time.sleep(1); mon.step()
        print("stats:", json.dumps(mon.view()))
        return 0
    pet_cfg = cfg.get("pet", {})
    pet = None
    if pet_cfg is not False:
        pet = Pet(HERE / "pet_state.json", name=pet_cfg.get("name", "Volt"),
                  night=pet_cfg.get("night", (22, 7)))
        global LANGCHAT
        if pet_cfg.get("langchat_events"):    # opt-in; see examples/README.md
            LANGCHAT = LangChatActivity(expand(pet_cfg["langchat_events"]))
        games = pet_cfg.get("games", {})
        if games is not False:
            global GAMES
            GAMES = GameWatcher(processes=games.get("processes", {}),
                                steam=games.get("steam", True), ignore=games.get("ignore_steam_apps", []))
    global STATS, RADAR, VOICE
    STATS = SysMonitor()
    if cfg["radar"] is not False:
        RADAR = radar.Radar(HERE / "radar_cache")
    try:
        server = ListenerServer(("0.0.0.0", cfg["port"]), make_handler(desk, cfg["token"], pet))
    except OSError as e:
        # Normal when the watchdog task fires while a listener is already up.
        log.debug("port %d busy (%s); another listener is running", cfg["port"], e)
        return 0
    threading.Thread(target=STATS.run, daemon=True).start()
    VOICE = voice.start(cfg["token"], cfg["voice"])
    if VOICE:
        global TALK
        TALK = talk.Talk(cfg["token"], cfg["voice"], look=VOICE.snapshot)
        TALK.camera = lambda: VOICE.connected is not None
        TALK.langchat_busy = lambda: LANGCHAT is not None and LANGCHAT.poll() is not None
        TALK.weather = lambda: WEATHER
        wire_dictation(TALK)
        TALK.listen = VOICE.listen            # listen mode: the XIAO records the message
        VOICE.on_dictation = TALK.dictated
        VOICE.on_listen, VOICE.on_idle = TALK.listening, TALK.nothing
        VOICE.on_prompt, VOICE.on_error = TALK.prompt, TALK.failed
        if cfg["presence"] is not False:
            global PRESENCE
            PRESENCE = presence.Presence(cfg["presence"])
            VOICE.on_faces = PRESENCE.check
    start_quips(pet_cfg, cfg["voice"])
    threading.Thread(target=serve_discovery, args=(cfg["token"], cfg["port"]), daemon=True).start()
    if cfg.get("account_usage", True):
        global ACCOUNT
        ACCOUNT = AccountPoller(every=60)
        threading.Thread(target=ACCOUNT.run, daemon=True).start()
    log.info("listening on port %d (discovery on UDP %d) with %d buttons",
             cfg["port"], DISCOVERY_PORT, len(cfg["buttons"]))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
