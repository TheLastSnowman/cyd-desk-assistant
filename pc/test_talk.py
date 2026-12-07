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
    def chat(url, model, messages, keep_alive):
        chat.messages = messages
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

    def chat(url, model, messages, keep_alive):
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


if __name__ == "__main__":
    tests = [(n, fn) for n, fn in sorted(globals().items()) if n.startswith("test_")]
    for name, fn in tests:
        fn()
        print("ok  ", name)
    print(f"{len(tests)} passed")
