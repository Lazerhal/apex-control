# Morpheus, the Windows-side agent

Morpheus runs on the Windows side of the build node as its own Windows service. APEX itself runs in
WSL and can't see the CPU's temperature, the fans, the motherboard, the UPS or Windows' power
settings; Morpheus can.

What it does:

- **Readings, every minute:** CPU, motherboard, fan, drive and GPU hot spot readings from
  LibreHardwareMonitor, Windows' memory use straight from Windows (`memory.py`, the same "In use"
  share Task Manager shows), every power plan's sleep and hibernate timers on wall power
  (`sleep_timers.py`, the never-sleep guard: only read, never changed), plus the UPS's battery
  state, sent to `POST /api/machine/readings`.
  They show on the Machine page and feed the alert rules (`src/machine/alerts.py`). Memory never
  comes from LibreHardwareMonitor: its RAM readings stay off (step 3).
- **The Fan Control curves, only read** (`fan_control.py`): when APEX asks (`GET /fans`), it reads
  the config files listed under `fan_control.configs` and answers with their curves and which fan
  follows which. It also sends whether Fan Control runs (`fan_control.running`). It never writes to
  any of these files. What APEX does with them: README, Fan curves.
- **The speeds of the fans and pumps only Fan Control sees** (`fan_speeds.py`), such as Corsair's iCUE
  ones: once `fan_control.configs` lists a config and while Fan Control runs, the agent asks it for its
  live readings through its local pipe, with the one call that only reads, and sends each speed with the
  other readings. Each fan is called what its card in Fan Control is called the first time it is seen
  ("Back fan" is `fan.back_fan.rpm`) and keeps that name when you rename it, so its history stays
  whole. The names are in `fans.json` beside the agent's logs: to give a fan a new name, stop the
  service, change its name there and start it again (its history goes on under the new name only from
  then). `fan_control.speeds` is 1 while it works. Fan Control doesn't document this pipe, so an update
  may change it; everything else then goes on, and Austin says once that these speeds are missing.
- **Gaming hold:** while a program from its `games` list runs, it holds the GPU (`gaming`, 3
  minutes, renewed every 30 seconds), so the GPU broker keeps local model work off the GPU.
- **A fixed list of actions** (`actions.py`), each only with values its settings file lists:
  switch the power plan, set the display timeout, switch the Fan Control config, load an OpenRGB
  profile, report the UPS's state, shut Windows down for APEX's UPS-safe shutdown
  (`ups_shutdown`, below), and, only once turned on in its settings, shut the PC down or restart
  it on Hunter's confirmed request. Anything else is refused and written to `actions.log`.

Who may ask it: only APEX Core, with the key (`X-Morpheus-Key`), from an allowed address
(localhost by default). In APEX every action is an approval request first
(`src/machine/morpheus.py`): `machine.control` is L2 (Hunter approves it), and scheduled mode
changes, later in Stage 3, are `machine.scheduled_mode` (L4). The UPS's own shutdown is
`machine.ups_shutdown` (below), and only on battery. Shutdown and restart on request are
`machine.shutdown` and `machine.reboot` (L3: Hunter approves, then confirms with a code), and are
never promoted to a more automatic level; after a failure drops one to L1, only Hunter's
`/promote` brings it back, to L3.

One key does both directions: the agent sends it to APEX as `X-Bot-Auth`, and APEX sends it to the
agent as `X-Morpheus-Key`. In APEX it is `APEX_MORPHEUS_KEY` and opens only the readings and the
agent's own GPU hold.

## Setup (Hunter's steps)

All of these are on the Windows PC or in WSL, after the PR is merged and deployed with
"deploy APX". Windows steps are in **PowerShell run as Administrator**.

1. **The key.** In WSL, make a key and put it in Bitwarden first:

   ```bash
   python3 -c "import secrets; print(secrets.token_urlsafe(48))"
   ```

   Add it to APEX's `.env` as `APEX_MORPHEUS_KEY=...`, then restart the API:

   ```bash
   sudo systemctl restart apex-api
   ```

