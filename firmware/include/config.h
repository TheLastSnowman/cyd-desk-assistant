// Non-secret settings. Wi-Fi, location and the PC address live in secrets.h.
#pragma once

// 1 = landscape with the USB ports on the right; 3 = rotated 180 degrees (ports left).
#define SCREEN_ROTATION 1

// Touch calibration: raw XPT2046 readings at the screen edges. The display test
// (hold a finger on the screen while it boots) prints raw values as you touch.
// Swap a MIN/MAX pair to flip an axis.
#define TOUCH_X_MIN 200
#define TOUCH_X_MAX 3700
#define TOUCH_Y_MIN 240
#define TOUCH_Y_MAX 3800

// Backlight: dims between NIGHT_START and NIGHT_END (24h clock); a tap brightens it
// for WAKE_SECONDS.
#define BRIGHT_DAY 255
#define BRIGHT_NIGHT 25
#define NIGHT_START 22
#define NIGHT_END 7
#define WAKE_SECONDS 30

// How often things refresh
#define WEATHER_EVERY_MIN 15
#define WEATHER_RETRY_SEC 60
#define BUTTONS_EVERY_SEC 4     // only while PC > Controls is open
#define STATS_EVERY_SEC 3       // only while PC > Monitor is open
#define RADAR_EVERY_SEC 300     // new frame list (RainViewer adds one every 10 min)
#define RADAR_FRAME_MS 500      // radar loop speed
#define RADAR_HOLD_MS 2000      // pause on the newest frame
#define USAGE_TAB 1             // 0 hides the Usage tab (Claude usage limits; needs Claude Code)
#define USAGE_EVERY_SEC 30      // only while the Usage tab is open
#define CONFIRM_SECONDS 3       // window for the second tap on a "confirm" button

// Task watchdog: if loop() stops coming round for this long the chip panics and
// restarts (panic mode, so the restart report can name the cause).
#define WDT_SEC 30

#define FW_VERSION "1.4.0"   // reported to the PC in the boot report (max 16 chars)

#define MAX_BUTTONS 6

// "Rain likely 3-5 PM" line: hours whose chance of rain is at least this (percent)
#ifndef RAIN_THRESHOLD
#define RAIN_THRESHOLD 30
#endif

// Animated face: after this many seconds untouched on the Clock tab the screen shows
// a pair of animated eyes with the time underneath. A tap brings the clock back.
// 0 turns it off.
#define IDLE_FACE_SECONDS 120

// Volt, the desk pet (Pet tab; its needs are kept by pc/pet.py on the PC).
#define PET_IDLE 1              // 1: the idle screen shows Volt; 0: the plain robot eyes
#define PET_EVERY_SEC 15        // mood refresh while the idle screen shows (so he gets to
                                // his laptop soon after something reports it's busy)
#define PET_TAB_EVERY_SEC 10    // refresh while the Pet tab is open

// "Hey Volt" (an optional XIAO ESP32-S3 Sense; see xiao/README.md). The PC shows what
// was heard and Volt's answer on this screen; these only affect how it's shown.
#define TALK_UI_PORT 8768       // UDP port the PC sends the conversation to (talk.py UI_PORT)
#define TALK_HOLD_SEC 30        // an answer stays up this long (a tap closes it sooner)
#define TALK_SHOW_HOLD_SEC 3    // a "show" answer holds this long, then opens the page

// Volt's weather outfits, in degrees F whatever WEATHER_FAHRENHEIT says. Tuned for a
// mild coast where winter nights reach the 30s-40s and snow almost never falls, so
// "cold" means a chilly foggy morning, not frost. Shift them for a colder climate.
#define CHILLY_F 55   // beanie and scarf
#define COLD_F 47     // ...and a mug of hot cocoa beside him
#define FROSTY_F 40   // ...and he shivers now and then anyway
#define HOT_F 80      // sunglasses (daytime, dry)

// Holiday looks on the idle screen: this many days before each holiday, and on the day.
// A holiday's look never starts before the day after the previous holiday, though, so
// Christmas waits for Thanksgiving to pass and New Year's for Christmas.
#define HOLIDAY_DAYS 14
#define HOLIDAY_DAYS_LONG 30    // Christmas and Halloween
