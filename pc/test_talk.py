"""Tests for talk.py. No Ollama and no display: a fake model and a list of packets.
Run with  python test_talk.py"""

import http.server
import json
import os
import threading
import time
from contextlib import contextmanager

import talk as T

TOKEN = "test-token-123456"


def test_ui_packet_round_trip():
    msg = {"seq": 3, "state": "answer", "q": "Wie geht's?", "a": "Gut — danke!", "done": True}
    p = T.encode_ui(TOKEN, msg)
    assert p.startswith(b"VOLTUI1 ")
    assert T.decode_ui(TOKEN, p) == msg
    assert T.decode_ui("other-token-1234", p) is None
    assert T.decode_ui(TOKEN, p.replace(b'"seq":3', b'"seq":9')) is None   # tampered
    assert T.decode_ui(TOKEN, b"VOLTUI1 nothex {}") is None
    assert T.decode_ui(TOKEN, b"") is None


def test_ascii_safe():
    assert T.ascii_safe("It’s 72° — café… 😀") == "It's 72 deg  -  cafe... "
    assert T.ascii_safe("") == ""


def test_tidy():
    assert T.tidy("**Yes!**  It's `blue`.\n\n- because light") == "Yes! It's blue. because light"
    assert T.tidy("# Title\nText") == "Title Text"
    long = "One sentence here. " * 50
    t = T.tidy(long, limit=100)
    assert len(t) <= 100 and t.endswith(".")
    words = "word " * 100
    t = T.tidy(words, limit=50)
    assert t.endswith("...") and len(t) <= 53
    assert T.tidy("   ") == ""
    assert T.tidy("<channel|>You hold a mug.") == "You hold a mug."


def test_build_messages_keeps_recent_history():
    now = 1_000_000.0
    hist = [("old", "x", now - 1000), ("a", "1", now - 200), ("b", "2", now - 100),
            ("c", "3", now - 50), ("d", "4", now - 10)]
    msgs = T.build_messages(hist, "next?", now)
    assert msgs[0]["role"] == "system" and "Volt" in msgs[0]["content"]
    contents = [m["content"] for m in msgs[1:]]
    assert contents == ["b", "2", "c", "3", "d", "4", "next?"]   # last 3, none expired
    assert T.build_messages([], "hi", now)[1:] == [{"role": "user", "content": "hi"}]


def test_system_prompt_has_the_time():
    p = T.system_prompt(0)
    assert "1970" in p or "1969" in p      # depends on the local time zone


def test_weather_line_and_prompt():
    now = 1_800_000_000.0
    data = {"temp": 41, "hi": 48, "lo": 35, "rain_pct": 60, "humidity": 80,
            "wind": 8, "unit": "F", "wind_unit": "mph", "conditions": "Partly Cloudy",
            "rain": "Rain likely 3-5 PM (60%)"}
    line = T.weather_line((data, now), now)
    assert line == ("Outside it is 41°F and partly cloudy, humidity 80%, wind 8 mph. "
                    "Today: high 48°F, low 35°F, 60% chance of rain. Rain likely 3-5 PM (60%)")
    assert T.ascii_safe(line) == ("Outside it is 41 degF and partly cloudy, humidity 80%, "
                                  "wind 8 mph. Today: high 48 degF, low 35 degF, "
                                  "60% chance of rain. Rain likely 3-5 PM (60%)")
    # stale, missing or incomplete reports give nothing
    assert T.weather_line((data, now - 3601), now) == ""
    assert T.weather_line((data, now - 3600), now) != ""      # exactly at max_age is still fresh
    assert T.weather_line((data, now - 3601), now) == ""      # just over is stale
    assert T.weather_line(None, now) == "" and T.weather_line(("", now), now) == ""
    for bad in [{"temp": 41}, {"temp": True, "hi": 1, "lo": 1, "rain_pct": 1, "humidity": 1, "wind": 1},
                {"temp": "41", "hi": 1, "lo": 1, "rain_pct": 1, "humidity": 1, "wind": 1},
                {"temp": float("nan"), "hi": 1, "lo": 1, "rain_pct": 1, "humidity": 1, "wind": 1},
                {"temp": float("inf"), "hi": 1, "lo": 1, "rain_pct": 1, "humidity": 1, "wind": 1},
                {"temp": 41, "hi": 48, "lo": 35, "rain_pct": 60, "humidity": 80, "wind": 8},
                {"temp": 41, "hi": 48, "lo": 35, "rain_pct": 60, "humidity": 80, "wind": 8, "unit": "F"},
                # conditions is required and must be non-empty
                {"temp": 41, "hi": 48, "lo": 35, "rain_pct": 60, "humidity": 80, "wind": 8,
                 "unit": "F", "wind_unit": "mph"},
                {"temp": 41, "hi": 48, "lo": 35, "rain_pct": 60, "humidity": 80, "wind": 8,
                 "unit": "F", "wind_unit": "mph", "conditions": ""},
                {"temp": 41, "hi": 48, "lo": 35, "rain_pct": 60, "humidity": 80, "wind": 8,
                 "unit": "F", "wind_unit": "mph", "conditions": "   "}]:
        assert T.weather_line((bad, now), now) == "", bad
    # rain may be missing or empty: the sentence just ends after the chance of rain
    no_rain = T.weather_line(({k: v for k, v in data.items() if k != "rain"}, now), now)
    assert no_rain == ("Outside it is 41°F and partly cloudy, humidity 80%, wind 8 mph. "
                       "Today: high 48°F, low 35°F, 60% chance of rain.")
    assert T.weather_line(({**data, "rain": ""}, now), now) == no_rain
    # °C/km/h; the rain line is optional; a missing unit or wind_unit gives nothing
    # rather than guessing (°F read as °C would say 41 for 41°F)
    c = T.weather_line(({"temp": 5.4, "hi": 6, "lo": 4, "rain_pct": 10, "humidity": 50, "wind": 9.2,
                         "unit": "C", "wind_unit": "km/h", "conditions": "Light Rain"}, now), now)
    assert c == ("Outside it is 5°C and light rain, humidity 50%, wind 9 km/h. "
                 "Today: high 6°C, low 4°C, 10% chance of rain.")
    # the prompt carries the weather, or says he doesn't know
    assert T.system_prompt(now, weather=line).endswith(line)
    assert T.system_prompt(now).endswith(T.WEATHER_UNKNOWN)
    msgs = T.build_messages([], "how's it out?", now, False, line)
    assert msgs[0]["content"] == T.system_prompt(now, weather=line)


