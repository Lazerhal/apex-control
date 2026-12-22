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
        self._problems: dict[str, str | None] = {}
        self._last_game: str | None = None
        self._calls_running = 0
        self._calls_lock = threading.Lock()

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

    def _say(self, part: str, problems: list[str]) -> None:
        """A problem goes in the log once, not every round; its end is logged too. The readings
        and the gaming hold each keep their own."""
        problem = "; ".join(problems) or None
        last = self._problems.get(part)
        if problem and problem != last:
            logger.warning(problem)
        elif not problem and last:
            logger.info("Working again (was: %s)", last)
        self._problems[part] = problem

    def readings_round(self) -> None:
        """Sends the readings."""
        readings, problems = self.readings()
        if readings:
            try:
                self.apex.send_readings(readings)
            except ApexError as e:
                problems.append(str(e))
        self._say("readings", problems)

    def presence_round(self) -> None:
        """Renews the GPU hold if a game runs."""
        if not self.cfg.games:
            return
        problems = []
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
            if problem := self._hold(game):
                problems.append(problem)
        self._say("presence", problems)

    def _hold(self, game: str) -> str | None:
        """Renews the hold, waiting at most presence.CALL_SECONDS in all. A socket timeout bounds
        each read, not the whole answer, so the call runs in its own thread: one that stalls is
        left to end on its own while the next renewals go on. Returns the problem, if any."""
        if self._calls_running >= presence.MAX_STALLED_CALLS:
            return "earlier GPU hold calls to APEX are still hanging"
        outcome: list = []

        def call():
            try:
                self.apex.hold_gpu(game, presence.HOLD_MINUTES)
                outcome.append(None)
            except ApexError as e:
                outcome.append(str(e))
            except Exception as e:  # never lost in a thread
                outcome.append(f"the GPU hold call went wrong ({type(e).__name__})")
            finally:
                with self._calls_lock:
                    self._calls_running -= 1

        with self._calls_lock:
            self._calls_running += 1
        thread = threading.Thread(target=call, name="morpheus-hold", daemon=True)
        thread.start()
        thread.join(presence.CALL_SECONDS)
        if thread.is_alive():
            return f"APEX did not answer the GPU hold within {presence.CALL_SECONDS} seconds"
        return outcome[0] if outcome else None

    def round(self) -> None:
        """Both, once (python -m morpheus_agent check, and the tests)."""
        self.readings_round()
        self.presence_round()

    def _repeat(self, work, every: float, name: str) -> None:
        while not self.stopping.is_set():
            try:
                work()
            except Exception:  # a bad round never ends the agent
                logger.exception("A %s round went wrong", name)
            self.stopping.wait(every)

    def loop(self) -> None:
        """The readings every readings_every_seconds, and the gaming hold on its own, every
        presence.EVERY_SECONDS, so a slow readings round never lets the hold run out."""
        holds = threading.Thread(target=self._repeat, name="morpheus-presence", daemon=True,
                                 args=(self.presence_round, presence.EVERY_SECONDS, "presence"))
        holds.start()
        self._repeat(self.readings_round, self.cfg.readings_every_seconds, "readings")
        holds.join(timeout=5)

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
