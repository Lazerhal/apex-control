"""infra/pc: the nightly backup and the deploy script, which run on the PC only.

Copies of them run here for real, with only their fixed paths changed. git is the real one; docker,
sudo, systemctl, npm, curl and the live folder's Python programs are stand-ins."""
import fcntl
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

from tests.test_backup_offsite import DAY, OFFSITE, Box

FOLDER = Path(__file__).resolve().parent.parent / "infra" / "pc"
DUMP = f"apex-{DAY}.dump"


def stand_in(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/bash\n" + text)
    path.chmod(0o755)


def copy_script(name: str, target: Path, changes: dict[str, str]) -> Path:
    text = (FOLDER / name).read_text()
    for old, new in changes.items():
        assert old in text, old  # else the copy would work on the real path
        text = text.replace(old, new)
    target.write_text(text)
    return target


# The day these tests started on, also when they run past midnight
FAKE_DATE = f'exec /bin/date "${{1//%F/{DAY}}}"'


# ── apex-backup.sh ────────────────────────────────────────────────

FAKE_BACKUP_DOCKER = r'''
echo "docker $*" >> "$LOG"
case "$*" in
  *pg_isready*) exit 0 ;;
  *pg_dump*)
    printf 'PGDMP new dump '
    case "$MODE" in
      dump-fails) exit 1 ;;
      hangs) echo started > "$LOG.started"; exec /bin/sleep 60 ;;
      cut-off) exit 0 ;;   # as when the last part is lost without an error
    esac
    printf 'END' ;;
  *"pg_restore -f /dev/null")
    if [ "$MODE" = read-fails-once ] && [ ! -e "$LOG.read" ]; then touch "$LOG.read"; exit 1; fi
    [[ $(cat) == PGDMP*END ]] ;;
  *) exit 99 ;;
esac
'''
# What a Windows drive does now and then
FAKE_MV = r'''
echo "mv" >> "$LOG"
case "$MODE" in
  rename-refused) exit 1 ;;
  rename-refused-once) [ -e "$LOG.mv" ] || { touch "$LOG.mv"; exit 1; } ;;
  rename-refused-lookalike) touch -r "${@: -2:1}" "${@: -1}"; exit 1 ;;
  rename-done-with-error) /bin/mv "$@"; exit 1 ;;
esac
exec /bin/mv "$@"
'''
FAKE_DD = r'''
echo "dd" >> "$LOG"
case "$MODE" in
  flush-fails) exit 1 ;;
  flush-fails-once) [ -e "$LOG.dd" ] || { touch "$LOG.dd"; exit 1; } ;;
esac
exec /usr/bin/dd "$@"
'''
FAKE_FIND = r'''
[ "$MODE" != delete-fails ] || { echo "find: Cannot allocate memory" >&2; exit 1; }
exec /usr/bin/find "$@"
'''


class Backup:
    def __init__(self, tmp: Path):
        self.dest = tmp / "F" / "APEX-backups"
        self.dest.mkdir(parents=True)
        self.log = tmp / "calls.log"
        self.bin = tmp / "bin"
        for name, text in {"docker": FAKE_BACKUP_DOCKER, "mv": FAKE_MV, "dd": FAKE_DD, "find": FAKE_FIND,
                           "date": FAKE_DATE, "sleep": ":"}.items():
            stand_in(self.bin / name, text)
        self.script = copy_script("apex-backup.sh", tmp / "apex-backup.sh",
                                  {"/mnt/f/APEX-backups": str(self.dest)})

    def env(self, mode: str) -> dict:
        return {**os.environ, "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                "LOG": str(self.log), "MODE": mode}

    def run(self, mode="") -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(self.script)], env=self.env(mode), capture_output=True,
                              text=True, timeout=60)

    def add(self, name: str, days_old: float = 0, text="PGDMP earlier END") -> Path:
        path = self.dest / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
        then = time.time() - days_old * 86400
        os.utime(path, (then, then))
        return path

    def names(self) -> list[str]:
        return sorted(str(p.relative_to(self.dest)) for p in self.dest.rglob("*") if p.is_file())


@pytest.fixture
def backup(tmp_path):
    return Backup(tmp_path)


@pytest.mark.parametrize("earlier", [False, True])
def test_a_good_backup_gets_the_days_name(backup, earlier):
    if earlier:
        backup.add(DUMP)
    done = backup.run()
    assert done.returncode == 0, done.stderr
    assert f"Backup written: {backup.dest}/{DUMP}" in done.stdout
    assert backup.names() == [DUMP]
    assert (backup.dest / DUMP).read_text() == "PGDMP new dump END"
    assert time.time() - (backup.dest / DUMP).stat().st_mtime < 60


@pytest.mark.parametrize("mode", ["dump-fails", "cut-off", "flush-fails", "rename-refused"])
@pytest.mark.parametrize("earlier", [False, True])
def test_a_failed_backup_leaves_the_earlier_one_and_no_half_file(backup, mode, earlier):
    if earlier:
        backup.add(DUMP)
    old = backup.add("apex-2020-01-01.dump", days_old=30)
    done = backup.run(mode)
    assert done.returncode != 0
    assert "Backup written" not in done.stdout
    assert backup.names() == sorted([old.name] + [DUMP] * earlier)  # and nothing old was deleted
    if earlier:
        assert (backup.dest / DUMP).read_text() == "PGDMP earlier END"