2. **Python and pywin32 on Windows** (skip what is already there):

   ```powershell
   winget install -e --id Python.Python.3.12 --scope machine
   py -3.12 -m pip install pywin32==311
   py -3.12 -m win32.scripts.pywin32_postinstall -install
   ```

3. **LibreHardwareMonitor.** First, **make sure SignalRGB isn't running, and never run it
   alongside LibreHardwareMonitor.** The two together froze the PC twice, and SignalRGB is being
   retired (master plan, Stage 3). Quit it from its tray icon (or end it in Task Manager), then
   take it out of the startup apps (Settings > Apps > Startup) or uninstall it, so it doesn't
   come back at the next sign-in. RGB goes through OpenRGB once its device test passes (below),
   and is optional until then.

   Then download the latest release from
   github.com/LibreHardwareMonitor/LibreHardwareMonitor/releases, unzip it to
   `C:\Program Files\LibreHardwareMonitor`, and run `LibreHardwareMonitor.exe` as Administrator.
   In its Options menu tick **Run On Windows Startup** and **Start Minimized**, then **Remote Web
   Server > Run** (port 8085). If Windows Firewall asks about it, allow nothing: Morpheus reads it
   on this PC only.

   **Keep its RAM readings off.** Untick RAM in its list of hardware, so it never reads the
   memory modules. Then quit it and check that `LibreHardwareMonitor.config` beside the .exe
   has `<add key="ramMenuItem" value="false" />`, and start it again. Its memory reads collided
   with SignalRGB on the memory bus and froze the PC twice (Dec 23), so this stays off for good;
   Morpheus takes the memory figure from Windows instead.

