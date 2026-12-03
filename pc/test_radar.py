"""Tests for radar.py. No network: tiles and the frame list are faked.
Run with  python test_radar.py"""

import io
import json
import tempfile

import radar as R
from PIL import Image


def test_world_px_and_tiles():
    x, y = R.world_px(0, 0, 0)
    assert (x, y) == (128, 128)
    x, y = R.world_px(0, 180, 1)
    assert x == 512
    # a window straddling the antimeridian wraps x
    tiles = R.window_tiles(-100, 0, 200, 100, 1)
    assert sorted((tx, ty) for tx, ty, _, _ in tiles) == [(0, 0), (1, 0)]
    assert (1, 0, -156, 0) in tiles
    # rows off the map are dropped
    assert all(ty >= 0 for _, ty, _, _ in R.window_tiles(0, -300, 10, 310, 1))


def test_parse_query():
    q = {"lat": ["51.5072"], "lon": ["-0.1276"], "view": ["regional"]}
    assert R.parse_query(q) == (51.507, -0.128, "regional")
    assert R.parse_query({"lat": ["1"], "lon": ["2"]}) == (1.0, 2.0, "local")
    assert R.parse_query({"lat": ["91"], "lon": ["2"]}) is None
    assert R.parse_query({"lat": ["x"], "lon": ["2"]}) is None
    assert R.parse_query({"lat": ["1"]}) is None
    assert R.parse_query({"lat": ["1"], "lon": ["2"], "view": ["huge"]}) is None


def test_frames_from_index():
    idx = {"radar": {"past": [{"time": i, "path": f"/p{i}"} for i in range(13)] + [{"time": "bad"}]}}
    fr = R.frames_from_index(idx)
    assert [f["time"] for f in fr] == list(range(6, 13))
    assert R.frames_from_index({}) == [] and R.frames_from_index(None) == []


def _png(color, mode="RGBA"):
    buf = io.BytesIO()
    Image.new(mode, (R.TILE, R.TILE), color).save(buf, "PNG")
    return buf.getvalue()


def test_image_is_display_sized_jpeg_and_cached():
    calls = {"maps": 0, "radar": 0, "osm": 0}
    index = {"host": "https://h", "radar": {"past": [{"time": 100, "path": "/a"}, {"time": 200, "path": "/b"}]}}

    def fetch(url):
        if url == R.MAPS_URL:
            calls["maps"] += 1
            return json.dumps(index).encode()
        if "openstreetmap" in url:
            calls["osm"] += 1
            return _png((240, 240, 240), "RGB")
        calls["radar"] += 1
        if "/2/" not in url.split("/256/")[1]:
            raise OSError("unexpected url " + url)
        return _png((0, 0, 255, 128))

    t = {"now": 0.0}
    with tempfile.TemporaryDirectory() as d:
        r = R.Radar(d, fetch=fetch, clock=lambda: t["now"])
        r._prerender = lambda *a: None          # keep the test single-threaded
        out = r.index(51.5, -0.1, "local")
        assert out == {"ok": True, "view": "local", "frames": [{"time": 100}, {"time": 200}]}
        jpg = r.image(200, 51.5, -0.1, "local")
        im = Image.open(io.BytesIO(jpg))
        assert im.format == "JPEG" and im.size == R.SIZE
        n = dict(calls)
        assert r.image(200, 51.5, -0.1, "local") == jpg and calls == n       # cached
        assert r.image(999, 51.5, -0.1, "local") is None                    # not a frame
        # OSM tiles are kept on disk: a fresh Radar on the same folder fetches none
        r2 = R.Radar(d, fetch=fetch, clock=lambda: t["now"])
        r2._prerender = lambda *a: None
        r2.index(51.5, -0.1, "local")
        osm = calls["osm"]
        r2.image(100, 51.5, -0.1, "local")
        assert calls["osm"] == osm
        # the frame list is re-read only every INDEX_SECONDS
        maps = calls["maps"]
        r2.index(51.5, -0.1, "local")
        assert calls["maps"] == maps
        t["now"] += R.INDEX_SECONDS
        r2.index(51.5, -0.1, "local")
        assert calls["maps"] == maps + 1


def test_recolour_rain_green_to_red_snow_kept():
    assert len(R._hex_colours(R.UB_RAIN)) == 85 and len(R._hex_colours(R.UB_SNOW)) == 87
    light, heavy = (0x88, 0xdd, 0xee, 255), (0xff, 0x44, 0x00, 255)     # 15 and 45 dBZ
    snow, odd = (0x98, 0xd8, 0xff, 255), (1, 2, 3, 255)
    noise = (0x63, 0x61, 0x59, 0x14)                                    # -10 dBZ
    img = Image.new("RGBA", (5, 1))
    img.putdata([light, heavy, snow, odd, noise])
    out = list(R.recolour(img).getdata())
    r, g, b, a = out[0]
    assert g > r and g > b and a == 255                 # light rain is green
    assert out[1] == (255, 90, 0, 255)                  # heavy rain on the orange stop
    assert out[2] == snow and out[3] == odd             # snow and unknown colours kept
    assert out[4][3] == 0                               # below 5 dBZ is not drawn
    assert R.rain_colour(80) == (255, 255, 255, 255) and R.rain_colour(4) == (0, 0, 0, 0)


def test_index_reports_a_failed_fetch():
    def fetch(url):
        raise OSError("down")
    with tempfile.TemporaryDirectory() as d:
        out = R.Radar(d, fetch=fetch).index(1, 2, "local")
    assert out["ok"] is False and "unavailable" in out["message"]


def test_missing_radar_tile_is_just_no_rain():
    index = {"radar": {"past": [{"time": 1, "path": "/a"}]}}

    def fetch(url):
        if url == R.MAPS_URL:
            return json.dumps(index).encode()
        if "openstreetmap" in url:
            return _png((0, 0, 0), "RGB")
        raise OSError("404")
    with tempfile.TemporaryDirectory() as d:
        r = R.Radar(d, fetch=fetch)
        r._prerender = lambda *a: None
        r.index(10, 10, "regional")
        assert Image.open(io.BytesIO(r.image(1, 10, 10, "regional"))).size == R.SIZE


if __name__ == "__main__":
    tests = [(n, fn) for n, fn in sorted(globals().items()) if n.startswith("test_")]
    for name, fn in tests:
        fn()
        print("ok  ", name)
    print(f"{len(tests)} passed")
