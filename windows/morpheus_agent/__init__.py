"""Morpheus, the Windows-side agent of APEX (master plan, Stage 3: Machine and power).

It runs as its own Windows service and does five things:

- Every minute it reads LibreHardwareMonitor (CPU, motherboard, fan, drive and GPU hot spot
  readings), Windows' own memory use, every power plan's sleep and hibernate timers (the
  never-sleep guard) and the UPS's battery state, and sends them to APEX
  (POST /api/machine/readings).
- While a game from its list runs, it holds the GPU for Hunter (PUT /api/gpu/holds/morpheus),
  so the GPU broker keeps local model work off the GPU.
- It takes a small, fixed list of actions from APEX Core (ALLOWED in actions.py): switch the
  Windows power plan, set the display timeout, switch the Fan Control config, load an OpenRGB
  profile, report the UPS's state, as the last step of APEX's UPS-safe shutdown, shut Windows
  down while it sees the PC on the UPS's battery itself, and, once turned on in its settings,
  shut the PC down or restart it on Hunter's confirmed request. Anything else is refused and
  logged. Only a caller with the key, from an allowed address (localhost by default), is heard.
- It reads the Fan Control configs its settings list and tells APEX their curves (GET /fans). It
  never writes one.
- It reads the speeds of the fans and pumps only Fan Control sees (iCUE ones) from Fan Control's own
  live readings, and sends them with the rest.

It uses only the Python standard library, plus pywin32 for the Windows service itself, so the
same code is tested in APEX's CI on Linux. Setup and removal: README.md in this folder.
"""

VERSION = "1.5.0"