@pytest.mark.parametrize("mode", ["flush-fails-once", "read-fails-once", "rename-refused-once", "rename-done-with-error"])
def test_a_passing_error_of_the_windows_drive_is_no_failure(backup, mode):
    backup.add(DUMP)
    done = backup.run(mode)
    assert done.returncode == 0, done.stderr
    assert backup.names() == [DUMP]
    assert (backup.dest / DUMP).read_text() == "PGDMP new dump END"


def test_an_earlier_dump_of_the_same_size_and_time_is_not_taken_for_the_new_one(backup):
    backup.add(DUMP, text="PGDMP old dump END")  # as long as the new one
    done = backup.run("rename-refused-lookalike")
    assert done.returncode != 0 and "Backup written" not in done.stdout
    assert (backup.dest / DUMP).read_text() == "PGDMP old dump END"


@pytest.mark.parametrize("how", [signal.SIGTERM, signal.SIGKILL])
def test_a_backup_that_is_stopped(backup, how):
    backup.add(DUMP)
    running = subprocess.Popen(["bash", str(backup.script)], env=backup.env("hangs"),
                               start_new_session=True)
    started = Path(f"{backup.log}.started")
    for _ in range(200):
        if started.exists():
            break
        time.sleep(0.05)
    os.killpg(running.pid, how)
    assert running.wait(timeout=10) != 0
    assert (backup.dest / DUMP).read_text() == "PGDMP earlier END"
    left = [name for name in backup.names() if name != DUMP]
    if how == signal.SIGTERM:
        assert left == []
        return
    # A power cut: the half file stays, under a name that nothing takes for a backup, for a day
    assert len(left) == 1 and left[0].startswith(f"{DUMP}.partial.")
    assert backup.run().returncode == 0
    assert left[0] in backup.names()
    backup.add(left[0], days_old=2.1)
    assert backup.run().returncode == 0
    assert backup.names() == [DUMP]


def test_old_backups_go_but_copies_set_aside_stay(backup):
    backup.add("apex-2020-01-01.dump", days_old=16)
    backup.add("apex-2020-01-02.dump", days_old=13)
    backup.add("other.dump", days_old=99)
    backup.add("keep/apex-2020-01-01.dump", days_old=99)
    backup.add("coolify/apex-2020-01-01.dump", days_old=99)
    assert backup.run().returncode == 0
    assert backup.names() == sorted([DUMP, "apex-2020-01-02.dump", "other.dump",
                                     "keep/apex-2020-01-01.dump", "coolify/apex-2020-01-01.dump"])


def test_old_backups_that_cant_be_deleted_only_give_a_warning(backup):
    old = backup.add("apex-2020-01-01.dump", days_old=16)
    done = backup.run("delete-fails")
    assert done.returncode == 0
    assert "old backups were not deleted" in done.stderr
    assert backup.names() == sorted([DUMP, old.name])


def test_the_offsite_copy_never_takes_an_unfinished_dump(tmp_path):
    box = Box(tmp_path)
    half = box.backups / f"{DUMP}.partial.123"
    half.write_text("PGDMP half")
    later = time.time() + 60  # newer than the good one
    os.utime(half, (later, later))
    done = box.run(OFFSITE)
    assert done.returncode == 0, done.stderr
    sent = [p.name for p in (box.drive / DAY).iterdir()]
    assert DUMP in sent and half.name not in sent


# ── apex-deploy ───────────────────────────────────────────────────