def test_pick_page():
    for page in T.PAGES:
        assert T.pick_page(page, "show me the " + page) == page
    # radar only when the question actually says "radar", in any case, as a whole word
    assert T.pick_page("radar", "Show me the RADAR") == "radar"
    assert T.pick_page("radar", "can you show me the Radar now?") == "radar"
    assert T.pick_page("radar", "should I bring an umbrella?") == "weather"
    assert T.pick_page("radar", "what's the temperature?") == "weather"
    # "radar" inside another word doesn't count
    assert T.pick_page("radar", "what does radarscope mean?") == "weather"
    # anything not a page gives None
    assert T.pick_page("kitchen", "show me the kitchen") is None
    assert T.pick_page(None, "show me something") is None
    assert T.pick_page("", "open") is None


def show_chat(first, second):
    """A model that answers `first` to the question and `second` on the tool reply."""
    def chat(url, model, messages, keep_alive, tools=None):
        chat.calls.append((list(messages), tools))
        yield from (first if len(chat.calls) == 1 else second)
    chat.calls = []
    return chat


def dictate_chat(first, second):
    """A model that answers `first` to the question and `second` on the tool reply."""
    def chat(url, model, messages, keep_alive, tools=None):
        chat.calls.append((list(messages), tools))
        yield from (first if len(chat.calls) == 1 else second)
    chat.calls = []
    return chat


def test_show_tool_offered_on_every_route():
    # Ollama without a camera: show and dictate. With a camera: look too.
    chat = show_chat(["Hi."], [])
    t, _ = make_talk(chat)
    t.camera = lambda: False
    t.answer("Hello?")
    assert [f["function"]["name"] for f in chat.calls[0][1]] == ["show", "dictate"]
    chat2 = show_chat(["Hi."], [])
    t2, _ = make_talk(chat2)
    t2.camera = lambda: True
    t2.look = lambda: b"x"
    t2.answer("Hello?")
    assert [f["function"]["name"] for f in chat2.calls[0][1]] == ["look", "show", "dictate"]


def test_show_opens_page_and_answers():
    chat = show_chat([T.ToolCall("show", {"page": "usage"})], ["You're at 80% of your limit."])
    t, sent = make_talk(chat)
    answer = t.answer("How's my Claude usage?")
    assert answer == "You're at 80% of your limit."
    last = states(sent)[-1]
    assert last["show"] == "usage" and last["done"] is True
    assert all("show" not in m for m in states(sent)[:-1])   # only the final message
    assert chat.calls[1][1] is None                          # the second call has no tools
    assert chat.calls[1][0][-1]["role"] == "tool"
    assert "usage page will open" in chat.calls[1][0][-1]["content"]


def test_show_invalid_page_gives_no_key():
    chat = show_chat([T.ToolCall("show", {"page": "kitchen"})], ["I can't open that."])
    t, sent = make_talk(chat)
    t.answer("Open the kitchen")
    assert "show" not in states(sent)[-1]


def test_show_radar_without_the_word_gives_weather():
    chat = show_chat([T.ToolCall("show", {"page": "radar"})], ["Bringing an umbrella is wise."])
    t, sent = make_talk(chat)
    t.answer("Should I bring an umbrella?")
    assert states(sent)[-1]["show"] == "weather"


