"""Tests for voice.py. No microphone, no Whisper: a fake transcriber, and a real
socket to a local server for the handshake and framing.
Run with  python test_voice.py"""

import json
import socket
import struct
import time

import voice as V

TOKEN = "test-token-123456"


def test_auth():
    nonce = "ab" * 16
    mac = V.auth_mac(TOKEN, nonce)
    assert V.check_auth(TOKEN, nonce, f"AUTH {mac}".encode())
    assert V.check_auth(TOKEN, nonce, f"AUTH {mac}\r".encode())
    assert not V.check_auth(TOKEN, "cd" * 16, f"AUTH {mac}".encode())
    assert not V.check_auth("other-token-1234", nonce, f"AUTH {mac}".encode())
    assert not V.check_auth(TOKEN, nonce, b"AUTH nothex")
    assert not V.check_auth(TOKEN, nonce, b"")


def test_frames_split_and_joined():
    data = V.encode_frame("S", {"rate": 16000}) + V.encode_frame("A", b"\x01\x02" * 50) + V.encode_frame("E")
    r = V.FrameReader()
    got = []
    for i in range(0, len(data), 7):        # arrives in awkward pieces
        got += r.feed(data[i:i + 7])
    assert [k for k, _ in got] == ["S", "A", "E"]
    assert json.loads(got[0][1]) == {"rate": 16000}
    assert got[1][1] == b"\x01\x02" * 50 and got[2][1] == b""
    assert r.buf == bytearray()


def test_frames_rejected():
    for bad in (b"Z" + struct.pack(">I", 0), b"A" + struct.pack(">I", V.MAX_FRAME + 1)):
        try:
            V.FrameReader().feed(bad)
        except V.ProtocolError:
            continue
        raise AssertionError(f"accepted {bad!r}")


def test_parse_json():
    assert V.parse_json(b'{"a": 1}') == {"a": 1}
    assert V.parse_json(b"") == {}
    assert V.parse_json(b"[1]") == {}
    assert V.parse_json(b"\xff") == {}
    assert V.parse_json(b"{oops") == {}


def test_strip_wake():
    assert V.strip_wake("Hey Volt, what time is it?") == "What time is it?"
    assert V.strip_wake("hey bolt what am I holding") == "What am I holding"
    assert V.strip_wake("Hey, vault. Turn on VR.") == "Turn on VR."
    assert V.strip_wake("  Hey Volt.  ") == ""
    assert V.strip_wake("What's the weather") == "What's the weather"
    assert V.strip_wake("Hey voltage meter") == "Hey voltage meter"   # not the wake phrase
    assert V.strip_wake("") == ""


def test_utterance_cap_and_rate():
    u = V.Utterance(16000)
    u.add(b"\x00" * (16000 * 2 * (V.MAX_UTTERANCE_S + 5)))
    assert u.seconds == V.MAX_UTTERANCE_S
    assert V.Utterance("fast").rate == V.RATE and V.Utterance(4000).rate == V.RATE
    odd = V.Utterance(16000)
    odd.limit = 5
    odd.add(b"\x01" * 9)
    assert len(odd.pcm) == 4                 # never half a sample


class FakeTranscriber:
    model_name = "fake"

    def __init__(self, text="Hey Volt, what's on my desk?"):
        self.text, self.calls = text, []

    def transcribe(self, pcm, rate=V.RATE):
        self.calls.append((len(pcm), rate))
        return self.text


def test_hub_heard():
    prompts = []
    hub = V.VoiceHub(FakeTranscriber(), on_prompt=lambda t, s: prompts.append(t))
    sent = []
    send = sent.append          # one bound method: detach matches it by identity
    hub.attach("1.2.3.4", send)
    short = V.Utterance()
    short.add(b"\x00" * 3000)                # under 0.3 s: ignored
    assert hub.heard(short) is None and not prompts
    u = V.Utterance()
    u.add(b"\x00" * 32000)
    assert hub.heard(u) == "What's on my desk?"
    assert prompts == ["What's on my desk?"]
    assert hub.last["text"] == "What's on my desk?" and hub.last["audio_s"] == 1.0
    kind, payload = V.FrameReader().feed(sent[-1])[0]
    assert kind == "T" and json.loads(payload) == {"kind": "heard", "text": "What's on my desk?"}
    hub.detach(send)
    assert hub.view() == {"ok": True, "connected": False, "last": hub.last}
    assert hub.send("T", {}) is False