MIGRATION = "src/db/migrations/newest"
# Each stand-in writes down what it was asked, then fails if STOP_AT is part of that
NOTE = r'''
line="$(basename "$0") $*"
echo "$line" >> "$LOG"
[ -z "$STOP_AT" ] || [[ "$line" != *"$STOP_AT"* ]] || { echo "stand-in: $line failed" >&2; exit 1; }
'''
DEPLOY_STAND_INS = {
    # The backup holds the database's version at that moment
    "sudo": NOTE + '[[ "$*" != *"start apex-backup"* ]] || cp "$STATE/database" "$F/' + DUMP + '"',
    # CRASHING gets a new ID (so it was started again) each of the first CRASHES times after the first look;
    # ONCE gets one a single time, the fourth time.
    # Like the real one, is-active is content when any one of the units it is asked about runs
    "systemctl": NOTE + r'''
case "$*" in
  "show apex-backup.service -p Result --value") echo success; exit ;;
  "show $CRASHING -p InvocationID --value")
    asked=$(grep -cxF "systemctl $*" "$LOG")
    echo "run-$((asked <= CRASHES ? asked : CRASHES + 1))"; exit ;;
  "show $NO_ID -p InvocationID --value") exit 1 ;;
  "show $ONCE -p InvocationID --value")
    [ "$(grep -cxF "systemctl $*" "$LOG")" -lt 4 ] && echo run-1 || echo run-2; exit ;;
  "show "*" -p InvocationID --value") echo run-1; exit ;;
  "is-active "*) ;;
  *) exit 99 ;;
esac
shift; say=echo; [ "$1" != -q ] || { say=:; shift; }
code=3
for unit in "$@"; do
  if [[ " $DOWN " == *" $unit "* ]]; then now=activating; else now=active; code=0; fi
  $say "$now"
done
exit $code''',
    # The API answers after API_TRIES failed tries, and no longer after API_STOPS tries
    "curl": NOTE + r'''
tries=$(grep -c "^curl" "$LOG")
[ "$tries" -gt "$API_TRIES" ] && [ "$tries" -le "$API_STOPS" ] && echo '{"status":"ok"}'
''',
    "npm": NOTE, "date": FAKE_DATE, "sleep": 'echo "$1" >> "$STATE/slept"',
    "ls": '[ -z "$F_ERROR" ] || { echo "ls: Cannot allocate memory" >&2; exit 2; }; exec /bin/ls "$@"',
    "find": '[ -z "$F_ERROR" ] || { echo "find: Cannot allocate memory" >&2; exit 1; }; exec /usr/bin/find "$@"',
}
FAKE_ALEMBIC = NOTE + r'''
newest=$(cat src/db/migrations/newest)
case "$1" in
  upgrade)  # as with the real one, two newest ones at the same time are an error
    [ "$(wc -w <<< "$newest")" = 1 ] || { echo "Multiple head revisions" >&2; exit 255; }
    echo "$newest" > "$STATE/database" ;;
  current) [ "$*" = "current --check-heads" ] || exit 2; [ "$(cat "$STATE/database")" = "$newest" ] || exit 255 ;;
esac
'''
# What the sudo rules on the PC allow (they aren't in the repo)
SUDO_ALLOWED = {f"sudo /usr/bin/systemctl {what}" for what in (
    "start apex-backup.service", "restart apex-api", "restart apex-bot", "restart apex-dashboard",
    "restart apex-forge-worker")}
AFTER_PULL = ["pip install -q -r requirements.txt", "alembic upgrade head", "python -c",
              "sudo /usr/bin/systemctl restart apex-api", "sudo /usr/bin/systemctl restart apex-bot",
              "sudo /usr/bin/systemctl restart apex-forge-worker", "npm ci", "npm run build",
              "sudo /usr/bin/systemctl restart apex-dashboard"]
BACKUP = "sudo /usr/bin/systemctl start apex-backup.service"
DATABASE_LOOK = "alembic current --check-heads"
EVERYTHING = {"requirements.txt": "b", MIGRATION: "rev2", "src/main.py": "b",
              "src/forge_worker/worker.py": "b", "src/dashboard/page.tsx": "b"}
UNITS = ("apex-api", "apex-bot", "apex-dashboard", "apex-forge-worker")


class Deploy:
    """GitHub's main (a bare repo), someone's clone that changes it, and the live folder."""

    def __init__(self, tmp: Path):
        self.work, self.live, self.state = tmp / "work", tmp / "live", tmp / "state"
        self.log = tmp / "calls.log"
        self.bin = tmp / "bin"
        self.state.mkdir()
        self.f = tmp / "F"
        self.f.mkdir()
        for name, text in DEPLOY_STAND_INS.items():
            stand_in(self.bin / name, text)
        self.git(tmp, "init", "-q", "--bare", "-b", "main", "origin.git")
        self.git(tmp, "clone", "-q", "origin.git", "work")
        self.git(self.work, "switch", "-q", "-C", "main")
        self.merge({**{name: "a" for name in EVERYTHING}, MIGRATION: "rev1",
                    ".gitignore": ".venv/\n.env\n"})
        self.git(tmp, "clone", "-q", "-b", "main", "origin.git", "live")
        (self.live / ".env").write_text("X=1\n")
        stand_in(self.live / ".venv/bin/alembic", FAKE_ALEMBIC)
        stand_in(self.live / ".venv/bin/pip", NOTE)
        stand_in(self.live / ".venv/bin/python", NOTE)
        self.database = "rev1"
        self.env_copies = self.f / "env"
        self.done_note = self.live / ".git" / "apex-deploy-done"
        self.done_note.write_text(self.git(self.live, "rev-parse", "HEAD") + "\n")
        script = (FOLDER / "apex-deploy").read_text()
        self.script = copy_script("apex-deploy", tmp / "apex-deploy", {
            next(line for line in script.splitlines() if line.startswith("export PATH=")): "",
            "/home/lazerhal/repos/apex-control": str(self.live),
            "/mnt/f/APEX-backups": str(self.f)})

    def env(self, stop_at="", down="", api_tries=0, f_error="", crashing="", crashes=99, once="",
            no_id="", api_stops=999) -> dict:
        who = {f"GIT_{role}_{part}": "t@example.com" for role in ("AUTHOR", "COMMITTER")
               for part in ("NAME", "EMAIL")}
        # Without any GIT_ setting from outside (a git hook sets GIT_DIR): git would use that repo
        outside = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        return {**outside, **who, "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                "LOG": str(self.log), "STATE": str(self.state), "STOP_AT": stop_at,
                "F": str(self.f), "DOWN": down, "API_TRIES": str(api_tries), "API_STOPS": str(api_stops), "F_ERROR": f_error,
                "CRASHING": crashing, "CRASHES": str(crashes), "ONCE": once, "NO_ID": no_id}

    def git(self, folder: Path, *args) -> str:
        return subprocess.run(["git", *args], cwd=folder, env=self.env(), check=True,
                              capture_output=True, text=True).stdout.strip()

    def merge(self, files: dict[str, str]):
        """A PR lands on main."""
        for name, text in files.items():
            path = self.work / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.git(self.work, "add", "-A")
        self.git(self.work, "commit", "-q", "-m", "a PR")
        self.git(self.work, "push", "-q", "origin", "main")

    def run(self, stop_at="", **how) -> tuple[subprocess.CompletedProcess, list[str]]:
        """The deploy, and what it asked of the stand-ins."""
        self.log.write_text("")
        (self.state / "slept").write_text("")
        done = subprocess.run(["bash", str(self.script)], env=self.env(stop_at, **how),
                              capture_output=True, text=True, timeout=60)
        calls = self.log.read_text().splitlines()
        assert {c for c in calls if c.startswith("sudo ")} <= SUDO_ALLOWED
        return done, calls

    @property
    def database(self):
        return (self.state / "database").read_text().strip()

    @database.setter
    def database(self, version):
        (self.state / "database").write_text(version)

    @property
    def backups(self) -> dict[str, str]:
        """Each dump's name after the day, with the database's version in it."""
        return {p.name.removeprefix(f"apex-{DAY}"): p.read_text().strip() for p in self.f.glob("apex-*.dump")}

    @property
    def slept(self) -> int:
        """How many seconds the last run waited on purpose."""
        return sum(map(int, (self.state / "slept").read_text().split()))

    def pull_by_hand(self):
        self.git(self.live, "pull", "-q", "--ff-only", "origin", "main")

    def is_newest(self) -> bool:
        return self.git(self.live, "rev-parse", "HEAD") == self.git(self.work, "rev-parse", "HEAD")