4. **The agent's files.** Copy the `windows` folder out of WSL (check the distro's name with
   `wsl -l` first):

   ```powershell
   robocopy "\\wsl.localhost\Ubuntu-24.04\home\lazerhal\repos\apex-control\windows" "C:\Program Files\APEX\Morpheus" /E /XD __pycache__
   New-Item -ItemType Directory -Force C:\ProgramData\APEX\Morpheus\logs
   icacls C:\ProgramData\APEX\Morpheus /inheritance:r /grant:r "SYSTEM:(OI)(CI)F" "Administrators:(OI)(CI)F"
   Copy-Item "C:\Program Files\APEX\Morpheus\morpheus_agent\morpheus.example.json" C:\ProgramData\APEX\Morpheus\morpheus.json
   notepad C:\ProgramData\APEX\Morpheus\key.txt
   ```

   Paste the key from Bitwarden into Notepad, save, close. (Typing it in Notepad keeps it out of
   PowerShell's history.)

5. **The settings.** `notepad C:\ProgramData\APEX\Morpheus\morpheus.json`:
   - `power_plans`: the GUIDs from `powercfg /list` (the three in the example are Windows'
     defaults).
   - `fan_control.configs`: a name for each Fan Control config you want APEX to switch to, and
     the full path of its .json file (Fan Control saves them in its Configurations folder).
     Fan Control must already be running at your desktop (its "Start with Windows" option): the
     agent only hands it the config, and refuses to start a copy of its own (see "Fans and
     lights" below).
   - `openrgb.profiles`: leave empty until the OpenRGB device test passes. Then name the profiles
     saved in OpenRGB, and turn on OpenRGB's SDK server (Settings > SDK Server, and start
     OpenRGB with `--server` at sign-in).
   - `ignore_fans`: names of fans to leave out, as LibreHardwareMonitor or Fan Control shows them.
     A plug on the motherboard with nothing on it needs no entry: the Machine page leaves it out
     by itself.
   - `games`: the .exe names of your games, e.g. `"eldenring.exe"`.
   - `allow_shutdown` and `allow_reboot`: `false` in the example, so `/shutdown` and `/reboot`
     are refused. Set either to `true` to let APEX shut the PC down or restart it (see
     "Shutdown and restart" below), then restart the service.

6. **Check, then send one round:**

   ```powershell
   cd "C:\Program Files\APEX\Morpheus"
   py -3.12 -m morpheus_agent check --send
   ```

   It lists the readings it found and ends with "APEX stored N readings". It sends nothing
   without `--send`.

7. **Install and start the service:**

   ```powershell
   cd "C:\Program Files\APEX\Morpheus"
   py -3.12 morpheus_service.py --startup auto install
   py -3.12 morpheus_service.py start
   ```

   Its logs: `C:\ProgramData\APEX\Morpheus\logs\agent.log` and `actions.log` (beside them,
   `done.json` remembers the last hour's approvals, so none runs twice; if `agent.log` says it
   can't be read, delete it and restart the service, since it is read only at start). If the
   service can't start, Event Viewer (Windows Logs > Application, source ApexMorpheus) says why.

8. **Can APEX reach it?** In WSL:

   ```bash
   curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8766/health
   ```

   **401** is right: it answered, and refused a call without the key. **000** means WSL can't
   reach Windows' localhost, which is what WSL's default NAT networking does.

   **The build node runs WSL with mirrored networking** (since Dec 23), so APEX reaches the agent
   on `http://127.0.0.1:8766`, the agent keeps its defaults (`listen_host` 127.0.0.1, callers
   from localhost only), APEX's `.env` needs no `MORPHEUS_URL`, and no firewall rule is needed.
   It is set in `%UserProfile%\.wslconfig` (Windows 11 22H2 or later):

   ```ini
   [wsl2]
   networkingMode=mirrored
   ```

   A change to it takes effect after `wsl --shutdown`, which stops every APEX service; they
   start again with WSL. Check it in WSL with `wslinfo --networking-mode` (it prints
   `mirrored`). If the curl above gives 000 on mirrored networking, check that file first.

   - **Only if WSL ever goes back to NAT:** in WSL, `ip route show default dev eth0` gives the Windows host's address (the
     `via` one, e.g. 172.24.16.1) and `ip -4 addr show eth0` gives WSL's own network (e.g.
     172.24.18.5/20, so 172.24.16.0/20). In `morpheus.json` set `"listen_host"` to the Windows
     host's address and add WSL's network to `"allowed_clients"` (the agent refuses any other
     caller). In APEX's `.env` set `MORPHEUS_URL=http://<that address>:8766`; APEX takes only
     loopback or WSL's current gateway, so the key never goes elsewhere. `"apex_url"` stays
     `http://127.0.0.1:8001` (Windows reaches WSL on localhost either way, and the agent takes
     no other address for APEX). Let the port through Windows' firewall for WSL's network only
     (the one from `ip -4 addr show eth0`, here 172.24.16.0/20), in an admin PowerShell:

     ```powershell
     New-NetFirewallRule -DisplayName "APEX Morpheus (WSL)" -Direction Inbound -Protocol TCP -LocalPort 8766 -RemoteAddress 172.24.16.0/20 -Action Allow
     ```

     Restart the service and `sudo systemctl restart apex-api`, then run the curl above with
     the new address. NAT's addresses can change when Windows restarts; if APEX stops reaching
     the agent after a restart, redo these settings and the firewall rule (or switch back to
     mirrored).

9. **Try one action** from WSL:

   ```bash
   cd ~/repos/apex-control && .venv/bin/python -m src.machine.morpheus status
   .venv/bin/python -m src.machine.morpheus ask power_plan balanced
   ```

   Austin tells you about the request; `/approve A-n`, and within a minute the plan switches
   (check with `powercfg /getactivescheme`).

## Updating it

After a deploy that changes this folder, copy the `windows` folder again (step 4's `robocopy`
line) and restart the service in an admin PowerShell:

```powershell
cd "C:\Program Files\APEX\Morpheus"
py -3.12 morpheus_service.py restart
```

`morpheus.json` and `key.txt` stay as they are unless the change says otherwise. Then, in WSL,
`cd ~/repos/apex-control && .venv/bin/python -m src.machine.morpheus status` gives the version
the agent now runs.

For version 1.5.0 (the speeds and the files of Fan Control 291), also run the check once in the same
PowerShell, with Fan Control open:

```powershell
py -3.12 -m morpheus_agent check
```