def test_show_first_call_wins():
    chat = show_chat([T.ToolCall("show", {"page": "usage"}), T.ToolCall("show", {"page": "pet"})],
                     ["Opened usage."])
    t, sent = make_talk(chat)
    t.answer("Show me usage")
    assert states(sent)[-1]["show"] == "usage"


def test_show_and_look_together():
    def chat(url, model, messages, keep_alive, tools=None):
        chat.calls.append((list(messages), tools))
        if len(chat.calls) == 1:
            yield T.ToolCall("look")
            yield T.ToolCall("show", {"page": "weather"})
        else:
            yield from ["It's 41°F outside."]
    chat.calls = []
    t, sent = make_talk(chat)
    t.camera = lambda: True
    t.look = lambda: b"jpeg"
    answer = t.answer("What's the temperature outside?")
    assert answer == "It's 41°F outside."
    last = states(sent)[-1]
    assert last["show"] == "weather" and last["done"] is True
    assert chat.calls[1][1] is None          # the photo answer has no tools
    roles = [m["role"] for m in chat.calls[1][0]]
    assert roles.count("tool") == 2          # the photo and the show reply both went back


def fake_chat(pieces, fail=None):
    def chat(url, model, messages, keep_alive, tools=None):
        chat.messages, chat.tools = messages, tools
        if fail:
            raise fail
        yield from pieces
    return chat


def make_talk(chat):
    sent = []
    t = T.Talk(TOKEN, {"model": "m"}, sender=sent.append, chat=chat)
    return t, sent


def states(sent):
    return [T.decode_ui(TOKEN, p) for p in sent]


def test_answer_streams_to_display():
    t, sent = make_talk(fake_chat(["The sky ", "is **blue**", " because of Rayleigh scattering."]))
    assert t.answer("Why is the sky blue?") == "The sky is blue because of Rayleigh scattering."
    msgs = states(sent)
    assert msgs[0]["state"] == "thinking" and msgs[0]["q"] == "Why is the sky blue?"
    assert msgs[-1] == {"seq": msgs[-1]["seq"], "state": "answer", "q": "Why is the sky blue?",
                        "a": "The sky is blue because of Rayleigh scattering.", "done": True}
    assert [m["seq"] for m in msgs] == sorted(m["seq"] for m in msgs)   # always increasing
    assert t.history[-1][:2] == ("Why is the sky blue?", "The sky is blue because of Rayleigh scattering.")


def test_follow_up_sees_history():
    chat = fake_chat(["Sure."])
    t, _ = make_talk(chat)
    t.answer("First?")
    t.answer("And then?")
    roles = [m["role"] for m in chat.messages]
    assert roles == ["system", "user", "assistant", "user"]
    assert chat.messages[1]["content"] == "First?"


def test_ollama_down_shows_error():
    t, sent = make_talk(fake_chat([], fail=OSError("connection refused")))
    assert t.answer("Hello?") is None
    last = states(sent)[-1]
    assert last["state"] == "error" and last["done"] and "Ollama" in last["a"]
    assert t.history == []


def test_empty_answer_gets_a_line():
    t, sent = make_talk(fake_chat(["  "]))
    assert t.answer("?") == "Hmm, I've got nothing for that one."


def test_new_prompt_cancels_old_answer():
    t, sent = make_talk(None)

    def chat(url, model, messages, keep_alive, tools=None):
        yield "Part one. "
        t._cancel.set()          # as if "Hey Volt" was heard again mid-answer
        yield "Part two."
    t.chat = chat
    assert t.answer("Long question") is None
    assert t.history == []


def test_events_push_states():
    t, sent = make_talk(fake_chat([]))
    t.warm = []
    T.warm_up, real = (lambda *a: t.warm.append(a)), T.warm_up
    try:
        t.listening()
    finally:
        T.warm_up = real
    t.nothing()
    t.failed("Nope")
    got = [(m["state"], m["a"]) for m in states(sent)]
    assert got == [("listening", ""), ("idle", ""), ("error", "Nope")]


def camera_chat(first, second):
    """A model that answers `first` to the question and `second` once it has a photo."""
    def chat(url, model, messages, keep_alive, tools=None):
        chat.calls.append((list(messages), tools))
        yield from (first if len(chat.calls) == 1 else second)
    chat.calls = []
    return chat


def test_look_takes_a_photo_and_answers_from_it():
    chat = camera_chat([T.ToolCall("look")], ["A red ", "mug."])
    shots = []
    t, sent = make_talk(chat)
    t.look = lambda: shots.append(1) or b"jpeg"
    assert t.answer("What am I holding?") == "A red mug."
    assert shots == [1]
    (msgs1, tools1), (msgs2, tools2) = chat.calls
    assert tools1 == [T.LOOK_TOOL, T.SHOW_TOOL, T.DICTATE_TOOL] and tools2 is None   # no second look
    assert T.CAMERA in msgs1[0]["content"]
    assert msgs2[-2]["tool_calls"][0]["function"]["name"] == "look"
    photo = msgs2[-1]
    assert photo["role"] == "tool" and photo["images"] == ["anBlZw=="]   # base64 of b"jpeg"
    assert [m["state"] for m in states(sent)][:2] == ["thinking", "looking"]
    assert t.history[-1][:2] == ("What am I holding?", "A red mug.")   # text only, no photo


