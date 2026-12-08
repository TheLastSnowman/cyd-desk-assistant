"""CPU, GPU, memory, disk and uptime for the display's PC > Monitor tab. Standard library only.

CPU use is the share of time the cores weren't idle between two GetSystemTimes samples, so
it needs a sampler running: SysMonitor takes one every SAMPLE_SECONDS in a background
thread and keeps the last HISTORY of them for the display's graph.

GPU use comes from Windows' "GPU Engine" performance counters (any vendor, Windows 10
1709 or later), read the way Task Manager does: per adapter, add up the engines of each
type (3D, compute, copy, video...) and report the busiest type. The adapter shown is the
one with the most dedicated memory in use, which on a desktop is the graphics card rather
than an integrated or virtual display adapter.
"""

import ctypes
import os
import re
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


GPU_ENGINE = r"\GPU Engine(*)\Utilization Percentage"
GPU_MEMORY = r"\GPU Adapter Memory(*)\Dedicated Usage"
_LUID = re.compile(r"luid_(0x[0-9a-fA-F]+_0x[0-9a-fA-F]+)")
_ENGTYPE = re.compile(r"engtype_(.+)$")


def gpu_busy(engines, memory):
    """(busy %, dedicated bytes in use) for the adapter with the most dedicated memory in
    use, from {counter instance: value} maps of the two counters above. Engines of one type
    on one adapter add up; the adapter's load is its busiest type, capped at 100. Without
    memory readings the busiest adapter is taken. (None, None) when there are no engines."""
    load = {}                                       # luid -> {engine type: summed %}
    for name, v in (engines or {}).items():
        m, t = _LUID.search(name or ""), _ENGTYPE.search(name or "")
        if not m or not t or not isinstance(v, (int, float)):
            continue
        types = load.setdefault(m.group(1).lower(), {})
        types[t.group(1).lower()] = types.get(t.group(1).lower(), 0) + max(0.0, v)
    used = {}
    for name, v in (memory or {}).items():
        m = _LUID.search(name or "")
        if m and isinstance(v, (int, float)):
            used[m.group(1).lower()] = used.get(m.group(1).lower(), 0) + max(0, v)
    pct = {luid: min(100, round(max(types.values()))) for luid, types in load.items() if types}
    if not pct:
        return None, None
    if any(used.get(luid, 0) > 0 for luid in pct):
        luid = max(pct, key=lambda k: used.get(k, 0))
    else:
        luid = max(pct, key=pct.get)
    return pct[luid], used.get(luid)


class _PdhValue(ctypes.Structure):
    _fields_ = [("CStatus", ctypes.c_ulong), ("doubleValue", ctypes.c_double)]


class _PdhItem(ctypes.Structure):
    _fields_ = [("szName", ctypes.c_wchar_p), ("FmtValue", _PdhValue)]


class GpuCounters:
    """Reads the two GPU counters through PDH. Utilisation is a rate, so the first
    read() after opening (and each engine's first after it appears) has nothing yet."""
    PDH_FMT_DOUBLE, PDH_FMT_NOCAP100, PDH_MORE_DATA = 0x200, 0x8000, 0x800007D2

    def __init__(self):
        self.pdh = ctypes.windll.pdh
        self.query = ctypes.c_void_p()
        if self.pdh.PdhOpenQueryW(None, None, ctypes.byref(self.query)):
            raise OSError("PdhOpenQuery failed")
        self.counters = []
        for path in (GPU_ENGINE, GPU_MEMORY):
            h = ctypes.c_void_p()
            if self.pdh.PdhAddEnglishCounterW(self.query, path, None, ctypes.byref(h)):
                raise OSError("no GPU performance counters")
            self.counters.append(h)

    def _values(self, counter):
        size, count = ctypes.c_ulong(0), ctypes.c_ulong(0)
        fmt = self.PDH_FMT_DOUBLE | self.PDH_FMT_NOCAP100
        rc = self.pdh.PdhGetFormattedCounterArrayW(counter, fmt, ctypes.byref(size),
                                                   ctypes.byref(count), None)
        if rc & 0xFFFFFFFF != self.PDH_MORE_DATA or not size.value:
            return {}
        buf = (ctypes.c_byte * size.value)()
        if self.pdh.PdhGetFormattedCounterArrayW(counter, fmt, ctypes.byref(size),
                                                 ctypes.byref(count), buf):
            return {}
        items = ctypes.cast(buf, ctypes.POINTER(_PdhItem))
        return {items[i].szName: items[i].FmtValue.doubleValue
                for i in range(count.value) if items[i].FmtValue.CStatus in (0, 1)}

    def read(self):
        """{engine instance: %}, {adapter instance: bytes}."""
        if self.pdh.PdhCollectQueryData(self.query):
            return {}, {}
        return self._values(self.counters[0]), self._values(self.counters[1])


