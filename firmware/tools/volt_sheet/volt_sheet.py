"""Volt's style sheet: every growth stage, paint, head, neck and gear item, holiday look,
weather outfit and mood, drawn by the firmware's own volt::draw() and laid out on one page.

It cuts the Volt drawing code out of firmware/src/main.cpp, compiles it for the PC with a
stand-in for TFT_eSprite (volt::draw only ever calls fillRect), renders each look to an
image, and builds volt-styles.png and volt-styles.pdf next to this script.

    python -m pip install ziglang pillow
    python firmware/tools/volt_sheet/volt_sheet.py
"""
import re
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
FW = HERE.parent.parent
MAIN = FW / "src" / "main.cpp"
BUILD = HERE / "build"
OUT_PNG = HERE / "volt-styles.png"
OUT_PDF = HERE / "volt-styles.pdf"


def block(src, start, end):
    """The lines from the one matching regex `start` up to (not including) `end`'s."""
    lines = src.splitlines()
    i = next(n for n, l in enumerate(lines) if re.match(start, l))
    j = next(n for n in range(i + 1, len(lines)) if re.match(end, lines[n]))
    return "\n".join(lines[i:j]) + "\n"


def ids(src, table):
    """A firmware id table, e.g. HEAD_IDS: the item ids in enum order."""
    body = re.search(table + r"\[[A-Z_]+\]\s*=\s*\{([^}]*)\}", src).group(1)
    return re.findall(r'"([^"]*)"', body)


def closet():
    """The PC's item table (pc/pet.py): id -> (name, XP), and the growth stages."""
    sys.path.insert(0, str(FW.parent / "pc"))
    import pet
    return {i: (name, need) for i, _, name, need in pet.ITEMS}, pet.STAGES


HARNESS_TOP = r"""
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <cmath>
#include <ctime>
#include <vector>
#include <algorithm>
#include "config.h"
#include "volt_sprite.h"
template <class T, class L, class H> T constrain(T v, L lo, H hi) { return v < lo ? (T)lo : v > hi ? (T)hi : v; }
static long random(long n) { return n > 0 ? rand() % n : 0; }
static long random(long a, long b) { return b > a ? a + rand() % (b - a) : a; }
static uint32_t millis() { return 0; }
using std::min; using std::max;
struct FakeTft {
  uint16_t color565(uint8_t r, uint8_t g, uint8_t b) { return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3); }
  uint8_t color16to8(uint16_t c) { return ((c & 0xE000) >> 8) | ((c & 0x0700) >> 6) | ((c & 0x0018) >> 3); }
  uint16_t color8to16(uint8_t c) {
    static const uint8_t b2[4] = {0, 10, 21, 31}, rg[8] = {0, 4, 9, 13, 18, 22, 27, 31};
    static const uint8_t g6[8] = {0, 9, 18, 27, 36, 45, 54, 63};
    return (rg[c >> 5] << 11) | (g6[(c >> 2) & 7] << 5) | b2[c & 3];
  }
} tft;
static bool swapRB = false;
// The pet sprites are 8-bit (RGB332) on the display: store what they would show.
struct TFT_eSprite {
  int w, h; std::vector<uint16_t> px;
  TFT_eSprite(int w_, int h_, uint16_t bg) : w(w_), h(h_), px(w_ * h_, bg) {}
  void fillRect(int x, int y, int rw, int rh, uint16_t c) {
    c = tft.color8to16(tft.color16to8(c));
    for (int j = std::max(y, 0); j < std::min(y + rh, h); j++)
      for (int i = std::max(x, 0); i < std::min(x + rw, w); i++) px[j * w + i] = c;
  }
};
"""