def test_empty_photo_answer_is_asked_once():
    # The photo ask returns no text at all (Gemma does this): it must be asked exactly
    # once — the old loop re-asked forever while text stayed empty.
    chat = camera_chat([T.ToolCall("look")], [])
    t, _ = make_talk(chat)
    t.look = lambda: b"jpeg"
    answer = t.answer("What am I holding?")
    assert len(chat.calls) == 2
    assert answer == "Hmm, I've got nothing for that one."


def test_no_camera_no_tool():
    chat = camera_chat(["Paris."], [])
    t, _ = make_talk(chat)                       # look is None: no XIAO
    assert t.answer("Capital of France?") == "Paris."
    msgs, tools = chat.calls[0]
    # No camera, but show and dictate are offered on every route; only look is camera-gated.
    assert tools == [T.SHOW_TOOL, T.DICTATE_TOOL] and T.CAMERA not in msgs[0]["content"]
    t.look = lambda: b"x"
    t.camera = lambda: False                     # a XIAO was set up but isn't connected
    t.answer("Again?")
    assert chat.calls[1][1] == [T.SHOW_TOOL, T.DICTATE_TOOL]     # still no look tool


def test_failed_photo_is_told_to_the_model():
    for look in (lambda: None, lambda: 1 / 0):
        chat = camera_chat([T.ToolCall("look")], ["My camera isn't working."])
        t, _ = make_talk(chat)
        t.look = look
        assert t.answer("What do you see?") == "My camera isn't working."
        tool_msg = chat.calls[1][0][-1]
        assert tool_msg["role"] == "tool" and "images" not in tool_msg
        assert "didn't work" in tool_msg["content"]


def test_other_tools_and_repeat_looks_are_ignored():
    chat = camera_chat([T.ToolCall("search"), "Hi."], [])
    t, _ = make_talk(chat)
    t.look = lambda: b"x"
    assert t.answer("Hello?") == "Hi." and len(chat.calls) == 1

    chat = camera_chat([T.ToolCall("look")], [T.ToolCall("look"), "Done."])
    shots = []
    t, _ = make_talk(chat)
    t.look = lambda: shots.append(1) or b"x"
    assert t.answer("Look twice?") == "Done." and shots == [1]


# ---- shared-server tests -------------------------------------------------------

def test_route_every_combination():
    # no URL -> ollama regardless of up/busy
    for url in ("", None):
        assert T.route(url, True, False) == "ollama"
        assert T.route(url, True, True) == "ollama"
        assert T.route(url, False, False) == "ollama"
        assert T.route(url, False, True) == "ollama"
    # URL set, server down -> ollama
    assert T.route("http://x/v1", False, True) == "ollama"
    assert T.route("http://x/v1", False, False) == "ollama"
    # URL set, server up, busy -> wait
    assert T.route("http://x/v1", True, True) == "wait"
    # URL set, server up, idle -> shared
    assert T.route("http://x/v1", True, False) == "shared"


@contextmanager
def fake_sse_server(lines):
    """Local HTTP server that serves SSE from *lines* on POST /chat/completions
    and returns 200 "{}" on GET /models. Records the last request body."""
    shared = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(length)
            shared["body"] = json.loads(raw)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for line in lines:
                self.wfile.write(line)
                self.wfile.flush()

        def do_GET(self):
            if self.path == "/models":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format, *args):
            pass  # silence

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    shared["url"] = "http://127.0.0.1:%d" % port
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        yield shared
    finally:
        server.shutdown()


def test_stream_openai_text_and_noise():
    lines = [
        b": keep-alive\n",
        b"\n",
        b'data: {"choices":[{"delta":{"content":"Hello "}}]}\n',
        b'data: {"choices":[{"delta":{"content":""}}]}\n',
        b'data: {"choices":[{"delta":{"reasoning_content":"thinking","content":null}}]}\n',
        b'data: {"choices":[{"delta":{"content":"world"}}]}\n',
        b"data: [DONE]\n",
    ]
    with fake_sse_server(lines) as srv:
        result = list(T.stream_openai(srv["url"], "m", [{"role": "user", "content": "hi"}]))
        assert result == ["Hello ", "world"]


def test_stream_openai_tool_call():
    lines = [
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1","function":{"name":"look","arguments":"{"}}]}}]}\n',
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\"a\\": 1"}}]}}]}\n',
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"}"}}]}},{"finish_reason":"tool_calls"}]}\n',
        b"data: [DONE]\n",
    ]
    with fake_sse_server(lines) as srv:
        result = list(T.stream_openai(srv["url"], "m", [{"role": "user", "content": "hi"}]))
        assert len(result) == 1
        tc = result[0]
        assert isinstance(tc, T.ToolCall)
        assert tc.name == "look"
        assert tc.arguments == {"a": 1}