def test_link_end_to_end():
    fake = FakeTranscriber("hey volt turn on VR")
    hub = V.VoiceHub(fake)
    server = V.VoiceServer(("127.0.0.1", 0), V.make_voice_handler(TOKEN, hub))
    import threading
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        s = socket.create_connection(server.server_address, timeout=5)
        f = s.makefile("rb")
        nonce = f.readline().split()[1].decode()
        s.sendall(f"AUTH {V.auth_mac(TOKEN, nonce)}\n".encode())
        assert f.readline() == b"OK\n"
        s.sendall(V.encode_frame("H", {"fw": "test"}) + V.encode_frame("S", {"rate": 16000, "wake": "hey volt"})
                  + V.encode_frame("A", b"\x00" * 16000) + V.encode_frame("A", b"\x00" * 16000)
                  + V.encode_frame("E", {"reason": "silence"}))
        r, frames = V.FrameReader(), []
        while not any(k == "T" for k, _ in frames):
            frames += r.feed(s.recv(4096))
        t = [json.loads(p) for k, p in frames if k == "T"][0]
        assert t == {"kind": "heard", "text": "Turn on VR"}
        assert fake.calls == [(32000, 16000)]
        assert hub.connected == "127.0.0.1"
        f.close()                            # the file wrapper holds the socket open too
        s.close()
        for _ in range(50):
            if hub.connected is None:
                break
            time.sleep(0.02)
        assert hub.connected is None
    finally:
        server.shutdown()
        server.server_close()


def test_snapshot():
    hub = V.VoiceHub(FakeTranscriber())
    assert hub.snapshot(timeout=0.1) is None            # no XIAO connected
    import threading
    sent = []

    def xiao(data):                                     # answers each request on another thread
        sent.append(data)
        pid = json.loads(data[5:])["id"]       # PC -> XIAO frames: FrameReader only takes the other way
        reply = {2: b"", 3: b"jpeg-3"}.get(pid, b"jpeg")   # id 1 went unsent
        if pid == 4:                                    # a stale photo first, then the right one
            threading.Timer(0.02, hub.photo, [struct.pack(">I", 3) + b"old"]).start()
        if pid != 5:                                    # 5 never answers
            threading.Timer(0.05, hub.photo, [struct.pack(">I", pid) + reply]).start()

    hub.attach("10.0.0.9", xiao)
    assert hub.snapshot(timeout=2) is None              # 2: no camera (empty photo)
    assert hub.snapshot(timeout=2) == b"jpeg-3"
    assert hub.snapshot(timeout=2) == b"jpeg"           # 4: ignored the stale one
    t = time.monotonic()
    assert hub.snapshot(timeout=0.2) is None            # 5: timed out
    assert time.monotonic() - t < 1
    assert [d[:1] for d in sent] == [b"P"] * 4
    hub.photo(b"\x00")                                  # too short: ignored, no crash


def test_rotate_jpeg():
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (64, 32), "red").save(buf, "JPEG")
    jpeg = buf.getvalue()
    assert Image.open(io.BytesIO(V.rotate_jpeg(jpeg, 90))).size == (32, 64)
    assert Image.open(io.BytesIO(V.rotate_jpeg(jpeg, -90))).size == (32, 64)
    assert V.rotate_jpeg(jpeg, 0) is jpeg and V.rotate_jpeg(jpeg, 45) is jpeg
    assert V.rotate_jpeg(jpeg, "90") is jpeg               # a typo in the config: left alone
    assert V.rotate_jpeg(b"not a jpeg", 90) == b"not a jpeg"

def test_link_bad_auth_closes():
    hub = V.VoiceHub(FakeTranscriber())
    server = V.VoiceServer(("127.0.0.1", 0), V.make_voice_handler(TOKEN, hub))
    import threading
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        s = socket.create_connection(server.server_address, timeout=5)
        f = s.makefile("rb")
        f.readline()
        s.sendall(b"AUTH " + b"0" * 64 + b"\n")
        assert f.readline() == b""           # closed, no OK
        assert hub.connected is None
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    tests = [(n, fn) for n, fn in sorted(globals().items()) if n.startswith("test_")]
    for name, fn in tests:
        fn()
        print("ok  ", name)
    print(f"{len(tests)} passed")
