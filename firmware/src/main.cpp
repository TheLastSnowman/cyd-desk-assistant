// Desk assistant for the ESP32-2432S028R "Cheap Yellow Display".
//
//   Clock tab     - time (NTP) and current weather (Open-Meteo, no API key)
//   Usage tab     - Claude 5-hour and weekly limits, from pc/desk_listener.py
//   Clock tab     - two sub-tabs: Weather (clock + forecast) and Radar (the last hour of rain
//                   radar around WEATHER_LAT/LON, built by pc/radar.py)
//   PC tab        - two sub-tabs: Monitor (this PC's CPU / GPU / RAM load) and Controls (buttons),
//                   both served by pc/desk_listener.py on your PC
//   Pet tab       - Volt, a little robot dragon whose needs are kept by pc/pet.py.
//                   Volt is also the idle screen (PET_IDLE in config.h).
//
// Hold a finger on the screen while it boots to open the display test.

#include <Arduino.h>
#include <esp_task_wdt.h>
#include <WiFi.h>
#include <HTTPClient.h>
#include <WiFiClientSecure.h>
#include <SPI.h>
#include <Preferences.h>
#include <time.h>
#include <TFT_eSPI.h>
#include <XPT2046_Touchscreen.h>
#include <ArduinoJson.h>
#include <TJpg_Decoder.h>
#include <WiFiUdp.h>
#include <mbedtls/md.h>

#include "config.h"
#include "volt_sprite.h"

static void crumb(const char *stage);   // forward: called from many places below
#if __has_include("secrets.h")
#include "secrets.h"
#else
#error "Copy include/secrets.example.h to include/secrets.h and fill it in."
#endif

// ---- hardware ---------------------------------------------------------------
#define TOUCH_IRQ 36
#define TOUCH_MOSI 32
#define TOUCH_MISO 39
#define TOUCH_CLK 25
#define TOUCH_CS 33
#define BACKLIGHT_PIN 21
#define BACKLIGHT_CH 0

TFT_eSPI tft;
SPIClass touchSpi(VSPI);
XPT2046_Touchscreen ts(TOUCH_CS, TOUCH_IRQ);
Preferences prefs;

static const int W = 320, H = 240;
static const int TAB_Y = 204;  // tab bar occupies TAB_Y..H
static const int SUB_H = 26;   // Clock and PC: a sub-tab strip just above the tab bar
static const int SUB_Y = TAB_Y - SUB_H;   // the strip occupies SUB_Y..TAB_Y

// ---- colors (built at runtime so red/blue can be swapped per panel) ---------
static bool swapRB = DEFAULT_SWAP_RB;
static bool invertPanel = DEFAULT_INVERT;

struct Palette {
  uint16_t bg, panel, text, dim, accent, on, off, busy, warn, sun, cloud, darkCloud, rain;
  // bg as an 8-bit sprite shows it. Screens with sprites on them (Volt, the face, the
  // game) use this as their background, so the sprite doesn't sit in a visible box.
  uint16_t bg8;
} C;

static uint16_t rgb(uint8_t r, uint8_t g, uint8_t b) {
  return swapRB ? tft.color565(b, g, r) : tft.color565(r, g, b);
}

static void buildPalette() {
  C.bg = rgb(16, 18, 24);
  C.panel = rgb(34, 38, 48);
  C.text = rgb(235, 235, 240);
  C.dim = rgb(140, 145, 160);
  C.accent = rgb(90, 160, 255);
  C.on = rgb(40, 150, 80);
  C.off = rgb(70, 74, 86);
  C.busy = rgb(200, 140, 30);
  C.warn = rgb(210, 70, 60);
  C.sun = rgb(255, 200, 40);
  C.cloud = rgb(210, 215, 225);
  C.darkCloud = rgb(120, 125, 140);
  C.rain = rgb(80, 150, 255);
  C.bg8 = tft.color8to16(tft.color16to8(C.bg));
}

// ---- state ------------------------------------------------------------------
enum Screen { SCR_CLOCK, SCR_USAGE, SCR_PC, SCR_PET };
enum PcSub { PC_MONITOR, PC_CONTROLS };
static PcSub pcSub = PC_MONITOR;   // the PC tab opens on Monitor
enum ClockSub { CLK_WEATHER, CLK_RADAR };
static ClockSub clockSub = CLK_WEATHER;
// The tabs along the bottom, left to right. USAGE_TAB 0 (config.h) leaves Usage out.
static const Screen TABS[] = {SCR_CLOCK,
#if USAGE_TAB
                              SCR_USAGE,
#endif
                              SCR_PC, SCR_PET};
static const char *const SCREEN_NAMES[] = {"Clock", "Usage", "PC", "Pet"};   // by Screen
static const int TAB_COUNT = sizeof TABS / sizeof TABS[0];
static Screen screen = SCR_CLOCK;

struct Weather {
  bool ok = false;
  float temp = 0, hi = 0, lo = 0, wind = 0;
  int code = 0, humidity = 0, rainPct = 0;
  bool isDay = true;
  // Next spell of likely rain in the coming hours (hours are 0-23 local time).
  bool rainSoon = false, rainNow = false, rainOpenEnded = false;
  int rainFrom = 0, rainTo = 0, rainPeak = 0;
  char updated[8] = "";
  char error[40] = "";
} wx;

struct Btn {
  char id[24];
  char label[32];
  char state[10];   // on | off | busy | unknown | action
  bool confirm;
};
static Btn btns[MAX_BUTTONS];
static int btnCount = 0;
static bool pcOk = false;
static char pcMsg[64] = "";
static int confirmIdx = -1;
static uint32_t confirmUntil = 0;

struct Dial {
  bool has = false, stale = false;
  int pct = 0;
  long resetsIn = -1;   // seconds at fetch time; -1 = unknown
  long age = 0;         // seconds since the source was updated, at fetch time
  char source[20] = "";
};
struct Usage {
  bool ok = false;
  char msg[48] = "";
  char note[48] = "";   // e.g. "Sign in again: run claude, then /login"; "" = none
  Dial session, week;
  uint32_t fetchedMs = 0;
} usage;

// PC > Monitor: /api/stats. Readings the PC couldn't take are -1.
static const int STATS_HIST = 60;
struct Stats {
  bool ok = false;
  char msg[48] = "";
  int cpu = -1, cores = 0, ramPct = -1, diskPct = -1, gpuPct = -1;
  float ramUsed = 0, ramTotal = 0, diskUsed = 0, diskTotal = 0;
  float vramUsed = -1, vramTotal = -1;   // GB; -1 = not reported
  long uptime = -1;
  uint8_t hist[STATS_HIST];
  int histN = 0;
} stats;

static uint32_t nextWeather = 0, nextButtons = 0, nextUsage = 0, nextStats = 0, lastTouchMs = 0;
static int lastMinute = -1;

// ---- small helpers ----------------------------------------------------------
static uint8_t backlightLevel = 0;
static void setBacklight(uint8_t level) {
  if (level == backlightLevel) return;
  backlightLevel = level;
  ledcWrite(BACKLIGHT_CH, level);
}

static bool timeValid() { return time(nullptr) > 1700000000; }

static bool readTouch(int &x, int &y, int *rawX = nullptr, int *rawY = nullptr) {
  if (!ts.touched()) return false;
  TS_Point p = ts.getPoint();
  if (rawX) *rawX = p.x;
  if (rawY) *rawY = p.y;
  x = constrain(map(p.x, TOUCH_X_MIN, TOUCH_X_MAX, 0, W - 1), 0, W - 1);
  y = constrain(map(p.y, TOUCH_Y_MIN, TOUCH_Y_MAX, 0, H - 1), 0, H - 1);
  return true;
}

static void centerText(const char *s, int cx, int y, int font, uint16_t fg, uint16_t bg) {
  tft.setTextDatum(TC_DATUM);
  tft.setTextColor(fg, bg);
  tft.drawString(s, cx, y, font);
  tft.setTextDatum(TL_DATUM);
}

// ---- weather ----------------------------------------------------------------
static const char *wmoText(int c) {
  if (c == 0) return "Clear";
  if (c == 1) return "Mostly clear";
  if (c == 2) return "Partly cloudy";
  if (c == 3) return "Overcast";
  if (c == 45 || c == 48) return "Fog";
  if (c >= 51 && c <= 57) return "Drizzle";
  if (c >= 61 && c <= 67) return "Rain";
  if (c >= 71 && c <= 77) return "Snow";
  if (c >= 80 && c <= 82) return "Showers";
  if (c == 85 || c == 86) return "Snow showers";
  if (c >= 95) return "Thunderstorm";
  return "Unknown";
}

static void drawCloud(int x, int y, uint16_t col) {  // ~44x24 cloud at (x,y)
  tft.fillCircle(x + 14, y + 14, 10, col);
  tft.fillCircle(x + 26, y + 10, 12, col);
  tft.fillCircle(x + 36, y + 16, 8, col);
  tft.fillRoundRect(x + 4, y + 14, 40, 12, 6, col);
}

static void drawSunOrMoon(int cx, int cy, int r, bool day) {
  if (day) {
    for (int i = 0; i < 8; i++) {
      float a = i * PI / 4;
      tft.drawLine(cx + cos(a) * (r + 3), cy + sin(a) * (r + 3),
                   cx + cos(a) * (r + 8), cy + sin(a) * (r + 8), C.sun);
    }
    tft.fillCircle(cx, cy, r, C.sun);
  } else {
    tft.fillCircle(cx, cy, r, C.cloud);
    tft.fillCircle(cx + r / 2, cy - r / 3, r, C.bg);  // crescent
  }
}

// 64x64 icon with its top-left at (x,y)
static void drawWeatherIcon(int x, int y, int code, bool day) {
  tft.fillRect(x, y, 64, 64, C.bg);
  if (code <= 1) { drawSunOrMoon(x + 32, y + 32, 16, day); return; }
  if (code == 2) { drawSunOrMoon(x + 22, y + 22, 11, day); drawCloud(x + 14, y + 28, C.cloud); return; }
  if (code == 3) { drawCloud(x + 10, y + 18, C.cloud); return; }
  if (code == 45 || code == 48) {
    for (int i = 0; i < 4; i++) tft.fillRoundRect(x + 6 + (i % 2) * 6, y + 14 + i * 11, 46, 5, 2, C.darkCloud);
    return;
  }
  bool snow = (code >= 71 && code <= 77) || code == 85 || code == 86;
  bool storm = code >= 95;
  drawCloud(x + 10, y + 8, storm ? C.darkCloud : C.cloud);
  if (storm) {
    tft.fillTriangle(x + 34, y + 34, x + 24, y + 50, x + 32, y + 50, C.sun);
    tft.fillTriangle(x + 32, y + 46, x + 40, y + 46, x + 28, y + 62, C.sun);
  } else if (snow) {
    for (int i = 0; i < 3; i++) tft.fillCircle(x + 20 + i * 12, y + 46 + (i % 2) * 8, 3, C.cloud);
  } else {
    for (int i = 0; i < 3; i++) tft.drawLine(x + 22 + i * 10, y + 40, x + 17 + i * 10, y + 56, C.rain),
                                 tft.drawLine(x + 23 + i * 10, y + 40, x + 18 + i * 10, y + 56, C.rain);
  }
}

// First run of consecutive hours with prob >= threshold. On success sets start
// (index of its first hour), end (index just past its last hour; == n if it runs to
// the end of the data) and peak (highest prob in the run). Negative probs = missing.
static bool findRainWindow(const int *prob, int n, int threshold, int &start, int &end, int &peak) {
  for (int i = 0; i < n; i++) {
    if (prob[i] < threshold) continue;
    start = i;
    peak = prob[i];
    end = i + 1;
    while (end < n && prob[end] >= threshold) peak = max(peak, prob[end++]);
    return true;
  }
  return false;
}

static void rainText(char *out, size_t n);

static bool fetchWeather() {
  char url[460];
  snprintf(url, sizeof url,
           "https://api.open-meteo.com/v1/forecast?latitude=%.4f&longitude=%.4f"
           "&current=temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m,is_day"
           "&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max"
           "&hourly=precipitation_probability&forecast_hours=" "13"
           "&forecast_days=1&timezone=auto%s",
           (double)WEATHER_LAT, (double)WEATHER_LON,
           WEATHER_FAHRENHEIT ? "&temperature_unit=fahrenheit&wind_speed_unit=mph" : "");
  WiFiClientSecure client;
  client.setInsecure();  // public weather data; no certificate pinning
  HTTPClient http;
  http.setTimeout(8000);
  if (!http.begin(client, url)) { strcpy(wx.error, "Weather: bad URL"); return false; }
  int status = http.GET();
  if (status != 200) {
    snprintf(wx.error, sizeof wx.error, "Weather: HTTP %d", status);
    http.end();
    return false;
  }
  JsonDocument doc;
  DeserializationError err = deserializeJson(doc, http.getString());
  http.end();
  if (err) { snprintf(wx.error, sizeof wx.error, "Weather: %s", err.c_str()); return false; }

  JsonObject cur = doc["current"];
  JsonObject daily = doc["daily"];
  if (cur.isNull() || daily.isNull()) { strcpy(wx.error, "Weather: unexpected reply"); return false; }
  wx.temp = cur["temperature_2m"] | 0.0f;
  wx.humidity = cur["relative_humidity_2m"] | 0;
  wx.code = cur["weather_code"] | 0;
  wx.wind = cur["wind_speed_10m"] | 0.0f;
  wx.isDay = (cur["is_day"] | 1) == 1;
  wx.hi = daily["temperature_2m_max"][0] | 0.0f;
  wx.lo = daily["temperature_2m_min"][0] | 0.0f;
  wx.rainPct = daily["precipitation_probability_max"][0] | 0;

  // Hourly chance of rain, from the current hour on. Times are local
  // "YYYY-MM-DDTHH:00" strings; anything before the current hour is skipped.
  wx.rainSoon = wx.rainNow = wx.rainOpenEnded = false;
  JsonArray hTime = doc["hourly"]["time"];
  JsonArray hProb = doc["hourly"]["precipitation_probability"];
  const char *nowStr = cur["time"] | "";
  int prob[13], hourOf[13], n = 0;
  for (size_t i = 0; i < hTime.size() && i < hProb.size() && n < 13; i++) {
    const char *ts = hTime[i] | "";
    if (strlen(ts) < 13 || strncmp(ts, nowStr, 13) < 0) continue;
    prob[n] = hProb[i].isNull() ? -1 : (int)hProb[i];
    hourOf[n] = atoi(ts + 11);
    n++;
  }
  int s, e, peak;
  if (n > 0 && findRainWindow(prob, n - 1, RAIN_THRESHOLD, s, e, peak)) {  // 12 h ahead
    wx.rainSoon = true;
    wx.rainNow = s == 0;
    wx.rainOpenEnded = e >= n - 1;
    wx.rainFrom = hourOf[s];
    wx.rainTo = hourOf[e];  // the hour the rain spell ends
    wx.rainPeak = peak;
  }
  Serial.printf("Rain window: %s from %d to %d peak %d%% (now %s, %d hours)\n",
                wx.rainSoon ? "yes" : "no", wx.rainFrom, wx.rainTo, wx.rainPeak, nowStr, n);
  wx.ok = true;
  wx.error[0] = 0;
  struct tm t;
  if (getLocalTime(&t, 10)) strftime(wx.updated, sizeof wx.updated, CLOCK_24H ? "%H:%M" : "%I:%M", &t);
  char line[48];
  rainText(line, sizeof line);
  Serial.printf("Rain line: %s\n", line);
  return true;
}

// ---- PC listener ------------------------------------------------------------
// Where the listener is. Found by discovery (see pc/desk_listener.py), remembered
// across reboots, and re-discovered whenever the PC stops answering.
#define DISCOVERY_PORT 8766
static String pcHost = "";
static uint16_t pcPort = PC_PORT;
static bool needDiscover = true;
static uint32_t nextDiscover = 0;

static void hmacHex(const char *msg, char out[65]) {
  uint8_t mac[32];
  mbedtls_md_hmac(mbedtls_md_info_from_type(MBEDTLS_MD_SHA256),
                  (const uint8_t *)PC_TOKEN, strlen(PC_TOKEN),
                  (const uint8_t *)msg, strlen(msg), mac);
  for (int i = 0; i < 32; i++) sprintf(out + i * 2, "%02x", mac[i]);
  out[64] = 0;
}

// Broadcast "DESKQ1 <nonce>" and accept the first "DESKA1 <port> <hmac>" whose hmac
// proves the sender knows our token. Blocks for up to ~1.5 s.
static bool discoverPc() {
  WiFiUDP udp;
  if (!udp.begin(DISCOVERY_PORT + 1)) return false;
  char nonce[17];
  snprintf(nonce, sizeof nonce, "%08lx%08lx", (unsigned long)esp_random(), (unsigned long)esp_random());
  char query[32];
  snprintf(query, sizeof query, "DESKQ1 %s", nonce);
  bool found = false;
  for (int attempt = 0; attempt < 3 && !found; attempt++) {
    udp.beginPacket(IPAddress(255, 255, 255, 255), DISCOVERY_PORT);
    udp.print(query);
    udp.endPacket();
    uint32_t until = millis() + 500;
    while (millis() < until && !found) {
      int len = udp.parsePacket();
      if (len <= 0) { delay(10); continue; }
      char buf[128];
      len = udp.read(buf, sizeof buf - 1);
      buf[len > 0 ? len : 0] = 0;
      unsigned port = 0;
      char mac[65] = "";
      if (sscanf(buf, "DESKA1 %u %64s", &port, mac) != 2 || port == 0 || port > 65535) continue;
      char msg[64], want[65];
      snprintf(msg, sizeof msg, "DESKA1|%s|%u", nonce, port);
      hmacHex(msg, want);
      uint8_t diff = strlen(mac) != 64;
      for (int i = 0; i < 64 && !diff; i++) diff |= mac[i] ^ want[i];
      if (diff) continue;  // wrong token or forged
      pcHost = udp.remoteIP().toString();
      pcPort = port;
      found = true;
    }
  }
  udp.stop();
  if (found) {
    prefs.putString("pchost", pcHost);
    prefs.putUShort("pcport", pcPort);
    Serial.printf("Found PC listener at %s:%u\n", pcHost.c_str(), pcPort);
  }
  return found;
}

static String pcUrl(const char *path) {
  return String("http://") + pcHost + ":" + pcPort + path;
}

// ---- restart report: breadcrumbs and boot reason ---------------------------
// The Crumbs struct lives in RTC memory: it survives a watchdog or panic restart
// (the chip only powers the RTC domain down on power-on), so the display can
// tell the PC what it was doing just before it restarted. After power-on the
// contents are garbage, so they are only trusted when CRUMB_MAGIC matches.
#define CRUMB_MAGIC 0xC0FFEE42UL

struct Crumbs {
  uint32_t magic;
  char stage[24];
  uint32_t up_s;
  uint32_t heap_min;
};
RTC_NOINIT_ATTR Crumbs crumbs;

static void crumb(const char *stage) {
  strlcpy(crumbs.stage, stage, sizeof crumbs.stage);   // truncated, always NUL-terminated
}

static const char *resetReasonName() {
  switch (esp_reset_reason()) {
    case ESP_RST_EXT:    return "external";
    case ESP_RST_SW:     return "software";
    case ESP_RST_PANIC:  return "panic";
    case ESP_RST_INT_WDT: return "interrupt watchdog";
    case ESP_RST_TASK_WDT: return "task watchdog";
    case ESP_RST_WDT:    return "other watchdog";
    case ESP_RST_DEEPSLEEP: return "deep sleep";
    case ESP_RST_BROWNOUT: return "brownout";
    case ESP_RST_POWERON: return "power on";
    default:             return "unknown";
  }
}

// Filled in at boot from the crumbs and reset reason; sent to the PC once it is known.
static const char *bootReason = "";
static char bootStage[24] = "";
static uint32_t bootUpS = 0, bootHeapMin = 0;
static bool reportPending = false; // a report is waiting to be sent (true after every boot)
static bool haveCrumbs = false;    // valid crumbs from the last run (stage/up_s/heap_min go in the JSON)
static int bootTries = 0;
static uint32_t nextBootTry = 0;
static bool bootDone = false;

static void bootReportRead() {
  bootReason = resetReasonName();
  reportPending = true;
  if (crumbs.magic == CRUMB_MAGIC && strcmp(bootReason, "power on") != 0) {
    strlcpy(bootStage, crumbs.stage, sizeof bootStage);
    bootUpS = crumbs.up_s;
    bootHeapMin = crumbs.heap_min;
    haveCrumbs = true;
  }
  // Reset the crumbs for this run (magic last, so a reset mid-write can't look valid).
  crumbs.stage[0] = 0;
  crumbs.up_s = crumbs.heap_min = 0;
  crumbs.magic = CRUMB_MAGIC;
  Serial.printf("boot: reason=%s stage=%s\n", bootReason, bootStage);
}

// POST the boot report to the PC (desk_listener.py /api/boot) once it is known.
// One attempt per loop pass, at most 5, at least 10 s apart; then give up quietly.
// Blocks for at most one request's timeout (2 s connect, 3 s read).
static void bootReportSend() {
  if (bootDone || !reportPending || pcHost.isEmpty() || WiFi.status() != WL_CONNECTED) return;
  if (bootTries >= 5 || (int32_t)(millis() - nextBootTry) < 0) return;
  bootTries++;
  nextBootTry = millis() + 10000;
  JsonDocument doc;
  doc["reason"] = bootReason;
  if (bootStage[0]) doc["stage"] = bootStage;
  if (haveCrumbs) { doc["up_s"] = bootUpS; doc["heap_min"] = bootHeapMin; }
  doc["fw"] = FW_VERSION;
  String body;
  serializeJson(doc, body);
  HTTPClient http;
  http.setConnectTimeout(2000);
  http.setTimeout(3000);
  http.begin(pcUrl("/api/boot"));
  http.addHeader("X-Token", PC_TOKEN);
  http.addHeader("Content-Type", "application/json");
  int status = http.POST(body);
  http.end();
  if (status == 200) { bootDone = true; reportPending = false; }
  else if (status < 0) needDiscover = true;  // no answer at all: the PC may have moved
}

// Defined after fetchStats() (it needs wmoText/rainText); fetchButtons() calls it when the
// PC comes back so Volt knows the weather again without waiting for the next refresh.
static void pushWeather();

static bool fetchButtons() {
  if (pcHost.isEmpty()) {
    pcOk = false;
    strcpy(pcMsg, "Looking for the PC listener...");
    return false;
  }
  bool wasOk = pcOk;
  HTTPClient http;
  http.setTimeout(4000);
  http.begin(pcUrl("/api/buttons"));
  http.addHeader("X-Token", PC_TOKEN);
  int status = http.GET();
  if (status != 200) {
    pcOk = false;
    if (status == 401) strcpy(pcMsg, "PC rejected the token (check secrets.h)");
    else snprintf(pcMsg, sizeof pcMsg, "PC listener not reachable (%d)", status);
    if (status < 0) needDiscover = true;  // no answer at all: the PC may have moved
    http.end();
    return false;
  }
  JsonDocument doc;
  DeserializationError err = deserializeJson(doc, http.getString());
  http.end();
  if (err) { pcOk = false; strcpy(pcMsg, "PC sent bad JSON"); return false; }
  btnCount = 0;
  for (JsonObject b : doc["buttons"].as<JsonArray>()) {
    if (btnCount >= MAX_BUTTONS) break;
    Btn &d = btns[btnCount++];
    strlcpy(d.id, b["id"] | "", sizeof d.id);
    strlcpy(d.label, b["label"] | "?", sizeof d.label);
    strlcpy(d.state, b["state"] | "unknown", sizeof d.state);
    d.confirm = b["confirm"] | false;
  }
  if (!pcOk) pcMsg[0] = 0;  // clear a stale "not reachable" message
  pcOk = true;
  // The PC came back (e.g. after a listener restart): let Volt know the weather again
  // without waiting up to 15 minutes for the next refresh.
  if (!wasOk) pushWeather();
  return true;
}

static void readDial(JsonVariant v, Dial &d) {
  d.has = v.is<JsonObject>();
  if (!d.has) return;
  d.pct = v["pct"] | 0;
  d.resetsIn = v["resets_in"].isNull() ? -1 : (long)(v["resets_in"] | 0L);
  d.age = v["age"] | 0L;
  d.stale = v["stale"] | false;
  strlcpy(d.source, v["source"] | "", sizeof d.source);
}

static void fetchUsage() {
  usage.ok = false;
  if (pcHost.isEmpty()) { strcpy(usage.msg, "Looking for the PC listener..."); return; }
  HTTPClient http;
  http.setTimeout(4000);
  http.begin(pcUrl("/api/usage"));
  http.addHeader("X-Token", PC_TOKEN);
  int status = http.GET();
  if (status != 200) {
    snprintf(usage.msg, sizeof usage.msg, "PC listener not reachable (%d)", status);
    if (status < 0) needDiscover = true;
    http.end();
    return;
  }
  JsonDocument doc;
  DeserializationError err = deserializeJson(doc, http.getString());
  http.end();
  if (err) { strcpy(usage.msg, "PC sent bad JSON"); return; }
  if (!(doc["ok"] | false)) { strlcpy(usage.msg, doc["message"] | "No usage data", sizeof usage.msg); return; }
  strlcpy(usage.note, doc["note"] | "", sizeof usage.note);
  readDial(doc["session"], usage.session);
  readDial(doc["week"], usage.week);
  usage.fetchedMs = millis();
  usage.ok = true;
}

