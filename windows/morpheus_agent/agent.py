"""The agent itself: the server for APEX Core, and a round every readings_every_seconds that sends
the readings and, while a game runs, the GPU hold. Run by the Windows service (service.py) or,
for a test, in a console (python -m morpheus_agent run).
"""
import logging
import logging.handlers
import ntpath
import threading
import time
from pathlib import Path

from . import fan_control, fan_speeds, lhm, memory, power, presence, sleep_timers
from .actions import Runner
from .apex import Apex, ApexError
from .config import Config
from .server import make_server

# 1 while Fan Control runs, else 0. Sent only once fan_control.configs lists a config
FAN_CONTROL_SENSOR = "fan_control.running"
# 1 when Fan Control gave the speed of any fan only it sees this round, else 0. Not sent while
# it is closed or has no such fan
SPEEDS_SENSOR = "fan_control.speeds"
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
                 read_tree=None, read_ups=power.read, running=presence.running_programs,
                 read_memory=memory.read, read_sleep=sleep_timers.read, read_speeds=fan_speeds.read):
        self.cfg = cfg
        self.apex = apex or Apex(cfg.apex_url, cfg.key)
        self.runner = runner or Runner(cfg)
        self.read_tree = read_tree or (lambda: lhm.fetch(cfg.lhm_url))
        self.read_ups = read_ups
        self.read_memory = read_memory
        self.read_sleep = read_sleep
        self.read_speeds = read_speeds
        self.running = running
        self.stopping = threading.Event()
        self._problems: dict[str, str | None] = {}
        self._last_game: str | None = None
        self._fan_ids: dict[str, str] = {}  # lhm.fan_ids of the last round
        self._fan_names = fan_speeds.Names(Path(cfg.log_dir) / fan_speeds.NAMES_FILE if cfg.log_dir else None)
        self._cpu_sensor: str | None = None  # and its lhm.cpu_temp_id

    def readings(self) -> tuple[list[tuple[str, float]], list[str]]:
        """The readings to send, and what could not be read. Each source on its own: one that
        fails doesn't keep the others' readings back."""
        found: list[tuple[str, float]] = []
        problems = []
        board_read = False
        try:
            tree = self.read_tree()
            found += lhm.readings(tree, self.cfg.drive_letters, self.cfg.ignore_fans)
            self._fan_ids = lhm.fan_ids(tree, self.cfg.ignore_fans)
            self._cpu_sensor = lhm.cpu_temp_id(tree)
            board_read = True
        except lhm.LhmError as e:
            problems.append(str(e))
        try:
            found += memory.readings(self.read_memory())
        except memory.MemoryReadError as e:
            problems.append(str(e))
        if self.cfg.fan_configs and (running := self.running()) is not None:
            # Closed, Fan Control leaves the fans to the board: APEX alerts on 0
            exe = ntpath.basename(self.cfg.fan_control_exe).lower()
            found.append((FAN_CONTROL_SENSOR, float(exe in running)))
            if exe in running:
                speeds: list[tuple[str, float]] = []
                given: bool | None = False
                try:
                    fans = fan_speeds.fans(self.read_speeds())
                    # Also when none of them is sent, as with all of them in ignore_fans
                    given = any(fan["rpm"] is not None for fan in fans.values()) if fans else None
                    speeds = self._speeds(fans, {name for name, _ in found}, board_read)
                    if self._fan_names.problem:
                        problems.append(self._fan_names.problem)
                except fan_speeds.SpeedsError as e:
                    given = False  # also without their names: APEX says it once, not for each fan
                    problems.append(str(e))
                found += ([] if given is None else [(SPEEDS_SENSOR, float(given))]) + speeds
        timers: list[tuple[str, float]] = []
        try:
            # The never-sleep guard: every power plan's sleep and hibernate timers, and how many
            # it can't watch (0 when it sees them all)
            plans = self.read_sleep()
            if plans is not None:
                timers = [(sleep_timers.GUARD_SENSOR, sleep_timers.unseen(plans))] \
                    + sleep_timers.readings(plans)
            if problem := sleep_timers.problems(plans):
                problems.append(problem)
        except Exception as e:  # whatever went wrong, the other readings still go
            problems.append(str(e) if isinstance(e, sleep_timers.SleepReadError)
                            else f"The power plans' timers couldn't be read ({type(e).__name__}: {e})")
            timers = [(sleep_timers.GUARD_SENSOR, 1.0)]  # blind this round: APEX alerts
        # The timers and the UPS's readings keep their room (at most 2 * MAX_PLANS + 4): anything
        # cut is cut from the sensors, and said
        ups = power.readings(self.read_ups()) if self.cfg.ups else []
        keep = max(0, MAX_READINGS - len(ups))  # only short if MAX_READINGS were tiny
        if len(timers) > keep and keep:
            # Timers cut to fit are timers the guard can't see: counted, and said
            cut = len(timers) - keep
            timers = [(timers[0][0], timers[0][1] + cut)] + timers[1:keep]
            problems.append(f"{cut} power plan timer readings left out: at most "
                            f"{MAX_READINGS} go in one round")
        timers = timers[:keep]
        room = max(0, MAX_READINGS - len(timers) - len(ups))
        if len(found) > room:
            problems.append(f"{len(found) - room} sensor readings left out: at most "
                            f"{MAX_READINGS} go in one round")
        return found[:room] + timers + ups, problems

    def _speeds(self, fans: dict[str, dict], taken: set[str], board_read: bool) -> list[tuple[str, float]]:
        """The readings of the fans and pumps only Fan Control sees (fan_speeds.fans). taken: this round's other readings.
        A fan seen for the first time waits for a round with the board's fans in it (board_read), so
        that it never gets one of their names. Raises fan_speeds.SpeedsError."""
        ignore = {f.lower() for f in self.cfg.ignore_fans}
        named = self._fan_names.all()
        nicknames = fan_control.nicknames(self.cfg.fan_configs) if ignore or fans.keys() - named.keys() else {}
        labels = {}
        for ident, fan in fans.items():
            own, cards = lhm.plain_name(fan["name"]), nicknames.get(ident, ())
            label = next((name for name in cards if name != own), own)
            if label and not {name.lower() for name in (fan["name"], own, *cards)} & ignore \
                    and (board_read or ident in named):
                labels[ident] = label
        names = self._fan_names.give(labels, taken, set(fans))
        return [(name, fans[ident]["rpm"]) for ident, name in names.items() if fans[ident]["rpm"] is not None]

    def fans(self) -> dict:
        """What the listed Fan Control configs hold (GET /fans). Reads files only. own_fans: APEX's
        sensors of the fans only Fan Control sees."""
        try:
            names = self._fan_names.all()  # all it ever saw: which is which doesn't change meanwhile
        except fan_speeds.SpeedsError:
            names = {}
        return {**fan_control.read_all(self.cfg.fan_configs, {**names, **self._fan_ids}),
                "cpu_sensor": self._cpu_sensor, "own_fans": sorted(names.values()), "booted_at": power.booted_at()}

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
            # tasklist failed: not renewed, and not dropped either. The last renewal still holds
            # the GPU for its HOLD_MINUTES, so a short outage changes nothing and a long one
            # lets the hold run out by that renewal's own deadline, never later
            problems.append("tasklist did not answer, so games can't be seen" + (
                f": the GPU hold runs on from its last renewal, at most "
                f"{presence.HOLD_MINUTES} minutes" if self._last_game else ""))
            self._say("presence", problems)
            return
        game = presence.game_running(self.cfg.games, running)
        # Remembered only once APEX took the hold: a refused renewal leaves nothing running on
        self._last_game = None
        if game:
            if problem := self._hold(game):
                problems.append(problem)
            else:
                self._last_game = game
        self._say("presence", problems)

    def _hold(self, game: str) -> str | None:
        """Renews the hold. The call is over within apex.DEADLINE however APEX answers, so it
        never outlasts its round and never lands after the game has ended. Returns the problem,
        if any."""
        try:
            self.apex.hold_gpu(game, presence.HOLD_MINUTES)
        except ApexError as e:
            return str(e)
        return None

    def round(self) -> None:
        """Both, once (python -m morpheus_agent check, and the tests)."""
        self.readings_round()
        self.presence_round()

    def _repeat(self, work, every: float, name: str) -> None:
        """work() every `every` seconds, counted from each round's start: a slow round (a
        tasklist or a call at its time limit) doesn't push the next one later, so the gaming
        hold is renewed on time however the rounds before it went."""
        while not self.stopping.is_set():
            started = time.monotonic()
            try:
                work()
            except Exception:  # a bad round never ends the agent
                logger.exception("A %s round went wrong", name)
            self.stopping.wait(max(0.0, every - (time.monotonic() - started)))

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
        server = make_server(self.cfg, self.runner, fans=self.fans)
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
