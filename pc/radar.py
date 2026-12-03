"""Weather radar for the display's Clock > Radar tab: RainViewer radar over a darkened
OpenStreetMap base map, cropped to the display and sent as small JPEGs.

The display asks for the frame list, then each frame:
    GET /api/radar?lat=..&lon=..&view=local|regional   -> {"ok", "view", "frames": [{"time"}]}
    GET /api/radar/<time>.jpg?lat=..&lon=..&view=...    -> image/jpeg, SIZE pixels

Sources, both free with no key, both credited on the image:
  - RainViewer (https://www.rainviewer.com/api.html): the last two hours of radar in
    10-minute frames. The free tier serves zoom 7 at most ("Zoom Level Not Supported"
    tiles above that), so the local view is zoom-7 radar scaled up.
    Its free tier also ignores the colour scheme in the URL and always sends "Universal
    Blue", where light rain is a blue that is hard to see on the dark map, so rain is
    recoloured here to the usual green-yellow-red scale (see recolour()).
  - OpenStreetMap tiles, inverted and tinted dark to sit with the display's theme. Their
    tile policy asks for light use, an identifying User-Agent and caching: the map never
    changes here, so each tile is fetched once and kept in radar_cache/ for good.

Needs Pillow. Without it /api/radar answers {"ok": false, "message": ...}.
"""

import io
import json
import math
import threading
import time
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

try:
    from PIL import Image, ImageDraw, ImageFont, ImageOps
except ImportError:      # the rest of the listener works without it
    Image = None

TILE = 256
SIZE = (320, 178)                       # the display's area above the sub-tab strip
VIEWS = {"local": 8, "regional": 6}     # zoom: ~150 km and ~600 km across at mid latitudes
RADAR_MAX_ZOOM = 7
FRAMES = 7                              # the last hour, 10 minutes apart
INDEX_SECONDS = 300                     # re-read the frame list at most this often
MAPS_URL = "https://api.rainviewer.com/public/weather-maps.json"
OSM_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
USER_AGENT = "cyd-desk-assistant/1.0 (personal desk display; tiles cached)"
CREDIT = "RainViewer | (c) OpenStreetMap"

# RainViewer's "Universal Blue" colours as RGBA hex, one per dBZ from UB_FIRST_DBZ up,
# from https://www.rainviewer.com/files/rainviewer_api_colors_table.csv. Every coloured
# pixel in a sample of tiles matched one of these exactly.
UB_FIRST_DBZ = -10
UB_RAIN = (
    "6361591466635a1969665c1e6c685d246f6b5f29726e612e75706234787364397c75653e7f786744"
    "827b6949857d6a4e88806c548b826d598e856f5e928871649e93756eaa9e7978b6a97e82c2b4828c"
    "cec08796d2c48ba0d6c88faadacc93b4ded097be88ddeeff6cd1ebff51c5e8ff36bae5ff1baee2ff"
    "00a3e0ff009ad5ff0091caff0088bfff007fb4ff0077aaff0070a3ff00699cff006295ff005b8eff"
    "005588ff005180ff004e78ff004a70ff004768ffffee00ffffe000ffffd200ffffc500ffffb700ff"
    "ffaa00ffff9f00ffff9500ffff8b00ffff8100ffff4400fff23600ffe62800ffd91b00ffcd0d00ff"
    "c10000ffa80000ff8f0000ff760000ff5d0000ffffaaffffff9fffffff95ffffff8bffffff81ffff"
    "ff77ffffff6cffffff62ffffff58ffffff4effffffffffffffffffffffffffffffffffffffffffff"
    "ffffffffffffffffffffffffffffffffffffffff"
)
UB_SNOW = (     # snow keeps these white-to-blue colours: rain never uses them
    "cfffff00ceffff0ccdffff19ccffff26cbffff33cbffff3fcaffff4cc9ffff59c8ffff66c7ffff72"
    "c7ffff7fc6ffff8cc5ffff99c4ffffa5c3ffffb2c3ffffbfc2ffffccc1ffffd8c0ffffe5bffffff2"
    "bfffffffb8f8ffffb2f2ffffabebffffa5e5ffff9fdfffff98d8ffff92d2ffff8bcbffff85c5ffff"
    "7fbfffff78b8ffff72b2ffff6babffff65a5ffff5f9fffff5b9bffff5898ffff5595ffff5292ffff"
    "4f8fffff4b8bffff4888ffff4585ffff4282ffff3f7fffff3b7bffff3878ffff3575ffff3272ffff"
    "2f6fffff2b6bffff2868ffff2565ffff2262ffff1f5fffff1b5bffff1858ffff1555ffff1252ffff"
    "0f4fffff0c4bffff0948ffff0645ffff0242ffff003fffff003bffff0038ffff0035ffff0032ffff"
    "002fffff002bffff0028ffff0025ffff0022ffff001fffff001bffff0018ffff0015ffff0012ffff"
    "000fffff000cffff0009ffff0006ffff0002ffff0000ffff0000ffff"
)
# The colours rain is drawn in: (dBZ, RGBA), blended between stops. Below the first stop
# nothing is drawn (it rarely reaches the ground); the faint end fades in.
RAIN_SCALE = [
    (5, (60, 170, 60, 0)), (12, (70, 200, 70, 150)), (15, (80, 220, 80, 255)),
    (25, (20, 165, 20, 255)), (34, (0, 110, 0, 255)),                       # greens
    (35, (255, 235, 0, 255)), (40, (255, 170, 0, 255)), (45, (255, 90, 0, 255)),
    (50, (225, 0, 0, 255)), (55, (150, 0, 0, 255)),                         # yellow to red
    (60, (235, 0, 235, 255)), (65, (150, 70, 230, 255)), (70, (255, 255, 255, 255)),
]