static void fetchStats() {
  stats.ok = false;
  if (pcHost.isEmpty()) { strcpy(stats.msg, "Looking for the PC listener..."); return; }
  HTTPClient http;
  http.setConnectTimeout(2000);
  http.setTimeout(3000);
  http.begin(pcUrl("/api/stats"));
  http.addHeader("X-Token", PC_TOKEN);
  int status = http.GET();
  if (status != 200) {
    if (status == 401) strcpy(stats.msg, "PC rejected the token (check secrets.h)");
    else if (status == 404) strcpy(stats.msg, "Update desk_listener.py for PC stats");
    else snprintf(stats.msg, sizeof stats.msg, "PC listener not reachable (%d)", status);
    if (status < 0) needDiscover = true;
    http.end();
    return;
  }
  JsonDocument doc;
  DeserializationError err = deserializeJson(doc, http.getString());
  http.end();
  if (err) { strcpy(stats.msg, "PC sent bad JSON"); return; }
  if (!(doc["ok"] | false)) { strlcpy(stats.msg, doc["message"] | "No stats", sizeof stats.msg); return; }
  stats.cpu = doc["cpu"].isNull() ? -1 : constrain(doc["cpu"] | 0, 0, 100);
  stats.cores = doc["cores"] | 0;
  stats.uptime = doc["uptime"].isNull() ? -1 : (long)(doc["uptime"] | 0L);
  JsonVariant ram = doc["ram"], disk = doc["disk"];
  stats.ramPct = ram.isNull() ? -1 : constrain(ram["pct"] | 0, 0, 100);
  stats.ramUsed = ram["used_gb"] | 0.0f;
  stats.ramTotal = ram["total_gb"] | 0.0f;
  stats.diskPct = disk.isNull() ? -1 : constrain(disk["pct"] | 0, 0, 100);
  stats.diskUsed = disk["used_gb"] | 0.0f;
  stats.diskTotal = disk["total_gb"] | 0.0f;
  JsonVariant gpu = doc["gpu"];   // null when the PC has no GPU counters
  stats.gpuPct = gpu.isNull() || gpu["pct"].isNull() ? -1 : constrain(gpu["pct"] | 0, 0, 100);
  stats.vramUsed = gpu.isNull() || gpu["vram_used_gb"].isNull() ? -1 : (gpu["vram_used_gb"] | 0.0f);
  stats.vramTotal = gpu.isNull() || gpu["vram_total_gb"].isNull() ? -1 : (gpu["vram_total_gb"] | 0.0f);
  stats.histN = 0;
  JsonArray h = doc["history"].as<JsonArray>();
  int skip = max(0, (int)h.size() - STATS_HIST);   // keep the newest
  for (JsonVariant v : h) {
    if (skip > 0) { skip--; continue; }
    stats.hist[stats.histN++] = constrain(v | 0, 0, 100);
  }
  stats.ok = true;
}

// POST the last good weather to the listener (desk_listener.py /api/weather) so Volt can
// answer weather questions. The strings come from wmoText()/rainText(), so Volt says
// exactly what the screen shows. A failed POST is ignored; the next refresh (or the next
// time the PC comes back, see fetchButtons()) sends again.
static void pushWeather() {
  if (!wx.ok || pcHost.isEmpty()) return;
  char rain[48];
  rainText(rain, sizeof rain);
  JsonDocument doc;
  doc["temp"] = roundf(wx.temp);
  doc["unit"] = WEATHER_FAHRENHEIT ? "F" : "C";
  doc["conditions"] = wmoText(wx.code);
  doc["hi"] = roundf(wx.hi);
  doc["lo"] = roundf(wx.lo);
  doc["rain_pct"] = wx.rainPct;
  doc["humidity"] = wx.humidity;
  doc["wind"] = roundf(wx.wind);
  doc["wind_unit"] = WEATHER_FAHRENHEIT ? "mph" : "km/h";
  doc["rain"] = rain;
  String body;
  serializeJson(doc, body);
  HTTPClient http;
  http.setConnectTimeout(2000);
  http.setTimeout(3000);
  http.begin(pcUrl("/api/weather"));
  http.addHeader("X-Token", PC_TOKEN);
  http.addHeader("Content-Type", "application/json");
  int status = http.POST(body);
  if (status < 0) needDiscover = true;  // no answer at all: the PC may have moved
  else if (status != 200) Serial.printf("Weather POST: HTTP %d\n", status);
  http.end();
}

static void pressButton(int i) {
  HTTPClient http;
  http.setTimeout(4000);
  http.begin(pcUrl((String("/api/press/") + btns[i].id).c_str()));
  http.addHeader("X-Token", PC_TOKEN);
  int status = http.POST("");
  String body = http.getString();
  http.end();
  JsonDocument doc;
  if (status > 0 && !deserializeJson(doc, body)) strlcpy(pcMsg, doc["message"] | "", sizeof pcMsg);
  else snprintf(pcMsg, sizeof pcMsg, "Press failed (%d)", status);
  if (status < 0) needDiscover = true;
}

// ---- Volt, the desk pet: state from the PC (pc/pet.py) -----------------------
enum PetMood { PM_IDLE, PM_HAPPY, PM_HUNGRY, PM_SLEEPY, PM_SAD, PM_NERVOUS, PM_WORKING, PM_GAMING };

struct Pet {
  bool ok = false;            // have had at least one reading from the PC
  PetMood mood = PM_IDLE;
  int battery = 0, fun = 0, ageDays = 0;
  int streak = 0;             // care streak in a row, shown on the Pet tab
  char name[16] = "Volt";
  char note[48] = "";         // why it feels that way, e.g. "Battery low: tap Charge"
  char msg[48] = "";          // answer to the last button, shown for a few seconds
  uint32_t msgUntil = 0, fetchedMs = 0;
  // Growth and closet (pc/pet.py STAGES and ITEMS).
  int xp = 0, stage = 2, nextStageXp = -1;   // stage 2 (Grown) until the PC says otherwise
  char stageName[16] = "";
  char nextUnlock[24] = "";
  int nextUnlockXp = -1;
  char wear[4][16] = {"", "", "steel", ""};   // head, neck, paint, gear ("" = nothing)
  char preview[4][16] = {"", "", "", ""};     // a locked item being tried on in Style (not saved)
  int previewStage = -1;                   // Style: tap the stage name to preview each stage
  struct Item { char id[16], name[18]; uint8_t slot; int xp; bool unlocked; } items[32];
  int itemCount = 0;
} pet;
enum Slot { SLOT_HEAD, SLOT_NECK, SLOT_PAINT, SLOT_GEAR, SLOT_COUNT };
static const char *const SLOT_NAMES[SLOT_COUNT] = {"head", "neck", "paint", "gear"};
static uint32_t nextPet = 0;
static const uint32_t PET_STALE_MS = 10 * 60000UL;   // older than this, guess the mood locally

static bool nightNow() {
  struct tm t;
  if (!timeValid() || !getLocalTime(&t, 0)) return false;
  return NIGHT_START > NIGHT_END ? (t.tm_hour >= NIGHT_START || t.tm_hour < NIGHT_END)
                                 : (t.tm_hour >= NIGHT_START && t.tm_hour < NIGHT_END);
}
static bool petFresh() { return pet.ok && millis() - pet.fetchedMs < PET_STALE_MS; }
// Without a recent reading (PC off or asleep) Volt just idles, and sleeps at night.
static PetMood petMoodNow() { return petFresh() ? pet.mood : nightNow() ? PM_SLEEPY : PM_IDLE; }
static const char *petNote() { return petFresh() ? pet.note : ""; }
// What Volt wears and does besides its mood. The weather parts come from wx; the rest
// (idle activities, snowman progress) from an Idler, below.
enum Activity { ACT_NONE, ACT_HUM, ACT_JUGGLE };

// Holidays: each shows on the idle screen for HOLIDAY_DAYS before it and on the day.
// When two windows overlap the nearer holiday wins (Christmas until the 25th, then
// New Year's).
enum Holiday { HOL_NONE, HOL_NEWYEAR, HOL_VALENTINE, HOL_STPAT, HOL_EASTER, HOL_JULY4,
               HOL_HALLOWEEN, HOL_THANKS, HOL_XMAS, HOL_COUNT };
static const char *const HOL_NAMES[HOL_COUNT] = {"", "New Year's", "Valentine's Day", "St. Patrick's Day",
                                                 "Easter", "the 4th of July", "Halloween", "Thanksgiving", "Christmas"};
static const char *const HOL_GREETINGS[HOL_COUNT] = {"", "Happy New Year!", "Happy Valentine's Day!", "Happy St. Patrick's Day!",
                                                     "Happy Easter!", "Happy 4th of July!", "Happy Halloween!",
                                                     "Happy Thanksgiving!", "Merry Christmas!"};

static time_t dayNoon(int year, int mon, int mday) {   // mon 0-11
  struct tm t = {};
  t.tm_year = year - 1900; t.tm_mon = mon; t.tm_mday = mday; t.tm_hour = 12; t.tm_isdst = -1;
  return mktime(&t);
}

static void easterDate(int y, int &mon, int &mday) {   // Anonymous Gregorian algorithm
  int a = y % 19, b = y / 100, c = y % 100, d = b / 4, e = b % 4, f = (b + 8) / 25, g = (b - f + 1) / 3;
  int h = (19 * a + b - d - g + 15) % 30, i = c / 4, k = c % 4, l = (32 + 2 * e + 2 * i - h - k) % 7;
  int m = (a + 11 * h + 22 * l) / 451, x = h + l - 7 * m + 114;
  mon = x / 31 - 1;
  mday = x % 31 + 1;
}

static int thanksgivingDay(int y) {                    // 4th Thursday of November
  struct tm t = {};
  t.tm_year = y - 1900; t.tm_mon = 10; t.tm_mday = 1; t.tm_hour = 12; t.tm_isdst = -1;
  mktime(&t);
  return 1 + (4 - t.tm_wday + 7) % 7 + 21;
}

static int holidayLead(Holiday h) {
  return h == HOL_XMAS || h == HOL_HALLOWEEN ? HOLIDAY_DAYS_LONG : HOLIDAY_DAYS;
}

// The holiday whose window today falls in, and how many days until it (0 = today).
// A window runs from `lead` days before the holiday to the day itself, but never
// starts before the day after the previous holiday (so Christmas waits for
// Thanksgiving to pass, and New Year's for Christmas). Windows therefore can't overlap.
static Holiday holidayFor(const struct tm &now, int &daysTo) {
  const time_t today = dayNoon(now.tm_year + 1900, now.tm_mon, now.tm_mday);
  struct Dated { Holiday h; int days; } all[24];
  int count = 0;
  for (int y = now.tm_year + 1899; y <= now.tm_year + 1901; y++) {   // last year .. next year
    int em, ed;
    easterDate(y, em, ed);
    const struct { Holiday h; int mon, mday; } list[8] = {
        {HOL_NEWYEAR, 0, 1}, {HOL_VALENTINE, 1, 14}, {HOL_STPAT, 2, 17}, {HOL_EASTER, em, ed},
        {HOL_JULY4, 6, 4}, {HOL_HALLOWEEN, 9, 31}, {HOL_THANKS, 10, thanksgivingDay(y)}, {HOL_XMAS, 11, 25}};
    for (auto &c : list)   // already in calendar order within a year (Easter is always after Mar 17)
      all[count++] = {c.h, (int)lround(difftime(dayNoon(y, c.mon, c.mday), today) / 86400.0)};
  }
  for (int i = 1; i < count; i++)
    if (all[i].days >= 0 && all[i].days <= holidayLead(all[i].h) && all[i - 1].days < 0) {
      daysTo = all[i].days;
      return all[i].h;
    }
  daysTo = 999;
  return HOL_NONE;
}

static int holDemo = HOL_NONE;   // Pet tab demo: tap "Day N" to cycle; HOL_NONE = the real date

// The holiday to show now: the demo if one is picked, else today's (worked out once a minute).
static Holiday currentHoliday(int *daysOut = nullptr) {
  static Holiday cached = HOL_NONE;
  static int cachedDays = 999, cachedMin = -1;
  if (holDemo != HOL_NONE) { if (daysOut) *daysOut = 0; return (Holiday)holDemo; }
  struct tm t;
  if (timeValid() && getLocalTime(&t, 0) && t.tm_min != cachedMin) {
    cachedMin = t.tm_min;
    Holiday was = cached;
    cached = holidayFor(t, cachedDays);
    if (cached != was || cachedDays == 999)
      Serial.printf("Holiday %04d-%02d-%02d: %s (%d days)\n", t.tm_year + 1900, t.tm_mon + 1, t.tm_mday,
                    cached ? HOL_NAMES[cached] : "none", cachedDays);
  }
  if (daysOut) *daysOut = cachedDays;
  return cached;
}

// Closet items (pc/pet.py ITEMS); ids the firmware doesn't know are just not drawn.
// Each *_IDS table is in its enum's order.
enum HeadItem { HEAD_NONE, HEAD_FLOWER, HEAD_PHONES, HEAD_CROWN, HEAD_SPROUT, HEAD_PROPELLER,
                HEAD_HALO, HEAD_VIKING, HEAD_COUNT };
enum NeckItem { NECK_NONE, NECK_BOWTIE, NECK_BANDANA, NECK_MEDAL, NECK_TIE, NECK_LEI, NECK_BELL,
                NECK_PENDANT, NECK_COUNT };
enum GearItem { GEAR_NONE, GEAR_BELT, GEAR_CHAINMAIL, GEAR_WINGGUARDS, GEAR_KNIGHT, GEAR_CAPE,
                GEAR_GOLD, GEAR_COUNT };
enum Paint { PAINT_STEEL, PAINT_MINT, PAINT_SUNSET, PAINT_GOLD, PAINT_COBALT, PAINT_ROSE, PAINT_RUBY,
             PAINT_MOSS, PAINT_NIGHT, PAINT_PRISM, PAINT_COUNT };
static const char *const HEAD_IDS[HEAD_COUNT] = {"", "flower", "headphones", "crown", "sprout",
                                                 "propeller", "halo", "viking"};
static const char *const NECK_IDS[NECK_COUNT] = {"", "bowtie", "bandana", "medal", "necktie", "lei",
                                                 "bell", "pendant"};
static const char *const GEAR_IDS[GEAR_COUNT] = {"", "belt", "chainmail", "wingguards", "knight", "cape",
                                                 "goldarmor"};
static const char *const PAINT_IDS[PAINT_COUNT] = {"steel", "mint", "sunset", "gold", "cobalt", "rose",
                                                   "ruby", "moss", "night", "prism"};
static uint8_t idIndex(const char *const *ids, int count, const char *id) {
  for (int i = 1; i < count; i++)
    if (!strcmp(ids[i], id)) return i;
  return 0;   // none / steel, and ids this firmware doesn't know
}

struct VoltExtras {
  int stage = 2;                     // growth: 0 Hatchling .. 3 Champion
  uint8_t head = HEAD_NONE, neck = NECK_NONE, paint = PAINT_STEEL;   // what he's wearing
  uint8_t gear = GEAR_NONE;          // on the body: holiday hats never hide it
  Holiday holiday = HOL_NONE;        // hat, background and (idle screen) a prop beside him
  bool rain = false, snow = false;   // weather falling behind Volt (+ an umbrella in the rain)
  bool fog = false;                  // marine layer drifting past
  bool beanie = false;               // below CHILLY_F: beanie and scarf
  bool cocoa = false;                // below COLD_F: a steaming mug beside him
  bool shades = false;               // HOT_F and up, daytime, dry
  bool shiver = false;               // below FROSTY_F, even bundled up
  bool wide = false;                 // room to Volt's left (idle screen): mug or snowman go there
  int snowman = 0;                   // 0 none .. 5 finished (real snow only)
  Activity act = ACT_NONE;
  uint32_t actN = 0;                 // frames since the activity started
  int charge = -1;                   // charging scene: 0..100 progress, -1 when not charging
};

static float tempF() { return WEATHER_FAHRENHEIT ? wx.temp : wx.temp * 9 / 5 + 32; }
static bool snowing() { return wx.ok && ((wx.code >= 71 && wx.code <= 77) || wx.code == 85 || wx.code == 86); }
static bool foggy() { return wx.ok && (wx.code == 45 || wx.code == 48); }

// Weather demo: tap Volt's name on the Pet tab to cycle through the outfits without waiting
// for the weather, then back to the real thing. Not saved across reboots.
enum WxDemo { DEMO_OFF, DEMO_CHILLY, DEMO_COLD, DEMO_FOG, DEMO_RAIN, DEMO_HOT, DEMO_COUNT };
static int wxDemo = DEMO_OFF;
static const char *const DEMO_NAMES[DEMO_COUNT] = {
    "Real weather again", "Demo: chilly (under 55F)", "Demo: cold night (under 40F)",
    "Demo: foggy morning", "Demo: rainy day", "Demo: hot day (80F+)"};

static bool snowmanWeather() { return !wxDemo && snowing(); }

static VoltExtras weatherExtras() {
  VoltExtras e;
  switch (wxDemo) {
    case DEMO_CHILLY: e.beanie = true; return e;
    case DEMO_COLD: e.beanie = e.cocoa = e.shiver = true; return e;
    case DEMO_FOG: e.fog = e.beanie = true; return e;
    case DEMO_RAIN: e.rain = true; return e;
    case DEMO_HOT: e.shades = true; return e;
  }
  if (!wx.ok) return e;
  float f = tempF();
  e.snow = snowing();
  e.rain = wx.rainNow && !e.snow;
  e.fog = foggy();
  e.beanie = f < CHILLY_F;
  e.cocoa = f < COLD_F;
  e.shiver = f < FROSTY_F;
  e.shades = wx.isDay && f >= HOT_F && !wx.rainNow;
  return e;
}

// Weather plus who Volt is now: his growth stage and the clothes he has on.
static VoltExtras petExtras() {
  VoltExtras e = weatherExtras();
  e.stage = pet.previewStage >= 0 ? pet.previewStage : pet.stage;
  auto on =[](int s) { return pet.preview[s][0] ? pet.preview[s] : pet.wear[s]; };   // try-ons win
  const char *h = on(SLOT_HEAD), *nk = on(SLOT_NECK), *pt = on(SLOT_PAINT);
  e.head = idIndex(HEAD_IDS, HEAD_COUNT, h);
  e.neck = idIndex(NECK_IDS, NECK_COUNT, nk);
  e.paint = idIndex(PAINT_IDS, PAINT_COUNT, pt);
  e.gear = idIndex(GEAR_IDS, GEAR_COUNT, on(SLOT_GEAR));
  return e;
}

// Every 20-45 s a calm Volt (idle or happy) hums or bounces a spark for a few seconds.
// In snowman weather with room to spare it builds one, a piece every 2.5 s.
struct Idler {
  Activity act = ACT_NONE;
  uint32_t actStart = 0, actUntil = 0, nextAct = 0, nextSnow = 0;
  int snowman = 0;
  uint32_t frameAtStart = 0;

  void reset() { *this = Idler(); }

  void tick(PetMood m, bool snowmanOk, uint32_t frame) {
    uint32_t now = millis();
    bool calm = m == PM_IDLE || m == PM_HAPPY;
    if (!nextAct) nextAct = now + random(8000, 15000);
    if (act != ACT_NONE && ((int32_t)(now - actUntil) >= 0 || !calm)) {
      act = ACT_NONE;
      nextAct = now + random(20000, 45000);
    }
    if (act == ACT_NONE && calm && !building() && (int32_t)(now - nextAct) >= 0) {
      act = random(2) ? ACT_HUM : ACT_JUGGLE;
      actUntil = now + 4500;
      frameAtStart = frame;
    }
    if (snowmanOk && calm && snowman < 5 && (int32_t)(now - nextSnow) >= 0) {
      if (nextSnow) snowman++;
      nextSnow = now + 2500;
    }
  }
  bool building() const { return snowman > 0 && snowman < 5; }

  void apply(VoltExtras &e, uint32_t frame) const {
    e.act = act;
    e.actN = frame - frameAtStart;
    e.snowman = e.wide ? snowman : 0;
  }
};

static void readPet(JsonDocument &doc) {
  const char *m = doc["mood"] | "idle";
  pet.mood = !strcmp(m, "happy")     ? PM_HAPPY
             : !strcmp(m, "hungry")  ? PM_HUNGRY
             : !strcmp(m, "sleepy")  ? PM_SLEEPY
             : !strcmp(m, "sad")     ? PM_SAD
             : !strcmp(m, "nervous") ? PM_NERVOUS
             : !strcmp(m, "working") ? PM_WORKING   // LangChat is busy on a task
             : !strcmp(m, "gaming")  ? PM_GAMING    // you're playing a game; so is Volt
                                     : PM_IDLE;
  pet.battery = doc["battery"] | 0;
  pet.fun = doc["fun"] | 0;
  pet.ageDays = doc["age_days"] | 0;
  pet.streak = doc["streak"] | 0;
  strlcpy(pet.name, doc["name"] | "Volt", sizeof pet.name);
  strlcpy(pet.note, doc["note"] | "", sizeof pet.note);
  if (!doc["stage"].isNull()) {   // an older listener has no growth: keep Volt Grown
    pet.xp = doc["xp"] | 0;
    pet.stage = constrain(doc["stage"] | 2, 0, VOLT_STAGES - 1);
    pet.nextStageXp = doc["next_stage_xp"].isNull() ? -1 : (doc["next_stage_xp"] | -1);
    strlcpy(pet.stageName, doc["stage_name"] | "", sizeof pet.stageName);
    JsonVariant nu = doc["next_unlock"];
    strlcpy(pet.nextUnlock, nu.isNull() ? "" : (nu["name"] | ""), sizeof pet.nextUnlock);
    pet.nextUnlockXp = nu.isNull() ? -1 : (nu["xp"] | -1);
    for (int s = 0; s < SLOT_COUNT; s++) {
      JsonVariant w = doc["wear"][SLOT_NAMES[s]];
      strlcpy(pet.wear[s], w.isNull() ? (s == SLOT_PAINT ? "steel" : "") : (w | ""), sizeof pet.wear[s]);
    }
    pet.itemCount = 0;
    for (JsonObject it : doc["items"].as<JsonArray>()) {
      if (pet.itemCount >= (int)(sizeof pet.items / sizeof pet.items[0])) break;
      auto &d = pet.items[pet.itemCount];
      const char *slot = it["slot"] | "";
      int s = 0;
      while (s < SLOT_COUNT && strcmp(slot, SLOT_NAMES[s])) s++;
      if (s == SLOT_COUNT) continue;
      strlcpy(d.id, it["id"] | "", sizeof d.id);
      strlcpy(d.name, it["name"] | "", sizeof d.name);
      d.slot = s;
      d.xp = it["xp"] | 0;
      d.unlocked = it["unlocked"] | false;
      pet.itemCount++;
    }
  }
  pet.ok = true;
  pet.fetchedMs = millis();
}

// GET /api/pet, or POST /api/pet/<action> when action is given. Returns the HTTP status.
static int petRequest(const char *action, int timeoutMs) {
  if (pcHost.isEmpty()) return -1;
  HTTPClient http;
  http.setConnectTimeout(timeoutMs);
  http.setTimeout(timeoutMs);
  http.begin(pcUrl(action ? (String("/api/pet/") + action).c_str() : "/api/pet"));
  http.addHeader("X-Token", PC_TOKEN);
  int status = action ? http.POST("") : http.GET();
  if (status < 0) needDiscover = true;
  if (status == 200) {
    JsonDocument doc;
    if (!deserializeJson(doc, http.getString()) && (doc["ok"] | false)) {
      readPet(doc);
      if (action) strlcpy(pet.msg, doc["message"] | "", sizeof pet.msg);
    } else {
      status = 0;  // bad JSON, or the pet is turned off on the PC
    }
  }
  http.end();
  return status;
}

static int petAction(const char *action) {
  crumb("pet");
  int status = petRequest(action, 4000);
  if (status != 200) snprintf(pet.msg, sizeof pet.msg, "PC not reachable (%d)", status);
  pet.msgUntil = millis() + 4000;
  return status;
}

// ---- drawing ----------------------------------------------------------------
static void drawTabs() {
  const char *names[TAB_COUNT];
  for (int i = 0; i < TAB_COUNT; i++) names[i] = SCREEN_NAMES[TABS[i]];
  const int tw = W / TAB_COUNT;
  int font = 4;   // one size for every tab: the big font only if all the names fit in it
  for (int i = 0; i < TAB_COUNT; i++)
    if (tft.textWidth(names[i], 4) > tw - 8) font = 2;
  for (int i = 0; i < TAB_COUNT; i++) {
    bool active = screen == TABS[i];
    uint16_t bg = active ? C.accent : C.panel;
    int x = i * tw, w = i == TAB_COUNT - 1 ? W - x : tw;
    tft.fillRect(x, TAB_Y, w, H - TAB_Y, bg);
    centerText(names[i], x + w / 2, TAB_Y + (font == 4 ? 9 : 12), font, active ? C.bg : C.text, bg);
    if (i) tft.drawFastVLine(x, TAB_Y, H - TAB_Y, C.bg);
  }
}

// The two-way sub-tab strip the Clock and PC tabs share.
static void drawSubTabs(const char *a, const char *b, int active) {
  const char *names[2] = {a, b};
  const int w = (W - 16) / 2;
  tft.fillRect(0, SUB_Y, W, SUB_H, C.bg);
  for (int i = 0; i < 2; i++) {
    uint16_t bg = active == i ? C.accent : C.panel;
    tft.fillRoundRect(8 + i * w + (i ? 2 : 0), SUB_Y + 2, w - 2, SUB_H - 5, 6, bg);
    centerText(names[i], 8 + i * w + w / 2, SUB_Y + 5, 2, active == i ? C.bg : C.text, bg);
  }
}

// ---- Usage tab ----------------------------------------------------------------
static void fmtDuration(long s, char *out, size_t n) {
  if (s < 3600) snprintf(out, n, "%ldm", max(1L, s / 60));
  else if (s < 48 * 3600) snprintf(out, n, "%ldh %02ldm", s / 3600, (s % 3600) / 60);
  else snprintf(out, n, "%ldd %ldh", s / 86400, (s % 86400) / 3600);
}