@pytest.fixture
def deploy(tmp_path):
    return Deploy(tmp_path)


def after_pull(calls: list[str]) -> list[str]:
    return [step for step in AFTER_PULL if any(c.startswith(step) for c in calls)]


def assert_up_to_date(deploy):
    done, calls = deploy.run()
    assert done.returncode == 0 and done.stdout.startswith("Already up to date.")
    assert calls == [DATABASE_LOOK] and deploy.slept == 0


def test_a_deploy_of_everything(deploy):
    deploy.merge(EVERYTHING)
    done, calls = deploy.run()
    assert done.returncode == 0, done.stderr
    assert "stopped before" not in done.stdout
    assert calls[:2] == [DATABASE_LOOK, BACKUP]
    assert after_pull(calls) == AFTER_PULL
    assert deploy.is_newest() and deploy.database == "rev2" and deploy.backups == {".dump": "rev1"}
    assert len(list(deploy.env_copies.iterdir())) == 1
    assert_up_to_date(deploy)


@pytest.mark.parametrize("files, steps", [
    ({"src/dashboard/page.tsx": "b"}, {"npm ci", "npm run build", "sudo /usr/bin/systemctl restart apex-dashboard"}),
    ({"README.md": "b"}, {"sudo /usr/bin/systemctl restart apex-api", "sudo /usr/bin/systemctl restart apex-bot"}),
])
def test_a_deploy_does_only_what_the_change_needs(deploy, files, steps):
    deploy.merge(files)
    done, calls = deploy.run()
    assert done.returncode == 0, done.stderr
    assert set(after_pull(calls)) == steps | {"alembic upgrade head", "python -c"}


def test_a_file_moved_out_of_a_folder_counts_for_that_folder(deploy):
    deploy.git(deploy.work, "mv", "src/forge_worker/worker.py", "src/worker.py")
    deploy.merge({})
    done, calls = deploy.run()
    assert done.returncode == 0 and "sudo /usr/bin/systemctl restart apex-forge-worker" in calls


@pytest.mark.parametrize("step", AFTER_PULL)
def test_the_next_run_finishes_a_deploy_that_stopped(deploy, step):
    deploy.merge(EVERYTHING)
    done, calls = deploy.run(stop_at=step)
    assert done.returncode != 0
    assert after_pull(calls) == AFTER_PULL[:AFTER_PULL.index(step) + 1]  # nothing after the stop

    done, calls = deploy.run(stop_at=step)  # not fixed yet: it stops there again
    assert done.returncode != 0
    assert "The last deploy stopped before it was done" in done.stdout

    done, calls = deploy.run()
    assert done.returncode == 0, done.stderr
    assert "The last deploy stopped before it was done" in done.stdout
    assert "Already up to date" not in done.stdout
    assert after_pull(calls) == AFTER_PULL
    assert deploy.is_newest() and deploy.database == "rev2"
    # Each run made a backup, and the one from before the migration is still there
    assert deploy.backups["-earlier-1.dump"] == "rev1" and len(deploy.backups) == 3
    assert_up_to_date(deploy)


