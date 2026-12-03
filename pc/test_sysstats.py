"""Tests for sysstats.py. Run with  python test_sysstats.py"""

import os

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
                 "ram": None, "disk": None}
    v = S.stats_view(12, [3, 12], (8 * 2**30, 32 * 2**30), (2**39, 2**40), 3600, 16)
    assert v["ram"] == {"pct": 25, "used_gb": 8.0, "total_gb": 32.0}
    assert v["disk"]["pct"] == 50 and v["history"] == [3, 12]


def test_monitor_keeps_a_bounded_history():
    t = {"i": 0}

    def sample():
        t["i"] += 1
        return (t["i"] * 50, t["i"] * 100, 0)        # 50% busy every step
    m = S.SysMonitor(sample=sample, mem=lambda: None, disk_=lambda: None, up=lambda: 5, cores=4)
    m.step()
    assert m.view()["cpu"] is None                  # one sample isn't a rate yet
    for _ in range(S.HISTORY + 5):
        m.step()
    v = m.view()
    assert v["cpu"] == 50 and len(v["history"]) == S.HISTORY and v["uptime"] == 5


def test_real_readings_on_windows():
    if os.name != "nt":
        return
    used, total = S.memory()
    assert 0 < used < total
    assert S.uptime_seconds() > 0
    assert len(S._win_system_times()) == 3


if __name__ == "__main__":
    tests = [(n, fn) for n, fn in sorted(globals().items()) if n.startswith("test_")]
    for name, fn in tests:
        fn()
        print("ok  ", name)
    print(f"{len(tests)} passed")
