# The author's buttons

The desk assistant was built for one desk first. These are its original buttons, kept as worked examples of the harder cases: commands that need admin rights, and an app that takes a while to start and stop. They expect sibling projects next to this repo (`../vr-vram`, `../LangChat`), so they won't work as-is anywhere else.

[`vr-and-langchat.json`](vr-and-langchat.json) holds the buttons and pet settings. Merge its `"buttons"` and `"pet"` into your `desk_config.json`.

## VR on/off (admin scripts without a UAC prompt)

The VR buttons run `vr-vram`'s scripts, which stop VR services and disable virtual monitors to free VRAM, and they need admin rights. A button can't answer a UAC prompt, so the buttons start **scheduled tasks** set to run "with highest privileges" instead:

```powershell
powershell -ExecutionPolicy Bypass -File pc\examples\install-vr-tasks.ps1             # one UAC prompt, once
powershell -ExecutionPolicy Bypass -File pc\examples\install-vr-tasks.ps1 -Uninstall  # remove them
```

It registers `DeskAssistant-vr-on-meta`, `DeskAssistant-vr-on-vd` and `DeskAssistant-vr-off`, and the buttons run them with `schtasks /run /tn ...`. Each button's status is a Windows service (`OVRService` for Quest Link, `VirtualDesktop.Service.exe` for Virtual Desktop), and `settle_seconds` is 45 because the scripts return at once and the services take a while. Re-run the installer if `vr-vram` moves. The same pattern works for any command that needs admin rights.

## LangChat on/off, and Volt working while it does

[`langchat.ps1`](langchat.ps1) `-Action on` runs LangChat's `startConsole.bat`; `-Action off` first asks its supervisor for a clean shutdown (`.restart_request.json` with `{"scope": "shutdown"}`), waits up to 90 s, then closes the console and the model server it started. A model server that runs detached from the console (such as Strata's `launch --no-tui`) would keep holding the GPU, so it then also runs the `stop_command` that LangChat's `console.json` sets for the server in use (`model_server`). The button's status is LangChat's web UI answering on port 7860, and it asks for confirmation.

`"langchat_events"` under `"pet"` points the listener at LangChat's task log (`events.jsonl`), and Volt shows **working** while a task runs, with a note like *LangChat is using web_search* (see `pc/langchat_activity.py`). A task counts from *started* until *done*, *error* or *awaiting* an answer; one silent for 30 minutes is assumed dead. For any other tool, use `POST /api/busy` instead (see "Busy" in the main README).

## Games

`"games"` lists games Steam doesn't launch, by process name. Steam games are picked up without any setup.