def test_a_stop_before_pull_changes_nothing(deploy):
    deploy.merge(EVERYTHING)
    done, calls = deploy.run(stop_at="start apex-backup")
    assert done.returncode != 0 and after_pull(calls) == [] and not deploy.is_newest()
    done, calls = deploy.run()
    assert done.returncode == 0 and "stopped before" not in done.stdout
    assert after_pull(calls) == AFTER_PULL


@pytest.mark.parametrize("how", [
    {"down": "apex-api"}, {"down": "apex-bot"}, {"down": "apex-dashboard"}, {"down": "apex-forge-worker"},
    {"api_tries": 99}, {"api_stops": 1}])  # the last one answers at first, and hangs soon after
def test_what_does_not_come_up_leaves_the_deploy_unfinished(deploy, how):
    deploy.merge({"src/main.py": "b"})
    done, _ = deploy.run(**how)
    assert done.returncode == 1 and "STOP: not everything runs" in done.stdout
    for unit in UNITS:
        assert f"{unit}: {'activating' if unit == how.get('down') else 'active'}\n" in done.stdout
    assert ("The API doesn't answer" in done.stdout) == (not how.get("down"))
    done, calls = deploy.run()
    assert done.returncode == 0, done.stderr
    assert "sudo /usr/bin/systemctl restart apex-api" in calls
    assert_up_to_date(deploy)


@pytest.mark.parametrize("unit", UNITS)
def test_a_service_that_keeps_restarting_is_noticed(deploy, unit):
    """Each time it is asked, systemd says active: it caught the service between two crashes."""
    deploy.merge({"src/main.py": "b"})
    done, _ = deploy.run(crashing=unit)
    assert done.returncode == 1 and "STOP: not everything runs" in done.stdout
    for other in UNITS:
        state = "active, but it restarted in the last 20 seconds" if other == unit else "active"
        assert f"{other}: {state}\n" in done.stdout
    assert deploy.slept == 60
    done, calls = deploy.run()  # fixed: this finishes it
    assert done.returncode == 0 and "stopped before it was done" in done.stdout
    assert "sudo /usr/bin/systemctl restart apex-api" in calls
    assert_up_to_date(deploy)


@pytest.mark.parametrize("crashes, seconds", [(0, 20), (1, 40), (2, 60)])
def test_a_service_that_settles_is_fine(deploy, crashes, seconds):
    """As when Austin crashed once or twice before the API answered. A healthy deploy waits 20 seconds."""
    deploy.merge({"src/main.py": "b"})
    done, _ = deploy.run(crashing="apex-bot", crashes=crashes)
    assert done.returncode == 0 and "restarted in the last" not in done.stdout
    assert deploy.slept == seconds
    assert_up_to_date(deploy)


def test_a_service_that_starts_to_crash_later_is_noticed(deploy):
    """The dashboard gets through 40 seconds, and restarts while Austin is still being watched."""
    deploy.merge({"src/main.py": "b"})
    done, _ = deploy.run(crashing="apex-bot", crashes=2, once="apex-dashboard")
    assert done.returncode == 1 and "STOP: not everything runs" in done.stdout
    assert "apex-dashboard: active, but it restarted in the last 20 seconds\n" in done.stdout
    assert "apex-bot: active\n" in done.stdout


def test_a_service_without_an_id_is_not_taken_for_steady(deploy):
    deploy.merge({"src/main.py": "b"})
    done, _ = deploy.run(no_id="apex-bot")
    assert done.returncode == 1 and "STOP: not everything runs" in done.stdout
    assert "apex-bot: active, but systemd doesn't say whether it restarted\n" in done.stdout
    assert "apex-api: active\n" in done.stdout
    assert deploy.run()[0].returncode == 0


def test_a_newer_pr_after_the_stop_brings_both(deploy):
    """The worker changed in the first PR only, and a new one doesn't make that forgotten."""
    deploy.merge({"src/forge_worker/worker.py": "b"})
    assert deploy.run(stop_at="alembic upgrade")[0].returncode != 0
    deploy.merge({"src/dashboard/page.tsx": "b", MIGRATION: "rev2"})
    done, calls = deploy.run()
    assert done.returncode == 0, done.stderr
    assert "sudo /usr/bin/systemctl start apex-backup.service" in calls  # new code, new backup
    assert after_pull(calls) == AFTER_PULL[1:]  # all but pip
    assert deploy.is_newest() and deploy.database == "rev2"
    assert deploy.backups == {"-earlier-1.dump": "rev1", ".dump": "rev1"}
    assert_up_to_date(deploy)


@pytest.mark.parametrize("went_back", [False, True])
def test_a_fix_after_a_stop_keeps_the_backup_from_before(deploy, went_back):
    before = deploy.git(deploy.live, "rev-parse", "HEAD")
    deploy.merge(EVERYTHING)
    assert deploy.run(stop_at="npm run build")[0].returncode != 0
    if went_back:  # only the code: the database keeps the migration
        deploy.git(deploy.live, "switch", "-q", "--detach", before)
    deploy.merge({"src/dashboard/page.tsx": "fixed"})
    done, calls = deploy.run()
    assert done.returncode == 0, done.stderr
    assert after_pull(calls) == AFTER_PULL and deploy.is_newest()
    assert deploy.database == "rev2" and deploy.backups == {"-earlier-1.dump": "rev1", ".dump": "rev2"}