static void drawDial(int cx, const char *label, const Dial &d) {
  const int cy = 88, r = 62, ir = 50;
  long since = (millis() - usage.fetchedMs) / 1000;
  tft.fillRect(cx - 78, 14, 156, 186, C.bg);
  tft.drawSmoothArc(cx, cy, r, ir, 60, 300, C.panel, C.bg, true);
  char buf[40];
  if (!d.has) {
    centerText("--", cx, cy - 12, 4, C.dim, C.bg);
    centerText(label, cx, cy + 16, 2, C.dim, C.bg);
    centerText("not reported", cx, 158, 2, C.dim, C.bg);
    return;
  }
  uint16_t col = d.stale ? C.dim : d.pct >= 80 ? C.warn : d.pct >= 50 ? C.busy : C.on;
  int end = 60 + 240 * min(d.pct, 100) / 100;
  if (end > 61) tft.drawSmoothArc(cx, cy, r, ir, 60, end, col, C.bg, true);
  snprintf(buf, sizeof buf, "%d%%", d.pct);
  centerText(buf, cx, cy - 12, 4, d.stale ? C.dim : C.text, C.bg);
  centerText(label, cx, cy + 16, 2, C.dim, C.bg);

  long left = d.resetsIn < 0 ? -1 : d.resetsIn - since;
  if (left > 0) {
    char dur[16];
    fmtDuration(left, dur, sizeof dur);
    snprintf(buf, sizeof buf, "resets in %s", dur);
  } else {
    snprintf(buf, sizeof buf, left == 0 ? "resetting now" : "reset time unknown");
  }
  centerText(buf, cx, 158, 2, d.stale ? C.dim : C.text, C.bg);

  char ago[16];
  fmtDuration(d.age + since, ago, sizeof ago);
  snprintf(buf, sizeof buf, "%s, %s ago%s", strncmp(d.source, "Claude ", 7) ? d.source : d.source + 7,
           ago, d.stale ? " (stale)" : "");
  centerText(buf, cx, 178, 1, C.dim, C.bg);
}

static void drawUsage() {
  if (!usage.ok) {
    tft.fillRect(0, 0, W, TAB_Y, C.bg);
    centerText(usage.msg[0] ? usage.msg : "Loading usage...", W / 2, 90, 2, C.dim, C.bg);
    return;
  }
  centerText("Claude usage", W / 2, 0, 2, C.dim, C.bg);
  drawDial(W / 4, "5-hour", usage.session);
  drawDial(3 * W / 4, "Week", usage.week);
  // Under the dials: why they may be going stale (the PC's sign-in expired, say).
  tft.fillRect(0, 188, W, TAB_Y - 188, C.bg);
  if (usage.note[0]) centerText(usage.note, W / 2, 192, 1, C.warn, C.bg);
}

static void drawClock() {
  tft.fillRect(0, 0, W, 88, C.bg);
  struct tm t;
  if (!timeValid() || !getLocalTime(&t, 10)) {
    centerText(WiFi.status() == WL_CONNECTED ? "Getting time..." : "Connecting to Wi-Fi...",
               W / 2, 36, 4, C.dim, C.bg);
    return;
  }
  char buf[32];
  int hour = CLOCK_24H ? t.tm_hour : ((t.tm_hour + 11) % 12 + 1);
  snprintf(buf, sizeof buf, CLOCK_24H ? "%02d:%02d" : "%d:%02d", hour, t.tm_min);
  centerText(buf, W / 2 - (CLOCK_24H ? 0 : 16), 2, 7, C.text, C.bg);
  if (!CLOCK_24H) {
    tft.setTextColor(C.dim, C.bg);
    int right = W / 2 - 16 + tft.textWidth(buf, 7) / 2;
    tft.drawString(t.tm_hour < 12 ? "AM" : "PM", right + 6, 24, 4);
  }
  strftime(buf, sizeof buf, "%A, %B %e", &t);
  centerText(buf, W / 2, 58, 4, C.dim, C.bg);
}

// "3 PM" / "15:00"; withSuffix=false gives "3" so a range can share one AM/PM.
static void fmtHour(int h, bool withSuffix, char *out, size_t n) {
  if (CLOCK_24H) { snprintf(out, n, "%02d:00", h); return; }
  int h12 = (h + 11) % 12 + 1;
  if (withSuffix) snprintf(out, n, "%d %s", h12, h < 12 ? "AM" : "PM");
  else snprintf(out, n, "%d", h12);
}

// "Rain likely 3-5 PM (60%)", "Rain likely now-5 PM (80%)", "Rain likely from 9 PM (40%)",
// or "No rain expected next 12 h".
static void rainText(char *out, size_t n) {
  if (!wx.rainSoon) { snprintf(out, n, "No rain expected next 12 h"); return; }
  char a[12], b[12];
  bool samePart = !CLOCK_24H && ((wx.rainFrom < 12) == (wx.rainTo < 12));
  fmtHour(wx.rainTo, true, b, sizeof b);
  if (wx.rainNow) {
    if (wx.rainOpenEnded) snprintf(out, n, "Rain likely now (%d%%)", wx.rainPeak);
    else snprintf(out, n, "Rain likely now-%s (%d%%)", b, wx.rainPeak);
    return;
  }
  fmtHour(wx.rainFrom, !samePart, a, sizeof a);
  if (wx.rainOpenEnded) {
    fmtHour(wx.rainFrom, true, a, sizeof a);
    snprintf(out, n, "Rain likely from %s (%d%%)", a, wx.rainPeak);
  } else {
    snprintf(out, n, "Rain likely %s-%s (%d%%)", a, b, wx.rainPeak);
  }
}

static void drawWeather() {
  tft.fillRect(0, 88, W, SUB_Y - 88, C.bg);
  tft.drawFastHLine(10, 90, W - 20, C.panel);
  if (!wx.ok) {
    centerText(wx.error[0] ? wx.error : "Loading weather...", W / 2, 124, 2, C.dim, C.bg);
    return;
  }
  drawWeatherIcon(8, 96, wx.code, wx.isDay);

  char buf[32];
  snprintf(buf, sizeof buf, "%d", (int)lroundf(wx.temp));
  tft.setTextColor(C.text, C.bg);
  tft.drawString(buf, 82, 102, 6);
  int degX = 82 + tft.textWidth(buf, 6) + 6;
  tft.drawCircle(degX, 108, 4, C.text);
  tft.drawCircle(degX, 108, 3, C.text);

  const char *u = WEATHER_FAHRENHEIT ? "mph" : "km/h";
  tft.setTextColor(C.text, C.bg);
  tft.drawString(wmoText(wx.code), 178, 96, 2);
  tft.setTextColor(C.dim, C.bg);
  snprintf(buf, sizeof buf, "High %d  Low %d", (int)lroundf(wx.hi), (int)lroundf(wx.lo));
  tft.drawString(buf, 178, 113, 2);
  snprintf(buf, sizeof buf, "Rain %d%%  Hum %d%%", wx.rainPct, wx.humidity);
  tft.drawString(buf, 178, 129, 2);
  snprintf(buf, sizeof buf, "Wind %d %s", (int)lroundf(wx.wind), u);
  tft.drawString(buf, 178, 145, 2);
  char rain[48];
  rainText(rain, sizeof rain);
  tft.setTextColor(wx.rainSoon ? C.rain : C.dim, C.bg);
  tft.drawString(rain, 10, 161, 2);

  tft.setTextColor(C.dim, C.bg);
  tft.setTextDatum(TR_DATUM);
  tft.drawString(wx.error[0] ? wx.error : (String("Updated ") + wx.updated).c_str(), W - 6, 165, 1);
  tft.setTextDatum(TL_DATUM);
}

// ---- Clock > Radar ------------------------------------------------------------------
// The last hour of rain radar as JPEG frames the PC builds (pc/radar.py), kept in RAM and
// looped oldest to newest with a pause on the newest. Frames load one per pass of loop(),
// newest first, so the current picture shows within seconds and taps still work while
// the rest arrive. Tap the map to switch between the local and regional view.
static const int RADAR_MAX = 8;
static const uint32_t RADAR_MAX_JPG = 40000;   // the PC's are ~7 KB
struct RadarFrame { uint32_t t; uint8_t *jpg; uint32_t len; };
static RadarFrame radarFrames[RADAR_MAX];
static int radarCount = 0, radarShown = -1;
static bool radarRegional = false;
static char radarMsg[48] = "";
static uint32_t nextRadar = 0, nextRadarFrame = 0, radarRetry = 0;

static void radarFree() {
  for (int i = 0; i < radarCount; i++) free(radarFrames[i].jpg);
  radarCount = 0;
  radarShown = -1;
  nextRadar = radarRetry = 0;
}

static String radarQuery() {
  return String("?lat=") + String(WEATHER_LAT, 3) + "&lon=" + String(WEATHER_LON, 3) +
         "&view=" + (radarRegional ? "regional" : "local");
}

// TJpg_Decoder hands over 16x16 blocks of native RGB565.
static bool jpgToTft(int16_t x, int16_t y, uint16_t w, uint16_t h, uint16_t *bmp) {
  if (y >= SUB_Y) return false;
  if (swapRB)   // this panel's red/blue swap, which rgb() handles for everything else
    for (uint32_t i = 0, n = (uint32_t)w * h; i < n; i++) {
      uint16_t p = bmp[i];
      bmp[i] = (uint16_t)(p << 11) | (p & 0x07E0) | (p >> 11);
    }
  tft.pushImage(x, y, w, min<int>(h, SUB_Y - y), bmp);
  return true;
}

static void radarMessage(const char *msg) {
  tft.fillRect(0, 0, W, SUB_Y, C.bg);
  centerText(msg, W / 2, 80, 2, C.dim, C.bg);
}

static void radarDraw(int i) {
  const RadarFrame &f = radarFrames[i];
  tft.setSwapBytes(true);
  TJpgDec.drawJpg(0, 0, f.jpg, f.len);
  tft.setSwapBytes(false);
  // the frame's time top left, the view top right (tap the map to switch)
  char buf[16];
  time_t tt = f.t;
  struct tm tm;
  localtime_r(&tt, &tm);
  if (CLOCK_24H) snprintf(buf, sizeof buf, "%02d:%02d", tm.tm_hour, tm.tm_min);
  else snprintf(buf, sizeof buf, "%d:%02d %s", (tm.tm_hour + 11) % 12 + 1, tm.tm_min, tm.tm_hour < 12 ? "AM" : "PM");
  tft.setTextColor(C.text, C.panel);
  int tw = tft.textWidth(buf, 2);
  tft.fillRoundRect(4, 4, tw + 10, 20, 5, C.panel);
  tft.drawString(buf, 9, 6, 2);
  const char *v = radarRegional ? "Regional" : "Local";
  tw = tft.textWidth(v, 2);
  tft.fillRoundRect(W - tw - 14, 4, tw + 10, 20, 5, C.panel);
  tft.drawString(v, W - tw - 9, 6, 2);
  for (int k = 0; k < radarCount; k++)   // one dot per frame, the shown one lit
    tft.fillCircle(10 + k * 10, SUB_Y - 9, 3, k == i ? C.accent : radarFrames[k].jpg ? C.dim : C.panel);
  radarShown = i;
}

// The frame list from the PC. Frames already loaded are kept; ones that aged out go.
static bool radarFetchIndex() {
  if (pcHost.isEmpty()) { strcpy(radarMsg, "Looking for the PC listener..."); return false; }
  HTTPClient http;
  http.setConnectTimeout(2000);
  http.setTimeout(5000);
  http.begin(pcUrl((String("/api/radar") + radarQuery()).c_str()));
  http.addHeader("X-Token", PC_TOKEN);
  int status = http.GET();
  if (status != 200) {
    if (status == 404) strcpy(radarMsg, "Update desk_listener.py for radar");
    else if (status == 401) strcpy(radarMsg, "PC rejected the token (check secrets.h)");
    else snprintf(radarMsg, sizeof radarMsg, "PC listener not reachable (%d)", status);
    if (status < 0) needDiscover = true;
    http.end();
    return false;
  }
  JsonDocument doc;
  DeserializationError err = deserializeJson(doc, http.getString());
  http.end();
  if (err) { strcpy(radarMsg, "PC sent bad JSON"); return false; }
  if (!(doc["ok"] | false)) { strlcpy(radarMsg, doc["message"] | "No radar", sizeof radarMsg); return false; }
  uint32_t shownT = radarShown >= 0 ? radarFrames[radarShown].t : 0;
  JsonArray list = doc["frames"].as<JsonArray>();
  RadarFrame next[RADAR_MAX];
  int n = 0, skip = max(0, (int)list.size() - RADAR_MAX);   // keep the newest
  for (JsonVariant v : list) {
    if (skip > 0) { skip--; continue; }
    uint32_t t = v["time"] | 0UL;
    next[n] = {t, nullptr, 0};
    for (int i = 0; i < radarCount; i++)
      if (radarFrames[i].t == t && radarFrames[i].jpg) {
        next[n] = radarFrames[i];
        radarFrames[i].jpg = nullptr;     // moved, so the free below skips it
      }
    n++;
  }
  for (int i = 0; i < radarCount; i++) free(radarFrames[i].jpg);
  memcpy(radarFrames, next, sizeof(RadarFrame) * n);
  radarCount = n;
  radarShown = -1;
  for (int i = 0; i < n; i++)
    if (radarFrames[i].jpg && radarFrames[i].t == shownT) radarShown = i;
  if (!n) { strcpy(radarMsg, "No radar frames right now"); return false; }
  radarMsg[0] = 0;
  return true;
}

// Download frame i into RAM. Returns the HTTP status (200 = loaded), 0 when it didn't fit.
static int radarFetchFrame(int i) {
  RadarFrame &f = radarFrames[i];
  char path[40];
  snprintf(path, sizeof path, "/api/radar/%lu.jpg", (unsigned long)f.t);
  HTTPClient http;
  http.setConnectTimeout(2000);
  http.setTimeout(15000);   // a frame the PC hasn't built yet takes it a few seconds
  http.begin(pcUrl((String(path) + radarQuery()).c_str()));
  http.addHeader("X-Token", PC_TOKEN);
  int status = http.GET();
  int len = http.getSize();
  if (status == 200) {
    status = 0;
    if (len > 0 && (uint32_t)len <= RADAR_MAX_JPG && ESP.getMaxAllocHeap() > (uint32_t)len + 30000) {
      uint8_t *buf = (uint8_t *)malloc(len);
      if (buf) {
        WiFiClient *st = http.getStreamPtr();
        int got = 0;
        uint32_t until = millis() + 10000;
        while (got < len && (int32_t)(millis() - until) < 0) {
          esp_task_wdt_reset();   // a frame read can take up to 10 s; feed so it can't fire mid-download
          int a = st->available();
          if (a > 0) got += st->readBytes(buf + got, min(a, len - got));
          else if (!http.connected()) break;
          else delay(2);
        }
        if (got == len) { f.jpg = buf; f.len = len; status = 200; }
        else free(buf);
      }
    }
    if (status != 200) strcpy(radarMsg, "Not enough memory for radar");
  } else {
    snprintf(radarMsg, sizeof radarMsg, "Radar frame failed (%d)", status);
    if (status < 0) needDiscover = true;
  }
  http.end();
  return status;
}

static void radarStep(bool online) {
  uint32_t now = millis();
  if (online && (int32_t)(now - nextRadar) >= 0) {
    bool ok = radarFetchIndex();
    nextRadar = millis() + (ok ? RADAR_EVERY_SEC * 1000UL : 15000UL);
    if (!ok && radarShown < 0) radarMessage(radarMsg);
    return;
  }
  if (online && (int32_t)(now - radarRetry) >= 0)
    for (int i = radarCount - 1; i >= 0; i--) {   // one missing frame per pass, newest first
      if (radarFrames[i].jpg) continue;
      int status = radarFetchFrame(i);
      if (status == 200) {
        if (radarShown < 0) { radarDraw(i); nextRadarFrame = millis() + RADAR_HOLD_MS; }
      } else {
        radarRetry = millis() + 10000;
        if (status == 404) nextRadar = 0;          // it aged out: get the new list
        if (radarShown < 0) radarMessage(radarMsg);
      }
      return;
    }
  if ((int32_t)(now - nextRadarFrame) < 0) return;
  int k = radarShown;   // the next loaded frame after the shown one, wrapping round
  for (int step = 0; step < radarCount; step++) {
    k = (k + 1) % max(1, radarCount);
    if (radarCount && radarFrames[k].jpg) break;
  }
  if (radarCount && radarFrames[k].jpg && k != radarShown) radarDraw(k);
  nextRadarFrame = millis() + (k == radarCount - 1 ? RADAR_HOLD_MS : RADAR_FRAME_MS);
}

static void drawClockTab() {
  drawSubTabs("Weather", "Radar", clockSub);
  if (clockSub == CLK_WEATHER) { drawClock(); drawWeather(); }
  else if (radarShown >= 0) radarDraw(radarShown);
  else radarMessage(radarMsg[0] ? radarMsg : "Loading radar...");
}

// ---- PC tab: Monitor or Controls, with the sub-tab strip above the main tabs ------
static void drawPcTabs() { drawSubTabs("Monitor", "Controls", pcSub); }

static uint16_t loadColor(int pct) { return pct >= 85 ? C.warn : pct >= 60 ? C.busy : C.on; }

// A dial like the Usage tab's, redrawn in place (no clear first, so it doesn't flicker
// at the Monitor's refresh rate). pct < 0 draws it empty with "--". Three sit side by
// side, W / 3 apart, so the dial and the line under it stay inside that column.
static void drawGauge(int cx, const char *label, int pct, const char *sub) {
  const int cy = 50, r = 40, ir = 31;
  char buf[12];
  if (pct < 0) {
    tft.drawSmoothArc(cx, cy, r, ir, 60, 300, C.panel, C.bg, true);
    strcpy(buf, "--");
  } else {
    int end = 60 + 240 * pct / 100;
    if (end > 60) tft.drawSmoothArc(cx, cy, r, ir, 60, end, loadColor(pct), C.bg, true);
    if (end < 300) tft.drawSmoothArc(cx, cy, r, ir, end, 300, C.panel, C.bg, true);
    snprintf(buf, sizeof buf, "%d%%", pct);
  }
  tft.setTextPadding(2 * ir - 8);
  centerText(buf, cx, cy - 12, 4, pct < 0 ? C.dim : C.text, C.bg);
  tft.setTextPadding(0);
  centerText(label, cx, cy + 14, 2, C.dim, C.bg);
  tft.setTextPadding(W / 3 - 4);
  centerText(sub, cx, 84, 2, C.text, C.bg);
  tft.setTextPadding(0);
}

// CPU over the last two minutes: one bar per sample, newest on the right. Each column
// is painted bar-then-background, so the graph never blanks between refreshes.
static void drawCpuGraph() {
  const int X = 10, Y = 120, GW = W - 20, GH = 34, step = GW / STATS_HIST;
  for (int i = 0; i < STATS_HIST; i++) {
    int j = stats.histN - STATS_HIST + i;
    int v = j >= 0 ? stats.hist[j] : 0;
    int bh = j >= 0 ? max(1, v * GH / 100) : 0;
    int x = X + i * step;
    tft.fillRect(x, Y, step - 1, GH - bh, C.bg);
    if (bh) tft.fillRect(x, Y + GH - bh, step - 1, bh, loadColor(v));
  }
  tft.drawFastHLine(X, Y + GH, GW, C.panel);
}

static void drawMonitor(bool full) {
  if (!stats.ok) {
    tft.fillRect(0, 0, W, SUB_Y, C.bg);
    centerText(stats.msg[0] ? stats.msg : "Contacting PC...", W / 2, 80, 2, C.dim, C.bg);
    return;
  }
  if (full) tft.fillRect(0, 0, W, SUB_Y, C.bg);
  char a[32], b[40], g[32];
  if (stats.cores > 0) snprintf(a, sizeof a, "%d threads", stats.cores);
  else a[0] = 0;
  if (stats.ramPct >= 0) snprintf(b, sizeof b, "%.1f/%.0f GB", stats.ramUsed, stats.ramTotal);
  else strcpy(b, "not reported");
  if (stats.vramUsed >= 0 && stats.vramTotal > 0)
    snprintf(g, sizeof g, "%.1f/%.0f GB", stats.vramUsed, stats.vramTotal);
  else if (stats.vramUsed >= 0) snprintf(g, sizeof g, "%.1f GB VRAM", stats.vramUsed);
  else strcpy(g, stats.gpuPct >= 0 ? "" : "not reported");
  drawGauge(W / 6, "CPU", stats.cpu, a);
  drawGauge(W / 2, "GPU", stats.gpuPct, g);
  drawGauge(5 * W / 6, "RAM", stats.ramPct, b);
  tft.setTextColor(C.dim, C.bg);
  tft.drawString("CPU, last 2 minutes", 10, 108, 1);
  drawCpuGraph();
  // footer: uptime left, system drive right
  tft.fillRect(0, 158, W, SUB_Y - 158, C.bg);
  tft.setTextColor(C.dim, C.bg);
  if (stats.uptime >= 0) {
    char d[16];
    fmtDuration(stats.uptime, d, sizeof d);
    snprintf(a, sizeof a, "Up %s", d);
    tft.drawString(a, 10, 160, 2);
  }
  if (stats.diskPct >= 0) {
    float freeGb = stats.diskTotal - stats.diskUsed;
    if (freeGb >= 1000) snprintf(b, sizeof b, "C: %d%% used, %.1f TB free", stats.diskPct, freeGb / 1024);
    else snprintf(b, sizeof b, "C: %d%% used, %.0f GB free", stats.diskPct, freeGb);
    tft.setTextDatum(TR_DATUM);
    tft.drawString(b, W - 10, 160, 2);
    tft.setTextDatum(TL_DATUM);
  }
}

static void buttonRect(int i, int &x, int &y, int &w, int &h) {
  w = 148; h = 46;
  x = 8 + (i % 2) * (w + 8);
  y = 4 + (i / 2) * (h + 5);
}

static void drawControls() {
  tft.fillRect(0, 0, W, SUB_Y, C.bg);
  if (!pcOk) {
    centerText(pcMsg[0] ? pcMsg : "Contacting PC...", W / 2, 80, 2, C.dim, C.bg);
    centerText(pcHost.isEmpty() ? "PC address not found yet" : pcHost.c_str(), W / 2, 104, 2, C.dim, C.bg);
    return;
  }
  if (btnCount == 0) centerText("No buttons configured on the PC", W / 2, 80, 2, C.dim, C.bg);
  for (int i = 0; i < btnCount; i++) {
    int x, y, w, h;
    buttonRect(i, x, y, w, h);
    const Btn &b = btns[i];
    bool confirming = i == confirmIdx && millis() < confirmUntil;
    uint16_t fill = confirming                    ? C.warn
                    : !strcmp(b.state, "on")      ? C.on
                    : !strcmp(b.state, "busy")    ? C.busy
                    : !strcmp(b.state, "action")  ? C.accent
                                                  : C.off;
    tft.fillRoundRect(x, y, w, h, 8, fill);
    centerText(b.label, x + w / 2, y + 6, 2, C.text, fill);
    const char *sub = confirming                   ? "Tap again to confirm"
                      : !strcmp(b.state, "on")     ? "ON"
                      : !strcmp(b.state, "off")    ? "OFF"
                      : !strcmp(b.state, "busy")   ? "Working..."
                      : !strcmp(b.state, "action") ? ""
                                                   : "?";
    centerText(sub, x + w / 2, y + 25, 2, C.text, fill);
  }
  centerText(pcMsg, W / 2, 160, 2, C.dim, C.bg);
}

static void drawPc() {
  drawPcTabs();
  if (pcSub == PC_MONITOR) drawMonitor(true);
  else drawControls();
}

// Fetch whatever the open sub-tab shows, draw it, and schedule the next refresh.
static void refreshPc() {
  if (pcSub == PC_MONITOR) {
    bool was = stats.ok;
    crumb("stats");
    fetchStats();
    nextStats = millis() + STATS_EVERY_SEC * 1000UL;
    drawMonitor(!was);   // a full clear only when coming back from a message
  } else {
    crumb("buttons");
    fetchButtons();
    nextButtons = millis() + BUTTONS_EVERY_SEC * 1000UL;
    drawControls();
  }
}

