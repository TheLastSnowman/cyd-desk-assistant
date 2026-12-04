// Bakes Volt's body into include/volt_sprite.h as ASCII pixel art.
//
//   node firmware/tools/bake_volt.js
//
// Volt is built from simple shapes here (the same ones as the options page), then
// rasterised to a 40x34 grid with a 1-pixel outline. One frame per pose:
//   b  = 0|1      breathing: head, antenna and visor 1 px up
//   f  = -1..2    wing tips lifted by f px
//   sw = -1..1    tail tip sway
// Eyes, mouth, cheeks and effects are not baked; the firmware draws them each frame.
// The generated header is plain text: hand-edit pixels there if you like, but a
// re-bake overwrites them.

const fs = require("fs");
const path = require("path");

const W = 40, H = 34;
const ell = (cx, cy, rx, ry) => (x, y) => ((x - cx) / rx) ** 2 + ((y - cy) / ry) ** 2 <= 1;
const sq = (cx, cy, rx, ry) => (x, y) => ((x - cx) / rx) ** 4 + ((y - cy) / ry) ** 4 <= 1;
const rect = (x0, y0, x1, y1) => (x, y) => x >= x0 && x < x1 && y >= y0 && y < y1;
const poly = pts => (x, y) => {
  let c = false;
  for (let i = 0, j = pts.length - 1; i < pts.length; j = i++) {
    const [xi, yi] = pts[i], [xj, yj] = pts[j];
    if ((yi > y) !== (yj > y) && x < (xj - xi) * (y - yi) / (yj - yi) + xi) c = !c;
  }
  return c;
};
const mx = pts => pts.map(([x, y]) => [40 - x, y]);

// Palette characters (colours live in the firmware): o outline, b body, s shade,
// l belly plate, w wing, a amber bolt, v visor.
//
// Growth stages (pc/pet.py STAGES). The head is the same size at every stage, but sits
// HEAD_DY rows lower on the young; the firmware moves what it draws on the head to match.
//   0 Hatchling - popping out of his egg: a round baby head between the bottom of the
//     shell and the top, which sits on his head like a cap (VOLT_EGG, VOLT_EGG_CAP);
//   1 Young - shorter (the head sits lower), a small body, short wings and tail;
//   2 Grown - the full design;
//   3 Champion - bigger wings, horns, a fin on the head and amber spikes down the tail.
const WING_SCALE = [0, 0.66, 1.0, 1.22];   // 0: no wings yet
const ANT_TOP = [3, 2, 1, 1];      // antenna bulb row, before HEAD_DY: shorter antennae on the young
const HEAD_DY = [6, 3, 0, 0];      // how far down the head sits: the young are shorter
const scaleAbout = (pts, ax, ay, k) => pts.map(([x, y]) => [ax + (x - ax) * k, ay + (y - ay) * k]);

function tail(stage, sw) {
  if (stage === 0) return [];   // still inside the shell
  if (stage === 1) return [
    [poly([[25, 29], [30, 28], [32.5 + sw * 0.5, 26], [33.5 + sw * 0.5, 27], [31, 31], [25, 32]]), "s"],
  ];
  const t = [
    [poly([[26, 27], [33, 25], [36, 20], [38, 21], [36, 27], [30, 31], [26, 31]]), "s"],
    [poly([[34 + sw, 20], [36 + sw, 15], [39, 20]]), "a"],
  ];
  if (stage === 3) t.push(
    [poly([[28.5, 26.8], [29.5, 23.8], [31, 26.4]]), "a"],
    [poly([[32, 25.6], [33.6, 22.6], [34.6, 24.4]]), "a"],
  );
  return t;
}

