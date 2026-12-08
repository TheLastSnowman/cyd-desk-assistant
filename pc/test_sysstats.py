"""Tests for sysstats.py. Run with  python test_sysstats.py"""

import os
import time

import sysstats as S


def test_cpu_percent():
    # kernel includes idle: 100 ticks total, 25 idle -> 75% busy
    assert S.cpu_percent((0, 0, 0), (25, 60, 40)) == 75
    assert S.cpu_percent((10, 10, 10), (10, 10, 10)) is None      # no time passed
    assert S.cpu_percent(None, (1, 2, 3)) is None
    assert S.cpu_percent((0, 0, 0), None) is None
    assert S.cpu_percent((0, 0, 0), (100, 100, 0)) == 0
    assert S.cpu_percent((0, 0, 0), (0, 50, 50)) == 100


def test_stats_view_handles_missing_readings():
    v = S.stats_view(None, [], None, (0, 0), None, 8)
    assert v == {"ok": True, "cpu": None, "cores": 8, "history": [], "uptime": None,
                 "ram": None, "disk": None, "gpu": None}
    v = S.stats_view(12, [3, 12], (8 * 2**30, 32 * 2**30), (2**39, 2**40), 3600, 16)
    assert v["ram"] == {"pct": 25, "used_gb": 8.0, "total_gb": 32.0}
    assert v["disk"]["pct"] == 50 and v["history"] == [3, 12]


def test_monitor_keeps_a_bounded_history():
    t = {"i": 0}

    def sample():
        t["i"] += 1
        return (t["i"] * 50, t["i"] * 100, 0)        # 50% busy every step
    m = S.SysMonitor(sample=sample, mem=lambda: None, disk_=lambda: None, up=lambda: 5, cores=4,
                     gpu=False)
    m.step()
    assert m.view()["cpu"] is None                  # one sample isn't a rate yet
    for _ in range(S.HISTORY + 5):
        m.step()
    v = m.view()
    assert v["cpu"] == 50 and len(v["history"]) == S.HISTORY and v["uptime"] == 5


DGPU = "luid_0x00000000_0x00013140_phys_0"
IGPU = "luid_0x00000000_0x00014f50_phys_0"


def eng(pid, luid, n, kind):
    return f"pid_{pid}_{luid}_eng_{n}_engtype_{kind}"


def test_gpu_busy_sums_an_engine_type_and_takes_the_busiest():
    engines = {eng(1, DGPU, 0, "3D"): 30.0, eng(2, DGPU, 0, "3D"): 25.0,     # 3D: 55
               eng(1, DGPU, 1, "Compute 0"): 40.0,
               eng(1, DGPU, 2, "Copy"): 5.0}
    assert S.gpu_busy(engines, {DGPU: 4 * 2**30}) == (55, 4 * 2**30)
    engines[eng(3, DGPU, 0, "3D")] = 70.0                                       # 125 -> capped
    assert S.gpu_busy(engines, {DGPU: 1})[0] == 100


def test_gpu_busy_picks_the_card_with_memory_in_use():
    engines = {eng(1, DGPU, 0, "3D"): 10.0, eng(1, IGPU, 0, "3D"): 90.0}
    assert S.gpu_busy(engines, {DGPU: 12 * 2**30, IGPU: 0}) == (10, 12 * 2**30)
    # no memory readings at all: the busiest adapter
    assert S.gpu_busy(engines, {}) == (90, None)


def test_gpu_busy_ignores_junk():
    assert S.gpu_busy({}, {}) == (None, None)
    assert S.gpu_busy(None, None) == (None, None)
    engines = {"_Total": 50.0, "pid_1_no_luid_here": 20.0, eng(1, DGPU, 0, "3D"): None,
               eng(1, DGPU, 1, "Copy"): -3.0, eng(1, DGPU, 2, "3D"): 0.4}
    assert S.gpu_busy(engines, {"junk": 5, DGPU: "lots"}) == (0, None)


def test_stats_view_gpu():
    v = S.stats_view(1, [], None, None, 1, 4, gpu=(42, 3 * 2**30, 16 * 2**30))
    assert v["gpu"] == {"pct": 42, "vram_used_gb": 3.0, "vram_total_gb": 16.0}
    v = S.stats_view(1, [], None, None, 1, 4, gpu=(7, None, None))
    assert v["gpu"] == {"pct": 7, "vram_used_gb": None, "vram_total_gb": None}
    assert S.stats_view(1, [], None, None, 1, 4, gpu=(None, 5, 5))["gpu"] is None


def test_monitor_reports_gpu_and_survives_counter_errors():
    reads = {"n": 0}

    def gpu():
        reads["n"] += 1
        if reads["n"] == 2:
            raise OSError("counter vanished")
        return {eng(1, DGPU, 0, "3D"): 33.0}, {DGPU: 2**30}
    m = S.SysMonitor(sample=lambda: None, mem=lambda: None, disk_=lambda: None,
                     up=lambda: 1, cores=1, gpu=gpu, vram=lambda: 16 * 2**30)
    m.step()
    assert m.view()["gpu"] == {"pct": 33, "vram_used_gb": 1.0, "vram_total_gb": 16.0}
    m.step()
    assert m.view()["gpu"] is None
    m.step()
    assert m.view()["gpu"]["pct"] == 33


def test_real_readings_on_windows():
    if os.name != "nt":
        return
    used, total = S.memory()
    assert 0 < used < total
    assert S.uptime_seconds() > 0
    assert len(S._win_system_times()) == 3
    c = S.GpuCounters()
    c.read()
    time.sleep(0.5)
    engines, mem = c.read()
    assert engines and mem, "no GPU counters"
    pct, used = S.gpu_busy(engines, mem)
    assert 0 <= pct <= 100
    total = S.vram_total()
    assert total is None or total > 0


if __name__ == "__main__":
    tests = [(n, fn) for n, fn in sorted(globals().items()) if n.startswith("test_")]
    for name, fn in tests:
        fn()
        print("ok  ", name)
    print(f"{len(tests)} passed")
