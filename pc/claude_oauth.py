"""Live Claude plan usage via Claude Code's own sign-in (what `/usage` shows).

Claude Code keeps its OAuth tokens in ~/.claude/.credentials.json. The access token
lasts a few hours; the refresh token much longer. When the access token has expired
this module refreshes it the way Claude Code does and writes BOTH new tokens back to
the same file, so Claude Code keeps working with them: each refresh replaces the
refresh token, and an old one stops working.

Care taken because of that:
  - The file is re-read immediately before refreshing; if someone else (the CLI)
    already refreshed, their token is used and no refresh happens.
  - Only an expired (or nearly expired) access token is refreshed.
  - The new file is written to a temp file and swapped in with os.replace, keeping
    every other field exactly as it was.
  - Nothing is logged or returned that contains a token.

The endpoints are the ones Claude Code itself calls; they are not a documented API.
If a refresh is ever rejected, run `claude` and `/login` to sign in again.
"""

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

CRED_PATH = Path.home() / ".claude" / ".credentials.json"
TOKEN_URL = "https://console.anthropic.com/v1/oauth/token"
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"   # Claude Code's public OAuth client
REFRESH_MARGIN_S = 300
USER_AGENT = "desk-listener/1"


class UsageError(Exception):
    pass


class SignInError(UsageError):
    """Only signing in again fixes this: the sign-in is gone, expired or was refused."""


SIGN_IN_MSG = "Sign in again: run claude, then /login"   # fits the display's 47 characters


def _load(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise UsageError("Claude Code isn't signed in on this PC (no credentials file)")
    except (OSError, ValueError) as e:
        raise UsageError(f"Can't read Claude Code's credentials: {type(e).__name__}")
    oauth = data.get("claudeAiOauth") if isinstance(data, dict) else None
    if not isinstance(oauth, dict) or not oauth.get("accessToken"):
        raise SignInError("Claude Code's credentials have no sign-in token")
    return data, oauth


def _expired(oauth, now):
    exp = oauth.get("expiresAt")
    return not isinstance(exp, (int, float)) or exp / 1000 - REFRESH_MARGIN_S <= now


def _post_json(url, body, timeout=15):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def apply_refresh(data, reply, now):
    """The credentials dict with the refresh reply applied (pure; for tests)."""
    if not isinstance(reply, dict) or not reply.get("access_token") or not reply.get("refresh_token"):
        raise UsageError("Token refresh returned an unexpected reply")
    expires_in = reply.get("expires_in")
    if not isinstance(expires_in, (int, float)) or expires_in <= 0:
        raise UsageError("Token refresh returned no lifetime")
    new = json.loads(json.dumps(data))  # deep copy; every other field kept as is
    o = new["claudeAiOauth"]
    o["accessToken"] = reply["access_token"]
    o["refreshToken"] = reply["refresh_token"]
    o["expiresAt"] = int((now + expires_in) * 1000)
    return new


def _save(path, data):
    path = Path(path)
    tmp = path.with_name(path.name + ".desk-tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def access_token(path=CRED_PATH, now=None, post=_post_json):
    """A valid access token, refreshing (and saving) first if needed."""
    now = time.time() if now is None else now
    data, oauth = _load(path)
    if not _expired(oauth, now):
        return oauth["accessToken"]
    if not oauth.get("refreshToken"):
        raise SignInError("Sign-in expired; run `claude` and /login")
    # Refresh tokens expire too (refreshTokenExpiresAt, in ms); asking with an expired
    # one only gets a 400, so say so without asking.
    rexp = oauth.get("refreshTokenExpiresAt")
    if isinstance(rexp, (int, float)) and not isinstance(rexp, bool) and rexp / 1000 <= now:
        raise SignInError("Sign-in expired; run `claude` and /login")
    try:
        reply = post(TOKEN_URL, {"grant_type": "refresh_token", "refresh_token": oauth["refreshToken"],
                                 "client_id": CLIENT_ID})
    except urllib.error.HTTPError as e:
        err = SignInError if e.code in (400, 401) else UsageError   # 400: invalid_grant
        raise err(f"Token refresh rejected (HTTP {e.code}); run `claude` and /login")
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise UsageError(f"Token refresh failed: {type(e).__name__}")
    # Re-read: if the CLI refreshed while we were asking, its file is newer. Ours is
    # also valid, but keep the file and our token consistent by writing ours only if
    # the file still holds the refresh token we just used.
    current, cur_oauth = _load(path)
    if cur_oauth.get("refreshToken") != oauth["refreshToken"]:
        return cur_oauth["accessToken"]
    _save(path, apply_refresh(current, reply, now))
    return reply["access_token"]


def parse_usage(body):
    """{'session': {'pct', 'resets_at'}|None, 'week': ...} from the usage reply."""
    if not isinstance(body, dict):
        raise UsageError("Usage reply wasn't an object")
    out = {}
    for name, key in (("session", "five_hour"), ("week", "seven_day")):
        w = body.get(key)
        util = w.get("utilization") if isinstance(w, dict) else None
        if isinstance(util, bool) or not isinstance(util, (int, float)) or not 0 <= util <= 1000:
            out[name] = None
            continue
        out[name] = {"pct": float(util), "resets_at": w.get("resets_at")}
    return out


def fetch_usage(path=CRED_PATH, now=None, post=_post_json, get=None):
    token = access_token(path, now, post)
    req = urllib.request.Request(USAGE_URL, headers={
        "Authorization": "Bearer " + token, "anthropic-beta": "oauth-2025-04-20", "User-Agent": USER_AGENT})
    try:
        if get:
            body = get(req)
        else:
            with urllib.request.urlopen(req, timeout=15) as r:
                body = json.loads(r.read())
    except urllib.error.HTTPError as e:
        err = SignInError if e.code == 401 else UsageError   # 401: the token was revoked
        raise err(f"Usage request rejected (HTTP {e.code})")
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise UsageError(f"Usage request failed: {type(e).__name__}")
    return parse_usage(body)