function layers(b, f, sw, stage) {
  const hy = HEAD_DY[stage] - b;   // vertical offset for everything on the head
  // Smaller wings also shift outwards and down, so they stick out past the head instead
  // of shrinking behind it.
  const k = WING_SCALE[stage], shrink = Math.max(0, 1 - k);
  const wingL = scaleAbout([[12, 19], [3, 10 - f], [3, 14 - f], [6, 15 - f], [4, 19 - f], [9, 23]], 12, 19, k)
    .map(([x, y]) => [x - shrink * 6.5, y + shrink * 4.4 + HEAD_DY[stage]]);
  const antTop = ANT_TOP[stage] + hy;
  const body = [   // body, belly plate and feet; the hatchling's is all inside the shell
    [],
    [[sq(20, 27.6, 8, 5.2), "s"], [sq(19.4, 27.1, 7.4, 4.6), "b"], [sq(20, 28.3, 4.4, 2.8), "l"],
     [sq(15, 32, 2.6, 1.4), "s"], [sq(25, 32, 2.6, 1.4), "s"]],
    [[sq(20, 25.5, 9.5, 6.8), "s"], [sq(19.4, 25, 8.9, 6.2), "b"], [sq(20, 26.5, 5.5, 4), "l"],
     [sq(14, 31, 3.2, 1.6), "s"], [sq(26, 31, 3.2, 1.6), "s"]],
  ][Math.min(stage, 2)];
  const L = [
    ...tail(stage, sw),
    ...(k ? [[poly(wingL), "w"], [poly(mx(wingL)), "w"]] : []),
    ...body,
  ];
  if (stage > 0)   // a hatchling has no antennae yet (and his shell cap would hide them)
    L.push([rect(12, antTop, 13, 6 + hy), "b"], [rect(27, antTop, 28, 6 + hy), "b"],
      [ell(12.5, antTop + 0.6, 1.6, 1.6), "a"], [ell(27.5, antTop + 0.6, 1.6, 1.6), "a"]);
  if (stage === 3) {
    L.push([poly([[17.5, 5 + hy], [20, 0 + hy], [22.5, 5 + hy]]), "a"]);   // head fin, base hidden by the head
    const horn = [[10, 7 + hy], [6.5, 3.5 + hy], [6, 0.5 + hy], [8, 2.5 + hy], [12, 5 + hy]];   // swept up and out
    L.push([poly(horn), "l"], [poly(mx(horn)), "l"]);
  }
  L.push(stage === 0 ? [ell(20, 12.6 + hy, 12.6, 9.2), "s"] : [sq(20, 12.5 + hy, 12, 8.8), "s"]);
  L.push(stage === 0 ? [ell(19.5, 12.1 + hy, 12, 8.6), "b"] : [sq(19.4, 12 + hy, 11.4, 8.2), "b"]);
  L.push([sq(20, 12.5 + hy, 8.5, 5.2), "v"]);
  return L;
}
const DETAILS = [   // chest bolts, per stage
  [],
  [[18, 28, "a"], [21, 28, "a"]],
  [[17, 25, "a"], [22, 25, "a"], [17, 28, "a"], [22, 28, "a"]],
  [[17, 25, "a"], [22, 25, "a"], [17, 28, "a"], [22, 28, "a"]],
];

// The hatchling's egg, broken in two around him: the bottom half (VOLT_EGG) comes up to
// his chin and is drawn in front of him and anything he wears there; the top (VOLT_EGG_CAP)
// sits on his head and moves with it. e shell, f shell in shade, z speckle, o outline.
const EGG = ell(20, 19.4, 13.3, 14.2);
const zig = x => (Math.floor(x / 2) % 2 ? 1 : 0);   // the cracked edge
function bakeShell(inside, specks) {
  const out = [];
  for (let y = 0; y < H; y++) {
    let r = "";
    for (let x = 0; x < W; x++) {
      if (inside(x, y)) r += specks.some(([sx, sy]) => sx === x && sy === y) ? "z" : x >= 27 || y >= 32 ? "f" : "e";
      else if (inside(x - 1, y) || inside(x + 1, y) || inside(x, y - 1) || inside(x, y + 1)) r += "o";
      else r += ".";
    }
    out.push(r);
  }
  return out;
}
const bakeEgg = () => bakeShell((x, y) => EGG(x + 0.5, y + 0.5) && y >= 24 + zig(x),
  [[11, 27], [24, 26], [19, 31], [28, 29], [15, 29], [30, 26]]);
