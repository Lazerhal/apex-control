"""The Windows service that runs the Morpheus agent (windows/morpheus_agent). Needs pywin32.

From an Administrator PowerShell, in the folder that holds this file (README in
morpheus_agent):

    py morpheus_service.py --startup auto install
    py morpheus_service.py start
    py morpheus_service.py stop
    py morpheus_service.py remove

Its settings: MORPHEUS_CONFIG, else C:\\ProgramData\\APEX\\Morpheus\\morpheus.json. If they
can't be read, the service stops and says why in the Windows event log (Application, source
ApexMorpheus).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import servicemanager  # noqa: E402  (pywin32)
import win32service  # noqa: E402
import win32serviceutil  # noqa: E402

from morpheus_agent.__main__ import config_path  # noqa: E402
from morpheus_agent.agent import Agent, setup_logging  # noqa: E402
from morpheus_agent.config import ConfigError, load  # noqa: E402


class MorpheusService(win32serviceutil.ServiceFramework):
    _svc_name_ = "ApexMorpheus"
    _svc_display_name_ = "APEX Morpheus agent"
    _svc_description_ = ("Sends this PC's sensor readings to APEX and carries out APEX's few "
                         "allowed machine actions (power plan, display timeout, Fan Control "
                         "config, OpenRGB profile, UPS state). Everything else is refused.")

    def __init__(self, args):
        super().__init__(args)
        self.agent = None
        self.stopped = False

    def SvcStop(self):
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
        self.stopped = True
        if self.agent is not None:
            self.agent.stop()

    def SvcDoRun(self):
        # pywin32's SvcRun already reports RUNNING before it calls this; said again here so the
        # service never depends on that (a repeated report is harmless)
        self.ReportServiceStatus(win32service.SERVICE_RUNNING)
        try:
            cfg = load(config_path(None))
        except ConfigError as e:
            servicemanager.LogErrorMsg(f"APEX Morpheus can't start: {e}")
            return
        setup_logging(cfg)
        self.agent = Agent(cfg)
        if self.stopped:
            return
        servicemanager.LogInfoMsg(f"APEX Morpheus started; its logs are in {cfg.log_dir}")
        self.agent.serve()


if __name__ == "__main__":
    if len(sys.argv) == 1:
        servicemanager.Initialize()
        servicemanager.PrepareToHostSingle(MorpheusService)
        servicemanager.StartServiceCtrlDispatcher()
    else:
        win32serviceutil.HandleCommandLine(MorpheusService)
