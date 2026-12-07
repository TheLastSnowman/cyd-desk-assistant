"""Tests for talk.py. No Ollama and no display: a fake model and a list of packets.
Run with  python test_talk.py"""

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


if __name__ == "__main__":
    tests = [(n, fn) for n, fn in sorted(globals().items()) if n.startswith("test_")]
    for name, fn in tests:
        fn()
        print("ok  ", name)
    print(f"{len(tests)} passed")