def test_stream_openai_empty_arguments():
    lines = [
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1","function":{"name":"look","arguments":""}}]}}]}\n',
        b"data: [DONE]\n",
    ]
    with fake_sse_server(lines) as srv:
        result = list(T.stream_openai(srv["url"], "m", [{"role": "user", "content": "hi"}]))
        assert len(result) == 1
        tc = result[0]
        assert isinstance(tc, T.ToolCall)
        assert tc.name == "look"
        assert tc.arguments == {}


def test_stream_openai_error_chunk():
    lines = [
        b'data: {"error": "boom"}\n',
    ]
    with fake_sse_server(lines) as srv:
        try:
            list(T.stream_openai(srv["url"], "m", [{"role": "user", "content": "hi"}]))
            assert False, "should have raised"
        except RuntimeError as e:
            assert "boom" in str(e)


def test_stream_openai_request_body():
    lines = [b"data: [DONE]\n"]
    with fake_sse_server(lines) as srv:
        msgs = [{"role": "user", "content": "hi"}]
        # tools=None -> no "tools" key, chat_template_kwargs present
        list(T.stream_openai(srv["url"], "m", msgs))
        body = srv["body"]
        assert body["chat_template_kwargs"] == {"enable_thinking": False}
        assert "tools" not in body

        # tools set -> "tools" key present
        list(T.stream_openai(srv["url"], "m", msgs, tools=[{"name": "look"}]))
        body = srv["body"]
        assert "tools" in body

        # model "" -> no "model" key
        list(T.stream_openai(srv["url"], "", msgs))
        body = srv["body"]
        assert "model" not in body


def test_server_up():
    lines = [b"data: [DONE]\n"]
    with fake_sse_server(lines) as srv:
        assert T.server_up(srv["url"]) is True
    # nothing listening on port 1
    assert T.server_up("http://127.0.0.1:1", timeout=0.5) is False


# ---- Talk.answer routing tests with fakes -------------------------------------

def make_shared_talk(up_val, busy_val, ollama_pieces=None, shared_pieces=None,
                     shared_fail=None):
    """Build a Talk with fake up/busy/chats for routing tests."""
    sent = []
    up_calls = []
    shared_calls = []

    def fake_up(url):
        up_calls.append(url)
        return up_val

    def fake_busy():
        return busy_val

    def fake_ollama(url, model, messages, keep_alive, tools=None):
        fake_ollama.called = True
        yield from (ollama_pieces or ["Ollama answer."])
    fake_ollama.called = False

    def fake_shared(url, model, messages, tools=None):
        shared_calls.append({"url": url, "model": model, "messages": list(messages)})
        if shared_fail:
            raise shared_fail
        yield from (shared_pieces or ["Shared answer."])

    t = T.Talk(TOKEN, {"model": "m", "shared": {"url": "http://x/v1", "model": "sm"}},
               sender=sent.append, chat=fake_ollama, shared_chat=fake_shared,
               up=fake_up)
    t.langchat_busy = fake_busy
    return t, sent, up_calls, shared_calls, fake_ollama


def test_answer_wait_when_busy():
    t, sent, up_calls, shared_calls, fake_ollama = make_shared_talk(True, True)
    assert t.answer("Hello?") is None
    last = states(sent)[-1]
    assert last["a"] == T.WAIT_MSG and last["done"] is True
    assert not fake_ollama.called
    assert shared_calls == []
    assert t.history == []


def test_answer_shared_when_idle():
    t, sent, up_calls, shared_calls, fake_ollama = make_shared_talk(True, False)
    answer = t.answer("Hello?")
    assert answer == "Shared answer."
    assert len(shared_calls) == 1
    sc = shared_calls[0]
    assert sc["url"] == "http://x/v1"
    assert sc["model"] == "sm"
    assert any(m["role"] == "user" and m["content"] == "Hello?" for m in sc["messages"])
    assert not fake_ollama.called
    assert len(t.history) == 1
    assert t.history[0][:2] == ("Hello?", "Shared answer.")


def test_answer_not_configured_ignores_up():
    sent = []
    up_calls = []

    def fake_up(url):
        up_calls.append(url)
        return True

    def fake_ollama(url, model, messages, keep_alive, tools=None):
        yield from ["Ollama answer."]

    # No "shared" in config
    t = T.Talk(TOKEN, {"model": "m"}, sender=sent.append, chat=fake_ollama, up=fake_up)
    answer = t.answer("Hello?")
    assert answer == "Ollama answer."
    assert up_calls == []   # up was never called


def test_answer_shared_look_gives_camera_msg():
    t, sent, up_calls, shared_calls, fake_ollama = make_shared_talk(
        True, False, shared_pieces=[T.ToolCall("look")])
    shots = []
    t.look = lambda: shots.append(1) or b"jpeg"
    t.camera = lambda: True
    assert t.answer("What do you see?") is None
    last = states(sent)[-1]
    assert last["a"] == T.CAMERA_MSG
    assert shots == []   # look was never called
    assert t.history == []