// ---- Volt: drawing -------------------------------------------------------------
// The body comes from include/volt_sprite.h (baked by tools/bake_volt.js); eyes, mouth
// and effects are drawn here each frame, all on the same 40x34 grid, `scale` screen
// pixels per grid pixel. Frames advance about 8 times a second; n counts them.
namespace volt {
TFT_eSprite *S;
int OX, OY, SC, DY, SHX;
uint8_t PAINT = PAINT_STEEL;   // set by draw() from the extras

// Paint jobs: body, shade, belly plate, wing. Prism has no fixed colors: its hue drifts.
const uint8_t PAINTS[PAINT_COUNT - 1][4][3] = {
    {{139, 147, 167}, {92, 100, 120}, {201, 206, 217}, {74, 82, 102}},     // steel
    {{120, 200, 170}, {70, 150, 125}, {210, 240, 225}, {60, 130, 120}},    // mint
    {{240, 150, 90}, {190, 95, 70}, {255, 215, 170}, {170, 80, 110}},      // sunset
    {{235, 190, 70}, {180, 135, 40}, {255, 235, 160}, {160, 110, 40}},     // gold
    {{75, 125, 215}, {45, 85, 165}, {195, 215, 245}, {40, 70, 145}},       // cobalt
    {{245, 150, 190}, {205, 100, 150}, {255, 220, 235}, {180, 90, 150}},   // rose
    {{205, 60, 75}, {150, 35, 55}, {245, 195, 185}, {120, 40, 65}},        // ruby
    {{115, 160, 85}, {75, 115, 55}, {210, 230, 175}, {95, 85, 50}},        // moss
    {{80, 75, 135}, {55, 50, 100}, {175, 170, 220}, {110, 65, 150}},       // night
};
uint16_t PAL[4];   // the current paint's four colors, set by setPaint()

// h 0..359, s and v 0..1.
uint16_t hsv(int h, float s, float v) {
  h = ((h % 360) + 360) % 360;
  float c = v * s, x = c * (1 - fabsf(fmodf(h / 60.0f, 2) - 1)), m = v - c, r, g, b;
  if (h < 60) { r = c; g = x; b = 0; } else if (h < 120) { r = x; g = c; b = 0; }
  else if (h < 180) { r = 0; g = c; b = x; } else if (h < 240) { r = 0; g = x; b = c; }
  else if (h < 300) { r = x; g = 0; b = c; } else { r = c; g = 0; b = x; }
  return rgb((uint8_t)((r + m) * 255), (uint8_t)((g + m) * 255), (uint8_t)((b + m) * 255));
}

void setPaint(uint8_t paint, uint32_t n) {
  PAINT = paint < PAINT_COUNT ? paint : PAINT_STEEL;
  if (PAINT == PAINT_PRISM) {   // a full turn of the color wheel about every 15 s
    const int h = (int)(n * 3 % 360);
    PAL[0] = hsv(h, 0.55f, 0.9f); PAL[1] = hsv(h, 0.6f, 0.65f);
    PAL[2] = hsv(h, 0.2f, 1.0f);  PAL[3] = hsv(h + 90, 0.6f, 0.7f);
    return;
  }
  for (int i = 0; i < 4; i++) { const uint8_t *c = PAINTS[PAINT][i]; PAL[i] = rgb(c[0], c[1], c[2]); }
}

uint16_t paintOf(int part) { return PAL[part]; }

uint16_t colorOf(char c) {
  switch (c) {
    case 'o': return rgb(27, 31, 42);
    case 'b': return paintOf(0);
    case 's': return paintOf(1);
    case 'l': return paintOf(2);
    case 'w': return paintOf(3);
    case 'a': return rgb(242, 165, 65);
    case 'v': return rgb(12, 17, 24);
    case 'e': return rgb(245, 240, 225);   // the hatchling's eggshell
    case 'f': return rgb(200, 192, 175);
    case 'z': return rgb(120, 180, 230);
    default: return C.bg;
  }
}

void px(int x, int y, uint16_t c) { S->fillRect(OX + (x + SHX) * SC, OY + (y + DY) * SC, SC, SC, c); }

struct Pose { int b, f, sw, dy; };   // breath, wing lift, tail sway, whole-body drop

Pose pose(PetMood m, uint32_t n) {
  static const int flap[4] = {0, 1, 2, 1}, sway4[4] = {0, 1, 0, -1}, sway8[8] = {0, 0, 1, 1, 0, 0, -1, -1};
  switch (m) {
    case PM_HAPPY:   return {0, flap[n % 4], sway4[n % 4], -flap[n % 4]};          // bounce and flap
    case PM_SLEEPY:  return {(int)(n / 10 % 2), 0, 0, 1};                          // slow breaths, sunk down
    case PM_HUNGRY:  return {(int)(n / 5 % 2), -1, 0, 0};                          // wings drooped
    case PM_SAD:     return {(int)(n / 8 % 2), -1, 0, 1};
    case PM_NERVOUS: return {(int)(n / 2 % 2), n % 24 < 4 ? flap[n % 4] : 0, 0, 0}; // quick breaths
    case PM_WORKING: return {(int)(n / 8 % 2), (int)(n % 2), 0, 0};                 // wings tapping keys
    case PM_GAMING:  return n % 64 < 10 ? Pose{0, flap[n % 4], sway4[n % 4], -flap[n % 4]}  // scored: a cheer
                                        : Pose{(int)(n / 4 % 2), (int)(n / 2 % 2), 0, 0};   // mashing buttons
    default:         return {(int)(n / 6 % 2), n % 48 < 8 ? flap[n / 2 % 4] : 0, sway8[n / 4 % 8], 0};
  }
}

// A filled, outlined disc on the grid (snowman parts).
void disc(float cx, float cy, float r, uint16_t fill) {
  const uint16_t ol = colorOf('o');
  for (int y = (int)(cy - r - 2); y <= (int)(cy + r + 2); y++)
    for (int x = (int)(cx - r - 2); x <= (int)(cx + r + 2); x++) {
      float d = (x + 0.5f - cx) * (x + 0.5f - cx) + (y + 0.5f - cy) * (y + 0.5f - cy);
      if (d <= r * r) px(x, y, fill);
      else if (d <= (r + 1) * (r + 1)) px(x, y, ol);
    }
}

// Built in five steps to Volt's left (negative grid x), on the idle screen only.
void snowman(int stage) {
  const uint16_t snow = rgb(240, 245, 255), coal = rgb(20, 20, 24), carrot = rgb(255, 140, 40),
                 twig = rgb(130, 90, 55);
  if (stage >= 1) disc(-8, 29.5f, 3.4f, snow);
  if (stage >= 2) disc(-8, 23.5f, 2.6f, snow);
  if (stage >= 3) disc(-8, 18.5f, 2.0f, snow);
  if (stage >= 4) { px(-9, 18, coal); px(-7, 18, coal); px(-6, 19, carrot); px(-5, 19, carrot); }
  if (stage >= 5) {
    px(-11, 23, twig); px(-12, 22, twig); px(-13, 21, twig);
    px(-5, 23, twig); px(-4, 22, twig); px(-3, 21, twig);
    px(-8, 23, coal); px(-8, 25, coal);   // buttons
  }
}

// ---- holidays ----------------------------------------------------------------------
// A small glyph from rows of '#' (and optionally '+' for a second color).
void glyph(int x, int y, const char *const *rows, int h, uint16_t c, uint16_t c2 = 0) {
  for (int r = 0; r < h; r++)
    for (int i = 0; rows[r][i]; i++) {
      if (rows[r][i] == '#') px(x + i, y + r, c);
      else if (rows[r][i] == '+') px(x + i, y + r, c2);
    }
}

void fillEllipse(float cx, float cy, float rx, float ry, uint16_t c) {
  for (int y = (int)(cy - ry - 1); y <= (int)(cy + ry + 1); y++)
    for (int x = (int)(cx - rx - 1); x <= (int)(cx + rx + 1); x++) {
      float dx = (x + 0.5f - cx) / rx, dy = (y + 0.5f - cy) / ry;
      if (dx * dx + dy * dy <= 1) px(x, y, c);
    }
}

// Behind Volt: bats, falling leaves, lights, confetti, hearts, clovers, flowers, fireworks.
void holidayBack(Holiday h, uint32_t n, int x0, int span) {
  switch (h) {
    case HOL_HALLOWEEN: {
      const uint16_t bat = rgb(150, 100, 190);
      static const char *UP[2] = {"#...#", ".###."}, *DOWN[2] = {".###.", "#...#"};
      for (int k = 0; k < 2; k++) {
        int bx = x0 - 5 + (int)((n / 2 + k * 23) % (span + 10)), by = 1 + k * 4;
        glyph(bx, by, (n / 2 + k) % 2 ? UP : DOWN, 2, bat);
      }
      break;
    }
    case HOL_THANKS: {
      const uint16_t cols[3] = {rgb(230, 120, 40), rgb(200, 60, 40), rgb(230, 180, 50)};
      for (int i = 0; i < 9; i++) {
        int y = (int)((n / 3 + i * 7) % (VOLT_H + 2)) - 1;
        int x = x0 + (i * 11 + 4 + (int)((n / 8 + i) % 3)) % span;
        px(x, y, cols[i % 3]); px(x + 1, y + 1, cols[i % 3]);
      }
      break;
    }
    case HOL_XMAS: {   // a string of lights along the top, twinkling
      const uint16_t wire = rgb(30, 90, 50);
      const uint16_t bulbs[4] = {rgb(255, 60, 60), rgb(60, 220, 90), rgb(255, 210, 60), rgb(80, 150, 255)};
      for (int x = x0; x < x0 + span; x++) px(x, -2, wire);
      for (int x = x0 + 1, i = 0; x < x0 + span; x += 4, i++)
        if ((i + n / 4) % 3) px(x, -1, bulbs[(i + n / 12) % 4]);
      break;
    }
    case HOL_NEWYEAR: {
      const uint16_t cols[4] = {rgb(255, 90, 170), rgb(255, 210, 60), rgb(94, 230, 255), rgb(140, 255, 120)};
      for (int i = 0; i < (span > VOLT_W ? 20 : 12); i++) {
        int y = (int)((n / 2 + i * 5) % (VOLT_H + 2)) - 1;
        int x = x0 + (i * 9 + 1 + (int)((n / 5 + i) % 3)) % span;
        px(x, y, cols[i % 4]);
      }
      break;
    }
    case HOL_VALENTINE: {   // small hearts rising
      static const char *HEART[3] = {"#.#", "###", ".#."};
      const uint16_t cols[2] = {rgb(255, 110, 160), rgb(230, 50, 80)};
      for (int i = 0; i < 4; i++) {
        int y = VOLT_H - (int)((n / 2 + i * 9) % (VOLT_H + 4));
        int x = x0 + (i * 17 + 2) % (span - 3);
        glyph(x, y, HEART, 3, cols[i % 2]);
      }
      break;
    }
    case HOL_STPAT: {       // clovers drifting down
      static const char *CLOVER[4] = {".#.", "###", ".#.", "..#"};
      const uint16_t green = rgb(60, 190, 90);
      for (int i = 0; i < 4; i++) {
        int y = (int)((n / 3 + i * 9) % (VOLT_H + 4)) - 4;
        int x = x0 + (i * 13 + 3 + (int)((n / 8 + i) % 2)) % (span - 3);
        glyph(x, y, CLOVER, 4, green);
      }
      break;
    }
    case HOL_EASTER: {      // a row of flowers along the ground, swaying
      const uint16_t stem = rgb(70, 160, 80);
      const uint16_t blooms[3] = {rgb(255, 180, 220), rgb(255, 230, 120), rgb(180, 160, 255)};
      for (int x = x0 + 1, i = 0; x < x0 + span; x += 5, i++) {
        int sway = (int)((n / 6 + i) % 2);
        px(x, 33, stem); px(x + sway, 32, stem); px(x + sway, 31, blooms[i % 3]);
      }
      break;
    }
    case HOL_JULY4: {       // fireworks: two bursts that grow and fade, in turn
      const uint16_t cols[3] = {rgb(255, 70, 70), rgb(245, 245, 255), rgb(80, 130, 255)};
      static const int8_t DIR[8][2] = {{2, 0}, {1, 1}, {0, 2}, {-1, 1}, {-2, 0}, {-1, -1}, {0, -2}, {1, -1}};
      for (int k = 0; k < 2; k++) {
        uint32_t t = n + k * 9, burst = t / 18;
        int ph = (int)(t % 18);
        if (ph < 2 || ph > 14) continue;
        int cx = x0 + 4 + (int)((burst * 17 + k * 29) % (span - 8)), cy = 3 + (int)((burst * 7 + k * 3) % 6);
        int r = min(ph - 1, 6);
        for (auto &d : DIR) px(cx + d[0] * r / 2, cy + d[1] * r / 2, cols[(burst + k) % 3]);
      }
      break;
    }
    default: break;
  }
}

// Beside Volt on the idle screen (grid x -14..-3, standing on the ground at row 32).
void holidayProp(Holiday h, uint32_t n) {
  const uint16_t ol = colorOf('o');
  switch (h) {
    case HOL_HALLOWEEN: {   // jack-o'-lantern with a flickering face
      fillEllipse(-8, 28.5f, 5.2f, 4.3f, ol);
      fillEllipse(-8, 28.5f, 4.5f, 3.6f, rgb(240, 130, 30));
      for (int y = 26; y <= 31; y++) { px(-10, y, rgb(200, 95, 20)); px(-6, y, rgb(200, 95, 20)); }
      px(-8, 24, rgb(60, 140, 60)); px(-7, 23, rgb(60, 140, 60));
      uint16_t glow = n % 7 < 5 ? rgb(255, 220, 80) : rgb(255, 170, 50);
      px(-10, 27, glow); px(-11, 27, glow); px(-6, 27, glow); px(-5, 27, glow); px(-8, 28, glow);
      for (int x = -10; x <= -6; x++) px(x, 30 + ((x & 1) ? 0 : 1), glow);
      break;
    }
    case HOL_THANKS: {      // a pie, still steaming
      for (int x = -13; x <= -3; x++) px(x, 32, rgb(160, 165, 175));
      for (int y = 29; y <= 31; y++)
        for (int x = -12; x <= -4; x++)
          px(x, y, (x + y) % 3 == 0 && y > 29 ? rgb(170, 80, 40) : rgb(225, 175, 105));
      for (int x = -11; x <= -5; x++) px(x, 28, rgb(225, 175, 105));
      for (int w = 0; w < 2; w++) px(-10 + w * 4 + (int)((n / 4 + w) % 2), 26 - (int)((n / 3 + w) % 3), rgb(200, 205, 215));
      break;
    }
    case HOL_XMAS: {        // a little tree: star, three tiers, blinking ornaments
      static const int8_t HALF[13] = {0, 1, 1, 2, 3, 2, 3, 4, 4, 5, 4, 5, 6};
      const uint16_t green = rgb(40, 140, 70), dark = rgb(25, 100, 50);
      for (int i = 0; i < 13; i++)
        for (int x = -8 - HALF[i]; x <= -8 + HALF[i]; x++) px(x, 18 + i, x == -8 - HALF[i] || x == -8 + HALF[i] ? dark : green);
      px(-8, 31, rgb(120, 80, 50)); px(-8, 32, rgb(120, 80, 50)); px(-9, 32, rgb(120, 80, 50));
      px(-8, 17, rgb(255, 220, 60)); px(-9, 16, n % 8 < 4 ? rgb(255, 255, 200) : rgb(255, 220, 60));
      static const int8_t ORN[6][2] = {{-9, 21}, {-7, 23}, {-10, 25}, {-6, 26}, {-8, 28}, {-11, 29}};
      const uint16_t cols[3] = {rgb(255, 60, 60), rgb(255, 210, 60), rgb(80, 150, 255)};
      for (int i = 0; i < 6; i++) if ((i + n / 5) % 4) px(ORN[i][0], ORN[i][1], cols[(i + n / 10) % 3]);
      break;
    }
    case HOL_NEWYEAR: {     // a bottle of bubbly, cork popping now and then
      const uint16_t glass = rgb(40, 120, 80), foil = rgb(230, 190, 60);
      for (int y = 25; y <= 32; y++) for (int x = -10; x <= -7; x++) px(x, y, glass);
      for (int y = 21; y <= 24; y++) { px(-9, y, glass); px(-8, y, glass); }
      px(-9, 21, foil); px(-8, 21, foil); px(-9, 22, foil); px(-8, 22, foil);
      for (int x = -10; x <= -7; x++) px(x, 28, rgb(240, 235, 220));   // label
      int ph = (int)(n % 40);
      if (ph < 10) { px(-9, 20 - ph, rgb(220, 190, 140)); px(-8 + ph / 3, 19 - ph, rgb(255, 255, 255)); }
      break;
    }
    case HOL_VALENTINE: {   // a big heart, beating
      static const char *SMALL[6] = {".##.##.", "#######", "#######", ".#####.", "..###..", "...#..."};
      static const char *BIG[8] = {".###.###.", "#########", "#########", "#########", ".#######.", "..#####..", "...###...", "....#...."};
      const uint16_t red = rgb(230, 50, 80);
      if (n % 8 < 2) { glyph(-12, 25, BIG, 8, red); px(-11, 26, rgb(255, 160, 190)); }
      else { glyph(-11, 27, SMALL, 6, red); px(-10, 28, rgb(255, 160, 190)); }
      break;
    }
    case HOL_STPAT: {       // a pot of gold, coins glinting
      for (int x = -13; x <= -3; x++) px(x, 27, rgb(80, 80, 92));
      fillEllipse(-8, 30, 4.6f, 2.8f, rgb(40, 40, 48));
      for (int x = -11; x <= -5; x++) px(x, 26, rgb(255, 200, 50));
      for (int x = -10; x <= -6; x++) px(x, 25, rgb(255, 200, 50));
      px(-10 + (int)(n / 3 % 5), 25, rgb(255, 255, 220));
      break;
    }
    case HOL_EASTER: {      // two decorated eggs
      fillEllipse(-11, 29.5f, 2.3f, 3.0f, rgb(150, 200, 255));
      for (int x = -13; x <= -9; x++) px(x, 29, rgb(255, 180, 220));
      fillEllipse(-6, 30.2f, 2.3f, 2.6f, rgb(255, 230, 120));
      px(-7, 29, rgb(120, 200, 140)); px(-5, 30, rgb(120, 200, 140)); px(-6, 31, rgb(120, 200, 140));
      break;
    }
    case HOL_JULY4: {       // a waving flag on a pole
      for (int y = 13; y <= 32; y++) px(-4, y, rgb(200, 200, 210));
      px(-4, 12, rgb(230, 190, 60));
      for (int x = -13; x <= -5; x++) {
        int wave = ((x + (int)(n / 2)) % 4 < 2) ? 0 : 1;
        for (int y = 13; y <= 19; y++) {
          bool canton = x <= -10 && y <= 16;
          uint16_t c = canton ? ((x + y) % 2 ? rgb(40, 60, 150) : rgb(240, 240, 250))
                              : (y % 2 ? rgb(200, 40, 50) : rgb(240, 240, 250));
          px(x, y + wave, c);
        }
      }
      break;
    }
    default: break;
  }
}

// The big hats replace the beanie; the party hat and bunny ears sit with it.
bool hatCoversBeanie(Holiday h) {
  return h == HOL_HALLOWEEN || h == HOL_THANKS || h == HOL_STPAT || h == HOL_XMAS;
}

// Hats (and ears) for the holidays that have one.
void holidayHat(Holiday h, uint32_t n, int t) {
  const uint16_t ol = colorOf('o');
  struct Row { int8_t y, x0, x1; };
  auto rows = [&](const Row *r, int count, uint16_t c) {
    for (int i = 0; i < count; i++) {
      px(r[i].x0 - 1, r[i].y + t, ol); px(r[i].x1 + 1, r[i].y + t, ol);
      for (int x = r[i].x0; x <= r[i].x1; x++) px(x, r[i].y + t, c);
    }
  };
  auto brim = [&](int x0, int x1, uint16_t c) {
    for (int y = 5; y <= 6; y++) { px(x0 - 1, y + t, ol); px(x1 + 1, y + t, ol); for (int x = x0; x <= x1; x++) px(x, y + t, c); }
  };
  switch (h) {
    case HOL_HALLOWEEN: {   // witch's hat, tip bent over
      static const Row CONE[7] = {{4, 13, 26}, {3, 14, 25}, {2, 15, 23}, {1, 16, 22}, {0, 17, 21}, {-1, 19, 22}, {-2, 21, 24}};
      rows(CONE, 7, rgb(90, 50, 140));
      for (int x = 13; x <= 26; x++) px(x, 4 + t, rgb(255, 140, 40));
      brim(8, 31, rgb(90, 50, 140));
      return;
    }
    case HOL_THANKS:
    case HOL_STPAT: {       // pilgrim's hat, or a leprechaun's in green
      bool green = h == HOL_STPAT;
      static const Row CROWN[6] = {{-1, 14, 25}, {0, 14, 25}, {1, 14, 25}, {2, 14, 25}, {3, 14, 25}, {4, 14, 25}};
      uint16_t c = green ? rgb(40, 150, 70) : rgb(55, 55, 66);
      rows(CROWN, 6, c);
      for (int x = 14; x <= 25; x++) px(x, 3 + t, green ? rgb(30, 30, 36) : rgb(230, 230, 235));
      const uint16_t gold = rgb(230, 190, 60);
      for (int y = 2; y <= 4; y++) { px(18, y + t, gold); px(21, y + t, gold); }
      px(19, 2 + t, gold); px(20, 2 + t, gold); px(19, 4 + t, gold); px(20, 4 + t, gold);
      brim(9, 30, c);
      return;
    }
    case HOL_XMAS: {        // Santa hat flopping to the right
      static const Row RED[6] = {{4, 11, 28}, {3, 12, 27}, {2, 14, 27}, {1, 17, 28}, {0, 21, 30}, {-1, 26, 31}};
      rows(RED, 6, rgb(210, 40, 45));
      brim(9, 30, rgb(240, 240, 245));
      for (int y = -2; y <= 0; y++) for (int x = 31; x <= 33; x++)
        if (!((y == -2 || y == 0) && (x == 31 || x == 33))) px(x, y + t, rgb(250, 250, 250));
      return;
    }
    case HOL_NEWYEAR: {     // striped party hat, antennae still showing
      static const Row CONE[7] = {{5, 16, 23}, {4, 17, 22}, {3, 17, 22}, {2, 18, 21}, {1, 18, 21}, {0, 19, 20}, {-1, 19, 20}};
      const uint16_t cols[3] = {rgb(255, 90, 170), rgb(255, 210, 60), rgb(94, 230, 255)};
      for (auto &r : CONE) {
        px(r.x0 - 1, r.y + t, ol); px(r.x1 + 1, r.y + t, ol);
        for (int x = r.x0; x <= r.x1; x++) px(x, r.y + t, cols[((x + r.y) % 3 + 3) % 3]);
      }
      px(19, -2 + t, rgb(255, 255, 255)); px(20, -2 + t, rgb(255, 255, 255));
      return;
    }
    case HOL_EASTER: {      // bunny ears; the right one twitches now and then
      const uint16_t fur = rgb(245, 245, 250), pink = rgb(255, 170, 200);
      for (int side = 0; side < 2; side++) {
        int ex = side ? 25 : 11;
        bool twitch = side && n % 40 < 5;
        for (int y = -2; y <= 5; y++) {
          int bend = twitch && y < 1 ? 1 : 0;
          px(ex - 1 + bend, y + t, ol); px(ex + 4 + bend, y + t, ol);
          for (int x = ex; x <= ex + 3; x++) px(x + bend, y + t, (x == ex + 1 || x == ex + 2) && y > -2 && y < 5 ? pink : fur);
        }
      }
      return;
    }
    default: return;
  }
}

// ---- closet ----------------------------------------------------------------------
// antY: the row of the antenna bulbs (lower on a Hatchling).
void headItem(uint8_t item, uint32_t n, int t, int antY) {
  const uint16_t ol = colorOf('o');
  switch (item) {
    case HEAD_FLOWER: {     // a flower on the right antenna, in place of its bulb
      const uint16_t petal = rgb(255, 140, 190), mid = rgb(255, 220, 80), leaf = rgb(70, 170, 90);
      const int cx = 27, cy = antY + t;
      px(cx - 1, cy, petal); px(cx + 1, cy, petal); px(cx, cy - 1, petal); px(cx, cy + 1, petal);
      px(cx, cy, mid);
      px(cx + 1, cy + 3, leaf);
      break;
    }
    case HEAD_PHONES: {     // band over the top, a cup on each side
      const uint16_t band = rgb(50, 55, 70), cup = rgb(230, 60, 70), pad = rgb(30, 30, 38);
      for (int x = 12; x <= 27; x++) px(x, 2 + t, band);
      px(10, 3 + t, band); px(11, 3 + t, band); px(28, 3 + t, band); px(29, 3 + t, band);
      for (int y = 4; y <= 8; y++) { px(9, y + t, band); px(30, y + t, band); }
      for (int y = 9; y <= 14; y++) {
        px(5, y + t, ol); px(34, y + t, ol);
        for (int x = 6; x <= 7; x++) px(x, y + t, cup);
        for (int x = 32; x <= 33; x++) px(x, y + t, cup);
        px(8, y + t, pad); px(31, y + t, pad);
      }
      if (n % 16 < 8) px(6, 10 + t, rgb(255, 160, 160));   // a little glint, as if music's on
      break;
    }
    case HEAD_CROWN: {      // gold crown with three points and jewels
      const uint16_t gold = rgb(240, 195, 60), dark = rgb(190, 140, 30);
      for (int y = 2; y <= 5; y++) {
        px(12, y + t, ol); px(27, y + t, ol);
        for (int x = 13; x <= 26; x++) px(x, y + t, y == 5 ? dark : gold);
      }
      for (int x : {13, 14, 19, 20, 25, 26}) px(x, 1 + t, gold);
      for (int x : {13, 19, 20, 26}) px(x, 0 + t, gold);
      px(16, 3 + t, rgb(230, 50, 70)); px(23, 3 + t, rgb(230, 50, 70));
      px(19, 3 + t, rgb(80, 140, 255)); px(20, 3 + t, rgb(80, 140, 255));
      if (n % 20 < 3) px(14, 2 + t, rgb(255, 255, 230));
      break;
    }
    case HEAD_SPROUT: {     // a seedling on top of his head, leaves swaying
      const uint16_t stem = rgb(90, 170, 80), leaf = rgb(130, 215, 105), leafD = rgb(80, 155, 70);
      const int sw = n / 6 % 4 == 1 ? 1 : n / 6 % 4 == 3 ? -1 : 0;
      px(20, 2 + t, stem); px(20, 1 + t, stem);
      px(18 + sw, -1 + t, leafD); px(18 + sw, 0 + t, leaf); px(19 + sw, 0 + t, leaf);
      px(21 + sw, 0 + t, leaf); px(22 + sw, 0 + t, leaf); px(22 + sw, -1 + t, leafD);
      break;
    }
    case HEAD_PROPELLER: {  // striped beanie cap, propeller spinning on top
      const uint16_t panel[3] = {rgb(230, 60, 70), rgb(250, 200, 60), rgb(60, 120, 230)},
                     stem = rgb(70, 72, 85), blade1 = rgb(250, 200, 60), blade2 = rgb(60, 120, 230);
      static const int8_t dome[3][2] = {{15, 24}, {13, 26}, {12, 27}};   // rows 3..5
      for (int x = 15; x <= 24; x++) px(x, 2 + t, ol);
      for (int i = 0; i < 3; i++) {
        const int row = 3 + i + t;
        px(dome[i][0] - 1, row, ol); px(dome[i][1] + 1, row, ol);
        for (int x = dome[i][0]; x <= dome[i][1]; x++) px(x, row, panel[(x - 12) / 4 % 3]);
      }
      px(19, 1 + t, stem); px(20, 1 + t, stem);
      static const int8_t reach[4] = {6, 3, 0, 3};   // blade half-width: wide, turning, edge-on, turning
      const int r = reach[n % 4];
      const bool flip = n % 8 >= 4;                  // the blades swap sides every half turn
      for (int x = 19 - r; x <= 20 + r; x++) px(x, 0 + t, (x < 20) != flip ? blade1 : blade2);
      break;
    }
    case HEAD_HALO: {       // a gold ring floating above him, bobbing, a glint running round
      const uint16_t gold = rgb(255, 215, 90), glint = rgb(255, 250, 215);
      const int hy = (int)(n / 8 % 2) - 1 + t;
      for (int x = 17; x <= 22; x++) { px(x, hy, gold); px(x, hy + 2, gold); }
      px(15, hy + 1, gold); px(16, hy + 1, gold); px(23, hy + 1, gold); px(24, hy + 1, gold);
      px(17 + (int)(n / 2 % 6), hy, glint);
      break;
    }
    case HEAD_VIKING: {     // iron helmet with a riveted band and two curved horns
      const uint16_t iron = rgb(150, 156, 168), ironD = rgb(105, 110, 122), rivet = rgb(225, 225, 235),
                     horn = rgb(240, 230, 200), tip = rgb(200, 185, 150);
      static const int8_t dome[4][2] = {{15, 24}, {13, 26}, {12, 27}, {11, 28}};   // rows 2..5
      for (int x = 15; x <= 24; x++) px(x, 1 + t, ol);
      for (int i = 0; i < 4; i++) {
        const int row = 2 + i + t;
        px(dome[i][0] - 1, row, ol); px(dome[i][1] + 1, row, ol);
        for (int x = dome[i][0]; x <= dome[i][1]; x++)
          px(x, row, i == 3 ? (x % 3 == 1 ? rivet : ironD) : (x == 17 && i < 2 ? rivet : iron));
      }
      static const int8_t HORN[6][2] = {{9, 5}, {8, 4}, {8, 3}, {7, 2}, {7, 1}, {8, 0}};
      for (int i = 0; i < 6; i++) {
        const uint16_t c = i >= 4 ? tip : horn;
        px(HORN[i][0], HORN[i][1] + t, c);
        px(39 - HORN[i][0], HORN[i][1] + t, c);
      }
      px(10, 5 + t, horn); px(29, 5 + t, horn);
      break;
    }
    default: break;
  }
}

void neckItem(uint8_t item, uint32_t n, int t) {
  switch (item) {
    case NECK_BOWTIE: {
      const uint16_t red = rgb(220, 50, 60), knot = rgb(160, 30, 40);
      for (int y = 19; y <= 21; y++) { px(16, y + t, red); px(17, y + t, red); px(22, y + t, red); px(23, y + t, red); }
      px(18, 20 + t, red); px(21, 20 + t, red);
      px(19, 20 + t, knot); px(20, 20 + t, knot);
      break;
    }
    case NECK_BANDANA: {
      const uint16_t blue = rgb(50, 110, 210), dot = rgb(240, 240, 250);
      for (int y = 19; y <= 20; y++) for (int x = 11; x <= 28; x++) px(x, y + t, (x % 3 == 0 && y == 19) ? dot : blue);
      static const int8_t TRI[4][2] = {{15, 24}, {16, 23}, {17, 22}, {18, 21}};
      for (int i = 0; i < 4; i++)
        for (int x = TRI[i][0]; x <= TRI[i][1]; x++) px(x, 21 + i + t, (x + i) % 3 == 0 ? dot : blue);
      break;
    }
    case NECK_MEDAL: {
      const uint16_t red = rgb(220, 50, 60), blue = rgb(60, 100, 220), gold = rgb(240, 195, 60);
      for (int i = 0; i < 4; i++) { px(16 + i, 19 + i + t, red); px(23 - i, 19 + i + t, blue); }
      for (int y = 23; y <= 25; y++)
        for (int x = 18; x <= 21; x++)
          if (!((y == 23 || y == 25) && (x == 18 || x == 21))) px(x, y + t, gold);
      px(19, 23 + t, rgb(255, 255, 230));
      break;
    }
    case NECK_TIE: {        // white collar points and a striped tie down the belly plate
      const uint16_t collar = rgb(240, 240, 245), tie = rgb(50, 80, 170), knot = rgb(35, 55, 120),
                     stripe = rgb(235, 195, 70);
      px(16, 19 + t, collar); px(17, 19 + t, collar); px(17, 20 + t, collar);
      px(22, 19 + t, collar); px(23, 19 + t, collar); px(22, 20 + t, collar);
      for (int x = 18; x <= 21; x++) px(x, 19 + t, knot);
      px(19, 20 + t, knot); px(20, 20 + t, knot);
      static const int8_t blade[6][2] = {{19, 20}, {18, 21}, {18, 21}, {18, 21}, {18, 21}, {19, 20}};
      for (int i = 0; i < 6; i++)
        for (int x = blade[i][0]; x <= blade[i][1]; x++) px(x, 21 + i + t, (x + i) % 4 == 0 ? stripe : tie);
      break;
    }
    case NECK_LEI: {        // a garland of flowers drooping across his chest
      const uint16_t c[4] = {rgb(255, 120, 170), rgb(255, 215, 80), rgb(250, 250, 250), rgb(255, 150, 70)};
      static const int8_t span[3][4] = {{11, 13, 26, 28}, {13, 15, 24, 26}, {15, 24, 15, 24}};   // rows 19..21
      for (int i = 0; i < 3; i++)
        for (int k = 0; k < 2; k++)
          for (int x = span[i][k * 2]; x <= span[i][k * 2 + 1]; x++) px(x, 19 + i + t, c[(x + i) % 4]);
      break;
    }
    case NECK_BELL: {       // leather collar with studs and a little bell that swings
      const uint16_t band = rgb(170, 50, 55), bandD = rgb(125, 35, 40), stud = rgb(240, 200, 90),
                     bell = rgb(245, 200, 70), bellD = rgb(185, 135, 35), shine = rgb(255, 245, 200);
      for (int x = 11; x <= 28; x++) { px(x, 19 + t, x % 4 == 1 ? stud : band); px(x, 20 + t, bandD); }
      const int b = n / 4 % 4 == 1 ? 1 : n / 4 % 4 == 3 ? -1 : 0;
      px(19 + b, 21 + t, bell); px(20 + b, 21 + t, bell);
      for (int x = 18; x <= 21; x++) { px(x + b, 22 + t, bell); px(x + b, 23 + t, x == 18 || x == 21 ? bellD : bell); }
      px(18 + b, 22 + t, shine);
      px(19 + b, 24 + t, colorOf('o')); px(20 + b, 24 + t, colorOf('o'));
      break;
    }
    case NECK_PENDANT: {    // a fine gold chain and a gem that slowly changes color
      const uint16_t chain = rgb(240, 200, 90);
      for (int i = 0; i < 4; i++) { px(15 + i, 19 + i + t, chain); px(24 - i, 19 + i + t, chain); }
      static const uint8_t GEM[3][3] = {{170, 90, 255}, {70, 220, 240}, {255, 90, 170}};
      const uint8_t *g = GEM[n / 24 % 3];
      const uint16_t gem = rgb(g[0], g[1], g[2]), gemD = rgb(g[0] * 2 / 3, g[1] * 2 / 3, g[2] * 2 / 3);
      px(19, 23 + t, gem); px(20, 23 + t, gem);
      for (int x = 18; x <= 21; x++) px(x, 24 + t, x == 21 ? gemD : gem);
      px(19, 25 + t, gemD); px(20, 25 + t, gemD);
      if (n % 24 < 3) px(19, 23 + t, rgb(255, 255, 255));
      break;
    }
    default: break;
  }
}

// ---- body gear ----------------------------------------------------------------
// Everything from row 21 down is the same in every breath, so gear needs no offset.
// The cape is drawn before the body (it hangs behind him), the rest after it.
void cape(uint32_t n) {
  const uint16_t red = rgb(200, 40, 55), redD = rgb(140, 25, 40), ol = colorOf('o');
  for (int y = 18; y <= 33; y++) {
    const int spread = (y - 18) / 2, x0 = 9 - spread, x1 = 30 + spread;
    for (int x = x0; x <= x1; x++) {
      const bool hem = y == 33 || (y == 32 && (x + (int)(n / 3)) % 4 == 0);   // a rippling hem
      if (y == 33 && (x + (int)(n / 3)) % 4 == 0) continue;
      px(x, y, x == x0 || x == x1 || hem ? ol : (x + (int)(n / 4)) % 5 == 0 ? redD : red);
    }
  }
}

// A breastplate with a lightning-bolt crest, and a pauldron on each shoulder.
void armor(const uint16_t *metal, uint16_t crest) {   // metal: light, mid, dark
  const uint16_t ol = colorOf('o');
  for (int x = 14; x <= 25; x++) { px(x, 21, ol); px(x, 30, ol); }
  for (int y = 22; y <= 29; y++) {
    const bool edge = y == 22 || y == 29;
    const int x0 = edge ? 14 : 13, x1 = edge ? 25 : 26;
    px(x0 - 1, y, ol); px(x1 + 1, y, ol);
    for (int x = x0; x <= x1; x++) px(x, y, x >= 24 ? metal[2] : x <= 15 || y == 22 ? metal[0] : metal[1]);
  }
  static const char *BOLT[5] = {"..#.", ".#..", "####", "..#.", ".#.."};
  for (int y = 0; y < 5; y++)
    for (int x = 0; x < 4; x++)
      if (BOLT[y][x] == '#') px(18 + x, 23 + y, crest);
  static const int8_t PAULDRON[4][2] = {{9, 11}, {8, 12}, {8, 12}, {9, 11}};   // rows 20..23
  for (int side = 0; side < 2; side++)
    for (int i = 0; i < 4; i++) {
      const int a = side ? 39 - PAULDRON[i][1] : PAULDRON[i][0], b = side ? 39 - PAULDRON[i][0] : PAULDRON[i][1];
      px(a - 1, 20 + i, ol); px(b + 1, 20 + i, ol);
      for (int x = a; x <= b; x++) px(x, 20 + i, i == 2 ? metal[2] : i == 0 ? metal[0] : metal[1]);
    }
  for (int x : {9, 10, 11, 28, 29, 30}) { px(x, 19, ol); px(x, 24, ol); }
}

// rows: the body frame just drawn (wing guards follow the wings wherever they are).
void gearItem(uint8_t item, uint32_t n, const char *const *rows) {
  const uint16_t ol = colorOf('o');
  static const uint16_t STEEL[3] = {rgb(205, 212, 225), rgb(160, 168, 182), rgb(115, 122, 138)};
  static const uint16_t GOLD[3] = {rgb(255, 225, 120), rgb(235, 185, 60), rgb(180, 130, 35)};
  auto wingPlates = [&](const uint16_t *metal) {   // banded plates over every wing pixel
    for (int y = 0; y < VOLT_H; y++)
      for (int x = 0; x < VOLT_W; x++)
        if (rows[y][x] == 'w') px(x, y, y % 3 == 0 ? metal[2] : (x + y) % 5 == 0 ? metal[0] : metal[1]);
  };
  switch (item) {
    case GEAR_BELT: {       // a leather tool belt: buckle, pouches, a screwdriver
      const uint16_t belt = rgb(125, 82, 45), beltD = rgb(88, 56, 30), buckle = rgb(240, 200, 90),
                     pouch = rgb(155, 108, 62);
      for (int x = 11; x <= 28; x++) { px(x, 26, belt); px(x, 27, beltD); }
      for (int y = 25; y <= 28; y++)
        for (int x = 18; x <= 21; x++) px(x, y, y == 25 || y == 28 || x == 18 || x == 21 ? buckle : beltD);
      for (int px0 : {12, 24}) {
        for (int x = px0; x <= px0 + 3; x++) { px(x, 27, ol); px(x, 30, ol); }
        for (int y = 28; y <= 29; y++) { px(px0, y, ol); px(px0 + 3, y, ol); px(px0 + 1, y, pouch); px(px0 + 2, y, pouch); }
      }
      px(14, 25, rgb(230, 60, 70)); px(14, 26, rgb(180, 185, 195));   // screwdriver poking out
      break;
    }
    case GEAR_CHAINMAIL: {  // mail shirt over the body; the amber lights still show through
      const uint16_t link = rgb(175, 180, 192), linkD = rgb(115, 120, 134);
      for (int y = 21; y <= 29; y++)
        for (int x = 11; x <= 28; x++) {
          const char c = rows[y][x];
          if (c == 'b' || c == 's' || c == 'l') px(x, y, (x + y % 2) % 2 ? link : linkD);
        }
      for (int x = 11; x <= 28; x++) if (rows[29][x] != '.' && rows[29][x] != 'o') px(x, 29, linkD);
      break;
    }
    case GEAR_WINGGUARDS: wingPlates(STEEL); break;
    case GEAR_KNIGHT: armor(STEEL, colorOf('a')); break;
    case GEAR_GOLD:         // the full set: gold plate, gold wings, a sparkle now and then
      wingPlates(GOLD);
      armor(GOLD, rgb(220, 45, 60));
      if (n % 30 < 3) px(14, 23, rgb(255, 255, 235));
      break;
    case GEAR_CAPE: {       // the cape itself hangs behind him (cape()); here, where it drapes the shoulders
      const uint16_t red = rgb(200, 40, 55), redD = rgb(140, 25, 40), clasp = rgb(245, 200, 70);
      for (int side = 0; side < 2; side++)
        for (int i = 0; i < 3; i++) {
          const int y = 21 + i, xa = side ? 27 + i : 9, xb = side ? 30 : 12 - i;   // narrowing as it falls
          px(side ? xa - 1 : xb + 1, y, ol);
          for (int x = xa; x <= xb; x++) px(x, y, i == 2 ? redD : red);
        }
      px(12, 21, clasp); px(27, 21, clasp);
      break;
    }
    default: break;
  }
}

// lookX -2..2 and lookY -1..1 move the eyes within the visor.
void draw(TFT_eSprite &spr, int ox, int oy, int scale, PetMood m, uint32_t n,
          int lookX, int lookY, bool blink, const VoltExtras &e) {
  S = &spr; OX = ox; OY = oy; SC = scale;
  setPaint(e.paint, n);
  const int stage = constrain(e.stage, 0, VOLT_STAGES - 1);
  Pose p = pose(m, n);
  DY = 0; SHX = 0;
  const int x0 = e.wide ? -15 : 0, span = e.wide ? VOLT_W + 30 : VOLT_W;
  if (e.rain) {   // drops falling behind Volt
    for (int i = 0; i < (e.wide ? 18 : 12); i++) {
      int x = x0 + (i * 7 + 3) % span, y = (int)((n * 2 + i * 11) % (VOLT_H + 4)) - 2;
      px(x, y, C.rain);
      px(x, y + 1, C.rain);
    }
  }
  if (e.snow) {   // flakes drifting down and sideways
    const uint16_t flake = rgb(235, 240, 255);
    for (int i = 0; i < (e.wide ? 14 : 9); i++) {
      int y = (int)((n / 2 + i * 7) % (VOLT_H + 2)) - 1;
      int x = x0 + (i * 9 + 2 + (int)((n / 6 + i) % 3)) % span;
      px(x, y, flake);
    }
  }
  if (e.fog) {    // marine layer: three dithered bands drifting sideways behind Volt
    const uint16_t mist = rgb(120, 128, 142);
    static const int8_t bands[3][2] = {{5, 8}, {17, 20}, {27, 31}};
    for (auto &b : bands)
      for (int y = b[0]; y <= b[1]; y++)
        for (int x = x0; x < x0 + span; x++)
          if ((x + 2 * y + (int)(n / 3)) % 5 == 0) px(x, y, mist);
  }
  if (e.holiday) holidayBack(e.holiday, n, x0, span);
  const bool holidayProps = e.wide && e.holiday;   // the prop takes the spot beside him
  if (holidayProps) holidayProp(e.holiday, n);
  if (e.snowman && !holidayProps) snowman(e.snowman);
  if (e.cocoa && !holidayProps) {  // a mug of hot cocoa beside him, steaming
    const uint16_t mug = rgb(235, 228, 215), cocoa = rgb(110, 70, 45), steam = rgb(200, 205, 215),
                   ol = colorOf('o');
    const int mx = e.wide ? -10 : 1, my = 26;
    for (int x = mx; x <= mx + 4; x++) { px(x, my, ol); px(x, my + 5, ol); }
    for (int y = my + 1; y <= my + 4; y++) {
      px(mx, y, ol); px(mx + 4, y, ol);
      for (int x = mx + 1; x <= mx + 3; x++) px(x, y, y == my + 1 ? cocoa : mug);
    }
    px(mx + 5, my + 1, ol); px(mx + 6, my + 2, ol); px(mx + 6, my + 3, ol); px(mx + 5, my + 4, ol);
    // Two separate wisps, each a short wavy column rising off the cocoa.
    for (int w = 0; w < 2; w++) {
      int base = mx + 1 + w * 2, phase = (int)(n / 3) + w * 2;
      for (int k = 0; k < 3; k++) {
        int y = my - 1 - ((phase + k) % 5);
        px(base + ((y + phase) % 4 < 2 ? 0 : (w ? 1 : -1)), y, steam);
      }
    }
  }
  DY = p.dy;
  SHX = e.shiver && m != PM_SLEEPY && n % 40 < 8 && (n & 1) ? 1 : 0;   // shivers in bursts
  const char *const *rows = VOLT_BODY[stage][p.b][p.f + 1][p.sw + 1];
  if (e.gear == GEAR_CAPE) cape(n);
  for (int y = 0; y < VOLT_H; y++)
    for (int x = 0; x < VOLT_W; x++)
      if (rows[y][x] != '.') px(x, y, colorOf(rows[y][x]));
  if (e.gear) gearItem(e.gear, n, rows);
  // From here on everything is drawn on his head, which sits lower on the young.
  const int bodyDY = DY;
  DY += VOLT_HEAD_DY[stage];

  const uint16_t eye = rgb(94, 230, 255);
  const int w = 4, h = stage == 0 ? 6 : 5;   // a hatchling's eyes are bigger
  if (m == PM_NERVOUS) lookX = n / 6 % 2 ? 2 : -2;   // darting glances
  if (m == PM_WORKING) { lookY = 1; lookX = (int)(n / 10 % 3) - 1; }   // reading across the screen
  if (m == PM_GAMING) { lookY = 0; lookX = n % 64 < 10 ? 0 : (int)(n / 5 % 3) - 1; }   // tracking the action
  if (e.act == ACT_JUGGLE) { lookX = 0; lookY = -1; } // watching the spark
  if (e.snowman > 0 && e.snowman < 5) lookX = -2;     // looking at the snowman it's building
  // Behind sunglasses the eyes aren't drawn at all; the glasses follow the gaze instead.
  const bool shadesOn = e.shades && m != PM_SLEEPY && e.charge < 0;
  for (int side = 0; side < 2 && !shadesOn; side++) {
    int ex = (side ? 22 : 14) + lookX, ey = 10 - p.b + lookY;
    if (e.charge >= 0) {                       // lightning-bolt eyes, flickering
      static const char *BOLT[5] = {"..#.", ".#..", "####", "..#.", ".#.."};
      uint16_t c = n & 2 ? eye : colorOf('a');
      for (int y = 0; y < 5; y++)
        for (int x = 0; x < 4; x++)
          if (BOLT[y][x] == '#') px(ex + x, ey + y, c);
    } else if (e.holiday == HOL_VALENTINE && (m == PM_IDLE || m == PM_HAPPY) && n % 64 < 24) {
      static const char *HEART[4] = {".#.#.", "#####", ".###.", "..#.."};   // heart eyes, now and then
      glyph(side ? ex - 1 : ex, ey + 1, HEART, 4, rgb(255, 110, 160));
    } else if (m == PM_HAPPY || (m == PM_GAMING && n % 64 < 10)) {   // ^ ^
      for (int x = ex + 1; x < ex + w - 1; x++) px(x, ey + 1, eye);
      for (int y = ey + 2; y <= ey + 3; y++) { px(ex, y, eye); px(ex + w - 1, y, eye); }
    } else if (m == PM_SLEEPY) {               // closed, curving down
      px(ex, ey + h - 2, eye); px(ex + w - 1, ey + h - 2, eye);
      for (int x = ex + 1; x < ex + w - 1; x++) px(x, ey + h - 1, eye);
    } else if (blink) {
      for (int x = ex; x < ex + w; x++) px(x, ey + h - 2, eye);
    } else {                                   // open; taller when hungry, inner corners cut when sad
      int top = m == PM_HUNGRY ? ey - 1 : ey, bot = ey + h - 1;
      for (int y = top; y <= bot; y++)
        for (int x = ex; x < ex + w; x++) {
          bool corner = (y == top || y == bot) && (x == ex || x == ex + w - 1);
          bool inner = side ? x <= ex + 1 - (y - top) : x >= ex + w - 2 + (y - top);
          bool sadCut = m == PM_SAD && y <= top + 1 && inner;
          if (!corner && !sadCut) px(x, y, eye);
        }
      if (stage <= 1) px(ex + 1, top + 1, rgb(235, 250, 255));   // a young shine
    }
  }

  const int my = 16 - p.b;                     // mouth row, on the visor
  const bool cheer = m == PM_HAPPY || (m == PM_GAMING && n % 64 < 10);
  if (cheer) { px(17, my - 1, eye); for (int x = 18; x <= 21; x++) px(x, my, eye); px(22, my - 1, eye); }
  if (m == PM_GAMING && !cheer) { px(19, my, eye); px(20, my, eye); }   // concentrating
  if (m == PM_HUNGRY) for (int x = 18; x <= 21; x++) px(x, my, eye);
  if (m == PM_SAD) { px(18, my, eye); px(19, my - 1, eye); px(20, my - 1, eye); px(21, my, eye); }
  if (m == PM_NERVOUS) for (int x = 17; x <= 22; x++) px(x, my - (x & 1), eye);
  if (m == PM_HAPPY) {
    const uint16_t pink = rgb(255, 111, 174);
    px(9, 16 - p.b, pink); px(10, 16 - p.b, pink); px(29, 16 - p.b, pink); px(30, 16 - p.b, pink);
  }
  if (e.act == ACT_HUM && m == PM_IDLE) { px(19, my, eye); px(20, my, eye); px(19, my - 1, eye); px(20, my - 1, eye); }

  const uint16_t ol = colorOf('o');
  if (shadesOn) {                              // mirrored shades: amber fading to pink, with a glint
    const uint16_t band[4] = {rgb(255, 190, 70), rgb(250, 140, 70), rgb(235, 90, 110), rgb(200, 70, 140)};
    const uint16_t bar = rgb(220, 220, 230), glint = rgb(255, 255, 255);
    // Shift a pixel towards where he's looking (kept inside the visor).
    const int sx = constrain(lookX, -1, 1), ey = 10 - p.b + constrain(lookY, -1, 1);
    for (int lx : {13 + sx, 21 + sx}) {
      for (int y = 0; y < 4; y++)
        for (int x = lx; x <= lx + 5; x++)
          if (!(y == 3 && (x == lx || x == lx + 5))) px(x, ey + y, band[y]);
      px(lx + 1, ey + 1, glint); px(lx + 2, ey, glint);
    }
    for (int x : {12, 19, 20, 27}) px(x + sx, ey, bar);   // arms and bridge
  }
  // Who wins on his head: a holiday hat, then what you've put on him, then the weather.
  const bool holidayOnHead = e.holiday && e.holiday != HOL_JULY4 && e.holiday != HOL_VALENTINE;
  const bool wearingHead = e.head && !holidayOnHead;
  if (e.beanie && !hatCoversBeanie(e.holiday) && !wearingHead) {   // knitted beanie; the antennae poke out
    const uint16_t red = rgb(205, 55, 60), redD = rgb(150, 35, 45), band = rgb(235, 228, 215),
                   bandD = rgb(195, 188, 176), pom = rgb(250, 250, 250);
    static const int8_t dome[4][2] = {{14, 25}, {11, 28}, {10, 29}, {9, 30}};   // rows 2..5
    const int t = -p.b;
    for (int x = 13; x <= 26; x++) px(x, 1 + t, ol);
    for (int y = 0; y <= 1; y++) for (int x = 18; x <= 21; x++) px(x, y + t - 1, pom);
    for (int i = 0; i < 4; i++) {
      int row = 2 + i + t;
      px(dome[i][0] - 1, row, ol); px(dome[i][1] + 1, row, ol);
      for (int x = dome[i][0]; x <= dome[i][1]; x++) px(x, row, (x + i) % 3 == 0 ? redD : red);
    }
    for (int y = 6; y <= 7; y++) {
      px(7, y + t, ol); px(32, y + t, ol);
      for (int x = 8; x <= 31; x++) px(x, y + t, x % 2 ? band : bandD);
    }
  }
  if (e.beanie && !e.neck) {                   // matching scarf, one end hanging down
    const uint16_t red = rgb(205, 55, 60), cream = rgb(235, 228, 215);
    const int t = -p.b;
    for (int y = 19; y <= 20; y++) {
      px(10, y + t, ol); px(29, y + t, ol);
      for (int x = 11; x <= 28; x++) px(x, y + t, (x / 3) % 2 ? red : cream);
    }
    for (int y = 21; y <= 25; y++) {
      px(23, y + t, ol); px(26, y + t, ol);
      px(24, y + t, y % 2 ? red : cream); px(25, y + t, y % 2 ? red : cream);
    }
    px(24, 26 + t, ol); px(25, 26 + t, ol);
  }
  static const int8_t ANT_Y[VOLT_STAGES] = {3, 2, 1, 1};   // antenna bulb row (tools/bake_volt.js ANT_TOP)
  if (wearingHead) headItem(e.head, n, -p.b, ANT_Y[stage]);
  if (e.neck) neckItem(e.neck, n, -p.b);
  if (stage == 0) {   // the hatchling, popping out of his egg: the bottom half in front of
                      // him, and the top on his head unless something else is
    const int headDY = DY;
    DY = bodyDY;
    for (int y = 0; y < VOLT_H; y++)
      for (int x = 0; x < VOLT_W; x++)
        if (VOLT_EGG[y][x] != '.') px(x, y, colorOf(VOLT_EGG[y][x]));
    const bool hatted = wearingHead || holidayOnHead || (e.beanie && !hatCoversBeanie(e.holiday));
    if (!hatted)
      for (int y = 0; y < VOLT_H; y++)
        for (int x = 0; x < VOLT_W; x++)
          if (VOLT_EGG_CAP[y][x] != '.') px(x, y - p.b, colorOf(VOLT_EGG_CAP[y][x]));
    DY = headDY;
  }
  if (stage == 3 && e.charge < 0 && n % 24 < 4) {   // a Champion crackles: sparks jump off the antennae
    const uint16_t spark = n % 2 ? colorOf('a') : rgb(255, 245, 200);
    const int sx = n % 48 < 24 ? 10 : 29, t = -p.b;
    px(sx, t, spark); px(sx + 1, t - 1, spark); px(sx + (n % 4 < 2 ? 0 : 2), t + 1, spark);
  }
  if (e.holiday) {
    holidayHat(e.holiday, n, -p.b);
    if (e.holiday == HOL_VALENTINE) {          // blushing all fortnight
      const uint16_t pink = rgb(255, 111, 174);
      px(9, 16 - p.b, pink); px(10, 16 - p.b, pink); px(29, 16 - p.b, pink); px(30, 16 - p.b, pink);
    }
    if (e.holiday == HOL_NEWYEAR && (m == PM_IDLE || m == PM_HAPPY) && n % 48 < 16) {   // party horn
      const uint16_t c1 = rgb(255, 90, 170), c2 = rgb(255, 210, 60);
      int len = 2 + (int)(min<uint32_t>(n % 48, 15 - n % 48) );
      for (int i = 0; i < min(len, 9); i++) px(22 + i, 16 - p.b, i % 2 ? c2 : c1);
    }
  }
  if (e.charge >= 0) {                         // plugged in: cable, chest gauge, crackling antennae
    const int headDY = DY;
    DY = bodyDY;                               // cable, plug and gauge are on the body
    const uint16_t green = rgb(80, 220, 120), grey = rgb(170, 175, 185), amber = colorOf('a'),
                   hot = rgb(255, 245, 200), dark = rgb(20, 24, 32);
    // Cable along the floor and up into a plug on his left side; pulses run along it.
    static const int8_t CABLE[][2] = {{0, 33}, {1, 33}, {2, 33}, {3, 33}, {4, 33}, {5, 33}, {5, 32},
                                      {5, 31}, {5, 30}, {5, 29}, {5, 28}, {6, 27}};
    const int L = sizeof CABLE / sizeof CABLE[0];
    for (int i = 0; i < L; i++) px(CABLE[i][0], CABLE[i][1] - DY, ol);
    for (int j = 0; j < 2; j++) {
      int i = (int)((n + j * 6) % L);
      px(CABLE[i][0], CABLE[i][1] - DY, j ? hot : amber);
    }
    for (int y = 26; y <= 28; y++) for (int x = 7; x <= 9; x++) px(x, y, grey);
    px(7, 26, ol); px(7, 28, ol);
    // Chest battery gauge filling up, the newest bar blinking.
    for (int y = 23; y <= 30; y++) for (int x = 15; x <= 24; x++) px(x, y, ol);
    px(19, 22, ol); px(20, 22, ol);
    for (int y = 24; y <= 29; y++) for (int x = 16; x <= 23; x++) px(x, y, dark);
    int bars = min(5, e.charge * 5 / 100 + 1);
    for (int b = 0; b < bars; b++) {
      if (b == bars - 1 && e.charge < 100 && (n & 2)) continue;
      int y = 29 - b;
      for (int x = 17; x <= 22; x++) px(x, y, green);
    }
    // Antennae flash and sparks crackle around his head.
    DY = headDY;
    if (n & 1) for (int y = 0; y <= 2; y++) for (int x : {11, 12, 13, 26, 27, 28}) px(x, y - p.b, hot);
    static const int8_t SPK[6][2] = {{8, 2}, {16, 0}, {23, 0}, {31, 2}, {6, 8}, {33, 8}};
    for (int k = 0; k < 6; k++)
      if ((n + k * 3) % 5 < 2) { px(SPK[k][0], SPK[k][1], hot); px(SPK[k][0] + 1, SPK[k][1] + 1, amber); }
  }
  if (e.rain) {                                // umbrella held by the right wing
    const uint16_t c1 = rgb(255, 200, 40), c2 = rgb(230, 90, 60), stick = rgb(120, 90, 60);
    static const int8_t can[4][2] = {{31, 35}, {29, 37}, {28, 38}, {27, 39}};   // rows 1..4
    for (int x = 31; x <= 35; x++) px(x, 0, ol);
    for (int i = 0; i < 4; i++) {
      px(can[i][0] - 1, 1 + i, ol);
      for (int x = can[i][0]; x <= can[i][1]; x++) px(x, 1 + i, (x - 27) / 3 % 2 ? c1 : c2);
    }
    for (int x = 26; x <= 39; x++) if (x % 3 != 2) px(x, 5, ol);   // scalloped edge
    for (int y = 5; y <= 14; y++) px(33, y, stick);
    px(34, 15, stick); px(35, 14, stick);
  }
  if (e.act == ACT_HUM) {                      // a note floating up
    static const char *NOTE[4] = {".##", ".#.", "##.", "##."};
    int ph = (int)(e.actN / 2 % 10);
    int nx = 31 + ph / 3, ny = 9 - ph;
    for (int y = 0; y < 4; y++)
      for (int x = 0; x < 3; x++)
        if (NOTE[y][x] == '#' && ny + y >= -2) px(nx + x, ny + y, eye);
  }
  if (e.act == ACT_JUGGLE) {                   // a spark bouncing between the antennae
    const uint16_t amber = colorOf('a'), hot = rgb(255, 245, 200);
    int k = (int)(e.actN % 8);
    int y = 1 - min(3, 4 - abs(k - 4)) - p.b;
    px(19, y, amber); px(20, y, amber); px(19, y + 1, amber); px(20, y + 1, hot);
  }

  if (m == PM_WORKING) {                       // at his laptop: lid towards us, keys clacking
    const uint16_t lid = rgb(58, 64, 80), lidHi = rgb(88, 96, 116), base = rgb(135, 142, 158),
                   logo = colorOf('a'), key = rgb(235, 240, 255), bits = rgb(94, 230, 255);
    // Lid: rows 21..29, cols 12..27, with a lighter top edge and a bolt logo that pulses.
    for (int x = 12; x <= 27; x++) px(x, 20, ol);
    for (int y = 21; y <= 29; y++) {
      px(11, y, ol); px(28, y, ol);
      for (int x = 12; x <= 27; x++) px(x, y, y == 21 ? lidHi : lid);
    }
    if (n % 16 < 12) {
      static const char *LOGO[4] = {".#", "##", "#.", "#."};
      for (int y = 0; y < 4; y++) for (int x = 0; x < 2; x++) if (LOGO[y][x] == '#') px(19 + x, 23 + y, logo);
    }
    // Base and keyboard edge, wider than the lid; a key flash where he's typing.
    for (int x = 9; x <= 30; x++) { px(x, 30, base); px(x, 31, base); px(x, 32, ol); }
    px(8, 30, ol); px(8, 31, ol); px(31, 30, ol); px(31, 31, ol);
    px(10 + (int)((n * 7) % 20), 30, key);
    // 1s and 0s drifting up beside his head.
    static const char *ONE[3] = {".#.", "##.", ".#."}, *ZERO[3] = {"###", "#.#", "###"};
    for (int k = 0; k < 2; k++) {
      int ph = (int)((n / 2 + k * 5) % 10), bx = 31 + k * 4, by = 10 - ph;
      const char *const *g = (n / 20 + k) % 2 ? ONE : ZERO;
      if (by >= -2)
        for (int y = 0; y < 3; y++)
          for (int x = 0; g[y][x]; x++)
            if (g[y][x] == '#') px(bx + x, by + y, bits);
    }
  }
  if (m == PM_GAMING) {                        // a controller in his wings, buttons lighting up as he plays
    static const char *PAD[7] = {"..oooooooooo..", ".oggggggggggo.", "oggdggggggyggo", "ogdddggggbgrgo",
                                 "oggdggggggaggo", "ogggoooooogggo", ".ooo......ooo."};
    const uint16_t body = rgb(70, 76, 92), dpad = rgb(30, 33, 42), lit = rgb(255, 255, 255);
    const uint16_t btn[4] = {rgb(255, 210, 60), rgb(80, 150, 255), rgb(255, 90, 90), rgb(80, 220, 120)};
    const char *const keys = "ybra";
    const int top = 23 - p.b, press = (int)(n / 3 % 5);   // 0..3 a face button, 4 the d-pad
    for (int y = 0; y < 7; y++)
      for (int x = 0; x < 14; x++) {
        char c = PAD[y][x];
        if (c == '.') continue;
        const char *k = strchr(keys, c);
        uint16_t col = c == 'o' ? ol : c == 'g' ? body : c == 'd' ? (press == 4 && y == 3 && x == 2 ? lit : dpad)
                     : (k && k - keys == press ? lit : btn[k ? k - keys : 0]);
        px(13 + x, top + y, col);
      }
    if (n % 64 < 10) {                         // scored: sparkles either side
      const uint16_t amber = colorOf('a'), hot = rgb(255, 245, 200);
      static const int8_t SPK[4][2] = {{4, 6}, {35, 6}, {6, 1}, {33, 1}};
      for (int k = 0; k < 4; k++)
        if ((n + k) % 3) { px(SPK[k][0], SPK[k][1], hot); px(SPK[k][0] + 1, SPK[k][1], amber);
                           px(SPK[k][0], SPK[k][1] + 1, amber); }
    }
  }
  if (m == PM_NERVOUS) {                       // a sweat drop sliding down
    const uint16_t drop = rgb(170, 220, 255);
    int dy = 4 + (int)(n / 2 % 4) - p.b;
    px(32, dy, drop); px(32, dy + 1, drop); px(31, dy + 1, drop);
  }
  if (m == PM_SLEEPY) {                        // two Z's drifting up
    static const int8_t Z[7][2] = {{0, 0}, {1, 0}, {2, 0}, {1, 1}, {0, 2}, {1, 2}, {2, 2}};
    const uint16_t zc = rgb(232, 236, 255);
    for (int k = 0; k < 2; k++) {
      int ph = (int)((n / 3 + k * 5) % 10), zx = 31 + k * 3 + ph / 4, zy = 8 - ph;
      if (zy >= 0) for (auto &d : Z) px(zx + d[0], zy + d[1], zc);
    }
  }
  if (m == PM_HUNGRY && n % 16 < 12) {          // thought bubble with a flat battery
    const uint16_t edge = rgb(44, 49, 64), fill = rgb(228, 236, 246), red = rgb(255, 90, 90);
    for (int y = 0; y < 7; y++)
      for (int x = 30; x < 39; x++) {
        bool rim = y == 0 || y == 6 || x == 30 || x == 38;
        if (!((y == 0 || y == 6) && (x == 30 || x == 38))) px(x, y, rim ? edge : fill);
      }
    px(32, 8, edge); px(31, 10, edge);
    static const char *BAT[3] = {"ooooo.", "or..oo", "ooooo."};
    for (int y = 0; y < 3; y++)
      for (int x = 0; x < 6; x++)
        if (BAT[y][x] != '.') px(32 + x, 2 + y, BAT[y][x] == 'r' ? red : edge);
  }
}
}  // namespace volt