const bakeEggCap = () => bakeShell((x, y) => EGG(x + 0.5, y + 0.5) && y <= 8 + zig(x + 1),
  [[16, 7], [23, 8], [12, 9]]);

function bake(b, f, sw, stage) {
  const g = new Array(W * H).fill(".");
  for (const [test, ch] of layers(b, f, sw, stage))
    for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) if (test(x + 0.5, y + 0.5)) g[y * W + x] = ch;
  const out = g.slice();
  const filled = (x, y) => x >= 0 && x < W && y >= 0 && y < H && g[y * W + x] !== ".";
  for (let y = 0; y < H; y++) for (let x = 0; x < W; x++)
    if (g[y * W + x] === "." && (filled(x - 1, y) || filled(x + 1, y) || filled(x, y - 1) || filled(x, y + 1)))
      out[y * W + x] = "o";
  for (const [x, y, ch] of DETAILS[stage]) out[y * W + x] = ch;
  const rows = [];
  for (let y = 0; y < H; y++) rows.push(out.slice(y * W, y * W + W).join(""));
  return rows;
}

const STAGES = [0, 1, 2, 3], BS = [0, 1], FS = [-1, 0, 1, 2], SWS = [-1, 0, 1];
let src = `// GENERATED by tools/bake_volt.js - Volt's body as ASCII pixel art, ${W}x${H}.
// Index as VOLT_BODY[stage][b][f + 1][sw + 1]: stage = growth (0 Hatchling .. 3 Champion),
// b = breath (0|1), f = wing lift (-1..2), sw = tail sway (-1..1). Characters: '.' clear,
// o outline, b body, s shade, l belly plate, w wing, a amber, v visor. Eyes, mouth and
// effects are drawn at runtime on top (eye cells: x 14..17 and 22..25, rows 10..14, 1 px
// higher when b = 1).
#pragma once

static const int VOLT_W = ${W}, VOLT_H = ${H}, VOLT_STAGES = ${STAGES.length};

static const char *const VOLT_BODY[${STAGES.length}][2][4][3][${H}] = {\n`;
for (const st of STAGES) {
  src += ` {  // stage ${st}\n`;
  for (const b of BS) {
    src += "  {\n";
    for (const f of FS) {
      src += "    {\n";
      for (const sw of SWS) {
        src += `      {  // stage=${st} b=${b} f=${f} sw=${sw}\n`;
        src += bake(b, f, sw, st).map(r => `        "${r}",`).join("\n") + "\n      },\n";
      }
      src += "    },\n";
    }
    src += "  },\n";
  }
  src += " },\n";
}
src += "};\n";
src += `
// How far down the head sits at each stage: the firmware moves everything it draws on
// the head (eyes, mouth, hats, neck items) by this much.
static const int8_t VOLT_HEAD_DY[${STAGES.length}] = {${HEAD_DY.join(", ")}};

// The hatchling's egg (stage 0), broken around him: e shell, f shell in shade, z speckle,
// o outline. VOLT_EGG, the bottom half, is drawn in front of him and does not move;
// VOLT_EGG_CAP sits on his head and rises 1 px with each breath.
static const char *const VOLT_EGG[${H}] = {
${bakeEgg().map(r => `  "${r}",`).join("\n")}
};
static const char *const VOLT_EGG_CAP[${H}] = {
${bakeEggCap().map(r => `  "${r}",`).join("\n")}
};
`;

const outPath = path.join(__dirname, "..", "include", "volt_sprite.h");
fs.writeFileSync(outPath, src);
console.log(`wrote ${outPath} (${STAGES.length * BS.length * FS.length * SWS.length} frames)`);
if (process.argv.includes("--show")) {   // print each stage's resting pose, to eyeball the art
  for (const st of STAGES) console.log(`\nstage ${st}\n` + bake(0, 0, 0, st).join("\n"));
  console.log("\negg\n" + bakeEgg().join("\n") + "\n\ncap\n" + bakeEggCap().join("\n"));
}