def test_a_revert_after_a_stop_restarts_what_ran_the_bad_version(deploy):
    """Nothing differs from before the stopped deploy, but its services already run the new code."""
    deploy.merge({name: text for name, text in EVERYTHING.items() if name != MIGRATION})
    assert deploy.run(stop_at="npm run build")[0].returncode != 0
    deploy.merge({name: "a" for name in EVERYTHING if name != MIGRATION})
    done, calls = deploy.run()
    assert done.returncode == 0, done.stderr
    assert after_pull(calls) == AFTER_PULL and deploy.is_newest()
    assert_up_to_date(deploy)


@pytest.mark.parametrize("older", [0, 1])
def test_going_back_by_hand_after_a_stop(deploy, older):
    """The runbook's way back: the old version, its services restarted. A later deploy counts from
    there (or from a version further back), also for what the stopped one had already restarted."""
    versions = [deploy.git(deploy.live, "rev-parse", "HEAD")]
    deploy.merge({"src/forge_worker/worker.py": "b"})
    assert deploy.run()[0].returncode == 0
    versions.insert(0, deploy.git(deploy.live, "rev-parse", "HEAD"))
    deploy.merge({"src/main.py": "b", "src/dashboard/page.tsx": "b"})
    assert deploy.run(stop_at="npm run build")[0].returncode != 0
    deploy.git(deploy.live, "switch", "-q", "--detach", versions[older])
    deploy.merge({"src/dashboard/page.tsx": "c"})
    assert deploy.run(stop_at="alembic upgrade")[0].returncode != 0  # and it stops once more
    done, calls = deploy.run()
    assert done.returncode == 0, done.stderr
    assert {"sudo /usr/bin/systemctl restart apex-api", "npm run build"} <= set(after_pull(calls))
    worker = "sudo /usr/bin/systemctl restart apex-forge-worker"
    assert (worker in calls) == (older == 1)


def test_code_pulled_by_hand_gets_a_backup_and_every_step(deploy):
    deploy.merge({"README.md": "b"})
    assert deploy.run()[0].returncode == 0  # leaves a backup for today
    deploy.merge(EVERYTHING)
    deploy.pull_by_hand()
    done, calls = deploy.run()
    assert done.returncode == 0, done.stderr
    assert "changed by hand" in done.stdout and "Already up to date" not in done.stdout
    assert calls[:3] == [DATABASE_LOOK, DATABASE_LOOK, BACKUP]
    assert after_pull(calls) == AFTER_PULL
    assert deploy.database == "rev2" and deploy.backups == {"-earlier-1.dump": "rev1", ".dump": "rev1"}
    assert_up_to_date(deploy)


def test_a_pull_by_hand_before_a_newer_pr_is_not_forgotten(deploy):
    """The worker came by hand, so the services don't run that yet when the next PR is deployed."""
    assert_up_to_date(deploy)
    deploy.merge({"src/forge_worker/worker.py": "b"})
    deploy.pull_by_hand()
    deploy.merge({"src/dashboard/page.tsx": "b"})
    done, calls = deploy.run()
    assert done.returncode == 0, done.stderr
    assert {"sudo /usr/bin/systemctl restart apex-forge-worker", "npm run build"} <= set(after_pull(calls))
    assert deploy.is_newest()
    assert_up_to_date(deploy)


def test_a_stop_after_a_pull_by_hand_is_finished(deploy):
    assert_up_to_date(deploy)
    deploy.merge(EVERYTHING)
    deploy.pull_by_hand()
    assert deploy.run(stop_at="npm ci")[0].returncode != 0
    done, calls = deploy.run()
    assert done.returncode == 0 and "stopped before it was done" in done.stdout
    assert after_pull(calls) == AFTER_PULL and deploy.backups["-earlier-1.dump"] == "rev1"
    assert_up_to_date(deploy)


@pytest.mark.parametrize("newer_pr", [False, True])
def test_the_first_run_does_every_step_once(deploy, newer_pr):
    """No deploy has left a note yet, so nothing tells what came by hand and what the services run."""
    deploy.done_note.unlink()
    deploy.merge({MIGRATION: "rev2", "src/forge_worker/worker.py": "b"})
    deploy.pull_by_hand()
    if newer_pr:
        deploy.merge({"src/dashboard/page.tsx": "b"})
    done, calls = deploy.run()
    assert done.returncode == 0, done.stderr
    assert "no note yet" in done.stdout
    assert calls[0] == "sudo /usr/bin/systemctl start apex-backup.service"
    assert after_pull(calls) == AFTER_PULL
    assert deploy.is_newest() and deploy.database == "rev2" and deploy.backups == {".dump": "rev1"}
    assert_up_to_date(deploy)


