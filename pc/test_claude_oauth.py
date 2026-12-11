"""Tests for claude_oauth.py and the listener's AccountPoller. No network: the HTTP
calls are replaced with fakes. Run with  python test_claude_oauth.py"""

import json
import tempfile
import urllib.error
from pathlib import Path

import claude_oauth as co
import desk_listener as dl

NOW = 1_800_000_000.0


def creds(expires_at_s, access="old-access", refresh="old-refresh"):
    return {"mcpOAuth": {"keep": 1},
            "claudeAiOauth": {"accessToken": access, "refreshToken": refresh,
                              "expiresAt": int(expires_at_s * 1000), "scopes": ["a"],
                              "subscriptionType": "pro"}}


def write(d, data):
    p = Path(d) / ".credentials.json"
    p.write_text(json.dumps(data))
    return p


class FakePost:
    def __init__(self, reply=None, exc=None, on_call=None):
        self.reply, self.exc, self.on_call, self.calls = reply, exc, on_call, []

    def __call__(self, url, body):
        self.calls.append((url, body))
        if self.on_call:
            self.on_call()
        if self.exc:
            raise self.exc
        return self.reply


REPLY = {"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 28800}


def test_valid_token_is_used_without_refresh():
    with tempfile.TemporaryDirectory() as d:
        p = write(d, creds(NOW + 3600))
        post = FakePost(REPLY)
        assert co.access_token(p, NOW, post) == "old-access" and post.calls == []


def test_expired_token_is_refreshed_and_saved_keeping_other_fields():
    with tempfile.TemporaryDirectory() as d:
        p = write(d, creds(NOW - 10))
        post = FakePost(REPLY)
        assert co.access_token(p, NOW, post) == "new-access"
        url, body = post.calls[0]
        assert url == co.TOKEN_URL and body == {"grant_type": "refresh_token", "refresh_token": "old-refresh",
                                                "client_id": co.CLIENT_ID}
        saved = json.loads(p.read_text())
        o = saved["claudeAiOauth"]
        assert o["accessToken"] == "new-access" and o["refreshToken"] == "new-refresh"
        assert o["expiresAt"] == int((NOW + 28800) * 1000)
        assert o["scopes"] == ["a"] and o["subscriptionType"] == "pro" and saved["mcpOAuth"] == {"keep": 1}
        assert not (Path(d) / ".credentials.json.desk-tmp").exists()


def test_nearly_expired_counts_as_expired():
    with tempfile.TemporaryDirectory() as d:
        p = write(d, creds(NOW + co.REFRESH_MARGIN_S - 1))
        post = FakePost(REPLY)
        co.access_token(p, NOW, post)
        assert len(post.calls) == 1


def test_cli_refreshed_meanwhile_keeps_its_file():
    with tempfile.TemporaryDirectory() as d:
        p = write(d, creds(NOW - 10))
        post = FakePost(REPLY, on_call=lambda: write(d, creds(NOW + 9000, "cli-access", "cli-refresh")))
        assert co.access_token(p, NOW, post) == "cli-access"
        assert json.loads(p.read_text())["claudeAiOauth"]["refreshToken"] == "cli-refresh"


def test_failures_raise_usage_error_and_leave_file_alone():
    for exc in [urllib.error.HTTPError(co.TOKEN_URL, 400, "bad", {}, None), urllib.error.URLError("down")]:
        with tempfile.TemporaryDirectory() as d:
            p = write(d, creds(NOW - 10))
            before = p.read_text()
            try:
                co.access_token(p, NOW, FakePost(exc=exc))
                raise AssertionError("expected UsageError")
            except co.UsageError:
                pass
            assert p.read_text() == before
    for bad_reply in [{}, {"access_token": "a"}, {"access_token": "a", "refresh_token": "r", "expires_in": 0}, []]:
        with tempfile.TemporaryDirectory() as d:
            p = write(d, creds(NOW - 10))
            before = p.read_text()
            try:
                co.access_token(p, NOW, FakePost(bad_reply))
                raise AssertionError(f"expected UsageError for {bad_reply}")
            except co.UsageError:
                pass
            assert p.read_text() == before
    for content in [None, "{not json", json.dumps({"claudeAiOauth": {}})]:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / ".credentials.json"
            if content is not None:
                p.write_text(content)
            try:
                co.access_token(p, NOW, FakePost(REPLY))
                raise AssertionError("expected UsageError")
            except co.UsageError:
                pass


def test_parse_usage():
    body = {"five_hour": {"utilization": 28.0, "resets_at": "2026-11-23T10:00:00.461666+00:00"},
            "seven_day": {"utilization": 6, "resets_at": None}, "seven_day_opus": None}
    u = co.parse_usage(body)
    assert u == {"session": {"pct": 28.0, "resets_at": "2026-11-23T10:00:00.461666+00:00"},
                 "week": {"pct": 6.0, "resets_at": None}}
    assert co.parse_usage({"five_hour": None, "seven_day": {"utilization": True}}) == {"session": None, "week": None}
    try:
        co.parse_usage([])
        raise AssertionError("expected UsageError")
    except co.UsageError:
        pass


def test_poller_feeds_read_usage_and_wins_when_fresh():
    usage = {"session": {"pct": 28.0, "resets_at": NOW + 3600}, "week": {"pct": 6.0, "resets_at": "2027-01-22T08:00:00Z"}}
    poller = dl.AccountPoller(fetch=lambda: usage)
    poller.poll_once(now=NOW - 30)
    with tempfile.TemporaryDirectory() as d:
        dd = Path(d) / "desk"
        dd.mkdir()
        (dd / "plan-usage-history.json").write_text(json.dumps(
            {"samples": [{"t": (NOW - 600) * 1000, "u": {"fh": 0, "sd": 3}}]}))
        u = dl.read_usage(NOW, str(Path(d) / "none.json"), [str(dd)], account=poller)
    assert u["session"] == {"pct": 28, "resets_in": 3600, "age": 30, "stale": False, "source": "Claude account"}
    assert u["week"]["source"] == "Claude account" and u["week"]["pct"] == 6


def test_poller_keeps_last_good_result_on_error():
    calls = {"n": 0}

    def fetch():
        calls["n"] += 1
        if calls["n"] > 1:
            raise co.UsageError("Usage request failed: URLError")
        return {"session": {"pct": 10.0, "resets_at": None}, "week": None}
    poller = dl.AccountPoller(fetch=fetch)
    poller.poll_once(now=NOW)
    poller.poll_once(now=NOW + 60)
    assert poller.error == "Usage request failed: URLError"
    r = poller.readings()
    assert r["session"]["pct"] == 10.0 and r["session"]["at"] == NOW and "week" not in r


def _raises(fn, cls):
    try:
        fn()
    except co.UsageError as e:
        assert type(e) is cls, f"{type(e).__name__} is not {cls.__name__}: {e}"
        return
    raise AssertionError(f"expected {cls.__name__}")


def test_sign_in_problems_are_sign_in_errors():
    # Rejected refresh (400 invalid_grant, 401) and a missing token need a new sign-in.
    for code in (400, 401):
        with tempfile.TemporaryDirectory() as d:
            p = write(d, creds(NOW - 10))
            exc = urllib.error.HTTPError(co.TOKEN_URL, code, "bad", {}, None)
            _raises(lambda: co.access_token(p, NOW, FakePost(exc=exc)), co.SignInError)
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / ".credentials.json"
        p.write_text(json.dumps({"claudeAiOauth": {}}))
        _raises(lambda: co.access_token(p, NOW, FakePost(REPLY)), co.SignInError)
    # Anything else is passing trouble, not a sign-in problem; never signed in isn't either.
    for exc in (urllib.error.HTTPError(co.TOKEN_URL, 429, "slow", {}, None),
                urllib.error.HTTPError(co.TOKEN_URL, 503, "down", {}, None),
                urllib.error.URLError("down")):
        with tempfile.TemporaryDirectory() as d:
            p = write(d, creds(NOW - 10))
            _raises(lambda: co.access_token(p, NOW, FakePost(exc=exc)), co.UsageError)
    with tempfile.TemporaryDirectory() as d:
        _raises(lambda: co.access_token(Path(d) / "none.json", NOW, FakePost(REPLY)), co.UsageError)


def test_expired_refresh_token_is_not_sent():
    with tempfile.TemporaryDirectory() as d:
        data = creds(NOW - 10)
        data["claudeAiOauth"]["refreshTokenExpiresAt"] = int((NOW - 1) * 1000)
        p = write(d, data)
        post = FakePost(REPLY)
        _raises(lambda: co.access_token(p, NOW, post), co.SignInError)
        assert post.calls == []
        # Still valid: refreshed as usual.
        data["claudeAiOauth"]["refreshTokenExpiresAt"] = int((NOW + 86400) * 1000)
        p = write(d, data)
        assert co.access_token(p, NOW, FakePost(REPLY)) == "new-access"
        # A valid access token is used even if the refresh token has expired.
        data = creds(NOW + 9000)
        data["claudeAiOauth"]["refreshTokenExpiresAt"] = int((NOW - 1) * 1000)
        p = write(d, data)
        assert co.access_token(p, NOW, FakePost(REPLY)) == "old-access"


def test_revoked_token_on_usage_request_is_sign_in_error():
    with tempfile.TemporaryDirectory() as d:
        p = write(d, creds(NOW + 9000))

        def get(req, code):
            raise urllib.error.HTTPError(co.USAGE_URL, code, "x", {}, None)
        _raises(lambda: co.fetch_usage(p, NOW, FakePost(REPLY), lambda r: get(r, 401)), co.SignInError)
        _raises(lambda: co.fetch_usage(p, NOW, FakePost(REPLY), lambda r: get(r, 429)), co.UsageError)


def test_sign_in_note_reaches_the_usage_tab_and_clears():
    state = {"fail": None}

    def fetch():
        if state["fail"]:
            raise state["fail"]
        return {"session": {"pct": 10.0, "resets_at": None}, "week": None}
    poller = dl.AccountPoller(fetch=fetch)
    missing = "C:/no/such/payload.json"
    poller.poll_once(now=NOW)
    assert "note" not in dl.read_usage(NOW, missing, [], account=poller)
    state["fail"] = co.UsageError("Usage request rejected (HTTP 429)")   # passing trouble: no note
    poller.poll_once(now=NOW + 60)
    assert "note" not in dl.read_usage(NOW + 60, missing, [], account=poller)
    state["fail"] = co.SignInError("Token refresh rejected (HTTP 400); run `claude` and /login")
    poller.poll_once(now=NOW + 120)
    u = dl.read_usage(NOW + 120, missing, [], account=poller)
    assert u["ok"] and u["note"] == co.SIGN_IN_MSG and u["session"]["pct"] == 10
    assert len(co.SIGN_IN_MSG) <= 47   # the display's note buffer
    state["fail"] = None
    poller.poll_once(now=NOW + 180)
    assert "note" not in dl.read_usage(NOW + 180, missing, [], account=poller)
    # Nothing to show at all: the note becomes the message.
    empty = dl.AccountPoller(fetch=lambda: (_ for _ in ()).throw(co.SignInError("x")))
    empty.poll_once(now=NOW)
    _eq = dl.read_usage(NOW, missing, [], account=empty)
    assert _eq == {"ok": False, "message": co.SIGN_IN_MSG}, _eq


if __name__ == "__main__":
    tests = [(n, fn) for n, fn in sorted(globals().items()) if n.startswith("test_")]
    for name, fn in tests:
        fn()
        print("ok  ", name)
    print(f"{len(tests)} passed")