def test_answer_shared_failure():
    t, sent, up_calls, shared_calls, fake_ollama = make_shared_talk(
        True, False, shared_fail=OSError("refused"))
    assert t.answer("Hello?") is None
    last = states(sent)[-1]
    assert last["state"] == "error"
    assert last["a"] == T.SHARED_FAIL_MSG
    assert t.history == []


def test_listening_warms_only_on_ollama_route():
    # (a) shared configured and up -> warm_up NOT called
    t, sent = make_talk(fake_chat([]))
    t.warm = []
    real_warm = T.warm_up
    try:
        T.warm_up = lambda *a: t.warm.append(a)
        # Configure shared and set up fake to return True
        t.shared_url = "http://x/v1"
        t.up = lambda url: True
        t.langchat_busy = lambda: False
        t.listening()
        time.sleep(0.2)   # let the warm thread finish
        assert t.warm == []   # warm_up was NOT called (route is "shared")
    finally:
        T.warm_up = real_warm

    # (b) no shared config -> warm_up IS called once with (ollama, model, keep_alive)
    t2, sent2 = make_talk(fake_chat([]))
    t2.warm = []
    try:
        T.warm_up = lambda *a: t2.warm.append(a)
        # No shared config, so shared_url is ""
        assert t2.shared_url == ""
        t2.listening()
        time.sleep(0.2)   # let the warm thread finish
        assert len(t2.warm) == 1
        assert t2.warm[0] == (t2.ollama, t2.model, t2.keep_alive)
    finally:
        T.warm_up = real_warm


def test_weather_question_matches_whole_words():
    for q in ("What's the temperature outside?", "Will it RAIN today", "Do I need an umbrella?",
              "is it cold", "how windy is it", "Is it raining?"):
        assert T.weather_question(q), q
    for q in ("Show me the radar", "How's my Claude usage?", "", None,
              "temperament", "brainstorm", "coldplay"):
        assert not T.weather_question(q), q


def test_weather_fallback_opens_the_page_only_when_nothing_was_picked():
    t, sent = make_talk(show_chat(["It's 56F."], []))
    t.answer("What's the temperature outside?")          # no show call: the net catches it
    assert T.decode_ui(TOKEN, sent[-1]).get("show") == "weather"
    t, sent = make_talk(show_chat([T.ToolCall("show", {"page": "monitor"})], ["CPU 12%."]))
    t.answer("Is my CPU running hot?")                   # the model's page wins
    assert T.decode_ui(TOKEN, sent[-1]).get("show") == "monitor"
    t, sent = make_talk(show_chat(["Hi!"], []))
    t.answer("How are you?")                             # not about the weather: no page
    assert "show" not in T.decode_ui(TOKEN, sent[-1])


class Typer:
    """A fake typer: records what it was given, never touches the keyboard."""
    def __init__(self, ok=True):
        self.ok, self.got = ok, []

    def __call__(self, text):
        self.got.append(text)
        return self.ok


def dictation_talk(first, window=(42, "Notepad - notes.txt", 4242), clock=None):
    """A Talk whose model answers `first`, with a fake typer and focused window."""
    t, sent = make_talk(dictate_chat(first, ["(no second call)"]))
    t.typer = Typer()
    t.window = lambda: window
    if clock is not None:
        t.clock = clock
    return t, sent


SAID = "Hey Volt, tell Claude the radar freezes on the first frame"
WORDS = "the radar freezes on the first frame"


def test_dictation_types_the_persons_own_words():
    t, sent = dictation_talk([T.ToolCall("dictate", {"text": WORDS})])
    msg = t.answer(SAID)
    assert t.typer.got == [WORDS]
    assert msg == T.TYPED_MSG.format(title="Notepad - notes.txt")
    last = states(sent)[-1]
    assert last["done"] and last["a"].startswith("Typed into") and "show" not in last
    assert len(t.chat.calls) == 1                   # no second model call
    assert t.history == []                          # dictation isn't kept


def test_dictation_title_is_cut_to_40():
    t, _ = dictation_talk([T.ToolCall("dictate", {"text": WORDS})], window=(1, "x" * 90, 7))
    assert t.answer(SAID) == T.TYPED_MSG.format(title="x" * 40)


def test_paraphrase_starts_listen_mode_then_dictated_types_it():
    now = [1000.0]
    t, sent = dictation_talk([T.ToolCall("dictate", {"text": "The radar is freezing"})],
                             clock=lambda: now[0])
    listened = []
    t.listen = lambda: listened.append(1) or True
    assert t.answer(SAID) is None
    assert listened == [1] and t.typer.got == []
    assert states(sent)[-1]["state"] == "dictate" and states(sent)[-1]["a"] == T.DICTATE_MSG
    now[0] += 90                                    # a long message: still within the window
    msg = t.dictated("Hey Volt, the radar freezes\non the first frame.")
    assert t.typer.got == ["The radar freezes on the first frame."]
    assert msg.startswith("Typed into") and states(sent)[-1]["done"]
    assert t.dictated("again") is None and len(t.typer.got) == 1   # listen mode is used up


