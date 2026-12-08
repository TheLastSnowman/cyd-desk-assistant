# Volt's XIAO: "Hey Volt"

Firmware for the Seeed XIAO ESP32-S3 Sense that sits in Volt's forehead (see `case/`).
It listens for **"Hey Volt"** on the board, then streams what you say next to the desk
listener on your PC (`pc/voice.py`), which turns it into text with Whisper. Nothing is
sent anywhere until it hears the phrase, and nothing leaves your network.

**It's optional.** The display, the PC listener and Volt all work without it; it adds voice
questions, the camera and presence.

Status: working end to end. The PC answers with a local model in Ollama and the answer
shows on the display (`pc/talk.py`). The camera takes a photo when the model needs one
("what am I holding?"), and between photos it checks whether you're at the desk (face and
person detectors, on the board; see Presence in the main README).

## How it works

- **The wake phrase** is recognised by Espressif's ESP-SR, on the XIAO. There is no
  trained "Hey Volt" model: MultiNet7 (English) takes the phrase as text and works out
  how it sounds. Change `WAKE_PHRASE` in `main/audio.c` to use another one. If it
  triggers too rarely, lower `WAKE_THRESHOLD`; too often, raise it.
- **End of speech** comes from ESP-SR's VADNet: about 0.8 s of quiet after you've spoken
  ends the prompt. Prompts stop at 15 s. You can pause after "Hey Volt": less than
  `WAKE_ONLY_MS` of speech before a pause counts as just the phrase, and it waits up to
  5 s for the question.
- **Nothing is clipped:** the stream starts 1.5 s before the phrase was recognised, so
  "Hey Volt what time is it" in one breath arrives whole. The PC strips the phrase.
- **The PC is found by itself**, the way the display finds it (UDP discovery, answered
  only by a listener that knows your token), then the XIAO asks `/api/voice` for the
  voice port and keeps one TCP connection open to it.
- **The camera** (the Sense's OV5640) takes a photo only when the PC asks for one, and
  sends it back over the same connection as a 640x480 JPEG (`main/camera.c`). It sits
  idle otherwise. The sensor's picture comes out mirrored, which `HMIRROR` undoes; the
  PC turns it upright (`camera_rotate`, see the main README). White balance is set to the
  sensor's "simple" mode (register `0x5183`): the default "advanced" mode is tuned for
  OmniVision's own lens and tints this module's photos magenta.

- **Presence:** every 2 s (`PRESENCE_EVERY_MS`) the camera task decodes a frame, turns it
  upright and halves it (`main/face.cpp`, `ROTATE_CW`), and runs Espressif's
  `human_face_detect` and `pedestrian_detect` on it: about 0.35 s for both. Only the counts
  and best scores go to the PC (an `F` frame). esp-dl compiles only the operators that
  components list, and these two models list none, so `main/face.compile_req.yml` does it
  for them (without it: "Do not support Concat" and a crash). esp-dl makes the app ~3.9 MB,
  which is why the app partition is 4.9 MB and the speech models' 3 MB.

## Build and flash

Needs [ESP-IDF](https://docs.espressif.com/projects/esp-idf/en/v5.5.6/esp32s3/get-started/)
**5.5** (not the Arduino framework the display uses: ESP-SR's models need ESP-IDF's
build, which writes them to their own flash partition).

1. Settings: the build uses the display's `firmware/include/secrets.h` (Wi-Fi and
   `PC_TOKEN`). To give the XIAO different ones, copy `main/secrets.example.h` to
   `main/secrets.h`.
2. Open an ESP-IDF terminal (on Windows, "ESP-IDF 5.5 PowerShell" from the Start menu,
   or run `C:\Espressif\esp-idf\export.ps1`), then from this folder:

```
idf.py set-target esp32s3
idf.py build
idf.py -p COM5 flash monitor
```

Use your XIAO's port in place of `COM5`. The first build downloads ESP-SR and takes a few
minutes. `flash` writes the app and the speech models. Updating a board flashed before presence was
added needs `flash` once (not `app-flash`): the partition layout changed.

**Unplug the display's cable from the XIAO while its USB is connected**, so the CYD's
5 V and the USB's 5 V never meet. Once it is in the case it is powered from the CYD.

**Use a strong USB power supply for the CYD** (2 A or more, with a short cable). The XIAO
draws its power through the CYD, and its bursts of current (Wi-Fi, the camera) sag a weak
supply enough to make the display's backlight flicker.

## Tuning

`idf.py monitor` prints the microphone's peak level every 10 s. Talking at a normal
volume from where you sit, it should peak somewhere around 8000-25000. Raise or lower
`MIC_GAIN` in `main/audio.c` to get there.

On the PC, `"voice"` in `desk_config.json` sets the Whisper model and extra words to
expect (see the main README).