def test_an_older_database_under_the_same_code_gets_a_backup_first(deploy):
    """As after a backup was restored. The services run this code, but start again on the changed database,
    also when the first try stops before that."""
    deploy.merge(EVERYTHING)
    assert deploy.run()[0].returncode == 0
    deploy.database = "rev1"
    done, calls = deploy.run(api_tries=99)
    assert done.returncode == 1
    assert "The database isn't at the version" in done.stdout
    assert calls[:3] == [DATABASE_LOOK, DATABASE_LOOK, BACKUP]
    assert after_pull(calls) == AFTER_PULL
    assert deploy.database == "rev2" and deploy.backups == {"-earlier-1.dump": "rev1", ".dump": "rev1"}
    done, calls = deploy.run()
    assert done.returncode == 0 and after_pull(calls) == AFTER_PULL
    assert_up_to_date(deploy)


@pytest.mark.parametrize("by_hand", [False, True])
def test_a_pending_database_change_waits_for_a_good_backup(deploy, by_hand):
    assert_up_to_date(deploy)
    deploy.merge(EVERYTHING)
    if by_hand:
        deploy.pull_by_hand()
    done, calls = deploy.run(stop_at="start apex-backup")
    assert done.returncode != 0 and after_pull(calls) == [] and deploy.database == "rev1"
    done, calls = deploy.run()
    assert done.returncode == 0 and after_pull(calls) == AFTER_PULL


@pytest.mark.parametrize("by_hand", [False, True])
def test_an_older_database_is_noticed_with_a_newer_pr_too(deploy, by_hand):
    """The PR changes the dashboard only, but the others have to start again on the changed database."""
    deploy.merge({MIGRATION: "rev2"})
    assert deploy.run()[0].returncode == 0
    deploy.database = "rev1"
    deploy.merge({"src/dashboard/page.tsx": "b"})
    if by_hand:
        deploy.pull_by_hand()
    done, calls = deploy.run()
    assert done.returncode == 0, done.stderr
    assert after_pull(calls) == AFTER_PULL and deploy.is_newest()
    assert deploy.database == "rev2" and deploy.backups == {"-earlier-1.dump": "rev1", ".dump": "rev1"}


def test_two_newest_migrations_are_not_up_to_date(deploy):
    """Two PRs that each add one to the same version. The database has one of them."""
    deploy.merge({MIGRATION: "rev1 rev2"})
    deploy.pull_by_hand()
    deploy.done_note.write_text(deploy.git(deploy.live, "rev-parse", "HEAD"))
    done, calls = deploy.run()
    assert done.returncode != 0 and "Multiple head revisions" in done.stderr
    assert "Already up to date" not in done.stdout and "restart" not in " ".join(calls)


def test_a_database_that_cant_be_read_is_not_up_to_date(deploy):
    done, calls = deploy.run(stop_at="alembic current")
    assert done.returncode == 0, done.stderr
    assert calls[:3] == [DATABASE_LOOK, DATABASE_LOOK, BACKUP] and after_pull(calls) == AFTER_PULL
    # When it is down, the backup fails too, and nothing else happens
    stand_in(deploy.live / ".venv/bin/alembic", "exit 1")
    done, calls = deploy.run(stop_at="start apex-backup")
    assert done.returncode != 0 and calls == [BACKUP]


def test_a_pull_by_hand_during_a_deploy_is_not_taken_for_deployed(deploy):
    """It comes after the restarts, so the services don't run it."""
    deploy.merge({"src/dashboard/page.tsx": "b"})
    newer = {**EVERYTHING, "src/dashboard/page.tsx": "c"}
    target = deploy.git(deploy.work, "rev-parse", "HEAD")
    # The newer PR lands while the packages are installed
    lands = deploy.state / "lands"
    stand_in(deploy.bin / "npm", NOTE + f"""
if [ "$1" = ci ] && [ ! -e "{lands}" ]; then touch "{lands}"; (
  cd "{deploy.work}" && git push -q origin newer:main && git -C "{deploy.live}" pull -q --ff-only origin main); fi""")
    deploy.git(deploy.work, "switch", "-q", "-c", "newer")
    for name, text in newer.items():
        (deploy.work / name).write_text(text)
    deploy.git(deploy.work, "commit", "-q", "-a", "-m", "a newer PR")
    done, _ = deploy.run()
    assert done.returncode == 0, done.stderr
    assert "changed by hand during this deploy" in done.stdout
    assert target in deploy.git(deploy.live, "rev-parse", "HEAD~1") and deploy.is_newest()
    done, calls = deploy.run()
    assert done.returncode == 0 and "Already up to date" not in done.stdout
    assert after_pull(calls) == AFTER_PULL and deploy.database == "rev2"
    assert_up_to_date(deploy)


def test_a_moment_without_the_database_restarts_nothing(deploy):
    stand_in(deploy.live / ".venv/bin/alembic",
             '[ -e "$STATE/looked" ] || { touch "$STATE/looked"; exit 1; }' + FAKE_ALEMBIC)
    done, calls = deploy.run()
    assert done.returncode == 0 and done.stdout == "Already up to date.\n" and calls == [DATABASE_LOOK]


def test_taking_the_note_away_runs_every_step_after_a_stop_too(deploy):
    deploy.merge({"src/dashboard/page.tsx": "b"})
    assert deploy.run(stop_at="npm run build")[0].returncode != 0
    deploy.done_note.unlink()
    done, calls = deploy.run()
    assert done.returncode == 0 and after_pull(calls) == AFTER_PULL
    assert_up_to_date(deploy)