def test_no_text_starts_listen_mode():
    t, _ = dictation_talk([T.ToolCall("dictate", {})])
    t.listen = lambda: True
    assert t.answer("Hey Volt, I want to send something to LangChat") is None
    assert t._dictating is not None


def test_dictated_after_the_timeout_types_nothing():
    now = [1000.0]
    t, sent = dictation_talk([T.ToolCall("dictate", {})], clock=lambda: now[0])
    t.listen = lambda: True
    t.answer("Hey Volt, take a message")
    now[0] += T.DICTATE_WINDOW + 1
    assert t.dictated("too late") is None and t.typer.got == []


def test_dictate_timed_out_goes_idle_once():
    now = [1000.0]
    t, sent = dictation_talk([T.ToolCall("dictate", {})], clock=lambda: now[0])
    t.listen = lambda: True
    t.answer("Hey Volt, take a message")
    assert t.dictate_timed_out() is False                 # still waiting
    now[0] += T.DICTATE_WINDOW + 1
    assert t.dictate_timed_out() is True and states(sent)[-1]["state"] == "idle"
    assert t.dictate_timed_out() is False                 # only once


def test_a_new_prompt_abandons_listen_mode():
    t, _ = dictation_talk([T.ToolCall("dictate", {})])
    t.listen = lambda: True
    t.answer("Hey Volt, take a message")
    t.chat = fake_chat(["It's noon."])
    t.answer("What time is it?")
    assert t._dictating is None and t.dictated("hello") is None and t.typer.got == []


def test_dictated_with_nothing_left_types_nothing():
    t, sent = dictation_talk([T.ToolCall("dictate", {})])
    t.listen = lambda: True
    t.answer("Hey Volt, take a message")
    assert t.dictated("Hey Volt") is None and t.typer.got == []
    assert states(sent)[-1]["done"]


def test_false_wake_types_nothing():
    t, sent = dictation_talk([T.ToolCall("dictate", {"text": "turn it on for the demo"})])
    msg = t.answer("Hey, we'll turn it on for the demo", woke=False)
    assert msg == T.NO_WAKE_MSG and t.typer.got == []


def test_no_xiao_for_listen_mode():
    for listen in (None, lambda: False, lambda: 1 / 0):
        t, sent = dictation_talk([T.ToolCall("dictate", {})])
        t.listen = listen
        assert t.answer("Hey Volt, take a message") is None
        last = states(sent)[-1]
        assert last["state"] == "error" and last["a"] == T.NO_LISTEN_MSG and t._dictating is None


def test_refusals_in_order():
    import os
    said = [T.ToolCall("dictate", {"text": WORDS})]
    cases = [  # (game, window, elevated, typer, expected)
        ("Elden Ring", (0, "", 0), True, None, T.NO_GAME_MSG.format(game="Elden Ring")),
        (None, (0, "", 0), True, None, T.NO_WINDOW_MSG),
        (None, (5, "Desk listener", os.getpid()), True, None, T.NO_WINDOW_MSG),
        (None, (5, "Admin PowerShell", 99), True, None, T.ADMIN_MSG),
        (None, (5, "Notepad", 99), False, "none", T.NO_WINDOW_MSG),
    ]
    for game, window, elevated, typer, expected in cases:
        t, _ = dictation_talk(said, window=window)
        t.game = lambda g=game: g
        t.elevated = lambda pid, e=elevated: e
        if typer == "none":
            t.typer = None
        got = t.answer(SAID)
        assert got == expected, (game, window, got)
        assert t.typer is None or t.typer.got == []


def test_typing_failure_and_broken_helpers_are_reported():
    t, _ = dictation_talk([T.ToolCall("dictate", {"text": WORDS})])
    t.typer = Typer(ok=False)
    assert t.answer(SAID) == T.TYPE_FAIL_MSG
    t, _ = dictation_talk([T.ToolCall("dictate", {"text": WORDS})])
    t.window = lambda: 1 / 0                              # a broken helper refuses, never raises
    assert t.answer(SAID) == T.NO_WINDOW_MSG
    t, _ = dictation_talk([T.ToolCall("dictate", {"text": WORDS})])
    t.typer = lambda text: 1 / 0
    assert t.answer(SAID) == T.TYPE_FAIL_MSG


def test_typer_never_gets_a_newline():
    q = "Hey Volt, type line one\nline two"
    t, _ = dictation_talk([T.ToolCall("dictate", {"text": "line one\nline two"})])
    t.answer(q)
    assert t.typer.got == ["line one line two"]


