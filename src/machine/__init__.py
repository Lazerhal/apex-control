"""Performance monitoring for the Machine page: GPU, VRAM, temperatures, CPU, RAM, disks and fans,
with history and alerts (master plan Stage 3).

- sensors.py: how a reading is named, and its unit
- collect.py: what APEX reads itself in WSL (nvidia-smi, /proc, the disks)
- windows.py: what the Windows side (Morpheus, with LibreHardwareMonitor) sends in
- store.py: saving readings, the hourly history and how long each is kept
- alerts.py: the alert rules, and telling Hunter through Austin
- jobs.py: the two scheduled jobs that tie them together
"""