HARNESS_MAIN = r"""
// One line per look on stdin: name stage head neck gear paint holiday mood flags frame
// flags: r rain, s snow, f fog, b beanie, c cocoa, h shades, v shiver, w wide, m=N snowman, - none
int main() {
  buildPalette();
  char name[64], flags[32];
  int stage, head, neck, gear, paint, hol, mood; unsigned frame;
  while (scanf("%63s %d %d %d %d %d %d %d %31s %u", name, &stage, &head, &neck, &gear, &paint, &hol, &mood, flags, &frame) == 10) {
    VoltExtras e;
    e.stage = stage; e.head = head; e.neck = neck; e.gear = gear; e.paint = paint; e.holiday = (Holiday)hol;
    for (char *f = flags; *f; f++) {
      if (*f == 'r') e.rain = true; if (*f == 's') e.snow = true; if (*f == 'f') e.fog = true;
      if (*f == 'b') e.beanie = true; if (*f == 'c') e.cocoa = true; if (*f == 'h') e.shades = true;
      if (*f == 'v') e.shiver = true; if (*f == 'w') e.wide = true;
      if (*f == 'm') e.snowman = 5;
    }
    const int SC = 4, PAD = 16, SW = (VOLT_W + 30) * SC + 2 * PAD, SH = (VOLT_H + 16) * SC;
    TFT_eSprite spr(SW, SH, C.bg8);
    volt::draw(spr, PAD + 15 * SC, 8 * SC, SC, (PetMood)mood, frame, 0, 0, false, e);
    char path[128]; snprintf(path, sizeof path, "%s.ppm", name);
    FILE *fp = fopen(path, "wb");
    fprintf(fp, "P6 %d %d 255\n", SW, SH);
    for (uint16_t c : spr.px) {
      unsigned char rgb[3] = {(unsigned char)((c >> 11) * 255 / 31), (unsigned char)(((c >> 5) & 63) * 255 / 63),
                              (unsigned char)((c & 31) * 255 / 31)};
      fwrite(rgb, 1, 3, fp);
    }
    fclose(fp);
  }
  return 0;
}
"""


def build(src):
    BUILD.mkdir(exist_ok=True)
    code = (HARNESS_TOP
            + block(src, r"struct Palette \{", r"// ---- state")
            + block(src, r"enum PetMood ", r"struct Pet \{")
            + block(src, r"enum Activity ", r"static time_t dayNoon")
            + block(src, r"enum HeadItem ", r"static float tempF\(\)")
            + block(src, r"namespace volt \{", r"\}  // namespace volt") + "}  // namespace volt\n"
            + HARNESS_MAIN)
    cpp = BUILD / "volt_host.cpp"
    cpp.write_text(code, encoding="utf-8")
    exe = BUILD / "volt_host.exe"
    r = subprocess.run([sys.executable, "-m", "ziglang", "c++", "-std=c++17", "-O1", "-w",
                        "-I", str(FW / "include"), str(cpp), "-o", str(exe)], capture_output=True, text=True)
    if r.returncode:
        sys.exit(r.stderr[-4000:])
    return exe


def enum_names(src, enum):
    body = re.search(r"enum " + enum + r"\s*\{([^}]*)\}", src).group(1)
    return [n.strip() for n in body.split(",") if n.strip()]


def pretty(ident):
    return ident.split("_", 1)[1].replace("_", " ").title()


