// Copy this file to secrets.h (same folder) and fill it in. secrets.h is gitignored.
#pragma once

// Wi-Fi (2.4 GHz only - the ESP32 has no 5 GHz radio)
#define WIFI_SSID "your-network"
#define WIFI_PASS "your-password"

// Weather location, as decimal degrees (right-click a spot in Google Maps to copy them)
#define WEATHER_LAT 39.10
#define WEATHER_LON -94.58
#define WEATHER_FAHRENHEIT 1   // 0 = Celsius, km/h

// POSIX time zone string. Examples:
//   US Eastern  "EST5EDT,M3.2.0,M11.1.0"
//   US Central  "CST6CDT,M3.2.0,M11.1.0"
//   US Mountain "MST7MDT,M3.2.0,M11.1.0"
//   US Pacific  "PST8PDT,M3.2.0,M11.1.0"
#define TIME_ZONE "CST6CDT,M3.2.0,M11.1.0"
#define CLOCK_24H 0

// The desk listener on your PC (pc/desk_listener.py). The display finds the PC by
// itself (UDP broadcast on port 8766), so PC_HOST can stay "". Set it only if
// broadcasts don't get through - it's tried before discovery finds anything.
#define PC_HOST ""
#define PC_PORT 8765
#define PC_TOKEN "same-token-as-pc/desk_config.json"