// ---- Pet tab -----------------------------------------------------------------------
// Volt animates on the left; its needs sit on the right; Charge / Play / Pet below.
// Tapping Volt itself pets it.
static TFT_eSprite petSpr(&tft);
static bool petSprOk = false;
static uint32_t petN = 0, nextPetFrame = 0, nextPetLook = 0;
static int petLookX = 0;
static Idler petIdler;
static const int PET_SX = 6, PET_SY = 0, PET_SW = VOLT_W * 4, PET_SH = 148;
static const char *const PET_ACTIONS[4] = {"charge", "play", "pet", ""};
static const char *const PET_LABELS[4] = {"Charge", "Play", "Pet", "Style"};
static bool petStyle = false;   // the Style screen (closet) is open: one "Done" button instead
static bool petPick = false;    // the game picker (Sparks | Zap | Back) is open
static const char *const PICK_LABELS[3] = {"Sparks", "Zap", "Back"};

static int petButtonCount() { return petStyle ? 1 : petPick ? 3 : 4; }

static void petButtonRect(int i, int &x, int &y, int &w, int &h) {
  h = 34; y = 167;
  if (petStyle) { x = 6; w = W - 12; return; }
  if (petPick) { w = 100; x = 6 + i * 104; return; }
  w = 74;
  x = 6 + i * 78;
}

