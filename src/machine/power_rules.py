"""Fixed lists for the UPS watch and the safe-shutdown flow (src/machine/power.py), kept apart so
the database models can use them without loading the flow.

The database enforces them with CHECK constraints: a new name needs a migration too.
"""

# Where a UPS reading comes from (UPS_SOURCE), and "drill" for a simulated power loss
UPS_SOURCES = ("morpheus", "nut", "apcupsd")
EVENT_SOURCES = (*UPS_SOURCES, "drill", "apex")

# What the power event log records, in the order they usually happen
EVENT_KINDS = (
    "signal_found",        # APEX reads the UPS (again)
    "signal_lost",         # no reading from the UPS for a while
    "on_battery",          # mains power lost: the PC runs on the UPS's battery
    "battery_low",         # the battery is at UPS_CRITICAL_* or the UPS says it is low
    "on_mains",            # mains power back
    "shutdown_scheduled",  # the cancel window started: APEX shuts down at its end
    "shutdown_cancelled",  # Hunter cancelled, power came back, or the request was turned down
    "shutdown_filed",      # the machine.ups_shutdown approval request was filed
    "shutdown_started",    # the safe-shutdown flow began
    "step_ok",             # one step of the flow went well
    "step_failed",         # one step of the flow did not
    "shutdown_done",       # Windows was asked to shut down
    "shutdown_failed",     # the flow ended without Windows shutting down
    "containers_started",  # after the flow: the containers it stopped are started again
)

# Where the flow stands (power_state.stage). None: no outage, or one with only a countdown
STAGES = ("filed", "running", "done", "failed", "cancelled")

# The flow's steps, in order (UPS-safe shutdown in the master plan)
STEPS = ("pause", "save", "stop", "shutdown")
STEP_NAMES = {
    "pause": "Pause APEX and the GPU queue",
    "save": "Save each project's markdown documents",
    "stop": "Stop the APEX containers",
    "shutdown": "Ask Windows to shut down",
}
