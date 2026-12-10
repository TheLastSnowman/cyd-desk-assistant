"""Tests for talk.py. No Ollama and no display: a fake model and a list of packets.
Run with  python test_talk.py"""

import http.server
import json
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
    assert tools1 == [T.LOOK_TOOL] and tools2 is None          # no second look
    assert T.CAMERA in msgs1[0]["content"]
    assert msgs2[-2]["tool_calls"][0]["function"]["name"] == "look"
    photo = msgs2[-1]
    assert photo["role"] == "tool" and photo["images"] == ["anBlZw=="]   # base64 of b"jpeg"
    assert [m["state"] for m in states(sent)][:2] == ["thinking", "looking"]
    assert t.history[-1][:2] == ("What am I holding?", "A red mug.")   # text only, no photo


def test_no_camera_no_tool():
    chat = camera_chat(["Paris."], [])
    t, _ = make_talk(chat)                       # look is None: no XIAO
    assert t.answer("Capital of France?") == "Paris."
    msgs, tools = chat.calls[0]
    assert tools is None and T.CAMERA not in msgs[0]["content"]
    t.look = lambda: b"x"
    t.camera = lambda: False                     # a XIAO was set up but isn't connected
    t.answer("Again?")
    assert chat.calls[1][1] is None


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


if __name__ == "__main__":
    tests = [(n, fn) for n, fn in sorted(globals().items()) if n.startswith("test_")]
    for name, fn in tests:
        fn()
        print("ok  ", name)
    print(f"{len(tests)} passed")
