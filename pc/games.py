"""Is a game running on this PC? Volt plays along when one is.

Two ways to tell:
  - Steam: for each app it starts, Steam sets HKCU\\Software\\Valve\\Steam\\Apps\\<id>\\Running
    to 1 (and back to 0 when it exits), with the game's name beside it. That catches any
    Steam game with no list to keep. Steam tools that aren't games (SteamVR, Wallpaper
    Engine, ...) are skipped by app id.
  - A list of process names for games Steam doesn't launch (a game with its own launcher,
    say), checked against `tasklist`: "pet.games.processes" in desk_config.json.

The answer is cached for POLL_SECONDS, so the display asking every few seconds costs at
most one registry scan and one tasklist every POLL_SECONDS.
"""

import csv
import io
import subprocess
import time

try:
    import winreg
except ImportError:          # not Windows: Steam detection just finds nothing
    winreg = None

POLL_SECONDS = 15
LAST_GAME_WINDOW = 900   # seconds: keep a finished game 15 minutes
MIN_GAME_SECONDS = 600   # a game under 10 minutes does not count
CREATE_NO_WINDOW = 0x08000000
STEAM_APPS = r"Software\Valve\Steam\Apps"

# Steam apps that run alongside games without being one.
NOT_GAMES = {
    250820,    # SteamVR
    431960,    # Wallpaper Engine
    1009850,   # OVR Advanced Settings
    1068820,   # OVR Toolkit
    908520,    # fpsVR
    382110,    # Virtual Desktop (Steam edition)
    1905180,   # OBS Studio
}

def steam_running(ignore=NOT_GAMES, reg=winreg):
    """Name of a Steam game marked running, "a Steam game" if it has no name, or None."""
    if reg is None:
        return None
    try:
        apps = reg.OpenKey(reg.HKEY_CURRENT_USER, STEAM_APPS)
    except OSError:
        return None
    with apps:
        i = 0
        while True:
            try:
                sub = reg.EnumKey(apps, i)
            except OSError:
                return None
            i += 1
            if not sub.isdigit() or int(sub) in ignore:
                continue
            try:
                with reg.OpenKey(apps, sub) as k:
                    running = reg.QueryValueEx(k, "Running")[0]
                    if running != 1:
                        continue
                    try:
                        name = reg.QueryValueEx(k, "Name")[0]
                    except OSError:
                        name = ""
            except OSError:
                continue
            return name.strip() if isinstance(name, str) and name.strip() else "a Steam game"


def process_names():
    """Lower-cased image names of running processes, or an empty set if tasklist fails."""
    try:
        out = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True, text=True,
                             timeout=10, creationflags=CREATE_NO_WINDOW).stdout
    except (OSError, subprocess.TimeoutExpired):
        return set()
    return {row[0].lower() for row in csv.reader(io.StringIO(out)) if row}


def match_process(names, games):
    """First label in `games` ({exe: label}) whose exe is among `names` (lower-cased)."""
    for exe, label in games.items():
        if exe.lower() in names:
            return label
    return None


class GameWatcher:
    def __init__(self, processes=None, steam=True, ignore=(), clock=time.time,
                 procs=process_names, steam_check=steam_running):
        self.processes = processes or {}
        self.steam = steam
        self.ignore = NOT_GAMES | {int(a) for a in ignore}
        self.clock, self.procs, self.steam_check = clock, procs, steam_check
        self.checked = None
        self.game = None
        self.started = None
        self.last_game = None

    def poll(self):
        """The running game's name, or None."""
        now = self.clock()
        if self.checked is not None and now - self.checked < POLL_SECONDS:
            return self.game
        self.checked = now
        game = self.steam_check(self.ignore) if self.steam else None
        if game is None and self.processes:
            game = match_process(self.procs(), self.processes)
        if game is not None and self.game is None:
            self.started = now
        elif game is None and self.game is not None:
            duration = now - (self.started or now)
            if duration >= MIN_GAME_SECONDS:
                self.last_game = {"name": self.game, "minutes": int(round(duration / 60)),
                                  "ended_at": now}
            self.started = None
        if self.last_game is not None and now - self.last_game["ended_at"] > LAST_GAME_WINDOW:
            self.last_game = None
        self.game = game
        return game

    def finished(self):
        """The last finished game {"name","minutes","ended_at"} within the last 15 minutes, or None. A game under 10 minutes never counts."""
        now = self.clock()
        if self.last_game is not None and now - self.last_game["ended_at"] > LAST_GAME_WINDOW:
            self.last_game = None
        return self.last_game