@pytest.mark.parametrize("stop_at", ["", "restart apex-forge-worker"])
def test_code_that_was_dropped_by_hand_does_not_keep_running(deploy, stop_at):
    """A commit that was only here ran, or was just about to. Without it, nothing in main says what it changed."""
    before = deploy.git(deploy.live, "rev-parse", "HEAD")
    (deploy.live / "src/forge_worker/worker.py").write_text("only here")
    deploy.git(deploy.live, "commit", "-q", "-a", "-m", "only here")
    assert (deploy.run(stop_at=stop_at)[0].returncode == 0) == (stop_at == "")
    deploy.git(deploy.live, "reset", "-q", "--hard", before)
    deploy.merge({"src/dashboard/page.tsx": "b"})
    done, calls = deploy.run()
    assert done.returncode == 0, done.stderr
    assert after_pull(calls) == AFTER_PULL and deploy.is_newest()
    assert_up_to_date(deploy)


def test_going_back_by_hand_after_a_deploy_that_finished(deploy):
    """Then main gets the old code back too. What was not put back by hand is done now."""
    before = deploy.git(deploy.live, "rev-parse", "HEAD")
    deploy.merge({"src/dashboard/page.tsx": "b"})
    assert deploy.run()[0].returncode == 0
    deploy.git(deploy.live, "switch", "-q", "--detach", before)
    deploy.merge({"src/dashboard/page.tsx": "a"})
    done, calls = deploy.run()
    assert done.returncode == 0, done.stderr
    assert "npm run build" in after_pull(calls) and deploy.is_newest()
    assert_up_to_date(deploy)


@pytest.mark.parametrize("text", ["", "not a version\n"])
def test_a_damaged_note_of_the_last_deploy_runs_every_step(deploy, text):
    assert_up_to_date(deploy)
    deploy.done_note.write_text(text)
    done, calls = deploy.run()
    assert done.returncode == 0, done.stderr
    assert after_pull(calls) == AFTER_PULL
    assert_up_to_date(deploy)


@pytest.mark.parametrize("text", ["", "not a version\n"])
def test_a_damaged_note_runs_every_step(deploy, text):
    deploy.merge({"src/dashboard/page.tsx": "b"})
    assert deploy.run(stop_at="npm ci")[0].returncode != 0
    note = deploy.live / ".git" / "apex-deploy-unfinished"
    assert note.exists()
    note.write_text(text)
    done, calls = deploy.run()
    assert done.returncode == 0, done.stderr
    assert after_pull(calls) == AFTER_PULL
    assert not note.exists()


def test_a_backup_folder_that_cant_be_read_is_not_taken_for_empty(deploy):
    deploy.merge(EVERYTHING)
    assert deploy.run(stop_at="npm ci")[0].returncode != 0
    done, calls = deploy.run(f_error="yes")
    assert done.returncode == 1 and "STOP: F: can't be read" in done.stdout
    assert calls == [DATABASE_LOOK]
    assert deploy.backups == {".dump": "rev1"}


def test_only_one_deploy_at_a_time(deploy):
    deploy.merge(EVERYTHING)
    with open(deploy.live / ".git" / "apex-deploy.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        done, calls = deploy.run()
    assert done.returncode == 1 and "STOP: another deploy is running" in done.stdout
    assert calls == [] and not deploy.is_newest()
    assert deploy.run()[0].returncode == 0


def test_what_npm_leaves_running_does_not_hold_the_lock(deploy):
    stand_in(deploy.bin / "npm", NOTE + "/bin/sleep 30 > /dev/null 2>&1 & echo $! >> $STATE/left")
    deploy.merge(EVERYTHING)
    try:
        assert deploy.run()[0].returncode == 0
        assert_up_to_date(deploy)
    finally:
        for pid in (deploy.state / "left").read_text().split():
            os.kill(int(pid), signal.SIGTERM)


def test_an_api_that_starts_slowly_is_waited_for(deploy):
    deploy.merge({"src/main.py": "b"})
    done, _ = deploy.run(api_tries=5)
    assert done.returncode == 0 and '{"status":"ok"}' in done.stdout
    assert_up_to_date(deploy)


def test_old_env_copies_that_cant_be_deleted_only_give_a_warning(deploy):
    deploy.merge({"src/main.py": "b"})
    done, _ = deploy.run(f_error="yes")
    assert done.returncode == 0 and "old .env copies were not deleted" in done.stderr


def test_local_changes_still_stop_it(deploy):
    deploy.merge(EVERYTHING)
    (deploy.live / "src/main.py").write_text("changed by hand")
    done, calls = deploy.run()
    assert done.returncode == 1 and "live folder has local changes" in done.stdout and calls == []


@pytest.mark.parametrize("name", ["apex-backup.sh", "apex-deploy"])
def test_the_scripts_are_valid_and_executable(name):
    assert os.access(FOLDER / name, os.X_OK)
    assert subprocess.run(["bash", "-n", str(FOLDER / name)]).returncode == 0