Its readings should have a `fan.<name>.rpm` for each of your fans and the pump. It ends with each Fan Control config it was given: its fans, the curve of each, whether APEX sees
the fan's speed, and the points of every curve. A config that can't be read says why.

## Removing it

```powershell
cd "C:\Program Files\APEX\Morpheus"
py -3.12 morpheus_service.py stop
py -3.12 morpheus_service.py remove
cd C:\
Remove-Item -Recurse -Force "C:\Program Files\APEX\Morpheus"
Remove-Item -Recurse -Force C:\ProgramData\APEX\Morpheus
# Only if you added it for NAT in step 8
Remove-NetFirewallRule -DisplayName "APEX Morpheus (WSL)"
```

Then take `APEX_MORPHEUS_KEY` out of APEX's `.env` and restart the API: APEX stops taking
readings from the agent and never calls it. The Machine page shows the Windows source as not
connected. LibreHardwareMonitor, Fan Control and OpenRGB stay as they were.

## Machine modes

APEX's four modes (`src/machine/modes.py`) use only the actions above: Normal and Quiet Build
switch to the `balanced` plan, Covert to `power_saver` and High Performance to
`high_performance`, each with its own display timeout. So `power_plans` in `morpheus.json` needs
those three names (as in the example). A mode is asked for with `/mode` in Austin or on the
Machine page, waits for Hunter's OK, and then runs its steps in order. The agent needs nothing
new for them.

## Fans and lights

Each mode also names a Fan Control config and an OpenRGB profile after itself: `normal`,
`quiet_build`, `covert_sleep` and `high_performance`. A mode runs its fan step once
`fan_control.configs` lists its name, and its light step once `openrgb.profiles` does; until then
it runs without them, and its approval request says what it left out. So set them up one at a
time, in any order.

1. **Fan Control:** make the four configs in Fan Control (File > Save as, or the configs menu),
   e.g. `normal.json`, `quiet_build.json`, `covert_sleep.json`, `high_performance.json` in its
   Configurations folder. List them in `morpheus.json`:

   ```json
   "fan_control": {
     "exe": "C:\\Program Files (x86)\\FanControl\\FanControl.exe",
     "configs": {
       "normal": "C:\\Program Files (x86)\\FanControl\\Configurations\\normal.json",
       "quiet_build": "C:\\Program Files (x86)\\FanControl\\Configurations\\quiet_build.json",
       "covert_sleep": "C:\\Program Files (x86)\\FanControl\\Configurations\\covert_sleep.json",
       "high_performance": "C:\\Program Files (x86)\\FanControl\\Configurations\\high_performance.json"
     }
   }
   ```

   The agent switches with `FanControl.exe -c <file>`, which hands the config to the Fan Control
   running at your desktop. If Fan Control isn't running, the switch fails and says so. If the
   launch keeps running instead of handing over (a copy in the service's own session, where
   nobody would see it), the agent stops that copy and the switch fails: two copies must never
   drive the fans. Try one switch first and check that Fan Control's window shows the new config.

2. **OpenRGB:** run the device test below first. If it passes, save the four profiles in OpenRGB
   under those names (for Covert, everything off), list them under `openrgb.profiles`,
   and keep the SDK server on.

3. Restart the service (`py -3.12 morpheus_service.py restart`). The Machine page's Mode cards
   show what each mode now runs, and **Fans and lights** lists every config and profile, each
   switchable on its own (an L2 request, like a mode).

## The OpenRGB device test

Hunter approved moving from SignalRGB and iCUE to OpenRGB on Dec 18, once OpenRGB drives every
device, the Corsair iCUE Link ones included. Since Dec 23 SignalRGB is retired whatever the test
shows (it froze the PC twice running alongside LibreHardwareMonitor); if OpenRGB can't cover the
devices, RGB control is optional. The test is his to run, at the PC, with LibreHardwareMonitor's
RAM readings off (step 3):

1. Install OpenRGB (openrgb.org, the latest Windows release), run it once as Administrator so it
   can reach the motherboard and RAM, and let it scan. Turn on **Settings > SDK Server > Start
   Server** (port 6742).