static void drawPetButtons(int busy = -1) {
  tft.fillRect(0, 166, W, 36, C.bg8);
  for (int i = 0; i < petButtonCount(); i++) {
    int x, y, w, h;
    petButtonRect(i, x, y, w, h);
    uint16_t fill = i == busy ? C.busy : C.panel;
    tft.fillRoundRect(x, y, w, h, 8, fill);
    centerText(petPick ? PICK_LABELS[i] : petStyle ? "Done" : PET_LABELS[i], x + w / 2, y + 9, 2, C.text, fill);
  }
}

// ---- Style screen: stage, XP, and one row per closet slot with < > arrows ----------
// Each row: a small label, then < name > on the line below. Four rows fill y 34..145.
static const int STYLE_Y[SLOT_COUNT] = {34, 62, 90, 118};
static const char *const SLOT_LABELS[SLOT_COUNT] = {"Head", "Neck", "Paint", "Gear"};
static const char *const STAGE_NAMES[4] = {"Hatchling", "Young", "Grown", "Champion"};   // pc/pet.py STAGES

static void styleArrowRect(int slot, bool right, int &x, int &y, int &w, int &h) {
  w = 26; h = 18;
  y = STYLE_Y[slot] + 9;
  x = right ? W - 6 - w : 174;
}

static const char *wornName(int slot) {
  const char *id = pet.preview[slot][0] ? pet.preview[slot] : pet.wear[slot];
  if (!*id || (slot == SLOT_PAINT && !strcmp(id, "steel"))) return slot == SLOT_PAINT ? "Steel" : "None";
  for (int i = 0; i < pet.itemCount; i++)
    if (!strcmp(pet.items[i].id, id)) return pet.items[i].name;
  return id;
}

static void styleHint(char *out, size_t n) {
  if (pet.nextUnlock[0]) snprintf(out, n, "Next: %s at %d XP", pet.nextUnlock, pet.nextUnlockXp);
  else strlcpy(out, "Everything unlocked!", n);
}

static void drawStyleRows() {
  char buf[24];
  tft.setTextColor(C.dim, C.bg8);
  tft.setTextDatum(TR_DATUM);
  tft.drawString(pet.previewStage >= 0 ? STAGE_NAMES[pet.previewStage] : pet.stageName, W - 8, 2, 2);
  if (pet.nextStageXp > 0) snprintf(buf, sizeof buf, "%d/%d XP", pet.xp, pet.nextStageXp);
  else snprintf(buf, sizeof buf, "%d XP", pet.xp);
  tft.drawString(buf, W - 8, 17, 2);
  tft.setTextDatum(TL_DATUM);
  for (int s = 0; s < SLOT_COUNT; s++) {
    tft.setTextColor(C.dim, C.bg8);
    tft.drawString(SLOT_LABELS[s], 174, STYLE_Y[s], 1);
    for (int r = 0; r < 2; r++) {
      int x, y, w, h;
      styleArrowRect(s, r, x, y, w, h);
      tft.fillRoundRect(x, y, w, h, 5, C.panel);
      centerText(r ? ">" : "<", x + w / 2, y + 2, 2, C.text, C.panel);
    }
    centerText(wornName(s), (174 + 26 + W - 32) / 2, STYLE_Y[s] + 10, 2, C.text, C.bg8);
  }
}

static void clearPreviews() {
  for (auto &p : pet.preview) p[0] = 0;
  pet.previewStage = -1;
}

static void cycleStagePreview() {
  pet.previewStage = pet.previewStage + 1 >= VOLT_STAGES ? -1 : pet.previewStage + 1;
  if (pet.previewStage < 0) strlcpy(pet.msg, "Back to how he is now", sizeof pet.msg);
  else snprintf(pet.msg, sizeof pet.msg, "Preview: %s", STAGE_NAMES[pet.previewStage]);
  pet.msgUntil = millis() + 3000;
}

// Step a slot to the next/previous item. Unlocked ones (and none / steel) are put on
// and saved on the PC; locked ones are only tried on here, with when they unlock.
static void cycleWear(int slot, int dir) {
  int opts[16];      // indexes into pet.items; -1 = none / steel
  int cnt = 0;
  opts[cnt++] = -1;
  for (int i = 0; i < pet.itemCount && cnt < 16; i++)
    if (pet.items[i].slot == slot) opts[cnt++] = i;
  const char *cur = pet.preview[slot][0] ? pet.preview[slot] : pet.wear[slot];
  int idx = 0;
  for (int i = 1; i < cnt; i++)
    if (!strcmp(pet.items[opts[i]].id, cur)) idx = i;
  idx = (idx + dir + cnt) % cnt;
  if (opts[idx] >= 0 && !pet.items[opts[idx]].unlocked) {
    const auto &it = pet.items[opts[idx]];
    strlcpy(pet.preview[slot], it.id, sizeof pet.preview[slot]);
    snprintf(pet.msg, sizeof pet.msg, "Try-on: %s unlocks at %d XP", it.name, it.xp);
    pet.msgUntil = millis() + 4000;
    return;
  }
  pet.preview[slot][0] = 0;
  char action[48];   // built before the request: readPet() rewrites pet.items
  snprintf(action, sizeof action, "wear/%s/%s", SLOT_NAMES[slot],
           opts[idx] < 0 ? (slot == SLOT_PAINT ? "steel" : "none") : pet.items[opts[idx]].id);
  petAction(action);
}

static void drawNeed(int x, int y, const char *label, int v) {
  const int bw = 136;
  v = constrain(v, 0, 100);
  char pct[8];
  snprintf(pct, sizeof pct, "%d%%", v);
  tft.setTextColor(C.dim, C.bg8);
  tft.setTextDatum(TL_DATUM);
  tft.drawString(label, x, y, 2);
  tft.setTextDatum(TR_DATUM);
  tft.drawString(pct, x + bw, y, 2);
  tft.setTextDatum(TL_DATUM);
  uint16_t col = v >= 50 ? C.on : v >= 20 ? C.busy : C.warn;
  tft.fillRoundRect(x, y + 18, bw, 8, 3, C.panel);
  if (v > 0) tft.fillRoundRect(x, y + 18, max(6, bw * v / 100), 8, 3, col);
}

static void drawPetPanel() {
  const int X = 174;
  tft.fillRect(X, 0, W - X, 146, C.bg8);
  tft.setTextColor(C.text, C.bg8);
  tft.setTextDatum(TL_DATUM);
  tft.drawString(pet.name, X, 6, 4);
  if (!pet.ok) {
    tft.setTextColor(C.dim, C.bg8);
    tft.drawString(pcHost.isEmpty() ? "Looking for the PC..." : "Waiting for the PC...", X, 44, 2);
  } else if (petStyle) {
    drawStyleRows();
  } else {
    char age[12];
    snprintf(age, sizeof age, "Day %d", pet.ageDays + 1);
    tft.setTextColor(C.dim, C.bg8);
    tft.setTextDatum(TR_DATUM);
    tft.drawString(age, W - 8, 12, 2);
    tft.setTextDatum(TL_DATUM);
    drawNeed(X, 38, "Battery", pet.battery);
    drawNeed(X, 74, "Fun", pet.fun);
    // Growth: stage, XP towards the next one, and a thin bar.
    char xp[20];
    if (pet.nextStageXp > 0) snprintf(xp, sizeof xp, "%d/%d XP", pet.xp, pet.nextStageXp);
    else snprintf(xp, sizeof xp, "%d XP", pet.xp);
    tft.setTextColor(C.dim, C.bg8);
    tft.drawString(pet.stageName, X, 110, 2);
    tft.setTextDatum(TR_DATUM);
    tft.drawString(xp, X + 136, 110, 2);
    tft.setTextDatum(TL_DATUM);
    tft.fillRoundRect(X, 128, 136, 5, 2, C.panel);
    int fill = pet.nextStageXp > 0 ? 136 * constrain(pet.xp, 0, pet.nextStageXp) / pet.nextStageXp : 136;
    if (fill > 0) tft.fillRoundRect(X, 128, max(5, fill), 5, 2, C.accent);
    if (pet.streak >= 2) {
      char streakTxt[24];
      snprintf(streakTxt, sizeof streakTxt, "%d-day streak", pet.streak);
      tft.setTextColor(C.dim, C.bg8);
      tft.setTextDatum(TR_DATUM);
      tft.drawString(streakTxt, X + 136, 136, 1);
      tft.setTextDatum(TL_DATUM);
    }
  }
  bool showMsg = (int32_t)(millis() - pet.msgUntil) < 0;
  char hint[48];
  if (petStyle) styleHint(hint, sizeof hint);
  tft.fillRect(0, 148, W, 18, C.bg8);
  centerText(showMsg ? pet.msg : petStyle ? hint : petNote(), W / 2, 149, 2, showMsg ? C.text : C.dim, C.bg8);
}

static void petFrame() {
  if (!petSprOk) return;
  uint32_t now = millis();
  if ((int32_t)(now - nextPetLook) >= 0) {
    petLookX = random(100) < 40 ? 0 : random(-2, 3);
    nextPetLook = now + random(1500, 4500);
  }
  PetMood m = petMoodNow();
  petIdler.tick(m, false, petN);
  VoltExtras e = petExtras();
  e.holiday = currentHoliday();   // hat and background here; the prop needs the idle screen's room
  petIdler.apply(e, petN);
  petSpr.fillSprite(C.bg);
  volt::draw(petSpr, 0, 8, 4, m, petN, petLookX, 0, petN % 37 == 0, e);
  petSpr.pushSprite(PET_SX, PET_SY);
  petN++;
}

static void petSpriteStart() {
  petSpr.setColorDepth(8);
  petSprOk = petSpr.createSprite(PET_SW, PET_SH) != nullptr;
  if (!petSprOk) Serial.println("Pet: sprite allocation failed");
}

static void petSpriteStop() {
  if (petSprOk) petSpr.deleteSprite();
  petSprOk = false;
}

static void drawPet() {
  tft.fillRect(0, 0, W, TAB_Y, C.bg8);
  drawPetPanel();
  drawPetButtons();
  if (petSprOk) petFrame();
  else centerText("Not enough memory to draw Volt", PET_SX + PET_SW / 2, 64, 2, C.dim, C.bg8);
}

// ---- Play: catch the sparks -----------------------------------------------------------
// 15 seconds. Sparks fall; slide a finger and Volt follows it along the bottom; a spark
// that reaches his head is caught. The score goes to the PC, which turns it into fun.
// Runs as its own loop (like the display test): nothing else needs the screen meanwhile.
static const int GAME_H = 164, GAME_VOLT_Y = GAME_H - VOLT_H * 2 - 2;
static const uint32_t GAME_MS = 15000;

static void drawSpark(TFT_eSprite &g, int x, int y, uint32_t n) {
  const uint16_t amber = rgb(242, 165, 65), hot = rgb(255, 245, 200);
  g.fillRect(x - 5, y - 1, 10, 2, amber);
  g.fillRect(x - 1, y - 5, 2, 10, amber);
  if (n & 2) { g.fillRect(x - 4, y - 4, 2, 2, amber); g.fillRect(x + 2, y + 2, 2, 2, amber); }
  else { g.fillRect(x + 2, y - 4, 2, 2, amber); g.fillRect(x - 4, y + 2, 2, 2, amber); }
  g.fillRect(x - 1, y - 1, 2, 2, hot);
}

