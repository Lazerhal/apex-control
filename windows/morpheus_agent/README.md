# Morpheus, the Windows-side agent

Morpheus runs on the Windows side of the build node as its own Windows service. APEX itself runs in
WSL and can't see the CPU's temperature, the fans, the motherboard, the UPS or Windows' power
settings; Morpheus can.

What it does:

- **Readings, every minute:** CPU, motherboard, fan, drive and GPU hot spot readings from
  LibreHardwareMonitor, plus the UPS's battery state, sent to `POST /api/machine/readings`. They
  show on the Machine page and feed the alert rules (`src/machine/alerts.py`).
- **Gaming hold:** while a program from its `games` list runs, it holds the GPU (`gaming`, 3
  minutes, renewed every 30 seconds), so the GPU broker keeps local model work off the GPU.
- **A fixed list of actions** (`actions.py`), each only with values its settings file lists:
  switch the power plan, set the display timeout, switch the Fan Control config, load an OpenRGB
  profile, report the UPS's state, and shut Windows down for APEX's UPS-safe shutdown
  (`ups_shutdown`, below). Anything else is refused and written to `actions.log`.

Who may ask it: only APEX Core, with the key (`X-Morpheus-Key`), from an allowed address
(localhost by default). In APEX every action is an approval request first
(`src/machine/morpheus.py`): `machine.control` is L2 (Hunter approves it), and scheduled mode
changes, later in Stage 3, are `machine.scheduled_mode` (L4). The one shutdown here is the UPS's
(`machine.ups_shutdown`, below), and only on battery. Shutdown and reboot on request come later
with `/shutdown` and `/reboot` (L3).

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

3. **LibreHardwareMonitor.** Download the latest release from
   github.com/LibreHardwareMonitor/LibreHardwareMonitor/releases, unzip it to
   `C:\Program Files\LibreHardwareMonitor`, and run `LibreHardwareMonitor.exe` as Administrator.
   In its Options menu tick **Run On Windows Startup** and **Start Minimized**, then **Remote Web
   Server > Run** (port 8085). If Windows Firewall asks about it, allow nothing: Morpheus reads it
   on this PC only.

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
     Fan Control must already be running (its "Start with Windows" option).
   - `openrgb.profiles`: leave empty until the OpenRGB device test passes. Then name the profiles
     saved in OpenRGB, and turn on OpenRGB's SDK server (Settings > SDK Server, and start
     OpenRGB with `--server` at sign-in).
   - `games`: the .exe names of your games, e.g. `"eldenring.exe"`.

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
   reach Windows' localhost (WSL's default NAT networking). Then pick one:

   - **Mirrored networking (simplest, Windows 11 22H2 or later):** add `networkingMode=mirrored`
     under `[wsl2]` in `%UserProfile%\.wslconfig`, then `wsl --shutdown` (this restarts every
     APEX service). Nothing else changes.
   - **Stay on NAT:** in WSL, `ip route show default dev eth0` gives the Windows host's address (the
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
     the agent after a restart, redo these settings and the firewall rule (or switch to mirrored).

9. **Try one action** from WSL:

   ```bash
   cd ~/repos/apex-control && .venv/bin/python -m src.machine.morpheus status
   .venv/bin/python -m src.machine.morpheus ask power_plan balanced
   ```

   Austin tells you about the request; `/approve A-n`, and within a minute the plan switches
   (check with `powercfg /getactivescheme`).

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
switch to the `balanced` plan, Covert Sleep to `power_saver` and High Performance to
`high_performance`, each with its own display timeout. So `power_plans` in `morpheus.json` needs
those three names (as in the example). A mode is asked for with `/mode` in Austin or on the
Machine page, waits for Hunter's OK, and then runs its steps in order. The agent needs nothing
new for them. Fan Control configs and OpenRGB profiles join a mode once they are listed here and
named in `modes.py`.

## The UPS-safe shutdown (`ups_shutdown`)

The last step of APEX's safe shutdown after a power loss (`src/machine/power.py`, README: UPS and
the safe shutdown). APEX asks for it only with an approved `machine.ups_shutdown` request, once
it has paused, saved the documents and stopped its containers. The agent then checks the UPS
itself: only while Windows sees the PC on the UPS's battery does it run
`shutdown /s /t <ups_shutdown_seconds>` (60 by default, 10 to 600 in `morpheus.json`). On mains,
or with `"ups": false`, it refuses: neither a wrong reading in APEX nor the key alone can shut
the PC down. It takes no value, and the same approval never runs twice (`done.json`).

With `UPS_SOURCE=morpheus` in APEX's `.env`, APEX reads the UPS from this agent's readings, so
the UPS needs nothing more than its USB cable to Windows: no apcupsd or NUT.

After updating APEX with this change, copy the `windows` folder again (step 4's `robocopy`) and
restart the service (`py -3.12 morpheus_service.py restart`); `morpheus.json` needs no change.

## Not here yet (later Stage 3 items)

The machine modes' schedule, fans and lights in the modes, `/shutdown` and `/reboot`, the OpenRGB
device test, and "in use" (a Windows service can't see the signed-in user's keyboard and mouse,
so only gaming holds the GPU for now).
