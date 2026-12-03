"""CPU, memory, disk and uptime for the display's PC > Monitor tab. Standard library only.

CPU use is the share of time the cores weren't idle between two GetSystemTimes samples, so
it needs a sampler running: SysMonitor takes one every SAMPLE_SECONDS in a background
thread and keeps the last HISTORY of them for the display's graph.
"""

import ctypes
import os
import shutil
import threading
import time
from collections import deque

SAMPLE_SECONDS = 2
HISTORY = 60                    # samples: two minutes of graph


def cpu_percent(prev, cur):
    """Busy share (0-100) between two (idle, kernel, user) tick samples. Kernel time
    includes idle time, as GetSystemTimes reports it. None if no time passed."""
    if prev is None or cur is None:
        return None
    idle = cur[0] - prev[0]
    total = (cur[1] - prev[1]) + (cur[2] - prev[2])
    if total <= 0:
        return None
    return max(0, min(100, round(100 * (total - idle) / total)))


def _win_system_times():
    if os.name != "nt":
        return None
    ft = [ctypes.c_ulonglong() for _ in range(3)]
    if not ctypes.windll.kernel32.GetSystemTimes(*(ctypes.byref(f) for f in ft)):
        return None
    return tuple(f.value for f in ft)


class _MemStatus(ctypes.Structure):
    _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]


def memory():
    """(used bytes, total bytes), or None off Windows / on failure."""
    if os.name != "nt":
        return None
    m = _MemStatus()
    m.dwLength = ctypes.sizeof(m)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
        return None
    return m.ullTotalPhys - m.ullAvailPhys, m.ullTotalPhys


def uptime_seconds():
    if os.name != "nt":
        return None
    f = ctypes.windll.kernel32.GetTickCount64
    f.restype = ctypes.c_ulonglong
    return int(f() // 1000)


def disk(path=None):
    """(used bytes, total bytes) of the system drive, or None."""
    try:
        u = shutil.disk_usage(path or os.environ.get("SystemDrive", "C:") + "\\")
    except OSError:
        return None
    return u.used, u.total


def _gb(b):
    return round(b / 2**30, 1)


def stats_view(cpu, history, mem, disk_, uptime, cores):
    """What /api/stats returns. Any reading may be None; it is then sent as null."""
    out = {"ok": True, "cpu": cpu, "cores": cores, "history": list(history),
           "uptime": uptime, "ram": None, "disk": None}
    for key, v in (("ram", mem), ("disk", disk_)):
        if v and v[1] > 0:
            out[key] = {"pct": round(100 * v[0] / v[1]), "used_gb": _gb(v[0]), "total_gb": _gb(v[1])}
    return out


class SysMonitor:
    def __init__(self, sample=_win_system_times, mem=memory, disk_=disk, up=uptime_seconds,
                 cores=None):
        self.sample, self.mem, self.disk, self.up = sample, mem, disk_, up
        self.cores = cores if cores is not None else os.cpu_count()
        self.prev = None
        self.cpu = None
        self.history = deque(maxlen=HISTORY)
        self.lock = threading.Lock()

    def step(self):
        cur = self.sample()
        pct = cpu_percent(self.prev, cur)
        with self.lock:
            self.prev = cur
            if pct is not None:
                self.cpu = pct
                self.history.append(pct)

    def run(self):
        while True:
            self.step()
            time.sleep(SAMPLE_SECONDS)

    def view(self):
        with self.lock:
            cpu, hist = self.cpu, list(self.history)
        return stats_view(cpu, hist, self.mem(), self.disk(), self.up(), self.cores)