2. Quit iCUE from its tray icon: it holds the devices too. SignalRGB should already be gone;
   if it still runs, quit it.
3. In a normal PowerShell:

   ```powershell
   cd "C:\Program Files\APEX\Morpheus"
   py -3.12 -m morpheus_agent.device_test
   ```

   It lists what OpenRGB found, lights each device (each zone, one at a time) and asks whether
   it lit up, asks for any device it missed, and asks whether Fan Control can drive the iCUE Link
   fans and pump with iCUE closed (that needs Fan Control's Corsair Link plugin) and whether the
   cooler's LCD is in use (OpenRGB doesn't drive the LCD). It ends with PASS or FAIL and writes
   `openrgb-device-test-<date>.json` in your user folder (`C:\Users\<you>`; `--out` picks
   another place). `--restore <profile>` loads an OpenRGB
   profile at the end; otherwise load your usual one in OpenRGB. Don't start SignalRGB again.

It talks only to OpenRGB on this PC and changes only the lights while it runs. Whether iCUE is
retired too is decided from the result, by Hunter.

## Shutdown and restart

`/shutdown` and `/reboot` in Austin, or Shut down and Restart on the Machine page, file a
`machine.shutdown` or `machine.reboot` request (L3). Nothing happens until Hunter approves it and
confirms the code within 60 seconds. APEX then asks the agent at the next round of its
once-a-minute job (later if an older request is still waiting ahead of it), and not at all if
more than 5 minutes have passed since the confirm. The agent runs Windows' own
`C:\Windows\System32\shutdown.exe /s` (or `/r`) with `shutdown_delay_seconds` of notice (60 by
default, 60 to 600, so Austin's message reaches Hunter well before it ends), answers, and Austin says when the PC goes down. During the notice,
`shutdown /a` at the PC cancels it. When the notice ends, Windows closes every program, unsaved
work included; APEX, WSL and Austin go down with it.

Both are off until `allow_shutdown` or `allow_reboot` is `true` in `morpheus.json` (then restart
the service): until then APEX refuses the request before filing it. The agent also refuses either
one that doesn't name an APEX approval (`A-n`), and never runs the same approval twice, so a PC
that comes back up is not shut down again for the same request. The agent can't check that APEX
confirmed that approval: like every action, it trusts whoever holds the key from an allowed
address, which is APEX Core alone. APEX sends a shutdown or restart only after Hunter's confirm,
and never more than 5 minutes after it.

## The UPS-safe shutdown (`ups_shutdown`)

The last step of APEX's safe shutdown after a power loss (`src/machine/power.py`, README: UPS and
the safe shutdown). APEX asks for it only with an approved `machine.ups_shutdown` request, once
it has paused, saved the documents and stopped its containers. The agent then checks the UPS
itself: only while Windows sees the PC on the UPS's battery does it run
`shutdown /s /t <ups_shutdown_seconds>` (60 by default, 10 to 600 in `morpheus.json`). On mains,
or with `"ups": false`, it refuses: neither a wrong reading in APEX nor the key alone can shut
the PC down. It takes no value, and the same approval never runs twice (`done.json`). If a
shutdown or restart Hunter asked for (`/shutdown`, `/reboot`) is still in its notice, the UPS's
shutdown cancels it (`shutdown /a`) and takes its place, so a restart never brings the PC back up
during the outage.

With `UPS_SOURCE=morpheus` in APEX's `.env`, APEX reads the UPS from this agent's readings, so
the UPS needs nothing more than its USB cable to Windows: no apcupsd or NUT.

After updating APEX with this change, copy the `windows` folder again (step 4's `robocopy`) and
restart the service (`py -3.12 morpheus_service.py restart`); `morpheus.json` needs no change.

## Not here yet (later Stage 3 items)

The machine modes' schedule, the cooler's LCD (not on the allowlist: adding it needs Hunter's
OK), and "in use" (a Windows service can't see the signed-in user's keyboard and mouse, so only
gaming holds the GPU for now).