// Returns sparks caught, or -1 if there wasn't memory for the game.
static int runSparkGame() {
  TFT_eSprite g(&tft);
  g.setColorDepth(8);
  if (!g.createSprite(W, GAME_H)) return -1;
  tft.fillRect(0, GAME_H, W, TAB_Y - GAME_H, C.bg8);
  centerText("Slide your finger to move Volt", W / 2, GAME_H + 12, 2, C.dim, C.bg8);

  struct Spark { bool on; float x, y, v; } sp[5] = {};
  float vx = W / 2;
  int score = 0;
  uint32_t start = millis(), nextSpawn = start + 500, happyUntil = 0, n = 0;
  VoltExtras e = petExtras();   // his look, but no weather in the game
  e.rain = e.snow = e.fog = e.beanie = e.cocoa = e.shades = e.shiver = false;
  while (millis() - start < GAME_MS) {
    esp_task_wdt_reset();   // the game runs 15 s; feed so the watchdog doesn't fire
    uint32_t now = millis();
    int tx, ty;
    if (readTouch(tx, ty) && ty < TAB_Y) {
      lastTouchMs = now;
      vx += constrain(tx - vx, -8.0f, 8.0f);
      vx = constrain(vx, 40.0f, (float)W - 40);
    }
    if ((int32_t)(now - nextSpawn) >= 0) {
      for (auto &s : sp)
        if (!s.on) { s = {true, (float)random(12, W - 12), -8, random(25, 45) / 10.0f}; break; }
      nextSpawn = now + random(450, 850);
    }
    for (auto &s : sp) {
      if (!s.on) continue;
      s.y += s.v;
      if (s.y > GAME_VOLT_Y && s.y < GAME_VOLT_Y + 40 && fabsf(s.x - vx) < 34) {
        s.on = false;
        score++;
        happyUntil = now + 700;
      } else if (s.y > GAME_H + 8) {
        s.on = false;
      }
    }
    g.fillSprite(C.bg);
    for (auto &s : sp) if (s.on) drawSpark(g, (int)s.x, (int)s.y, n);
    volt::draw(g, (int)vx - VOLT_W, GAME_VOLT_Y, 2, (int32_t)(now - happyUntil) < 0 ? PM_HAPPY : PM_IDLE,
               n / 2, 0, -1, false, e);
    char hud[24];
    snprintf(hud, sizeof hud, "Sparks: %d", score);
    g.setTextColor(C.text, C.bg);
    g.setTextDatum(TL_DATUM);
    g.drawString(hud, 6, 4, 2);
    snprintf(hud, sizeof hud, "%lus", (unsigned long)((GAME_MS - (millis() - start)) / 1000 + 1));
    g.setTextDatum(TR_DATUM);
    g.drawString(hud, W - 6, 4, 2);
    g.pushSprite(0, 0);
    n++;
    uint32_t spent = millis() - now;
    if (spent < 40) delay(40 - spent);
  }
  // A short celebration before handing back to the Pet tab.
  for (int i = 0; i < 24; i++) {
    g.fillSprite(C.bg);
    char done[32];
    snprintf(done, sizeof done, "Caught %d spark%s!", score, score == 1 ? "" : "s");
    g.setTextColor(C.text, C.bg);
    g.setTextDatum(TC_DATUM);
    g.drawString(done, W / 2, 16, 4);
    volt::draw(g, W / 2 - VOLT_W, GAME_VOLT_Y, 2, PM_HAPPY, i, 0, 0, false, e);
    g.pushSprite(0, 0);
    delay(70);
  }
  g.setTextDatum(TL_DATUM);
  g.deleteSprite();
  return score;
}

// Growing up: ~3 s of Volt flickering between his old and new shape, faster and faster,
// with sparkles, then a happy bounce in the new one.
static void evolveScene(int from, int to) {
  if (!petSprOk) return;
  VoltExtras e = petExtras();
  const uint16_t spark[2] = {rgb(255, 255, 220), rgb(94, 230, 255)};
  for (int i = 0; i < 44; i++) {
    int period = max(1, 6 - i / 6);
    e.stage = i >= 32 ? to : ((i / period) % 2 ? to : from);
    petSpr.fillSprite(C.bg);
    volt::draw(petSpr, 0, 8, 4, i >= 32 ? PM_HAPPY : PM_IDLE, petN++, 0, 0, false, e);
    if (i < 36)
      for (int k = 0; k < 10; k++) petSpr.fillRect(random(PET_SW - 3), random(PET_SH - 3), 3, 3, spark[k & 1]);
    petSpr.pushSprite(PET_SX, PET_SY);
    delay(80);
  }
}

// After any care: if that XP made him grow, show it (the PC's "Volt grew!" follows).
static void afterCare(int stageBefore) {
  if (pet.stage > stageBefore) {
    evolveScene(stageBefore, pet.stage);
    pet.msgUntil = millis() + 5000;
  }
}

// Zap the Glitches: glitch bugs creep in from the edges towards Volt; tap one to zap it.
// Three lives, and they speed up and come faster as the score rises. Returns glitches
// zapped, or -1 if there wasn't memory for the game.
static const int ZAP_LIVES = 3, ZAP_MAX = 8;
static const int ZAP_OY = 46;                       // Volt's top; his center is below
static const uint32_t ZAP_CAP_MS = 180000;          // safety cap: nothing else runs meanwhile

// A 6 x 5 critter in 2 x 2 px cells. The cyan copy and the nudges make it shimmer.
static void drawGlitch(TFT_eSprite &g, int x, int y, uint32_t n, int phase) {
  static const char *const BODY[4] = {" #### ", "#.##.#", "######", "# ## #"};
  static const char *const LEGS[2] = {"#    #", " #  #"};
  const int k = (n + phase) % 12;
  if (k == 0) x += 2;                              // the glitch stutters sideways
  else if (k == 6) x -= 2;
  const uint16_t main = rgb(255, 60, 200), ghost = rgb(60, 240, 255);
  const char *const *rows = BODY;
  auto cell = [&](int cx, int cy, char c, uint16_t col) {
    if (c == '#') g.fillRect(cx, cy, 2, 2, col);
    else if (c == '.') g.fillRect(cx, cy, 2, 2, C.text);   // the eye
  };
  for (int pass = k < 3 ? 0 : 1; pass < 2; pass++) {   // ghost first, under the magenta
    int ox = pass ? x : x - 3;
    uint16_t col = pass ? main : ghost;
    for (int r = 0; r < 4; r++)
      for (int c = 0; c < 6; c++) cell(ox + c * 2, y + r * 2, BODY[r][c], col);
    const char *legs = LEGS[(n / 3) & 1];          // scuttling legs
    for (int c = 0; c < 6; c++) cell(ox + c * 2, y + 8, legs[c], col);
  }
}

// A lightning bolt: five segments, each kinked sideways, drawn with a white core
// over an amber outline.
static void drawBolt(TFT_eSprite &g, int x0, int y0, int x1, int y1) {
  const uint16_t amber = rgb(242, 165, 65), core = rgb(255, 250, 220);
  int px[6], py[6];
  px[0] = x0; py[0] = y0; px[5] = x1; py[5] = y1;
  int dx = x1 - x0, dy = y1 - y0;
  float len = sqrtf((float)(dx * dx + dy * dy));
  if (len < 1) len = 1;
  for (int i = 1; i < 5; i++) {                    // kink inner points across the bolt
    int t = i * len / 5;
    int kink = random(-7, 8);
    px[i] = x0 + dx * t / (int)len - (int)(dy * kink / len);
    py[i] = y0 + dy * t / (int)len + (int)(dx * kink / len);
  }
  for (int i = 0; i < 5; i++) {
    g.drawLine(px[i] - 1, py[i], px[i + 1] - 1, py[i + 1], amber);
    g.drawLine(px[i] + 1, py[i], px[i + 1] + 1, py[i + 1], amber);
    g.drawLine(px[i], py[i], px[i + 1], py[i + 1], core);
  }
}

static int runZapGame() {
  TFT_eSprite g(&tft);
  g.setColorDepth(8);
  if (!g.createSprite(W, GAME_H)) return -1;
  tft.fillRect(0, GAME_H, W, TAB_Y - GAME_H, C.bg8);
  int best = prefs.getUShort("zapbest", 0);
  char strip[48];
  snprintf(strip, sizeof strip, "Tap the glitches!   Best: %d", best);
  centerText(strip, W / 2, GAME_H + 12, 2, C.dim, C.bg8);

  struct Glitch { bool on; float x, y, vx, vy; int phase; } gl[ZAP_MAX] = {};
  struct Burst { uint32_t until; int x, y; } bursts[4] = {};
  const int cx = W / 2, cy = ZAP_OY + VOLT_H;      // Volt's center, in sprite pixels
  int score = 0, lives = ZAP_LIVES, boltX = 0, boltY = 0;
  uint32_t start = millis(), nextSpawn = start + 600, boltUntil = 0;
  uint32_t happyUntil = 0, hurtUntil = 0, n = 0;
  bool wasDown = true;                             // the finger that tapped "Zap" may still be down
  VoltExtras e = petExtras();   // his look, but no weather in the game
  e.rain = e.snow = e.fog = e.beanie = e.cocoa = e.shades = e.shiver = false;
  const uint16_t amber = rgb(242, 165, 65), nearWhite = rgb(255, 250, 220);

  while (lives > 0 && millis() - start < ZAP_CAP_MS) {
    esp_task_wdt_reset();   // Zap can run the full 180 s cap; feed so the watchdog doesn't fire
    uint32_t now = millis();
    float speed = min(3.6f, 1.2f + score * 0.06f);
    uint32_t every = max(420, 1500 - score * 28);

    // Taps: press edge only, so holding a finger doesn't zap what walks under it.
    int tx, ty;
    bool down = readTouch(tx, ty);
    if (down) lastTouchMs = now;
    if (down && !wasDown && ty < GAME_H) {
      int hit = -1, hitD = 30 * 30;                // nearest glitch within 30 px: touch is imprecise
      for (int i = 0; i < ZAP_MAX; i++) {
        if (!gl[i].on) continue;
        int dx = (int)gl[i].x - tx, dy = (int)gl[i].y - ty;
        int d = dx * dx + dy * dy;                 // squared distance, so diagonals count too
        if (d < hitD) { hitD = d; hit = i; }
      }
      if (hit >= 0) {
        boltX = (int)gl[hit].x; boltY = (int)gl[hit].y;
        gl[hit].on = false;
        score++;
        boltUntil = now + 140;
        happyUntil = now + 500;
        for (auto &b : bursts)
          if ((int32_t)(now - b.until) >= 0) { b.until = now + 300; b.x = boltX; b.y = boltY; break; }
      }
    }
    wasDown = down;

    // Spawning: one from a random edge, aimed at Volt.
    if ((int32_t)(now - nextSpawn) >= 0) {
      for (auto &q : gl) {
        if (q.on) continue;
        float sx, sy;
        switch (random(3)) {
          case 0: sx = -8; sy = random(20, GAME_H - 8); break;
          case 1: sx = random(8, W - 8); sy = -8; break;
          default: sx = W + 8; sy = random(20, GAME_H - 8); break;   // keep off the score row
        }
        float ang = atan2f(cy - sy, cx - sx) + (random(100) - 50) / 100.0f * 0.35f;
        float v = speed * (85 + random(30)) / 100.0f;
        q = {true, sx, sy, cosf(ang) * v, sinf(ang) * v, random(12)};
        break;
      }
      nextSpawn = now + every;
    }

    // Movement: a glitch that reaches Volt costs a life.
    for (auto &q : gl) {
      if (!q.on) continue;
      q.x += q.vx; q.y += q.vy;
      if (fabsf(q.x - cx) < 30 && fabsf(q.y - cy) < 30) {
        q.on = false;
        lives--;
        hurtUntil = now + 450;
      }
    }

    // Draw. Volt watches the nearest glitch.
    g.fillSprite(C.bg);
    int nd = 100000, lx = 0, ly = 0;
    for (auto &q : gl)
      if (q.on) {
        int d = (int)(fabsf(q.x - cx) + fabsf(q.y - cy));
        if (d < nd) { nd = d; lx = (int)(q.x - cx); ly = (int)(q.y - cy); }
      }
    PetMood mood = (int32_t)(now - hurtUntil) < 0 ? PM_SAD
                 : (int32_t)(now - happyUntil) < 0 ? PM_HAPPY
                 : nd < 70 ? PM_NERVOUS : PM_IDLE;
    volt::draw(g, cx - VOLT_W, ZAP_OY, 2, mood, n / 2,
               constrain(lx / 40, -2, 2), constrain(ly / 40, -1, 1), false, e);
    for (auto &q : gl) if (q.on) drawGlitch(g, (int)q.x - 6, (int)q.y - 5, n, q.phase);
    if ((int32_t)(now - boltUntil) < 0) drawBolt(g, cx, ZAP_OY + 20, boltX, boltY);
    for (auto &b : bursts) {                       // sparks flying out of a zap
      if ((int32_t)(now - b.until) >= 0) continue;
      int r = (int)((300 - (int32_t)(b.until - now)) * 40 / 300);
      for (int k = 0; k < 8; k++) {
        float a = k * 3.14159f / 4;
        g.fillRect(b.x + (int)(cosf(a) * r) - 1, b.y + (int)(sinf(a) * r) - 1, 3, 3, k & 1 ? nearWhite : amber);
      }
    }
    if ((int32_t)(now - hurtUntil) < 0)            // static bars: the screen looks glitched
      for (int i = 0; i < 7; i++)
        g.fillRect(0, random(GAME_H), W, random(1, 4), i & 1 ? rgb(255, 60, 200) : rgb(60, 240, 255));
    char hud[24];
    snprintf(hud, sizeof hud, "Zapped: %d", score);
    g.setTextColor(C.text, C.bg);
    g.setTextDatum(TL_DATUM);
    g.drawString(hud, 6, 4, 2);
    for (int i = 0; i < ZAP_LIVES; i++) {          // little lightning bolts, one per life
      int bx = W - 14 - i * 16, by = 4;
      uint16_t col = i < lives ? amber : C.panel;
      g.fillTriangle(bx, by, bx + 6, by, bx + 2, by + 6, col);
      g.fillTriangle(bx + 2, by + 4, bx + 6, by + 4, bx + 1, by + 11, col);
    }
    g.pushSprite(0, 0);
    n++;
    uint32_t spent = millis() - now;
    if (spent < 40) delay(40 - spent);
  }

  // A short celebration before handing back to the Pet tab.
  bool record = score > best;
  if (record) { best = score; prefs.putUShort("zapbest", score); }
  for (int i = 0; i < 28; i++) {
    g.fillSprite(C.bg);
    char done[32];
    snprintf(done, sizeof done, "Zapped %d glitch%s!", score, score == 1 ? "" : "es");
    g.setTextColor(C.text, C.bg);
    g.setTextDatum(TC_DATUM);
    g.drawString(done, W / 2, 16, 4);
    if (record && i / 4 % 2) {
      g.setTextColor(amber, C.bg);
      g.drawString("New best!", W / 2, 52, 2);
    }
    volt::draw(g, W / 2 - VOLT_W, GAME_VOLT_Y, 2, score ? PM_HAPPY : PM_SAD, i, 0, 0, false, e);
    g.pushSprite(0, 0);
    delay(70);
  }
  g.setTextDatum(TL_DATUM);
  g.deleteSprite();
  return score;
}

static void openGamePicker() {
  if (petFresh() && pet.battery < 15) {   // too low on power: the PC refuses, and says why
    petAction("play");
    drawPetPanel();
    return;
  }
  petPick = true;
  strlcpy(pet.msg, "Pick a game!", sizeof pet.msg);
  pet.msgUntil = millis() + 4000;
  drawPetButtons();
  drawPetPanel();
}

static void playWithVolt(int game) {   // 0 = Sparks, 1 = Zap
  const int stageBefore = pet.stage;
  petPick = false;
  petSpriteStop();                      // free its memory for the game's bigger sprite
  crumb(game == 1 ? "zap" : "game");
  int score = game == 1 ? runZapGame() : runSparkGame();
  petSpriteStart();
  drawPet();
  drawPetButtons(1);
  strlcpy(pet.msg, "...", sizeof pet.msg);
  pet.msgUntil = millis() + 4000;
  drawPetPanel();
  char action[32];                      // "play?score=999&game=zap" needs the room
  if (score >= 0) {
    if (game == 1) snprintf(action, sizeof action, "play?score=%d&game=zap", min(score, 999));
    else snprintf(action, sizeof action, "play?score=%d", min(score, 999));
  }
  else strcpy(action, "play");          // no memory for the game: a plain play
  petAction(action);
  afterCare(stageBefore);
  drawPetButtons();
  drawPetPanel();
}

// Charge: about 3 s of Volt plugged in, eyes flickering, his chest gauge and the
// Battery bar filling from the old level to the new one, then a happy bounce.
static void chargeScene(int from, int to) {
  if (!petSprOk) return;
  const int FRAMES = 36, CHEER = 10;   // 80 ms each
  VoltExtras base = petExtras();
  for (int i = 0; i <= FRAMES + CHEER; i++) {
    float prog = min(1.0f, i / (float)FRAMES);
    VoltExtras e = base;
    bool done = i > FRAMES;
    e.charge = done ? -1 : (int)(prog * 100);
    petSpr.fillSprite(C.bg);
    volt::draw(petSpr, 0, 8, 4, done ? PM_HAPPY : PM_IDLE, petN++, 0, 0, false, e);
    petSpr.pushSprite(PET_SX, PET_SY);
    if (i % 3 == 0 || i == FRAMES) {
      tft.fillRect(174, 38, W - 174, 28, C.bg8);
      drawNeed(174, 38, "Battery", from + (int)((to - from) * prog));
    }
    delay(80);
  }
}

static void chargeVolt() {
  drawPetButtons(0);
  int before = pet.battery;
  const int stageBefore = pet.stage;
  bool known = pet.ok;
  strlcpy(pet.msg, "Plugging in...", sizeof pet.msg);
  pet.msgUntil = millis() + 4000;
  drawPetPanel();
  // Ask the PC first (quick, on the LAN), so the gauge fills to the real new level.
  // Already full, the scene still plays (the Battery bar just stays put) and ends on
  // the PC's "Volt is fully charged".
  if (petAction("charge") == 200 && known) {
    chargeScene(before, max(before, pet.battery));
    pet.msgUntil = millis() + 4000;   // the PC's message, after the scene
    afterCare(stageBefore);
  }
  drawPetButtons();
  drawPetPanel();
}

static void doPetAction(int i) {
  if (i == 0) { chargeVolt(); return; }
  if (i == 1) { openGamePicker(); return; }
  if (i == 3) {                         // open the Style screen
    petStyle = true;
    drawPetButtons();
    drawPetPanel();
    return;
  }
  const int stageBefore = pet.stage;
  drawPetButtons(i);
  strlcpy(pet.msg, "...", sizeof pet.msg);
  pet.msgUntil = millis() + 4000;
  drawPetPanel();
  petAction(PET_ACTIONS[i]);
  afterCare(stageBefore);
  drawPetButtons();
  drawPetPanel();
}

static void drawScreen() {
  if (screen == SCR_CLOCK) drawClockTab();
  else if (screen == SCR_USAGE) { tft.fillRect(0, 0, W, TAB_Y, C.bg); drawUsage(); }
  else if (screen == SCR_PET) drawPet();
  else drawPc();
  drawTabs();
}

// ---- display test (hold finger on screen at boot) ---------------------------
static void applyPanel() {
  tft.invertDisplay(invertPanel);
  buildPalette();
}

static void displayTest() {
  const int bw = W / 3;
  bool redraw = true;
  bool wasDown = true;  // the finger that opened the test is still down
  while (true) {
    if (redraw) {
      tft.fillScreen(rgb(0, 0, 0));
      const char *names[5] = {"RED", "GREEN", "BLUE", "WHITE", "BLACK"};
      uint16_t cols[5] = {rgb(255, 0, 0), rgb(0, 255, 0), rgb(0, 0, 255), rgb(255, 255, 255), rgb(0, 0, 0)};
      for (int i = 0; i < 5; i++) {
        tft.fillRect(i * 64, 0, 64, 70, cols[i]);
        centerText(names[i], i * 64 + 32, 76, 2, rgb(255, 255, 255), rgb(0, 0, 0));
      }
      tft.setTextColor(rgb(255, 255, 255), rgb(0, 0, 0));
      tft.drawString("Looks like a photo negative? Tap INVERT.", 6, 100, 2);
      tft.drawString("Red and blue swapped? Tap SWAP R/B.", 6, 118, 2);
      tft.drawString("Touch anywhere to see raw touch values.", 6, 136, 2);
      const char *labels[3] = {"INVERT", "SWAP R/B", "DONE"};
      for (int i = 0; i < 3; i++) {
        tft.fillRoundRect(i * bw + 4, 184, bw - 8, 50, 8, rgb(60, 60, 70));
        centerText(labels[i], i * bw + bw / 2, 197, 4, rgb(255, 255, 255), rgb(60, 60, 70));
      }
      redraw = false;
    }
    int x, y, rx, ry;
    bool down = readTouch(x, y, &rx, &ry);
    if (down) {
      char buf[48];
      snprintf(buf, sizeof buf, "raw %4d,%4d  ->  %3d,%3d   ", rx, ry, x, y);
      tft.setTextColor(rgb(255, 255, 0), rgb(0, 0, 0));
      tft.drawString(buf, 6, 158, 2);
      if (y < 180) tft.fillCircle(x, y, 2, rgb(255, 255, 0));
    }
    if (down && !wasDown && y >= 184) {
      int which = x / bw;
      if (which == 0) { invertPanel = !invertPanel; applyPanel(); redraw = true; }
      if (which == 1) { swapRB = !swapRB; applyPanel(); redraw = true; }
      if (which == 2) {
        prefs.putBool("invert", invertPanel);
        prefs.putBool("swaprb", swapRB);
        return;
      }
    }
    wasDown = down;
    delay(30);
  }
}

// ---- Animated face (idle screen) ------------------------------------------------
// Two rounded robot eyes that wander, blink, and change mood now and then; the time
// sits small underneath. At night the lids droop. On each new minute the eyes glance
// down at the clock. The eyes are drawn into an 8-bit sprite and pushed in one go, so
// they never flicker, and only when something visibly changed.
namespace face {
enum Mood { NORMAL, HAPPY, CURIOUS, SURPRISED, SLEEPY };

const int SX = 20, SY = 16, SW = 280, SH = 172;    // sprite area on screen
const int EYE_W = 72, EYE_H = 84, EYE_R = 20, EYE_GAP = 66, EYE_Y = 100;
const int LOOK_X = 30, LOOK_Y = 20;                // how far the eyes wander

TFT_eSprite spr(&tft);
bool active = false;
Mood mood = NORMAL;
float lookX, lookY, tgtX, tgtY;
uint32_t lastMs, nextLook, nextBlink, nextMood, blinkStart, glanceUntil;
bool blinking = false, doubleBlink = false;
int shownMinute = -1;
uint32_t lastSig = 0;
uint32_t nextFrame = 0, frameN = 0;   // Volt's frame timing (PET_IDLE)
Idler idler;                           // his activities; the snowman is rebuilt each idle spell

bool isNight() {
  struct tm t;
  if (!timeValid() || !getLocalTime(&t, 0)) return false;
  return NIGHT_START > NIGHT_END ? (t.tm_hour >= NIGHT_START || t.tm_hour < NIGHT_END)
                                 : (t.tm_hour >= NIGHT_START && t.tm_hour < NIGHT_END);
}

void drawTime() {
  struct tm t;
  if (!getLocalTime(&t, 0)) return;
  char buf[12];
  if (CLOCK_24H) strftime(buf, sizeof buf, "%H:%M", &t);
  else snprintf(buf, sizeof buf, "%d:%02d", (t.tm_hour + 11) % 12 + 1, t.tm_min);
  tft.fillRect(0, SY + SH, W, H - SY - SH, C.bg8);
  centerText(buf, W / 2, 206, 4, C.dim, C.bg8);
  shownMinute = t.tm_min;
}

void pickMood(uint32_t now) {
  if (isNight()) mood = SLEEPY;
  else {
    int r = random(100);
    mood = r < 55 ? NORMAL : r < 75 ? HAPPY : r < 90 ? CURIOUS : SURPRISED;
  }
  // Surprise is brief; the others hold a while.
  nextMood = now + (mood == SURPRISED ? random(1200, 2200) : random(8000, 20000));
}

void start() {
  spr.setColorDepth(8);
  if (!spr.createSprite(SW, SH)) {   // not enough memory: stay on the clock
    Serial.println("Face: sprite allocation failed");
    return;
  }
  active = true;
  tft.fillScreen(C.bg8);
  idler.reset();
  uint32_t now = millis();
  lookX = lookY = tgtX = tgtY = 0;
  lastMs = now;
  nextLook = now + 1500;
  nextBlink = now + 1200;
  blinking = false;
  glanceUntil = 0;
  pickMood(now);
  lastSig = 0;
  drawTime();
}

void stop() {
  active = false;
  spr.deleteSprite();
}

// One eye. side is -1 (left) or +1 (right); open is 0..1.
void drawEye(int side, float open) {
  // The eye on the side being looked towards grows a little, for a hint of depth.
  float s = 1.0f + 0.08f * side * lookX / LOOK_X;
  if (mood == SURPRISED) s *= 1.15f;
  if (mood == CURIOUS) s *= side > 0 ? 1.15f : 0.85f;
  int w = (int)(EYE_W * s);
  int fullH = (int)(EYE_H * s);
  int h = max(6, (int)(fullH * open));
  int cx = W / 2 + side * EYE_GAP + (int)lookX - SX;
  int cy = EYE_Y + (int)lookY - SY;
  int top = cy - h / 2;
  spr.fillRoundRect(cx - w / 2, top, w, h, min(EYE_R, h / 2), C.accent);

  if (mood == HAPPY && h > 20) {
    // Cut the bottom away with a background ellipse: an upturned "^" smile.
    spr.fillEllipse(cx, top + h + h / 8, w * 3 / 4, h * 3 / 5, C.bg);
  }
  if (mood == SLEEPY && h > 12) {
    // Heavy lids, sloping down towards the outer corner.
    int lid = h * 45 / 100;
    int outer = cx + side * (w / 2 + 2), inner = cx - side * (w / 2 + 2);
    spr.fillRect(cx - w / 2 - 2, top - 2, w + 4, lid + 2, C.bg);
    spr.fillTriangle(inner, top + lid - 1, outer, top + lid - 1, outer, top + lid + h / 6, C.bg);
  }
}

void step() {
  uint32_t now = millis();
  float dt = min(0.05f, (now - lastMs) / 1000.0f);
  lastMs = now;

  struct tm t;
  if (getLocalTime(&t, 0) && t.tm_min != shownMinute) {
    drawTime();
    glanceUntil = now + 1600;   // look down at the new time
  }
  if ((int32_t)(now - nextMood) >= 0) pickMood(now);
  if (mood != SLEEPY && isNight()) pickMood(now);

  // Where to look.
  if ((int32_t)(now - glanceUntil) < 0) {
    tgtX = 0;
    tgtY = LOOK_Y;
  } else if ((int32_t)(now - nextLook) >= 0) {
    if (random(100) < 35) { tgtX = 0; tgtY = 0; }
    else { tgtX = random(-LOOK_X, LOOK_X + 1); tgtY = random(-LOOK_Y, LOOK_Y + 1); }
    nextLook = now + (mood == SLEEPY ? random(4000, 9000) : random(1500, 5000));
  }
  float k = 1.0f - expf(-(mood == SLEEPY ? 4.0f : 12.0f) * dt);   // ease towards the target
  lookX += (tgtX - lookX) * k;
  lookY += (tgtY - lookY) * k;

  // Blinks: closed and open again over BLINK_MS, sometimes twice in a row.
  const uint32_t BLINK_MS = mood == SLEEPY ? 420 : 170;
  float open = 1.0f;
  if (!blinking && (int32_t)(now - nextBlink) >= 0) {
    blinking = true;
    blinkStart = now;
    doubleBlink = random(100) < 20;
  }
  if (blinking) {
    float p = (now - blinkStart) / (float)BLINK_MS;
    if (p >= 1.0f) {
      if (doubleBlink) { doubleBlink = false; blinkStart = now; p = 0; }
      else {
        blinking = false;
        nextBlink = now + (mood == SLEEPY ? random(2500, 6000) : random(2000, 6500));
      }
    }
    if (blinking) open = fabsf(1.0f - 2.0f * p);
  }

#if PET_IDLE
  // Volt instead of the plain eyes: same wandering gaze (and the glance down at each
  // new minute), scaled to the visor, at ~8 frames a second.
  (void)open;
  if ((int32_t)(now - nextFrame) < 0) return;
  nextFrame = now + 125;
  PetMood pm = petMoodNow();
  idler.tick(pm, snowmanWeather(), frameN);
  VoltExtras e = petExtras();
  e.wide = true;
  int holDays = 999;
  e.holiday = currentHoliday(&holDays);
  idler.apply(e, frameN);
  spr.fillSprite(C.bg);
  // Volt sits right of centre so the snowman has room on his left.
  volt::draw(spr, (SW - VOLT_W * 4) / 2 + 24, 8, 4, pm, frameN, (int)lroundf(lookX / 15),
             (int)lroundf(lookY / 20), frameN % 37 == 0, e);
  frameN++;
  const char *note = idler.building() ? "Building a snowman!" : petNote();
  char holNote[40];
  if (!*note && e.holiday) {               // "Halloween in 5 days" / "Happy Halloween!"
    if (holDays == 0) note = HOL_GREETINGS[e.holiday];
    else {
      snprintf(holNote, sizeof holNote, "%s in %d day%s", HOL_NAMES[e.holiday], holDays, holDays == 1 ? "" : "s");
      if (holNote[0] == 't') holNote[0] = 'T';   // "The 4th of July in 3 days"
      note = holNote;
    }
  }
  if (*note) {
    spr.setTextColor(C.dim, C.bg);
    spr.setTextDatum(TC_DATUM);
    spr.drawString(note, SW / 2, 152, 2);
    spr.setTextDatum(TL_DATUM);
  }
  spr.pushSprite(SX, SY);
  return;
#endif

  // Redraw only when the picture would change.
  uint32_t sig = ((uint32_t)(int)lookX & 0xFF) | (((uint32_t)(int)lookY & 0xFF) << 8) |
                 ((uint32_t)(open * 40) << 16) | ((uint32_t)mood << 24);
  if (sig == lastSig) return;
  lastSig = sig;

  spr.fillSprite(C.bg);
  drawEye(-1, open);
  drawEye(1, open);
  spr.pushSprite(SX, SY);
}
}  // namespace face