def test_dictated_text_is_never_logged_or_kept():
    import logging
    records = []
    h = logging.Handler()
    h.emit = lambda r: records.append(r.getMessage())
    logger = logging.getLogger(T.log.name)
    logger.addHandler(h)
    old = logger.level
    logger.setLevel(logging.DEBUG)
    try:
        t, _ = dictation_talk([T.ToolCall("dictate", {"text": WORDS})])
        t.answer(SAID)
        now = [1000.0]
        t2, _ = dictation_talk([T.ToolCall("dictate", {})], clock=lambda: now[0])
        t2.listen = lambda: True
        t2.answer("Hey Volt, take a message")
        t2.dictated("the secret launch date is friday")
    finally:
        logger.removeHandler(h)
        logger.setLevel(old)
    log_text = "\n".join(records)
    assert "radar freezes" not in log_text and "secret launch" not in log_text, log_text
    assert "dictated 7 words" in log_text and "dictated 6 words" in log_text, log_text
    assert t.history == [] and t2.history == []


def test_dictation_skips_show_and_weather_fallback():
    t, sent = dictation_talk([T.ToolCall("show", {"page": "weather"}),
                              T.ToolCall("dictate", {"text": "it is cold outside"})])
    t.answer("Hey Volt, tell Claude it is cold outside")
    last = states(sent)[-1]
    assert t.typer.got == ["it is cold outside"] and "show" not in last
    assert len(t.chat.calls) == 1


def test_asks_for_message():
    # Replies the shared model gave when it understood dictation but didn't call the tool.
    for a in ["Yes. What would you like me to type?", "Sure, what should I type?",
              "Okay, what would you like to say to Claude?", "What should I tell LangChat?",
              "I've opened Claude. What would you like me to say?", "What's the message?",
              "I'm ready when you are.",
              "I can do that for you. Please tell me what you would like to say and I will "
              "send it to Claude.",
              "I can help with that. Please tell me the message you would like me to send.",
              "I can certainly do that. Just tell me exactly what you would like me to type.",
              "I'm ready to type it into the open app on your PC. Go ahead and tell me what "
              "you want to send to Clyde."]:
        assert T.asks_for_message(a), a
    for a in ["Hey! What's up?", "What would you like to know?", "It's 56°F and clear.",
              "What would you like me to tell you about?", "Go ahead and check the radar page.",
              "I can type messages for you and check the weather.", "The radar is ready.",
              "Tell me what you think of the new case.",
              "", None]:
        assert not T.asks_for_message(a), a


def test_a_reply_asking_for_the_message_starts_listen_mode():
    t, sent = make_talk(show_chat([T.ToolCall("show", {"page": "controls"}),
                                   "Okay, what would you like to say to Claude?"], []))
    t.listen = lambda: True
    assert t.answer("I want to send a message to Claude.") is None
    last = states(sent)[-1]
    assert last["state"] == "dictate" and "show" not in last and t._dictating is not None
    assert t.history == []
    t2, sent2 = make_talk(fake_chat(["What would you like me to type?"]))
    t2.listen = lambda: True
    assert t2.answer("Hey, we'll turn it on", woke=False) == T.NO_WAKE_MSG   # false wake: no
    assert t2._dictating is None


def test_an_empty_answer_is_asked_once_more():
    calls = []
    replies = [[], ["It's noon."]]
    def chat(url, model, msgs, keep_alive, tools=None):
        calls.append(tools)
        return iter(replies[len(calls) - 1])
    t, sent = make_talk(chat)
    assert t.answer("What time is it?") == "It's noon."
    assert len(calls) == 2 and calls[1] is not None        # same tools the second time
    calls.clear()
    replies[:] = [[], [T.ToolCall("dictate", {})]]
    t.listen = lambda: True
    assert t.answer("Take a message for Claude.") is None and t._dictating is not None
    calls.clear()
    replies[:] = [[], []]                                   # asked once more only
    assert t.answer("Hello?") == "Hmm, I've got nothing for that one." and len(calls) == 2


def test_nothing_said_is_logged():
    import logging
    records = []
    h = logging.Handler()
    h.emit = lambda r: records.append(r.getMessage())
    logger = logging.getLogger(T.log.name)
    logger.addHandler(h)
    old = logger.level
    logger.setLevel(logging.DEBUG)
    try:
        t, _ = make_talk(fake_chat(["It's noon."]))
        t.answer("What time is it in the secret meeting room?")
        t2, _ = make_talk(fake_chat([]))                 # empty, asked again
        t2.answer("Tell me about the secret meeting room")
    finally:
        logger.removeHandler(h)
        logger.setLevel(old)
    text = "\n".join(records)
    assert "secret" not in text, text
    assert "<9 words> -> \"It's noon.\"" in text or "<9 words> -> 'It's noon.'" in text, text
    assert T.said("  a b  c ") == "<3 words>" and T.said(None) == "<0 words>"


if __name__ == "__main__":
    tests = [(n, fn) for n, fn in sorted(globals().items()) if n.startswith("test_")]
    for name, fn in tests:
        fn()
        print("ok  ", name)
    print(f"{len(tests)} passed")
