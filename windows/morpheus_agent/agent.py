"""The agent itself: the server for APEX Core, and a round every readings_every_seconds that sends
the readings and, while a game runs, the GPU hold. Run by the Windows service (service.py) or,
for a test, in a console (python -m morpheus_agent run).
"""
import logging
import logging.handlers
import threading
from pathlib import Path

from . import lhm, power, presence
from .actions import Runner
from .apex import Apex, ApexError
from .config import Config
from .server import make_server

MAX_READINGS = 200  # APEX takes at most this many in one request
logger = logging.getLogger("morpheus")


def setup_logging(cfg: Config) -> None:
    """agent.log for what the agent does, actions.log for every action asked for. Each file up to
    1 MB, with 5 older ones kept."""
    if not cfg.log_dir:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
        return
    folder = Path(cfg.log_dir)
    folder.mkdir(parents=True, exist_ok=True)
    form = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    for name, file in (("morpheus", "agent.log"), ("morpheus.actions", "actions.log")):
        handler = logging.handlers.RotatingFileHandler(folder / file, maxBytes=1_000_000,
                                                       backupCount=5, encoding="utf-8")
        handler.setFormatter(form)
        log = logging.getLogger(name)
        log.addHandler(handler)
        log.setLevel(logging.INFO)
    logging.getLogger("morpheus.actions").propagate = False


class Agent:
    def __init__(self, cfg: Config, apex: Apex | None = None, runner: Runner | None = None,
                 read_tree=None, read_ups=power.read, running=presence.running_programs):
        self.cfg = cfg
        self.apex = apex or Apex(cfg.apex_url, cfg.key)
        self.runner = runner or Runner(cfg)
        self.read_tree = read_tree or (lambda: lhm.fetch(cfg.lhm_url))
        self.read_ups = read_ups
        self.running = running
        self.stopping = threading.Event()
        self._last_problem: str | None = None
        self._last_game: str | None = None

    def readings(self) -> tuple[list[tuple[str, float]], list[str]]:
        """The readings to send, and what could not be read."""
        found: list[tuple[str, float]] = []
        problems = []
        try:
            found += lhm.readings(self.read_tree(), self.cfg.drive_letters, self.cfg.ignore_fans)
        except lhm.LhmError as e:
            problems.append(str(e))
        if self.cfg.ups:
            found += power.readings(self.read_ups())
        return found[:MAX_READINGS], problems

    def _say(self, problem: str) -> None:
        """A problem goes in the log once, not every minute; its end is logged too."""
        if problem != self._last_problem:
            logger.warning(problem)
        self._last_problem = problem

    def round(self) -> None:
        """One round: send the readings, then the GPU hold if a game runs."""
        readings, problems = self.readings()
        if readings:
            try:
                self.apex.send_readings(readings)
            except ApexError as e:
                problems.append(str(e))
        game = None
        if self.cfg.games:
            running = self.running()
            if running is None:
                # tasklist failed: a game that ran last round may still run, so keep its hold
                # going until tasklist answers again
                problems.append("tasklist did not answer: the GPU hold stays as it was")
                game = self._last_game
            else:
                game = presence.game_running(self.cfg.games, running)
            self._last_game = game
        if game:
            try:
                self.apex.hold_gpu(game, presence.HOLD_MINUTES)
            except ApexError as e:
                problems.append(str(e))
        if problems:
            self._say("; ".join(problems))
        elif self._last_problem:
            logger.info("Working again (was: %s)", self._last_problem)
            self._last_problem = None

    def loop(self) -> None:
        while not self.stopping.is_set():
            try:
                self.round()
            except Exception:  # a bad round never ends the agent
                logger.exception("A round went wrong")
            self.stopping.wait(self.cfg.readings_every_seconds)

    def serve(self) -> None:
        """Runs until stop(): the server in its own thread, the rounds in this one."""
        server = make_server(self.cfg, self.runner)
        thread = threading.Thread(target=server.serve_forever, name="morpheus-server", daemon=True)
        thread.start()
        logger.info("Morpheus is listening on %s:%s and sending to %s", self.cfg.listen_host,
                    self.cfg.listen_port, self.cfg.apex_url)
        try:
            self.loop()
        finally:
            server.shutdown()
            server.server_close()
            logger.info("Morpheus stopped")

    def stop(self) -> None:
        self.stopping.set()
