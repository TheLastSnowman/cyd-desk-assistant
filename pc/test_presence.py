"""Tests for presence.py: arrivals, leaving, sitting time, the XIAO going quiet.
Run with  python test_presence.py"""

import presence as P


def make(**cfg):
    return P.Presence(cfg or None, clock=lambda: 0)


def test_duration():
    assert P.duration(30) == "a moment"
    assert P.duration(12 * 60 + 5) == "12 min"
    assert P.duration(65 * 60) == "1 h 5 min"
    assert P.duration(3 * 3600) == "3 h"


def test_nothing_yet_is_unknown():
    p = make()
    assert p.view(0)["state"] == "unknown"
    p.check({"faces": 0, "score": 0.0}, now=10)
    v = p.view(10)
    assert v["state"] == "away" and v["away_s"] is None and v["seen_pct"] == 0


def test_arrive_stay_through_misses_then_leave():
    p = make(away_after=180)
    p.check({"faces": 1, "score": 0.9}, now=100)
    v = p.view(100)
    assert v["state"] == "present" and v["arrived_at"] == 100 and v["away_for"] is None
    for t in range(102, 270, 2):          # missed every check for 168 s: still here
        p.faces(0, 0.0, now=t)
    assert p.view(270)["state"] == "present" and p.view(270)["sitting_s"] == 170
    p.check({"faces": 0, "score": 0.0}, now=290)              # 190 s since the last sighting: gone, as of 100
    v = p.view(290)
    assert v["state"] == "away" and v["away_s"] == 190


def test_coming_back_reports_time_away():
    p = make()
    p.check({"faces": 1, "score": 0.8}, now=0)
    p.check({"faces": 0, "score": 0.0}, now=1000)
    p.check({"faces": 1, "score": 0.7}, now=1500)
    v = p.view(1500)
    assert v["state"] == "present" and v["arrived_at"] == 1500 and v["away_for"] == 1500
    assert v["sitting_s"] == 0


def test_low_scores_and_junk_dont_count():
    p = make(min_score=0.6)
    for n, s in [(1, 0.55), (None, 0.9), ("1", 0.9), (1, None), (-1, 0.9)]:
        p.check({"faces": n, "score": s}, now=5)
    assert p.view(5)["state"] == "away"
    p.check({"faces": 2, "score": 0.61}, now=6)
    assert p.view(6)["state"] == "present"


def test_xiao_going_quiet_is_unknown():
    p = make()
    p.check({"faces": 1, "score": 0.9}, now=0)
    assert p.view(29)["state"] == "present"
    assert p.view(31)["state"] == "unknown"     # no checks for 31 s


def test_away_counts_without_checks():
    p = make(away_after=60)
    p.check({"faces": 1, "score": 0.9}, now=0)
    p.check({"faces": 0, "score": 0.0}, now=20)
    assert p.view(20)["state"] == "present"
    assert p.view(25)["state"] == "present"
    p.check({"faces": 0, "score": 0.0}, now=70)
    assert p.view(70)["state"] == "away" and p.view(70)["away_s"] == 70


def test_seen_rate_window():
    p = make()
    p.check({"faces": 1, "score": 0.9}, now=0)
    p.check({"faces": 0, "score": 0.0}, now=2)
    p.check({"faces": 1, "score": 0.9}, now=4)
    p.check({"faces": 0, "score": 0.0}, now=6)
    assert p.view(6)["seen_pct"] == 50 and p.view(6)["checks"] == 4
    p.check({"faces": 0, "score": 0.0}, now=605)                     # 0, 2 and 4 have aged out (over 600 s)
    assert p.view(605)["checks"] == 2


def test_people_count_too():
    p = make()
    p.check({"faces": 0, "score": 0, "people": 1, "pscore": 0.55}, now=0)   # below 0.6
    assert p.view(0)["state"] == "away"
    p.check({"faces": 0, "score": 0, "people": 1, "pscore": 0.8}, now=2)
    v = p.view(2)
    assert v["state"] == "present" and v["person_pct"] == 50 and v["face_pct"] == 0
    p.check({"faces": 1, "score": 0.9, "people": 1, "pscore": 0.9}, now=4)
    assert p.view(4)["seen_pct"] == 67 and p.view(4)["face_pct"] == 33


def test_raw_scores_since():
    p = make()
    p.check({"faces": 0, "score": 0.0, "people": 1, "pscore": 0.4}, now=0)
    p.check({"faces": 1, "score": 0.7, "people": 1, "pscore": 0.8}, now=2)
    p.check({"faces": None, "score": "x", "pscore": True}, now=4)      # junk counts as 0
    assert "scores" not in p.view(4)
    assert p.view(4, since=2)["scores"] == [[0.7, 0.8], [0, 0]]
    assert p.view(4, since=0)["scores"][0] == [0.0, 0.4]


if __name__ == "__main__":
    tests = [(n, fn) for n, fn in sorted(globals().items()) if n.startswith("test_")]
    for name, fn in tests:
        fn()
        print("ok  ", name)
    print(f"{len(tests)} passed")