def http_get(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def world_px(lat, lon, z):
    """Web-Mercator pixel position of (lat, lon) at zoom z, as floats."""
    n = TILE * 2 ** z
    lat = max(-85.0, min(85.0, lat))
    x = (lon + 180) / 360 * n
    y = (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n
    return x, y


def window_tiles(left, top, w, h, z):
    """Tiles covering the pixel window (left, top, w, h) at zoom z: [(tx, ty, ox, oy)],
    with (ox, oy) where the tile's corner lands in the window. x wraps round the world;
    rows off the top or bottom of the map are left out."""
    n = 2 ** z
    out = []
    for ty in range(math.floor(top / TILE), math.floor((top + h - 1) / TILE) + 1):
        if not 0 <= ty < n:
            continue
        for tx in range(math.floor(left / TILE), math.floor((left + w - 1) / TILE) + 1):
            out.append((tx % n, ty, tx * TILE - left, ty * TILE - top))
    return out


def parse_query(params):
    """(lat, lon, view) from a parsed query string, or None if anything is off."""
    try:
        lat = float(params["lat"][0])
        lon = float(params["lon"][0])
    except (KeyError, IndexError, ValueError):
        return None
    view = params.get("view", ["local"])[0]
    if not (-85 <= lat <= 85 and -180 <= lon <= 180) or view not in VIEWS:
        return None
    return round(lat, 3), round(lon, 3), view


def frames_from_index(index, count=FRAMES):
    """The newest `count` past radar frames from weather-maps.json: [{"time", "path"}]."""
    past = ((index or {}).get("radar") or {}).get("past") or []
    good = [f for f in past if isinstance(f, dict) and isinstance(f.get("time"), int)
            and isinstance(f.get("path"), str)]
    return good[-count:]


class Radar:
    def __init__(self, cache_dir, fetch=http_get, clock=time.time):
        self.cache_dir = Path(cache_dir)
        self.fetch, self.clock = fetch, clock
        self.host = "https://tilecache.rainviewer.com"
        self.frames = []
        self.index_at = None
        self.bases = {}                       # (lat, lon, view) -> RGB base map
        self.images = OrderedDict()           # (time, lat, lon, view) -> JPEG bytes
        self.lock = threading.Lock()

    # -- frame list --------------------------------------------------------------
    def frame_list(self):
        now = self.clock()
        if self.index_at is None or now - self.index_at >= INDEX_SECONDS:
            index = json.loads(self.fetch(MAPS_URL))
            self.host = index.get("host") or self.host
            self.frames = frames_from_index(index)
            self.index_at = now
        return self.frames

    # -- tiles -------------------------------------------------------------------
    def _osm_tile(self, z, x, y):
        path = self.cache_dir / "osm" / str(z) / str(x) / f"{y}.png"
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(self.fetch(OSM_URL.format(z=z, x=x, y=y)))
        return Image.open(path).convert("RGB")

    def _radar_tile(self, frame_path, z, x, y):
        try:
            data = self.fetch(f"{self.host}{frame_path}/{TILE}/{z}/{x}/{y}/2/1_1.png")
        except OSError:
            return None                      # a missing tile is just no rain drawn
        return recolour(Image.open(io.BytesIO(data)).convert("RGBA"))

    def _stitch(self, tile, z, cx, cy, w, h, mode):
        """A w x h canvas centred on world pixel (cx, cy) at zoom z."""
        left, top = math.floor(cx - w / 2), math.floor(cy - h / 2)
        canvas = Image.new(mode, (w, h))
        spots = window_tiles(left, top, w, h, z)
        with ThreadPoolExecutor(8) as pool:      # tiles one at a time took 2-5 s a frame
            tiles = list(pool.map(lambda s: tile(z, s[0], s[1]), spots))
        for (tx, ty, ox, oy), t in zip(spots, tiles):
            if t is not None:
                canvas.paste(t, (ox, oy))
        return canvas

    def base_map(self, lat, lon, view):
        key = (lat, lon, view)
        if key not in self.bases:
            z = VIEWS[view]
            cx, cy = world_px(lat, lon, z)
            osm = self._stitch(self._osm_tile, z, cx, cy, *SIZE, "RGB")
            self.bases[key] = darken(osm)
        return self.bases[key]

    def radar_layer(self, frame_path, lat, lon, view):
        z = VIEWS[view]
        rz = min(z, RADAR_MAX_ZOOM)
        f = 2 ** (z - rz)
        cx, cy = world_px(lat, lon, rz)
        w, h = math.ceil(SIZE[0] / f) + 2, math.ceil(SIZE[1] / f) + 2
        tile = lambda tz, tx, ty: self._radar_tile(frame_path, tz, tx, ty)
        layer = self._stitch(tile, rz, cx, cy, w, h, "RGBA")
        if f == 1:
            return layer.crop((1, 1, 1 + SIZE[0], 1 + SIZE[1]))
        # Scale up, then crop so (lat, lon) lands in the middle as on the base map.
        layer = layer.resize((w * f, h * f), Image.BILINEAR)
        ox = round((cx - math.floor(cx - w / 2)) * f - SIZE[0] / 2)
        oy = round((cy - math.floor(cy - h / 2)) * f - SIZE[1] / 2)
        return layer.crop((ox, oy, ox + SIZE[0], oy + SIZE[1]))

    # -- what the endpoints return -------------------------------------------------
    def index(self, lat, lon, view):
        if Image is None:
            return {"ok": False, "message": "Install Pillow on the PC for radar"}
        try:
            with self.lock:
                frames = self.frame_list()
        except (OSError, ValueError) as e:
            return {"ok": False, "message": f"Radar unavailable ({type(e).__name__})"}
        # Render them in the background, newest first, so the display's requests that
        # follow find them ready.
        threading.Thread(target=self._prerender, args=([f["time"] for f in frames][::-1], lat, lon, view),
                         daemon=True).start()
        return {"ok": True, "view": view, "frames": [{"time": f["time"]} for f in frames]}

    def _prerender(self, times, lat, lon, view):
        for t in times:
            try:
                self.image(t, lat, lon, view)
            except Exception:                   # noqa: BLE001 - the display's own request will report it
                return

    def image(self, t, lat, lon, view):
        """JPEG bytes of frame `t`, or None if it isn't in the current list."""
        if Image is None:
            return None
        key = (t, lat, lon, view)
        with self.lock:
            if key in self.images:
                self.images.move_to_end(key)
                return self.images[key]
            frame = next((f for f in self.frames if f["time"] == t), None)
            if frame is None:
                return None
            img = compose(self.base_map(lat, lon, view),
                          self.radar_layer(frame["path"], lat, lon, view))
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=80)
            self.images[key] = buf.getvalue()
            while len(self.images) > 4 * FRAMES:
                self.images.popitem(last=False)
            return self.images[key]


def rain_colour(dbz):
    """RGBA for rain of strength `dbz` on RAIN_SCALE; clear below its first stop."""
    if dbz < RAIN_SCALE[0][0]:
        return (0, 0, 0, 0)
    for (d0, c0), (d1, c1) in zip(RAIN_SCALE, RAIN_SCALE[1:]):
        if dbz < d1:
            f = (dbz - d0) / (d1 - d0)
            return tuple(round(a + (b - a) * f) for a, b in zip(c0, c1))
    return RAIN_SCALE[-1][1]


def _hex_colours(s):
    return [tuple(bytes.fromhex(s[i:i + 8])) for i in range(0, len(s), 8)]


def _recolour_map():
    """Universal Blue colour -> the colour drawn. Where the table repeats a colour (the
    top of the scale) the lowest dBZ wins."""
    m = {}
    for i, c in enumerate(_hex_colours(UB_RAIN)):
        m.setdefault(c, rain_colour(UB_FIRST_DBZ + i))
    for c in _hex_colours(UB_SNOW):
        m.setdefault(c, c)
    return m


RECOLOUR = _recolour_map()


def recolour(img):
    """A RainViewer Universal Blue RGBA tile with rain redrawn green to red. Colours not
    in the table are left alone."""
    img.putdata([RECOLOUR.get(p, p) for p in img.getdata()])
    return img


def darken(img):
    """OSM's light map turned dark: greyscale, inverted, toned down and tinted blue-grey,
    so land is near-black, water a little lighter and roads faint."""
    g = ImageOps.invert(ImageOps.grayscale(img))
    g = g.point(lambda v: 14 + v * 0.55)
    return ImageOps.colorize(g, black=(10, 12, 18), white=(150, 160, 185))


def compose(base, radar):
    img = base.convert("RGBA")
    img.alpha_composite(radar)
    d = ImageDraw.Draw(img)
    cx, cy = SIZE[0] // 2, SIZE[1] // 2
    d.ellipse((cx - 4, cy - 4, cx + 4, cy + 4), outline=(255, 255, 255), width=2)
    font = ImageFont.load_default()
    x0, y0, x1, y1 = d.textbbox((0, 0), CREDIT, font=font)
    tw, th = x1 - x0, y1 - y0
    d.rectangle((SIZE[0] - tw - 6, SIZE[1] - th - 6, SIZE[0], SIZE[1]), fill=(0, 0, 0))
    d.text((SIZE[0] - tw - 3 - x0, SIZE[1] - th - 3 - y0), CREDIT, font=font, fill=(170, 170, 180))
    return img.convert("RGB")
