# cyd-desk-assistant

A desk display on the ESP32-2432S028R "Cheap Yellow Display" (CYD), with four tabs:

- **Clock**: two sub-tabs, picked from a strip just above the main tabs. **Weather** (what the tab opens on) has the time (from NTP) and the current weather from [Open-Meteo](https://open-meteo.com/), which needs no API key. It shows the temperature, conditions, the day's high and low, the chance of rain, humidity and wind. A line under it says when rain is next likely within the next 12 hours (at least `RAIN_THRESHOLD`%, 30 by default), such as *Rain likely 3-5 PM (60%)*. After `IDLE_FACE_SECONDS` (2 minutes) untouched on this tab, the screen shows **Volt** (see the Pet tab) in its current mood, with the time small underneath. Its eyes wander, blink, and glance down at the clock on each new minute. A tap brings the clock back. Set `PET_IDLE 0` in `config.h` to get the older plain robot eyes instead.
  - **Radar**: the last hour of rain radar around `WEATHER_LAT`/`WEATHER_LON`, looping every 10-minute frame and pausing on the newest. The frame's time is top left. Tap the map to switch between **Local** (about 150 km across) and **Regional** (about 600 km). The PC builds the pictures (`pc/radar.py`, see [Radar](#radar)), so this needs the listener running. The newest frame appears within a few seconds and the rest load behind it. The idle Volt screen doesn't take over while the radar is up, and leaving the sub-tab frees the frames' memory.
- **Usage**: your Claude plan limits as two dials, the 5-hour window and the week. Each dial runs green, then amber at 50%, then red at 80%, with the time until it resets and where the number came from. It's the same idea as [BLINK](https://github.com/KfirLevy258/Blink), written from scratch here. See [Claude usage](#claude-usage) for where the numbers come from. It needs Claude Code signed in on the PC; without it, set `USAGE_TAB 0` in `config.h` and the tab goes away.
- **PC**: two sub-tabs, picked from a strip just above the main tabs.
  - **Monitor** (what the tab opens on): CPU, GPU and RAM dials, a bar graph of CPU over the last two minutes, uptime, and how full the C: drive is. Under the GPU dial is the graphics card's memory in use out of its total. It refreshes every 3 seconds while it's open. The listener samples the PC itself (`pc/sysstats.py`, standard library only: `GetSystemTimes`, `GlobalMemoryStatusEx`, and Windows' GPU performance counters, so any GPU vendor works). The GPU figure is worked out the way Task Manager does it: the busiest kind of engine (3D, compute, video...) on the card with the most memory in use, so an integrated or virtual display adapter doesn't hide the real card. If Windows has no GPU counters, the dial shows `--`.
  - **Controls**: touch buttons that run things on the PC. The PC decides what they are (`desk_config.json`), so you can add or change them without reflashing. The example config has Spotify on/off, Play/Pause and Lock PC; see [Buttons](#buttons) to make your own.
- **Pet**: Volt, a little robot dragon with two needs (Battery and Fun) that drift with real time, faster by day than at night. **Charge**, **Play** and **Pet** (or tapping Volt) look after it. **Play** opens a picker between two games. **Sparks**: a 15-second game where sparks fall, you slide your finger to move Volt under them, and each one caught adds fun. **Zap the Glitches**: tap the glitches before they reach Volt — three lives, and they speed up as your score climbs. Both games give the same XP, and Zap's best score is kept on the board. Fun is at the same rate in both games (10 for playing, 4 per spark caught or glitch zapped), but Zap pays up to 80 rather than 40, so a longer Zap run earns more fun than a short one. It never dies; neglected, it just looks hungry, bored or sleepy until you care for it. See [Volt](#volt).

```
firmware/   PlatformIO project for the CYD (C++, TFT_eSPI + XPT2046_Touchscreen)
pc/         desk_listener.py: a small HTTP server on the PC for the PC, Usage and Pet tabs
pc/examples/  the author's own buttons (VR on/off, LangChat) as worked examples
xiao/       ESP-IDF project for an optional XIAO ESP32-S3 Sense: "Hey Volt" voice prompts
```

**Voice, camera and presence (optional):** with a Seeed XIAO ESP32-S3 Sense in the case, say "Hey Volt" and a question. The XIAO recognises the phrase on its own and only then streams what you say to the listener, which writes it down with Whisper on the PC, asks a local model in Ollama, and shows the answer on the display as it is written. Ask about what's in front of it ("what am I holding?") and it takes a photo with the XIAO's camera to answer. It also lets Volt notice when you're at the desk (see [Presence](#presence)). See [Voice](#voice) and `xiao/README.md`. **Everything else works without it:** the display, the PC listener and Volt need nothing from the XIAO.

**What you need:**

- The two-USB CYD (ESP32-2432S028R with an ST7789 panel). The single micro-USB board works too, with `-e cyd` below, but the case is made for the two-USB one.
- [PlatformIO](https://platformio.org/), to build the firmware.
- A **Windows** PC on the same network, running Python 3. The listener uses Windows-only pieces (the registry, `tasklist`, scheduled tasks, Windows services), so the PC, Pet and Usage tabs need Windows. The clock and weather work without a PC at all.
- A USB power supply of 2 A or more for the CYD. A weak one makes the screen flicker once a XIAO is fitted.
- Optional: the [Volt case](#case), and a XIAO ESP32-S3 Sense for voice.

**Getting started:** flash the [firmware](#firmware), start the [PC listener](#pc-listener), then build the [case](#case). Each step works on its own: the display shows the clock and weather as soon as it's flashed.

## Firmware

**Toolchain:** PlatformIO is installed in its standard place, `%USERPROFILE%\.platformio\penv`. The VS Code PlatformIO extension uses the same install.

1. Copy `firmware/include/secrets.example.h` to `secrets.h` and fill in your Wi-Fi details, latitude and longitude, and time zone. `PC_TOKEN` must match the PC side. `PC_HOST` can stay empty, because the display finds the PC by itself (see Discovery below). The Wi-Fi network has to be 2.4 GHz.
2. Plug the board in with either USB port, then build and flash:

   ```powershell
   cd firmware
   ~\.platformio\penv\Scripts\pio.exe run -e cyd2usb -t upload
   ```

   Use `-e cyd2usb` for the two-port board (ST7789 panel) and `-e cyd` for the single micro-USB board (ILI9341 panel). If the upload can't find the port, hold **BOOT** while it says `Connecting...`. If Windows shows no COM port at all, install the CH340 USB driver.
3. **Display test:** hold a finger on the screen while it boots. You get color bars and buttons to toggle inversion and swap red with blue, and the choice is saved on the board. The test also prints raw touch values. If taps land in the wrong place, adjust `TOUCH_*` in `include/config.h`. If the picture is upside down, set `SCREEN_ROTATION` to `3`.

`include/config.h` also has the night-dimming hours, the brightness levels and the refresh intervals. While the screen is dimmed, the first tap only wakes it, so you can't press a button without seeing it.

**If the display freezes:** it restarts itself within 30 s. A task watchdog (`WDT_SEC` in `include/config.h`, 30 by default) panics the chip if the main loop stops coming round, and the display comes back on its own. It also sends a restart report to the PC, so the listener log says why it restarted (`display restarted: ...` — the reason, what it was doing, how long it had been up).

## Case

A 3D-printable case shaped like Volt, for the two-USB CYD and an optional XIAO, is on MakerWorld: **[Volt Desktop Companion](https://makerworld.com/en/models/3778425-volt-desktop-companion)**. It comes in two versions: on a base with a tilting hinge, or standing on a fold-out kickstand. Its **assembly guide** (in the model's files there) walks through printing, fitting the boards, wiring the XIAO to the CYD, and closing it up.

## PC listener

`pc/desk_listener.py` uses only the Python standard library, except the radar, which needs [Pillow](https://pypi.org/project/pillow/) (`python -m pip install pillow`). Without it the rest works and the Radar tab says so.

```powershell
cd pc
copy desk_config.example.json desk_config.json   # then set "token" (same as PC_TOKEN)
python desk_listener.py --check                  # show each button's state once
python desk_listener.py                          # serve on port 8765
```

- **Firewall:** the first time it runs, Windows asks whether to let Python accept connections. Allow it on **Private** networks only.
- **Start at login, and keep it running:** run `powershell -ExecutionPolicy Bypass -File pc\install-listener-task.ps1` once (no admin needed). It registers the scheduled task `DeskAssistant-listener`, which runs `pythonw.exe pc\desk_listener.py` with no window at login, then checks every 5 minutes and starts it again if it has stopped. That covers the listener being killed along with whatever launched it, such as an app that updates itself overnight. Only one copy runs at a time: the listener takes its port exclusively, so an extra copy exits at once. It logs to `pc/desk_listener.log`, including any crash with its traceback. After editing `desk_config.json`, restart it with `Stop-ScheduledTask DeskAssistant-listener; Start-ScheduledTask DeskAssistant-listener`. A plain `shell:startup` shortcut to the same command also works, but it starts the listener only once and won't bring it back if it stops.
- **Discovery:** the display doesn't need the PC's IP address. When it joins Wi-Fi, or whenever the PC stops answering, it broadcasts a query on UDP port 8766. The listener answers with an HMAC of the display's random nonce, keyed with the token, and the display accepts only an answer that checks out. That way another device on the network can't pose as the PC to collect the token. The display saves the address it found, so a reboot doesn't need a fresh search. If the Windows firewall blocks UDP 8766 for `pythonw.exe`, discovery fails; setting `PC_HOST` in `secrets.h` is the fallback.
- **Security:** every API call must carry the token, and the display can only send a button *id*. The commands live in `desk_config.json` on the PC. Traffic is plain HTTP, which is fine on the home LAN, but don't port-forward it.

### Buttons

Each button in `desk_config.json` is one of:

- **Toggle**, with `status`, `on` and `off`. The display shows ON or OFF, and a press runs whichever command flips it.
- **Action**, with `run`. A one-shot command.

There are three ways to check a toggle's status:
- `{"service": "OVRService"}`: a Windows service is running.
- `{"http": "http://127.0.0.1:7860"}`: a URL answers.
- `{"process": "regex"}`: a running process's command line matches the pattern.

Commands are written as an argument list. `{projects}` stands for the folder that holds this repo and its sibling projects, and `{here}` stands for `pc/`. `"confirm": true` means the button needs a second tap within 3 s. `settle_seconds` controls how long the button shows *Working...* while the change takes effect.

The example config has three buttons:

| Button | Kind | What it runs | Status |
| --- | --- | --- | --- |
| Spotify | toggle | `explorer spotify:` / `taskkill /im Spotify.exe` | a `Spotify.exe` process is running |
| Play / Pause | action | sends the media Play/Pause key | |
| Lock PC (confirm) | action | `rundll32 user32.dll,LockWorkStation` | |

#### Adding your own buttons

Add an entry to `"buttons"` in `desk_config.json` and restart the listener; the display picks them up on its next refresh. Ids are 1-23 letters, digits, `_` or `-`. Some patterns:

```json
{"id": "obs", "label": "OBS", "status": {"process": "obs64\\.exe"},
 "on": ["powershell", "-NoProfile", "-Command", "Start-Process obs64.exe -WorkingDirectory 'C:/Program Files/obs-studio/bin/64bit'"],
 "off": ["taskkill", "/im", "obs64.exe"]}

{"id": "backup", "label": "Run backup", "confirm": true,
 "run": ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "{here}/backup.ps1"]}

{"id": "server", "label": "Home server", "status": {"http": "http://127.0.0.1:8080"},
 "on": ["cmd", "/c", "{projects}/my-server/start.bat"], "off": ["taskkill", "/im", "my-server.exe"]}
```

- **Commands run as you, with no window.** Anything needing admin rights would raise a UAC prompt on the PC; to avoid it, have the button start a scheduled task set to run "with highest privileges" (`schtasks /run /tn ...`). [`pc/examples/install-vr-tasks.ps1`](pc/examples/install-vr-tasks.ps1) shows how to create those.
- **Start or stop slow things?** Raise `settle_seconds` so the button reads *Working...* until the status catches up.
- `python desk_listener.py --check` prints each button's state, and failed commands are logged with their output in `pc/desk_listener.log`.

[`pc/examples/`](pc/examples/README.md) has the author's own setup: VR on/off (Quest Link and Virtual Desktop) through admin scripts, and LangChat on/off with Volt working while it runs a task.

#### Busy: Volt's working mood

Anything on the PC can tell Volt it's busy, and he sits at his laptop with your note until the time runs out:

```powershell
curl.exe -X POST -H "X-Token: <your token>" "http://127.0.0.1:8765/api/busy?seconds=600&note=Rendering%20video"
```

`seconds` is 0-3600 (default 120; send it again to extend, 0 to stop), and `note` is up to 40 plain characters. A long job can call it at the start with a generous time and again with `seconds=0` when it's done.

**Claude Code.** `pc/claude_busy.py` makes Volt work ("Claude is thinking") while [Claude Code](https://claude.com/claude-code) works on a prompt. Add it to the `hooks` in your `~/.claude/settings.json`, with your own path to the script:

```json
"hooks": {
  "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "python \"C:/path/to/pc/claude_busy.py\" start", "timeout": 5, "async": true}]}],
  "Stop":             [{"hooks": [{"type": "command", "command": "python \"C:/path/to/pc/claude_busy.py\" stop",  "timeout": 5, "async": true}]}],
  "StopFailure":      [{"hooks": [{"type": "command", "command": "python \"C:/path/to/pc/claude_busy.py\" stop",  "timeout": 5, "async": true}]}],
  "Interrupt":        [{"hooks": [{"type": "command", "command": "python \"C:/path/to/pc/claude_busy.py\" stop",  "timeout": 5, "async": true}]}]
}
```

It reads the token from `desk_config.json`, keeps track of which sessions are still working (so Volt keeps working until the last one finishes), and gives up on a session that hasn't finished after 30 minutes. If the listener isn't running, it does nothing and never holds Claude Code up.

### Radar

`pc/radar.py` puts [RainViewer](https://www.rainviewer.com/api.html) radar over an [OpenStreetMap](https://www.openstreetmap.org/copyright) base map, darkened to match the display, and serves 320x178 JPEGs of about 7 KB. Both credits are on the picture.

- **RainViewer** is free with no key for personal use. Its free tier stops at zoom 7 (it serves "Zoom Level Not Supported" tiles above that), so the Local view is zoom-7 radar scaled up 2x and looks a little soft. The listener re-reads the frame list at most every 5 minutes. A new frame costs it a few seconds the first time (it fetches tiles in parallel), and finished frames are kept in memory.
- **OpenStreetMap** tiles are fetched once and kept in `pc/radar_cache/` (gitignored), as the OSM tile policy asks. The map never changes, so after the first load no more map requests go out.
- The display sends `WEATHER_LAT`/`WEATHER_LON` with each request, so the location lives only in `secrets.h`. The tile servers only see which map tiles are fetched.
- `"radar": false` in `desk_config.json` turns it off.
- If RainViewer changes its free tier, the Iowa Environmental Mesonet's US radar composite is the fallback to switch to.

### Voice

`pc/voice.py` is the PC end of the XIAO's "Hey Volt" link (`xiao/`). The XIAO finds the listener by discovery like the display does, asks `GET /api/voice` for the port (TCP 8767), and keeps one connection open, authenticated with the same token. After "Hey Volt" it streams the prompt, and [faster-whisper](https://github.com/SYSTRAN/faster-whisper) turns it into text (`python -m pip install faster-whisper`; without it the rest of the listener works and the log says so).

Whisper runs on the CPU (int8), on purpose: the GPU stays free for the local model that will answer, and faster-whisper's GPU support is NVIDIA-only anyway. It loads when the listener starts, and a few seconds of speech take about half a second with the `base` model. Its first load downloads the model (about 145 MB).

**Nothing you say is logged.** The listener's log records how long each prompt was and how many words it had, plus Volt's answer, never your words. A prompt can be a message for Volt to type ("tell Claude ..."), and that is only known once the model has answered.

Optional, in `desk_config.json`:

```json
"voice": {"whisper_model": "base", "words": ["LangChat", "Spotify"]}
```

- `whisper_model`: `tiny`, `base` (default) or `small`; bigger is more accurate and slower.
- `dictation_whisper_model`: the model for dictated messages, `small` by default. They are
  longer free speech, where `base` gets names wrong; `small` takes about 2 s for a 10 s
  message on a desktop CPU.
- `words`: names Whisper should expect, so it spells them right ("Volt" is always included).
- `port`: the voice link's TCP port (8767). `"voice": false` turns the link off. **Without a XIAO**, either leave faster-whisper uninstalled or set `"voice": false`, so the listener doesn't load Whisper for nothing.

`pc/talk.py` answers. It sends the question, with the last few exchanges (up to five minutes old) so follow-ups work, to a local model in [Ollama](https://ollama.com) and streams the answer to the display. The display shows "Listening..." when it hears "Hey Volt", then your question and the answer as it comes in, and goes back to what it was showing 30 seconds after the answer (or at a tap). The listener sends these as signed UDP messages to port 8768, to the address the display last called from (broadcast until it has called). The model loads as soon as "Hey Volt" is heard, so it's usually ready by the time you finish asking; with `gemma4:12b` a warm answer takes under a second.

More keys in the same `"voice"` object:

- `model`: the Ollama model (default `gemma4:12b`: it fits in 8 GB of VRAM, followed the short-answer rules best of the models tried, and can see images, for the camera). It's told it's Volt and to keep answers to a few sentences. Thinking is turned off (`"think": false`), since it only delays a short answer.
- `ollama`: Ollama's address (default `http://127.0.0.1:11434`).
- `keep_alive`: how long Ollama keeps the model loaded after an answer (default `30m`).
- `shared`: a model server you already keep loaded (LangChat's, LM Studio, llama.cpp, or anything else with an OpenAI-compatible `/v1` API), for example `"shared": {"url": "http://127.0.0.1:8080/v1", "model": "qwen4-35b-a3b-ud-iq4_xs"}`. When it is up, Volt asks it instead of Ollama, so the two don't compete for one GPU. With LangChat's activity turned on (`"langchat_events"` under `"pet"`), Volt also holds back while LangChat works on a task: he says he's busy and asks no model, so he never slows it down. There's no camera through it: a question that needs a photo gets an apology instead. Leave it out to keep the Ollama-only behavior.
- `ui_port`: the display's UDP port for answers (8768; change `TALK_UI_PORT` in `firmware/include/config.h` to match).
- `camera_rotate`: degrees clockwise to turn the camera's photos (default 90, for how the Volt case holds the XIAO; 0 if yours sits upright). Needs Pillow.

**The camera.** While a XIAO is connected, the model is given a `look` tool: when a question needs to see something (you, what you're holding or showing, the desk), it asks for a photo, the XIAO takes one right then, and the model answers from it; the display shows "Looking..." meanwhile. Other questions don't take a photo. A photo goes only to the model: it isn't saved, and it isn't kept for later questions. Photo answers are made from the photo and question alone, without the earlier conversation, because with it in view the model repeated what it had said before instead of what the new photo showed. To see what the camera sees, `GET /api/voice/photo` (with the token) returns a photo taken now.

### Presence

With the XIAO connected, Volt notices when you're at the desk. Every 2 seconds, between photos, the XIAO checks a frame with two of Espressif's on-board detectors: one for faces, one for people (a person whichever way they're facing, which matters because the camera sees you from the side while you look at your monitor). It sends the PC only the counts and scores; the frame never leaves the board. `pc/presence.py` decides from those: one sighting and you're here; ten minutes without one and you've gone. The pet uses that for its welcome back, its nap while you're away, and the break nudge (see [Volt](#volt)).

Optional, in `desk_config.json`:

```json
"presence": {"away_after": 600, "break_after": 3600, "min_score": 0.5, "min_person": 0.6}
```

- `away_after`: seconds without a sighting before you count as gone (600, ten minutes).
- `break_after`: seconds at the desk before Volt suggests a break (3600).
- `min_score`, `min_person`: the lowest face and person scores that count. In one test with the XIAO in the case, 5 minutes of working at the desk gave a person score of 0.6 or more in 13% of checks (the median was 0.36); 5 minutes of empty desk, lights on, never scored above 0.39. 13% is plenty, since one sighting in ten minutes keeps you present, so the defaults leave a margin. The face detector hardly ever fires while you look at your monitor rather than at Volt. A lower `min_person` notices you sooner when you sit down, at the risk of mistaking the room for you.
- To tune them for your room: `GET /api/presence?since=<unix time>` adds the raw `[face, person]` scores of every check since then (up to 10 minutes back). Fetch it after a few minutes at the desk and again after a few minutes away, and set each minimum above the highest score the empty desk produced.
- `"presence": false` turns it off.

`GET /api/presence` (with the token) shows the state, how long you've been sitting or away, and `face_pct` / `person_pct`: how often each detector saw you over the last 10 minutes, to tune by. `GET /api/voice/photo?view=face` shows the image the detectors run on.

### Claude usage

`GET /api/usage` combines the sources below. Each dial takes the freshest source that has its number, and greys out after 30 minutes without an update.

**Live from your Claude account (the main source).** Once a minute, `pc/claude_oauth.py` asks Anthropic for the same numbers `/usage` shows, using Claude Code's sign-in token from `~/.claude/.credentials.json`. The Claude desktop app signs in separately and never renews that file, so when its access token has expired, the listener refreshes it the way Claude Code does. It then writes both new tokens back to the same file, keeping every other field, so the CLI keeps working.

- **Each refresh replaces the refresh token.** If the CLI and the listener ever refresh at the same moment, one of them could be signed out. Run `claude` and `/login` to fix it.
- **The sign-in itself expires too.** The refresh token has its own expiry (a few weeks), after which only signing in again works. When that happens, or Anthropic refuses the token, the Usage tab shows *Sign in again: run claude, then /login* in red under the dials, which keep their last numbers until they go stale. Run `claude`, type `/login`, and the note clears within a minute.
- **Race protection:** the file is re-read before each refresh, and the listener only refreshes an expired token.
- **Undocumented endpoints:** these are the ones Claude Code itself calls, not a published API, so they could change.
- **No tokens in the log:** they are never logged or sent to the display.
- **To turn this off,** add `"account_usage": false` to `desk_config.json`. The dials then fall back to the files below.

The other sources are files that Claude Code and Claude Desktop have already written:

| Source | What it gives | When it's live |
| --- | --- | --- |
| `~/.claude/statusline-payload.json` | 5-hour and weekly %, with reset times | While `claude` (the CLI) is running. Your status-line script saves the JSON that Claude Code pipes to it (see below) |
| Claude Desktop's Local Storage (`Claude-Data\*\Local Storage\leveldb`) | 5-hour % with reset time | Rewritten as you use the app. Desktop deletes the record when there is no current 5-hour window |
| Claude Desktop's `plan-usage-history.json` | 5-hour and weekly %, no reset times | Only occasional samples, so it's often marked stale |

- **Status line:** add this right after `input=$(cat)` in the script that `statusLine` in `~/.claude/settings.json` runs.:

  ```bash
  printf '%s' "$input" > "$HOME/.claude/statusline-payload.json.tmp" 2>/dev/null &&
    mv -f "$HOME/.claude/statusline-payload.json.tmp" "$HOME/.claude/statusline-payload.json" 2>/dev/null
  ```

  The Claude desktop app's Code tab doesn't appear to run status-line commands, so this source only updates from the CLI.
- **Desktop Local Storage** is a LevelDB folder. `pc/leveldb_lite.py` and `pc/snappy_lite.py` read it without changing it or locking it, and keep only the key containing `ochre_heron_tide`, an internal name. Its value looks like `{"utilization": 0.06, "resetsAt": <s>, "observedAt": <s>}`, where `utilization` is a fraction. This is undocumented app data, so a Claude Desktop update could rename or reshape it; if that happens, the dial falls back to the other sources.

### Volt

Volt's needs live on the PC in `pc/pet_state.json` (gitignored), kept by `pc/pet.py`, so they survive reflashing and keep drifting while the display is off. The display asks for them every 15 seconds while Volt is the idle screen, and every 10 seconds while the Pet tab is open.

| Need | Awake, per hour | Night, per hour | Raised by |
| --- | --- | --- | --- |
| Battery | −6 | −2 | Charge fills it to 100%; Play costs 10, and needs at least 15 |
| Fun | −8 | 0 | Play +10, plus 4 per spark caught or glitch zapped (40 at most, but Zap-the-Glitches pays up to 80, so a longer run earns more); Pet +8 |

Its mood, in priority order (the first that applies wins):

1. **Gaming**, whenever you're playing a game on the PC. Volt holds a controller with its buttons lighting up, eyes tracking the action, and now and then cheers with sparkles, with a note like *Playing WARDOGS with you*. It plays along even past bedtime, and while you play his Fun rises instead of falling (+30 an hour) and every 20 minutes earns an XP (inside the daily cap). See [Games](#games) for how it knows.
2. **Working**, while something on the PC has said it's busy (see [Busy](#busy-volts-working-mood)). Volt sits behind a little laptop, wings tapping the keys, eyes reading the screen, 1s and 0s drifting up, with its note, such as *Rendering video*.
3. **Sleepy** at night.
4. With the XIAO's camera (see [Presence](#presence)): **happy** for 90 seconds when you come back to the desk (*Welcome back! Away 42 min*), and **sleepy** while you're away (*Napping till you're back (25 min)*). Without a XIAO these never happen.
5. **Hungry** (a flat-battery thought bubble) when Battery is under 20.
6. **Happy** for 20 seconds after you look after it, or for 90 seconds after any Controls button turns on (*Spotify is on!*).
7. **Idle** with a nudge after an hour at the desk without a break (*You've sat 1 h 5 min: stretch break?*). This needs the XIAO too.
8. **Nervous** (darting eyes, a sweat drop) while a Claude usage dial is at 80% or more.
9. **Sad** when Fun is under 20.
10. **Happy** when every need is 70 or more; otherwise **idle**.

The reason shows as a line of text, such as *Battery low: tap Charge*.

The display dresses Volt for the weather on its own. The thresholds are in `config.h` in °F, tuned for a mild coastal climate, where "cold" is a chilly foggy morning rather than frost; adjust them for yours:

- **Below 55 °F (`CHILLY_F`):** a knitted beanie with the antennae poking out, and a matching scarf.
- **Below 47 °F (`COLD_F`):** a steaming mug of hot cocoa beside him too.
- **Below 40 °F (`FROSTY_F`):** he shivers now and then, even bundled up.
- **Fog** (Open-Meteo weather codes 45 and 48): bands of marine layer drift past behind him.
- **Raining:** rain falls behind him and he holds an umbrella.
- **80 °F and up (`HOT_F`), in daytime:** sunglasses.
- **Snow** (rare, on a mild coast): flakes fall, and on the idle screen he builds a snowman.

**Holidays** show on the idle screen for the 14 days before each one (`HOLIDAY_DAYS` in `config.h`), or 30 for Christmas and Halloween (`HOLIDAY_DAYS_LONG`), and on the day, with a countdown note (*Halloween in 5 days*, then *Happy Halloween!*). A holiday's look never starts before the day after the previous holiday, however long its lead-up: Christmas starts the day after Thanksgiving and New Year's on December 26th. Easter and Thanksgiving are worked out for each year.

| Holiday | Hat | Background | Beside him |
| --- | --- | --- | --- |
| New Year's | striped party hat, party horn | confetti | bottle popping its cork |
| Valentine's | (blushing, heart eyes now and then) | hearts rising | a beating heart |
| St. Patrick's | green leprechaun hat | clovers drifting | pot of gold |
| Easter | bunny ears, one twitching | flowers | decorated eggs |
| 4th of July | none | fireworks | waving flag |
| Halloween | witch's hat | bats | jack-o'-lantern |
| Thanksgiving | pilgrim hat | falling leaves | steaming pie |
| Christmas | Santa hat | string of lights | decorated tree |

The big hats replace the beanie on chilly days (the scarf stays). Tap **Day N** on the Pet tab to cycle a holiday demo; the idle screen follows it too.

Every 20–45 seconds a calm Volt (idle or happy) also hums a tune or bounces a spark between his antennae for a few seconds.

**Charge** plays a short scene: Volt plugs in, his eyes turn to flickering lightning bolts, a gauge on his chest fills bar by bar while the Battery bar climbs to its new level, his antennae crackle, and he finishes with a happy bounce. When he's already full, the scene still plays and ends on *Volt is fully charged*.

To see the outfits without waiting for the weather, tap Volt's name on the Pet tab. It cycles through chilly, a cold night, a foggy morning, a rainy day and a hot day, then back to the real weather; the idle screen follows too. If the PC hasn't answered for 10 minutes, Volt just idles, and sleeps at night.

#### Games

`pc/games.py` checks every 15 seconds:
- **Steam games:** Steam marks the running game in the registry (`HKCU\Software\Valve\Steam\Apps\<id>\Running`), with its name beside it, so any Steam game counts with nothing to set up. Steam tools that aren't games (SteamVR, Wallpaper Engine, OVR Advanced Settings and a few more) are skipped.
- **Other games, by process name:** list them under `"pet"` → `"games"` → `"processes"` in `desk_config.json`, as below.

Under `"pet"` in `desk_config.json`, `"games"` can add process names, skip more Steam apps by id, or turn Steam detection off; `"games": false` turns game-watching off:

```json
"games": {"processes": {"SomeGame.exe": "Some Game"}, "ignore_steam_apps": [123456], "steam": true}
```

`python desk_listener.py --check` prints the game it sees right now.

`"pet"` in `desk_config.json` is optional: `false` turns Volt off, and `{"name": "Volt", "night": [22, 7]}` renames it or moves its night hours (start and end hour, local time). Keep the night hours in step with `NIGHT_START` / `NIGHT_END` in `config.h`.

**Growth.** Looking after Volt earns XP (Charge +1, Pet +1, Play +2 plus 1 per 3 sparks or glitches), at most 12 a day, so growing up takes days of care. XP never goes down. He grows through four stages, each baked as its own body: **Hatchling** (popping out of his egg: a round baby head with big shiny eyes between the bottom of the shell and the top, which he wears like a cap), **Young** at 15 XP (shorter, with a small body, short wings and tail), **Grown** at 60 (the original design), and **Champion** at 250 (bigger wings, horns, a head fin, amber tail spikes, and sparks crackling off the antennae). The head is the same size at every stage, so whatever he wears fits all of them; a hat replaces the Hatchling's shell cap, and the bottom of the shell hides any gear. Reaching a stage plays a short growing-up flash on the Pet tab.

**Quips.** Volt can add a short one-line comment of his own under his status, reacting to how things are going: battery low, a long stretch at the desk, a game you just finished, and so on. Quips are off by default. They need the same local model as "Hey Volt" (Ollama, or the shared server described above) and are generated in the background, so the display never waits for them. To turn them on, add a `"quips"` object under `"pet"` in `desk_config.json`, for example `"quips": {"enabled": true, "min_interval_s": 600}`; `min_interval_s` is the shortest gap between two quips. The model is never called while a game is running, at night, or while the GPU is busy with another model, and whenever the model is unavailable the fixed status notes ("Battery low: tap Charge" and the rest) come back. A quip that must mention something (a low battery needs the word "Charge") is discarded if the model doesn't follow the rule, and the fixed note stays. The Claude usage warning always keeps its fixed note, so you can see the percentage.

**Care streak.** Each day you look after Volt (Charge, Pet or Play) counts toward a streak, but only care that actually does something counts: a Charge when he's already full, or a Play when he's too low on battery to play, doesn't count. The Pet tab shows the streak as "5-day streak" once it's 2 or more days. Every 7th day in a row, Volt says "7 days in a row! Volt loves it" (14, 21, and so on). Miss a day and the streak starts over; his best streak is kept in `pc/pet_state.json`.

**Closet.** Items unlock with XP. Head: Flower (5), Sprout (25), Headphones (30), Propeller cap (65), Halo (140), Crown (200), Viking helm (225). Neck: Bow tie (10), Necktie (38), Bandana (45), Flower lei (95), Medal (120), Bell collar (160), Gem pendant (275). Paint: Cobalt (15), Mint (20), Rose (55), Sunset (80), Ruby (105), Moss (180), Gold (250), Night (300), and Prism (350), whose color keeps drifting round the rainbow. Gear goes on the body, so a holiday hat never hides it: Tool belt (35), Chainmail (70), Wing guards (110), Knight armor (150), Hero cape (190), Gold armor (260). The last few come after Champion. **Style** on the Pet tab opens the closet: one row each for head, neck, paint and gear, with ◀ ▶ arrows. Unlocked items go on and are saved on the PC; locked ones are only tried on, with a note of when they unlock, and come off at **Done**. Tap the stage name at the top right to preview each growth stage. On his head a holiday hat wins, then what you've put on him, then the weather's beanie; a neck item replaces the chilly-day scarf.

**Style sheet.** [`firmware/tools/volt_sheet/volt-styles.png`](firmware/tools/volt_sheet/volt-styles.png) (and `.pdf`) shows every stage, paint, item, holiday look, weather outfit and mood, drawn by the firmware's own code. To rebuild it after changing the art: `python -m pip install ziglang pillow`, then `python firmware/tools/volt_sheet/volt_sheet.py`. It compiles Volt's drawing code for the PC (only that part of `main.cpp`) and renders each look.

Volt's body is ASCII pixel art in `firmware/include/volt_sprite.h`, generated by `node firmware/tools/bake_volt.js` from simple shapes: 24 poses (breathing, wing flaps, tail sway) for each of the 4 growth stages. `--show` prints each stage's resting pose. Eyes, mouth and effects are drawn on top at runtime.

### Tests

Each test file runs on its own with plain Python, no test framework needed. To run them all:

```powershell
cd pc
Get-ChildItem test_*.py | ForEach-Object { python $_.Name }
```

## Licence

MIT; see [LICENSE](LICENSE). Weather is from [Open-Meteo](https://open-meteo.com/), radar from [RainViewer](https://www.rainviewer.com/) and maps from [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors, each under its own terms.
