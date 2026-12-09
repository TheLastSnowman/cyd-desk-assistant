"""Are you at the desk? Decided here from the XIAO's face checks (voice.py, 'F' frames).

The XIAO checks a frame every couple of seconds with two detectors, faces and people
(a person whichever way they face), and reports only the counts and best scores; the
frame never leaves the board. Either one counts as a sighting. The detectors miss a lot,
so one sighting is enough to count you as here, and you only count as gone after
AWAY_AFTER seconds without one. The view's face_pct / person_pct show how often each
saw you lately, to tune them by, and view(since=t) adds the raw scores of every check
since t (as [face score, person score]), to pick min_score and min_person from: sit
at the desk for a few minutes, then leave for a few, and compare the two.

    present   seen in the last AWAY_AFTER seconds
    away      not seen for longer than that (left_at = when you were last seen)
    unknown   no checks lately: no XIAO, or it's offline

The pet (pet.py) uses the view: a greeting when you come back, a nap while you're away,
and a nudge after BREAK_AFTER seconds of sitting without a break.
"""

import threading
import time

AWAY_AFTER = 600       # seconds without a sighting before you count as gone
BREAK_AFTER = 3600     # seconds of sitting before Volt suggests a break
MIN_SCORE = 0.5        # a face scoring below this doesn't count
MIN_PERSON = 0.6       # nor a person below this
STALE = 30             # no check for this long: the XIAO is gone, state unknown
RATE_WINDOW = 600      # the seen-rate in the view covers this many seconds


def duration(seconds):
    """'a moment', '12 min', '1 h 5 min', '3 h'."""
    m = int(seconds // 60)
    if m < 1:
        return "a moment"
    if m < 60:
        return f"{m} min"
    h, m = divmod(m, 60)
    return f"{h} h {m} min" if m else f"{h} h"


def _hit(n, score, minimum):
    return (isinstance(n, int) and not isinstance(n, bool) and n > 0
            and isinstance(score, (int, float)) and score >= minimum)


class Presence:
    def __init__(self, cfg=None, clock=time.time):
        cfg = cfg if isinstance(cfg, dict) else {}
        self.away_after = cfg.get("away_after", AWAY_AFTER)
        self.break_after = cfg.get("break_after", BREAK_AFTER)
        self.min_score = cfg.get("min_score", MIN_SCORE)
        self.min_person = cfg.get("min_person", MIN_PERSON)
        self.clock = clock
        self.last_check = None
        self.last_seen = None
        self.present_since = None   # start of this stretch at the desk
        self.left_at = None         # when you were last seen before going away
        self.arrived_at = None      # the latest arrival...
        self.away_for = None        # ...and how long you'd been gone (None: first sighting)
        self.checks = []            # [(time, face seen, person seen, [face, person score])]
                                    # within RATE_WINDOW
        self._lock = threading.Lock()

    def _settle(self, now):
        """Count you as gone if you haven't been seen for away_after."""
        if self.present_since is not None and now - self.last_seen > self.away_after:
            self.left_at = self.last_seen
            self.present_since = None

    def check(self, info, now=None):
        """One presence check from the XIAO: the 'F' frame's dict."""
        info = info if isinstance(info, dict) else {}
        face = _hit(info.get("faces"), info.get("score"), self.min_score)
        person = _hit(info.get("people"), info.get("pscore"), self.min_person)
        num = lambda v: v if isinstance(v, (int, float)) and not isinstance(v, bool) else 0
        self.faces(face, person, now, [num(info.get("score")), num(info.get("pscore"))])

    def faces(self, face, person=False, now=None, scores=None):
        """One presence check, already judged: was a face seen, was a person seen."""
        now = self.clock() if now is None else now
        seen = face or person
        with self._lock:
            self._settle(now)
            self.last_check = now
            self.checks = [c for c in self.checks if now - c[0] <= RATE_WINDOW] + [(now, face, person, scores)]
            if not seen:
                return
            if self.present_since is None:     # an arrival
                self.present_since = self.arrived_at = now
                self.away_for = now - self.left_at if self.left_at is not None else None
            self.last_seen = now

    def view(self, now=None, since=None):
        now = self.clock() if now is None else now
        with self._lock:
            self._settle(now)
            recent = [c for c in self.checks if now - c[0] <= RATE_WINDOW]
            pct = lambda i: round(100 * sum(c[i] for c in recent) / len(recent)) if recent else None
            out = {"ok": True, "arrived_at": self.arrived_at, "away_for": self.away_for,
                   "break_after": self.break_after, "checks": len(recent),
                   "seen_pct": round(100 * sum(c[1] or c[2] for c in recent) / len(recent)) if recent else None,
                   "face_pct": pct(1), "person_pct": pct(2)}
            if since is not None:
                out["scores"] = [c[3] for c in recent if c[0] >= since and c[3] is not None]
            if self.last_check is None or now - self.last_check > STALE:
                out["state"] = "unknown"
            elif self.present_since is not None:
                out.update(state="present", sitting_s=round(now - self.present_since))
            else:
                out.update(state="away",
                           away_s=round(now - self.left_at) if self.left_at is not None else None)
            return out