def main():
    src = MAIN.read_text(encoding="utf-8")
    exe = build(src)
    hols, moods = enum_names(src, "Holiday")[:-1], enum_names(src, "PetMood")
    items, stages = closet()
    G = 2   # Grown: the default stage
    looks = []   # (section, label, sublabel, name, stage, head, neck, gear, paint, hol, mood, flags, frame)

    def add(section, label, sub, stage=G, head=0, neck=0, gear=0, paint=0, hol=0, mood=0, flags="-", frame=0):
        name = f"l{len(looks):03d}"
        looks.append((section, label, sub, name, stage, head, neck, gear, paint, hol, mood, flags, frame))

    for i, (need, sname) in enumerate(stages):
        add("Growth stages", sname, f"{need} XP" if need else "to start", stage=i)
    for section, table, key in (("Paint", "PAINT_IDS", "paint"), ("Head", "HEAD_IDS", "head"),
                                ("Neck", "NECK_IDS", "neck"), ("Gear", "GEAR_IDS", "gear")):
        order = sorted((items.get(iid, ("Steel paint", 0))[1], idx, iid) for idx, iid in enumerate(ids(src, table)) if iid)
        for need, idx, iid in order:
            name = items.get(iid, ("Steel paint" if iid == "steel" else iid, 0))[0].replace(" paint", "")
            sub = f"{need} XP" if need else "default"
            add(section, name, sub + (", colour drifts" if iid == "prism" else ""), **{key: idx})
    hol_names = re.findall(r'"([^"]*)"', re.search(r"HOL_NAMES\[HOL_COUNT\]\s*=\s*\{([^}]*)\}", src).group(1))
    for i in range(1, len(hols)):
        name = hol_names[i].removeprefix("the ")
        add("Holidays (idle screen)", name[0].upper() + name[1:], "", hol=i, flags="w", frame=40)
    add("Weather", "Chilly", "below CHILLY_F", flags="bw")
    add("Weather", "Cold", "below COLD_F", flags="bcw")
    add("Weather", "Frosty", "below FROSTY_F", flags="bcvw")
    add("Weather", "Fog", "codes 45, 48", flags="fw", frame=30)
    add("Weather", "Rain", "", flags="rw", frame=20)
    add("Weather", "Hot", "HOT_F and up", flags="hw")
    add("Weather", "Snow", "idle screen", flags="smw", frame=20)
    for i, m in enumerate(moods):
        add("Moods", pretty(m), "", mood=i, frame=24)

    feed = "\n".join(" ".join(str(v) for v in l[3:]) for l in looks) + "\n"
    r = subprocess.run([str(exe)], input=feed, text=True, cwd=BUILD, capture_output=True)
    if r.returncode:
        sys.exit(f"renderer failed: {r.stderr}")

    # ---- layout ------------------------------------------------------------------------
    font = lambda s: ImageFont.truetype("segoeui.ttf", s) if Path("C:/Windows/Fonts/segoeui.ttf").exists() else ImageFont.load_default()
    bold = lambda s: ImageFont.truetype("segoeuib.ttf", s) if Path("C:/Windows/Fonts/segoeuib.ttf").exists() else ImageFont.load_default()
    cell_w, cols, margin = 300, 8, 60
    sample = Image.open(BUILD / f"{looks[0][3]}.ppm")
    scale = (cell_w - 20) / sample.width
    img_h = int(sample.height * scale)
    cell_h = img_h + 64
    sections = []
    for l in looks:
        if not sections or sections[-1][0] != l[0]:
            sections.append((l[0], []))
        sections[-1][1].append(l)
    page_w = margin * 2 + cols * cell_w
    page_h = margin + 130 + sum(70 + ((len(items) + cols - 1) // cols) * cell_h for _, items in sections) + margin
    page = Image.new("RGB", (page_w, page_h), (255, 255, 255))
    d = ImageDraw.Draw(page)
    d.text((margin, margin), "Volt: style sheet", font=bold(56), fill=(29, 34, 48))
    d.text((margin, margin + 70), "Everything Volt can wear, drawn by the firmware itself. XP is when each unlocks; "
           "Style on the Pet tab puts it on. Shown on the Grown stage unless noted.", font=font(24), fill=(91, 96, 112))
    y = margin + 130
    for title, items in sections:
        d.text((margin, y + 18), title, font=bold(34), fill=(29, 34, 48))
        d.line((margin, y + 62, page_w - margin, y + 62), fill=(242, 165, 65), width=4)
        y += 70
        for k, l in enumerate(items):
            cx, cy = margin + (k % cols) * cell_w, y + (k // cols) * cell_h
            im = Image.open(BUILD / f"{l[3]}.ppm").resize((cell_w - 20, img_h), Image.NEAREST)
            page.paste(im, (cx + 10, cy))
            d.text((cx + cell_w // 2, cy + img_h + 8), l[1], font=bold(24), fill=(29, 34, 48), anchor="ma")
            if l[2]:
                d.text((cx + cell_w // 2, cy + img_h + 36), l[2], font=font(20), fill=(91, 96, 112), anchor="ma")
        y += ((len(items) + cols - 1) // cols) * cell_h
    page.save(OUT_PNG)
    page.save(OUT_PDF, resolution=page_w / 8.5)
    print(OUT_PNG)
    print(OUT_PDF)


if __name__ == "__main__":
    main()
