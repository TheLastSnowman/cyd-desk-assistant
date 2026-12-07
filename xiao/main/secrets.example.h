// Optional. Without this file the build uses the display's firmware/include/secrets.h,
// which has the same three settings. Copy this to secrets.h (gitignored) only if the
// XIAO needs different ones.
#pragma once

#define WIFI_SSID "your-network"     // 2.4 GHz
#define WIFI_PASS "your-password"
#define PC_HOST   ""                 // leave "" to find the desk listener by discovery
#define PC_TOKEN  "same-token-as-pc/desk_config.json"