// ---- main -------------------------------------------------------------------
static void updateBacklight() {
  bool awake = millis() - lastTouchMs < WAKE_SECONDS * 1000UL;
  struct tm t;
  bool night = false;
  if (timeValid() && getLocalTime(&t, 0)) {
    night = NIGHT_START > NIGHT_END ? (t.tm_hour >= NIGHT_START || t.tm_hour < NIGHT_END)
                                    : (t.tm_hour >= NIGHT_START && t.tm_hour < NIGHT_END);
  }
  setBacklight(night && !awake ? BRIGHT_NIGHT : BRIGHT_DAY);
}

// ---- "Hey Volt": the conversation screen -------------------------------------------
// With the XIAO in the case (xiao/), the PC (pc/talk.py) sends signed UDP messages as a
// prompt is heard and answered: listening, thinking (with what it heard), answer (growing
// as the model writes, until done), idle (nothing was said) and error. Each one carries
// the whole state, so only the newest matters. Checking for them costs the loop nothing,
// and the screen takes over from whatever tab (or the idle face) was showing.
static void handleTap(int x, int y);   // openPage() reuses the tap path

namespace talk {
WiFiUDP udp;
bool open_ = false;     // socket bound
bool active = false;    // the conversation screen is showing
uint32_t lastSeq = 0, lastMsgMs = 0, closeAt = 0;
String state, q, a;
bool done = false;
String pendingPage;     // the page to open when the hold ends ("" = none)
int answerY = 0;        // where the answer starts, for redrawing only it

// The middle of the tab a Screen occupies, so the tap lands right whatever
// TAB_COUNT is (USAGE_TAB 0 leaves three tabs, 1 leaves four).
int tabX(Screen s) {
  for (int i = 0; i < TAB_COUNT; i++)
    if (TABS[i] == s) return i * (W / TAB_COUNT) + W / TAB_COUNT / 2;
  return W / 2;   // not a tab; can't happen
}

// Open the page the model asked for, through the same code a tap runs, so the radar
// starts loading and the memory of the page being left is freed.
void openPage() {
  if (pendingPage == "weather") {
    if (screen != SCR_CLOCK) handleTap(tabX(SCR_CLOCK), TAB_Y + 2);
    if (clockSub != CLK_WEATHER) handleTap(W / 4, SUB_Y + 2);
  } else if (pendingPage == "radar") {
    if (screen != SCR_CLOCK) handleTap(tabX(SCR_CLOCK), TAB_Y + 2);
    if (clockSub != CLK_RADAR) handleTap(3 * W / 4, SUB_Y + 2);
  } else if (pendingPage == "usage") {
#if USAGE_TAB
    if (screen != SCR_USAGE) handleTap(tabX(SCR_USAGE), TAB_Y + 2);
#endif
  } else if (pendingPage == "monitor" || pendingPage == "controls") {
    if (screen != SCR_PC) handleTap(tabX(SCR_PC), TAB_Y + 2);
    if (pendingPage == "monitor" && pcSub != PC_MONITOR) handleTap(W / 4, SUB_Y + 2);
    if (pendingPage == "controls" && pcSub != PC_CONTROLS) handleTap(3 * W / 4, SUB_Y + 2);
  } else if (pendingPage == "pet") {
    if (screen != SCR_PET) handleTap(tabX(SCR_PET), TAB_Y + 2);
  }
  pendingPage = "";
}

void begin() {
  if (!open_) open_ = udp.begin(TALK_UI_PORT);
}

// Word-wrap s in font 2 from (x, y), width px wide, at most maxLines; "..." if cut.
int wrap(const String &s, int x, int y, int width, int maxLines, uint16_t fg) {
  tft.setTextDatum(TL_DATUM);
  tft.setTextColor(fg, C.bg);
  int n = s.length(), i = 0, lines = 0;
  while (i < n && lines < maxLines) {
    int end = i, lastSpace = -1;
    while (end < n) {
      if (s[end] == ' ') lastSpace = end;
      if (tft.textWidth(s.substring(i, end + 1), 2) > width) break;
      end++;
    }
    int cut = end >= n ? n : (lastSpace > i ? lastSpace : max(end, i + 1));
    String line = s.substring(i, cut);
    if (lines == maxLines - 1 && cut < n) {
      while (line.length() && tft.textWidth(line + "...", 2) > width) line.remove(line.length() - 1);
      line += "...";
    }
    tft.drawString(line, x, y, 2);
    y += 18;
    lines++;
    i = cut;
    while (i < n && s[i] == ' ') i++;
  }
  return y;
}

void drawAnswer() {
  tft.fillRect(0, answerY, W, H - answerY, C.bg);
  if (a.length()) wrap(a, 12, answerY, W - 24, (H - 6 - answerY) / 18, state == "error" ? C.warn : C.text);
}

void draw() {
  tft.fillScreen(C.bg);
  uint16_t amber = rgb(255, 170, 40);
  const char *title = state == "listening" || state == "dictate" ? "Listening..."
                    : state == "thinking" ? "Thinking..."
                    : state == "looking" ? "Looking..."
                    : state == "error" ? "Hmm..." : "Volt";
  tft.fillCircle(20, 19, 7, state == "error" ? C.warn : amber);
  tft.setTextDatum(TL_DATUM);
  tft.setTextColor(C.text, C.bg);
  tft.drawString(title, 36, 7, 4);
  int y = 46;
  if (q.length()) y = wrap(String("\"") + q + "\"", 12, y, W - 24, 3, C.dim) + 8;
  answerY = y;
  if (state == "listening") centerText("Go ahead, I'm listening.", W / 2, 110, 2, C.dim, C.bg);
  else drawAnswer();
}

void show() {
  if (!active) {
    if (face::active) face::stop();
    active = true;
    lastTouchMs = millis();   // wake the backlight, as a tap would
    updateBacklight();
  }
}

void close() {
  active = false;
  tft.fillScreen(C.bg);
  drawScreen();
}

// Take the newest valid message, if any arrived. A PC restart starts seq over, so after
// a quiet spell any seq is accepted again.
void poll() {
  if (!open_) return;
  static char buf[1500];
  JsonDocument doc;
  bool got = false;
  int len;
  while ((len = udp.parsePacket()) > 0) {
    len = udp.read(buf, sizeof buf - 1);
    if (len < 8 + 64 + 3) continue;
    buf[len] = 0;
    if (strncmp(buf, "VOLTUI1 ", 8) != 0 || buf[8 + 64] != ' ') continue;
    const char *json = buf + 8 + 64 + 1;
    char want[65];
    hmacHex(json, want);
    uint8_t diff = 0;
    for (int i = 0; i < 64; i++) diff |= buf[8 + i] ^ want[i];
    if (diff) continue;   // not signed with our token
    JsonDocument d;
    if (deserializeJson(d, json)) continue;
    uint32_t seq = d["seq"] | 0;
    if (seq <= lastSeq && millis() - lastMsgMs < 20000) continue;   // stale or replayed
    lastSeq = seq;
    lastMsgMs = millis();
    doc = d;
    got = true;
  }
  if (!got) return;
  String st = doc["state"] | "";
  String nq = doc["q"] | "";
  if (st == "idle") {
    pendingPage = "";   // a new conversation or the end of one cancels a pending page
    if (active) close();
    return;
  }
  bool onlyAnswer = active && st == state && nq == q;
  state = st;
  q = nq;
  a = doc["a"] | "";
  done = doc["done"] | false;
  String sp = doc["show"] | "";
  // Only the six known names, and usage only when the tab exists.
  if (sp == "usage" && !USAGE_TAB) sp = "";
  else if (sp != "weather" && sp != "radar" && sp != "usage" &&
           sp != "monitor" && sp != "controls" && sp != "pet") sp = "";
  pendingPage = sp;
  show();
  if (onlyAnswer) drawAnswer();
  else draw();
  uint32_t hold = done ? (pendingPage.length() ? TALK_SHOW_HOLD_SEC : TALK_HOLD_SEC) * 1000UL
                       : 45000UL;
  closeAt = millis() + hold;   // a stuck "thinking" gives up
}

// A tap during the hold opens the page right away (the loop calls this before close()).
void tapClose() {
  close();
  openPage();
}

void step() {
  if (active) {
    if ((int32_t)(millis() - closeAt) >= 0) {
      close();
      openPage();
    }
  }
}
}  // namespace talk

static void handleTap(int x, int y) {
  if (y >= TAB_Y) {
    Screen want = TABS[min(TAB_COUNT - 1, x / (W / TAB_COUNT))];
    if (want != screen) {
      if (screen == SCR_PET) { petSpriteStop(); petStyle = false; petPick = false; clearPreviews(); }
      if (screen == SCR_CLOCK) { radarFree(); clockSub = CLK_WEATHER; }   // its memory back
      screen = want;
      confirmIdx = -1;
      if (screen == SCR_PET) {
        petSpriteStart();
        drawScreen();
        crumb("pet");
        petRequest(nullptr, 3000);
        nextPet = millis() + PET_TAB_EVERY_SEC * 1000UL;
      }
      if (screen == SCR_PC) { pcSub = PC_MONITOR; pcMsg[0] = 0; drawScreen(); refreshPc(); }
      if (screen == SCR_USAGE) { drawScreen(); fetchUsage(); nextUsage = millis() + USAGE_EVERY_SEC * 1000UL; }
      drawScreen();
    }
    return;
  }
  if (screen == SCR_CLOCK) {
    if (y >= SUB_Y) {                    // the Weather | Radar strip
      ClockSub want = x < W / 2 ? CLK_WEATHER : CLK_RADAR;
      if (want != clockSub) {
        clockSub = want;
        radarFree();
        radarMsg[0] = 0;
        drawClockTab();
      }
    } else if (clockSub == CLK_RADAR) {  // tap the map: local <-> regional
      radarRegional = !radarRegional;
      radarFree();
      radarMessage(radarRegional ? "Loading regional radar..." : "Loading local radar...");
    }
    return;
  }
  if (screen == SCR_PET && petPick) {    // game picker: Sparks | Zap | Back, nothing else
    for (int i = 0; i < 3; i++) {
      int bx, by, bw, bh;
      petButtonRect(i, bx, by, bw, bh);
      if (x >= bx && x < bx + bw && y >= by && y < by + bh) {
        if (i < 2) { playWithVolt(i); return; }
        petPick = false;                 // Back
        pet.msgUntil = 0;
        drawPetButtons();
        drawPetPanel();
        return;
      }
    }
    return;                              // any other tap: picker stays open
  }
  if (screen == SCR_PET && petStyle) {   // Style screen: slot arrows, and Done
    if (x >= 230 && y < 34) {            // the stage name: preview each growth stage
      cycleStagePreview();
      drawPetPanel();
      return;
    }
    for (int s = 0; s < SLOT_COUNT; s++)
      for (int r = 0; r < 2; r++) {
        int bx, by, bw, bh;
        styleArrowRect(s, r, bx, by, bw, bh);
        if (x >= bx - 4 && x < bx + bw + 4 && y >= by - 4 && y < by + bh + 4) {   // slack for fingers; rows stay 2 px apart
          strlcpy(pet.msg, "...", sizeof pet.msg);
          pet.msgUntil = millis() + 3000;
          drawPetPanel();
          cycleWear(s, r ? 1 : -1);
          drawPetPanel();
          return;
        }
      }
    int bx, by, bw, bh;
    petButtonRect(0, bx, by, bw, bh);
    if (x >= bx && x < bx + bw && y >= by && y < by + bh) {
      petStyle = false;
      clearPreviews();     // try-ons come off
      drawPetButtons();
      drawPetPanel();
    }
    return;
  }
  if (screen == SCR_PET) {
    if (x >= 252 && y < 34) {          // "Day N": cycle the holiday demo
      holDemo = (holDemo + 1) % HOL_COUNT;
      if (holDemo == HOL_NONE) strlcpy(pet.msg, "Real date again", sizeof pet.msg);
      else snprintf(pet.msg, sizeof pet.msg, "Demo: %s", HOL_NAMES[holDemo]);
      pet.msgUntil = millis() + 3000;
      drawPetPanel();
      return;
    }
    if (x >= 174 && y < 34) {          // Volt's name: cycle the weather demo
      wxDemo = (wxDemo + 1) % DEMO_COUNT;
      strlcpy(pet.msg, DEMO_NAMES[wxDemo], sizeof pet.msg);
      pet.msgUntil = millis() + 3000;
      drawPetPanel();
      return;
    }
    for (int i = 0; i < petButtonCount(); i++) {
      int bx, by, bw, bh;
      petButtonRect(i, bx, by, bw, bh);
      if (x >= bx && x < bx + bw && y >= by && y < by + bh) { doPetAction(i); return; }
    }
    if (x >= PET_SX && x < PET_SX + PET_SW && y >= PET_SY && y < PET_SY + PET_SH) doPetAction(2);  // pet Volt
    return;
  }
  if (screen != SCR_PC) return;
  if (y >= SUB_Y) {                      // the Monitor | Controls strip
    PcSub want = x < W / 2 ? PC_MONITOR : PC_CONTROLS;
    if (want != pcSub) {
      pcSub = want;
      confirmIdx = -1;
      pcMsg[0] = 0;
      drawPc();
      refreshPc();
    }
    return;
  }
  if (pcSub != PC_CONTROLS || !pcOk) return;
  for (int i = 0; i < btnCount; i++) {
    int bx, by, bw, bh;
    buttonRect(i, bx, by, bw, bh);
    if (x < bx || x >= bx + bw || y < by || y >= by + bh) continue;
    if (!strcmp(btns[i].state, "busy")) return;
    if (btns[i].confirm && !(confirmIdx == i && millis() < confirmUntil)) {
      confirmIdx = i;
      confirmUntil = millis() + CONFIRM_SECONDS * 1000UL;
      drawControls();
      return;
    }
    confirmIdx = -1;
    strlcpy(btns[i].state, "busy", sizeof btns[i].state);
    strlcpy(pcMsg, "Sending...", sizeof pcMsg);
    drawControls();
    crumb("press");
    pressButton(i);
    nextButtons = millis() + 1000;  // pick up the new state quickly
    drawControls();
    return;
  }
}

void setup() {
  Serial.begin(115200);
  bootReportRead();
  prefs.begin("desk", false);
  invertPanel = prefs.getBool("invert", DEFAULT_INVERT);
  swapRB = prefs.getBool("swaprb", DEFAULT_SWAP_RB);
  if (prefs.isKey("pchost")) {  // last address discovery found
    pcHost = prefs.getString("pchost");
    pcPort = prefs.getUShort("pcport", PC_PORT);
  } else {
    pcHost = PC_HOST;
  }

  ledcSetup(BACKLIGHT_CH, 5000, 8);
  ledcAttachPin(BACKLIGHT_PIN, BACKLIGHT_CH);
  setBacklight(BRIGHT_DAY);

  tft.init();
  tft.setRotation(SCREEN_ROTATION);
  touchSpi.begin(TOUCH_CLK, TOUCH_MISO, TOUCH_MOSI, TOUCH_CS);
  ts.begin(touchSpi);
  ts.setRotation(SCREEN_ROTATION);
  applyPanel();
  TJpgDec.setJpgScale(1);
  TJpgDec.setSwapBytes(false);   // native RGB565; jpgToTft fixes red/blue, pushImage swaps bytes
  TJpgDec.setCallback(jpgToTft);

  tft.fillScreen(C.bg);
  centerText("Desk Assistant", W / 2, 90, 4, C.text, C.bg);
  centerText("Hold the screen now for the display test", W / 2, 130, 2, C.dim, C.bg);
  uint32_t until = millis() + 2000;
  bool held = false;
  while (millis() < until) {
    if (ts.touched()) { held = true; break; }
    delay(20);
  }
  if (held) displayTest();

  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  configTzTime(TIME_ZONE, "pool.ntp.org", "time.nist.gov");

  tft.fillScreen(C.bg);
  lastTouchMs = millis();
  drawScreen();

  // Task watchdog: panic-restart if loop() stops coming round for WDT_SEC seconds.
  // Arduino-esp32 already started the TWDT for the idle tasks; on IDF 4.4 calling
  // esp_task_wdt_init again updates the timeout and panic setting.
  esp_err_t wdtErr = esp_task_wdt_init(WDT_SEC, true);
  Serial.printf("task wdt init: %s (%d)\n", wdtErr == ESP_OK ? "ok" : "FAILED", wdtErr);
  wdtErr = esp_task_wdt_add(NULL);   // subscribe the loop task
  Serial.printf("task wdt add: %s (%d)\n", wdtErr == ESP_OK ? "ok" : "FAILED", wdtErr);
}

void loop() {
  esp_task_wdt_reset();   // feed the watchdog every pass
  bootReportSend();

#ifdef WDT_TEST_HANG_SEC
  if (millis() > (uint32_t)WDT_TEST_HANG_SEC * 1000UL) {
    Serial.println("WDT_TEST_HANG_SEC: hanging now (no feed, no delay)");
    crumb("test hang");
    while (true) { }
  }
#endif

  uint32_t now = millis();
  static bool wasDown = false;
  static wl_status_t lastWifi = WL_IDLE_STATUS;

  // touch: act on the press, not while held
  int x, y;
  bool down = readTouch(x, y);
  if (down && !wasDown) {
    bool wasDim = backlightLevel < BRIGHT_DAY;
    lastTouchMs = now;
    updateBacklight();
    if (talk::active) {  // a tap closes the conversation; a held "show" opens its page now
      talk::tapClose();
    } else if (face::active) {  // any tap leaves the face and shows the clock again
      face::stop();
      tft.fillScreen(C.bg);
      drawScreen();
    } else if (!wasDim) {
      // A tap on a dimmed screen only wakes it, so you don't press a button blind.
      handleTap(x, y);
    }
  }
  wasDown = down;

  wl_status_t ws = WiFi.status();
  if (ws != lastWifi) {
    lastWifi = ws;
    if (ws == WL_CONNECTED) { nextWeather = now; nextButtons = now; needDiscover = true; nextDiscover = now; talk::begin(); }
    if (screen == SCR_CLOCK && clockSub == CLK_WEATHER && !face::active && !talk::active) drawClock();
  }

  talk::poll();
  if (talk::active) {   // the conversation has the screen; the rest waits
    crumb("talk");
    talk::step();
    delay(15);
    return;
  }

  // clock: redraw when the minute changes
  static uint32_t lastTick = 0;
  if (now - lastTick >= 1000) {
    lastTick = now;
    crumbs.up_s = millis() / 1000;
    uint32_t freeHeap = ESP.getMinFreeHeap();
    if (crumbs.heap_min == 0 || freeHeap < crumbs.heap_min) crumbs.heap_min = freeHeap;
    struct tm t;
    if (timeValid() && getLocalTime(&t, 0) && t.tm_min != lastMinute) {
      lastMinute = t.tm_min;
      if (screen == SCR_CLOCK && clockSub == CLK_WEATHER && !face::active) drawClock();
    }
    updateBacklight();
    if (confirmIdx >= 0 && now > confirmUntil) {
      confirmIdx = -1;
      if (screen == SCR_PC && pcSub == PC_CONTROLS) drawControls();
    }
    currentHoliday();   // keeps the (per-minute) holiday current and logs changes to serial
    if (pet.msgUntil && (int32_t)(now - pet.msgUntil) >= 0) {   // button answer timed out
      pet.msgUntil = 0;
      if (screen == SCR_PET) drawPetPanel();
    }
  }

  if (ws == WL_CONNECTED && (int32_t)(now - nextWeather) >= 0) {
    crumb("weather");
    bool ok = fetchWeather();
    crumb("weather push");
    if (ok) pushWeather();  // a failed POST is ignored; the next refresh sends again
    nextWeather = now + (ok ? WEATHER_EVERY_MIN * 60000UL : WEATHER_RETRY_SEC * 1000UL);
    if (screen == SCR_CLOCK && clockSub == CLK_WEATHER && !face::active) drawWeather();
  }

  static uint32_t faceRetry = 0;
  if (IDLE_FACE_SECONDS > 0 && !face::active && screen == SCR_CLOCK && clockSub == CLK_WEATHER && timeValid() &&
      now - lastTouchMs > IDLE_FACE_SECONDS * 1000UL && (int32_t)(now - faceRetry) >= 0) {
    face::start();
    if (!face::active) faceRetry = now + 60000;  // sprite didn't fit; try again later
  }
  if (face::active) {
#if PET_IDLE
    if (ws == WL_CONNECTED && (int32_t)(now - nextPet) >= 0) {   // keep Volt's mood current
      crumb("pet");
      petRequest(nullptr, 1500);
      nextPet = millis() + PET_EVERY_SEC * 1000UL;
    }
#endif
    crumb("face");
    face::step();
    delay(15);  // ~40 fps; the rest of the loop is skipped while the face shows
    return;
  }

  if (needDiscover && ws == WL_CONNECTED && (int32_t)(now - nextDiscover) >= 0) {
    crumb("discover");
    if (discoverPc()) {
      needDiscover = false;
      nextButtons = millis();  // try the (possibly new) address straight away
    }
    nextDiscover = millis() + 10000;  // retry every 10 s while the PC can't be found
  }

  if (screen == SCR_CLOCK && clockSub == CLK_RADAR) { crumb("radar"); radarStep(ws == WL_CONNECTED); }

  if (screen == SCR_USAGE && ws == WL_CONNECTED && (int32_t)(now - nextUsage) >= 0) {
    crumb("usage");
    fetchUsage();
    nextUsage = millis() + USAGE_EVERY_SEC * 1000UL;
    drawUsage();
  }

  if (screen == SCR_PET) {
    if (ws == WL_CONNECTED && (int32_t)(now - nextPet) >= 0) {
      crumb("pet");
      petRequest(nullptr, 3000);
      nextPet = millis() + PET_TAB_EVERY_SEC * 1000UL;
      drawPetPanel();
    }
    if ((int32_t)(now - nextPetFrame) >= 0) {
      nextPetFrame = now + 125;
      petFrame();
    }
  }

  if (screen == SCR_PC && ws == WL_CONNECTED &&
      (int32_t)(now - (pcSub == PC_MONITOR ? nextStats : nextButtons)) >= 0)
    refreshPc();

  crumb("idle");
  delay(20);
}
