"""Is LangChat working on something right now? Read from LangChat's events.jsonl.

LangChat's task queue appends one JSON line per task event to events.jsonl (see
LangChat/event_log.py), and its supervisor empties the file at each start. A task is
"working" from "started" (or "resumed", or any tool/text event) until "done", "error"
or "awaiting" (it asked the user something and is waiting). "submitted" alone means
queued, not working.

The file is read incrementally: only what was appended since the last look. If it
shrinks, LangChat restarted and emptied it, so reading starts over. A task with no
event for STALE_SECONDS is assumed to have died (LangChat killed mid-task).
"""

import json
import threading
import time
from datetime import datetime
from pathlib import Path

STALE_SECONDS = 30 * 60
WORKING = {"started", "resumed", "tool_start", "tool_args", "tool_error", "text"}
FINISHED = {"done", "error", "awaiting"}


def _epoch(ts, fallback):
    try:
        return datetime.fromisoformat(ts).timestamp()
    except (TypeError, ValueError):
        return fallback


class LangChatActivity:
    def __init__(self, path, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self.offset = 0
        self.partial = b""      # an unfinished last line, completed on a later read
        self.active = {}        # task id -> {"at": epoch, "tool": str | None}
        self.lock = threading.Lock()   # poll() runs on the Pet tab and the voice thread

    def _read_new(self):
        try:
            size = self.path.stat().st_size
        except OSError:
            self.offset, self.partial, self.active = 0, b"", {}
            return []
        if size < self.offset:              # emptied: LangChat restarted
            self.offset, self.partial, self.active = 0, b"", {}
        if size == self.offset:
            return []
        try:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                data = f.read(size - self.offset)
        except OSError:
            return []
        self.offset += len(data)
        data = self.partial + data
        lines = data.split(b"\n")
        self.partial = lines.pop()          # b"" when the data ended with a newline
        out = []
        for line in lines:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict):
                out.append(rec)
        return out

    def poll(self):
        """Catch up on the log. Returns None when idle, else a short note for the display."""
        with self.lock:
            now = self.clock()
            for rec in self._read_new():
                tid, ev = rec.get("id"), rec.get("event")
                if tid is None or not isinstance(ev, str):
                    continue
                at = _epoch(rec.get("ts"), now)
                if ev in FINISHED:
                    self.active.pop(tid, None)
                elif ev in WORKING:
                    task = self.active.setdefault(tid, {"at": at, "tool": None})
                    task["at"] = max(task["at"], at)
                    if ev == "tool_start":
                        task["tool"] = (rec.get("payload") or "").strip()[:24] or None
                    elif ev in ("started", "resumed"):
                        task["tool"] = None
            self.active = {t: v for t, v in self.active.items() if now - v["at"] < STALE_SECONDS}
            if not self.active:
                return None
            newest = max(self.active.values(), key=lambda v: v["at"])
            return f"LangChat is using {newest['tool']}" if newest["tool"] else "Working on a LangChat task"