def vram_total():
    """Bytes of the largest graphics card's memory, from the display adapters' registry
    keys; None if none reports it. (PDH gives what's in use, not the size.)"""
    if os.name != "nt":
        return None
    import winreg
    base = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
    best = None
    try:
        root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base)
    except OSError:
        return None
    with root:
        for i in range(64):
            try:
                sub = winreg.EnumKey(root, i)
            except OSError:
                break
            try:
                with winreg.OpenKey(root, sub) as k:
                    v, kind = winreg.QueryValueEx(k, "HardwareInformation.qwMemorySize")
            except OSError:
                continue
            if isinstance(v, bytes):
                v = int.from_bytes(v[:8], "little")
            if isinstance(v, int) and v > 0:
                best = max(best or 0, v)
    return best


def _gb(b):
    return round(b / 2**30, 1)


def stats_view(cpu, history, mem, disk_, uptime, cores, gpu=None):
    """What /api/stats returns. Any reading may be None; it is then sent as null.
    gpu is (busy %, VRAM bytes in use or None, VRAM bytes total or None)."""
    out = {"ok": True, "cpu": cpu, "cores": cores, "history": list(history),
           "uptime": uptime, "ram": None, "disk": None, "gpu": None}
    for key, v in (("ram", mem), ("disk", disk_)):
        if v and v[1] > 0:
            out[key] = {"pct": round(100 * v[0] / v[1]), "used_gb": _gb(v[0]), "total_gb": _gb(v[1])}
    if gpu and gpu[0] is not None:
        used, total = gpu[1], gpu[2]
        out["gpu"] = {"pct": gpu[0],
                      "vram_used_gb": _gb(used) if used is not None else None,
                      "vram_total_gb": _gb(total) if total else None}
    return out


class SysMonitor:
    def __init__(self, sample=_win_system_times, mem=memory, disk_=disk, up=uptime_seconds,
                 cores=None, gpu=None, vram=vram_total):
        """gpu: a callable returning ({engine: %}, {adapter: bytes}); by default PDH's
        counters, opened on the first step(). Pass gpu=False to leave the GPU out."""
        self.sample, self.mem, self.disk, self.up = sample, mem, disk_, up
        self.gpu_read, self.vram = gpu, vram
        self.gpu = None                 # (pct, used bytes) from the last step
        self.vram_bytes = None
        self.gpu_opened = False
        self.cores = cores if cores is not None else os.cpu_count()
        self.prev = None
        self.cpu = None
        self.history = deque(maxlen=HISTORY)
        self.lock = threading.Lock()

    def _open_gpu(self):
        if self.gpu_opened:
            return
        self.gpu_opened = True
        if self.gpu_read is None:
            try:
                self.gpu_read = GpuCounters().read if os.name == "nt" else False
            except (OSError, AttributeError):
                self.gpu_read = False           # no counters here: never try again
        if self.gpu_read:
            try:
                self.vram_bytes = self.vram() if self.vram else None
            except OSError:
                self.vram_bytes = None

    def step(self):
        cur = self.sample()
        pct = cpu_percent(self.prev, cur)
        self._open_gpu()
        gpu = None
        if self.gpu_read:
            try:
                busy, used = gpu_busy(*self.gpu_read())
                gpu = (busy, used) if busy is not None else None
            except OSError:
                gpu = None
        with self.lock:
            self.prev = cur
            self.gpu = gpu
            if pct is not None:
                self.cpu = pct
                self.history.append(pct)

    def run(self):
        while True:
            self.step()
            time.sleep(SAMPLE_SECONDS)

    def view(self):
        with self.lock:
            cpu, hist, gpu = self.cpu, list(self.history), self.gpu
        if gpu:
            gpu = (gpu[0], gpu[1], self.vram_bytes)
        return stats_view(cpu, hist, self.mem(), self.disk(), self.up(), self.cores, gpu)
