"""infra/backup: the Coolify archive, the encrypted off-site copy, its setup and the restore test.

The scripts run for real, with fake docker, Postgres tools and (unless the real one is installed)
a fake rclone that keeps each remote in a folder. One test uses the real rclone when it is there,
so the crypt remotes and the flags are checked too."""
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

FOLDER = Path(__file__).resolve().parent.parent / "infra" / "backup"
OFFSITE = FOLDER / "apex-backup-offsite"
SETUP = FOLDER / "apex-backup-setup"
RESTORE = FOLDER / "apex-restore-test"
SCRIPTS = [OFFSITE, SETUP, RESTORE]
DAY = time.strftime("%Y-%m-%d")

FAKE_DOCKER = r'''#!{python}
import json, os, subprocess, sys
state_path = os.environ["FAKE_STATE"]
state = json.load(open(state_path))
args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write("docker " + " ".join(args) + "\n")
if args[0] == "inspect":
    fmt, container = args[2], args[3]
    if "working_dir" in fmt:
        print(state.get("stack_dirs", {}).get(container, ""))
    elif container in state.get("stopped", []):
        print("false")
    else:
        print("true" if state.get("running", True) else "false")
    sys.exit(0)
if args[:2] == ["volume", "ls"]:  # volume ls -q --filter label=com.docker.compose.project=NAME
    project = args[args.index("--filter") + 1].split("=", 2)[2]
    for volume in state.get("volumes", {}).get(project, []):
        print(volume)
    sys.exit(0)
if args[0] == "ps":  # by Compose's labels: ps [-a] -q --no-trunc --filter label=k=v ...
    assert "label=com.docker.compose.oneoff=False" in args, args  # never `compose run` leftovers
    wanted = dict(args[i + 1][len("label="):].split("=", 1)
                  for i, a in enumerate(args) if a == "--filter")
    if state.get("fail_ps"):
        sys.exit("Cannot connect to the Docker daemon")
    stack = state.get("stacks", {}).get(wanted["com.docker.compose.project"], {})
    service = wanted.get("com.docker.compose.service")  # none: every container of the stack
    for name, found_ones in stack.items():
        for found in found_ones if service in (None, name) else []:
            if "-a" in args or found not in state.get("stopped", []):
                print(found)
    sys.exit(0)
assert args[0] == "exec", args
args = args[1:]
if args[0] == "-i":
    args = args[1:]
container, rest = args[0], args[1:]
if container in ("listmonk-db", "plausible-db"):  # the stacks' own Postgres
    if rest[0] == "pg_dump":
        if state.get("fail_pg_dump_of") == container:
            sys.exit("pg_dump: error")
        sys.stdout.buffer.write(b"PGDMP " + container.encode())
        sys.exit(0)
    if rest[:2] == ["pg_restore", "--list"]:
        sys.exit(0 if sys.stdin.buffer.read(5) == b"PGDMP" else 1)
    sys.exit("unexpected stack db command")
if container == "listmonk-app":
    assert rest == ["tar", "-C", "/listmonk/uploads", "-cf", "-", "."], rest
    import io, tarfile
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as archive:
        for name, body in state.get("uploads", {}).items():
            info = tarfile.TarInfo("./" + name)
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body.encode()))
    sys.stdout.buffer.write(out.getvalue())
    sys.exit(0)
if container == "plausible-events":
    assert rest[:5] == ["clickhouse-client", "--host", "127.0.0.1", "--user", "plausible"], rest
    query = rest[rest.index("--query") + 1]
    tables = state.get("events_tables", {})
    if "system.tables" in query:
        print("\n".join(tables), end="\n" if tables else "")
    elif query.startswith("SHOW CREATE TABLE"):
        print("CREATE TABLE " + query.split()[3])
    elif query.startswith("SELECT * FROM"):
        sys.stdout.buffer.write(b"NATIVE " + query.split()[3].encode())
    elif query.startswith("SELECT count()"):
        print(tables[query.split(".")[-1]])
    else:
        sys.exit("unexpected ClickHouse query")
    sys.exit(0)
if container == "coolify-db":
    if rest[0] == "pg_dump":
        if state.get("hang_pg_dump"):
            import time; time.sleep(60)
        if state.get("fail_pg_dump"):
            sys.exit("pg_dump: error")
        sys.stdout.buffer.write(b"PGDMP coolify database")
        sys.exit(0)
    if rest[:2] == ["pg_restore", "--list"]:
        sys.exit(0 if sys.stdin.buffer.read(5) == b"PGDMP" else 1)
    sys.exit("unexpected coolify-db command")
env = dict(os.environ, POSTGRES_USER="apex", POSTGRES_DB=state["live_db"])
sys.exit(subprocess.call(rest, env=env))
'''

FAKE_PG = r'''#!{python}
import json, os, sys
tool = os.path.basename(sys.argv[0])
args = sys.argv[1:]
state_path = os.environ["FAKE_STATE"]
state = json.load(open(state_path))
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(tool + " " + " ".join(args) + "\n")
assert args[:2] == ["-U", "apex"], args
def save():
    json.dump(state, open(state_path, "w"))
def option(name):
    return args[args.index(name) + 1] if name in args else None
if tool == "dropdb":
    state["dbs"].pop(args[-1], None); save()
elif tool == "createdb":
    state["dbs"][args[-1]] = {"tables": {}, "alembic": None}; save()
elif tool == "pg_restore":
    if sys.stdin.buffer.read(5) != b"PGDMP":
        sys.exit("pg_restore: input file does not appear to be a valid archive")
    state["dbs"][option("-d")] = state["backup"]; save()
elif tool == "psql":
    db = state["dbs"][option("-d")]
    query = option("-c")
    if query is None:
        sys.stdin.read()
        state["dbs"][option("-d")] = state["backup"]; save()
    elif "information_schema.tables" in query:
        if state.get("fail_counts_of") == option("-d"):
            sys.exit("ERROR: permission denied")
        for name, rows in sorted(db["tables"].items()):
            print(f"{name}\t{rows}")
    elif "alembic_version" in query:
        if db["alembic"] is None:
            sys.exit("ERROR: relation alembic_version does not exist")
        print(db["alembic"])
'''

FAKE_RCLONE = r'''#!{python}
"""Enough of rclone for these scripts: each remote is a plain folder."""
import configparser, fnmatch, filecmp, os, shutil, sys, time
args = [a for a in sys.argv[1:]]
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write("rclone " + " ".join(args) + "\n")
flags_with_values = {"--tpslimit", "--transfers", "--checkers", "--retries", "--low-level-retries",
                     "--min-age", "--include"}
options, words, i = {}, [], 0
while i < len(args):
    if args[i] in flags_with_values:
        options[args[i]] = args[i + 1]; i += 2
    elif args[i].startswith("--"):
        options[args[i]] = True; i += 1
    else:
        words.append(args[i]); i += 1
conf = configparser.ConfigParser()
conf.read(os.environ["RCLONE_CONFIG"])
root = os.environ["FAKE_REMOTES"]
def where(spec):
    if ":" not in spec or spec.startswith("/"):
        return spec
    name, path = spec.split(":", 1)
    target = conf[name]["remote"] if conf.has_section(name) and "remote" in conf[name] else name
    base = target if target.startswith("/") else os.path.join(root, target.replace(":", "_"))
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, path) if path else base
command = words[0]
failing = os.environ.get("FAKE_RCLONE_FAIL", "").split(",")
if command in failing or (command == "lsf" and "--dirs-only" in options and "lsf-dirs" in failing) \
        or (command == "lsf" and "--min-age" in options and "lsf-old" in failing):
    sys.exit(f"fake rclone: {command} failed")
if command == "obscure":
    print("obscured-" + str(abs(hash(sys.stdin.read())))[:12])
elif command == "mkdir":
    os.makedirs(where(words[1]), exist_ok=True)
elif command == "listremotes":
    for name in conf.sections():
        print(f"{name}:" + (" " * 4 + conf[name].get("type", "") if "--long" in options else ""))
elif command == "copyto":
    os.makedirs(os.path.dirname(where(words[2])), exist_ok=True)
    shutil.copy2(where(words[1]), where(words[2]))
elif command == "copy":
    if "copy" in os.environ.get("FAKE_RCLONE_PARTIAL", ""):
        os.makedirs(where(words[2]), exist_ok=True)
        first = sorted(os.listdir(where(words[1])))[0]
        shutil.copy2(os.path.join(where(words[1]), first), os.path.join(where(words[2]), first))
        sys.exit("fake rclone: the upload broke off")
    shutil.copytree(where(words[1]), where(words[2]), dirs_exist_ok=True)
elif command == "moveto" and os.path.isdir(where(words[1])):
    os.rename(where(words[1]), where(words[2]))
elif command == "sync":
    source, target = where(words[1]), where(words[2])
    shutil.copytree(source, target, dirs_exist_ok=True)
    for name in set(os.listdir(target)) - set(os.listdir(source)):
        os.remove(os.path.join(target, name))
elif command == "delete":
    base, cutoff = where(words[1]), time.time() - int(options["--min-age"].rstrip("d")) * 86400
    for name in os.listdir(base):
        full = os.path.join(base, name)
        if fnmatch.fnmatch(name, options.get("--include", "*")) and os.path.getmtime(full) < cutoff:
            os.remove(full)
elif command == "lsf" and "--files-only" in options:
    base = where(words[1])
    cutoff = time.time() - int(options.get("--min-age", "0d").rstrip("d")) * 86400
    for name in sorted(os.listdir(base)):
        full = os.path.join(base, name)
        if (os.path.isfile(full) and fnmatch.fnmatch(name, options.get("--include", "*"))
                and ("--min-age" not in options or os.path.getmtime(full) < cutoff)):
            print(name)
elif command == "lsf":
    base = where(words[1])
    for name in sorted(os.listdir(base)):
        if os.path.isdir(os.path.join(base, name)):
            print(name + "/")
elif command == "deletefile":
    os.remove(where(words[1]))
elif command == "purge":
    shutil.rmtree(where(words[1]))
elif command == "cryptcheck":
    local, remote = where(words[1]), where(words[2])
    if "--one-way" not in options and set(os.listdir(local)) != set(os.listdir(remote)):
        sys.exit("cryptcheck: the file sets differ")
    for name in os.listdir(local):
        if not filecmp.cmp(os.path.join(local, name), os.path.join(remote, name), shallow=False):
            sys.exit(f"{name}: differs")
else:
    sys.exit(f"fake rclone: no {command}")
'''


def write_fake(path: Path, text: str):
    path.write_text(text.replace("{python}", sys.executable))
    path.chmod(0o755)


class Box:
    """A pretend build node: F:, Coolify's folder, rclone's config and the fakes."""

    def __init__(self, tmp: Path, real_rclone: bool = False):
        self.tmp = tmp
        self.backups = tmp / "F" / "APEX-backups"
        self.coolify = tmp / "coolify"
        self.state_dir = tmp / "state"
        self.conf = tmp / "etc" / "rclone.conf"
        self.remotes = tmp / "remotes"
        self.drive = self.remotes / "gdrive_APEX-offsite"  # the fake gdrive:APEX-offsite
        self.log = tmp / "calls.log"
        self.fake_state = tmp / "fake-state.json"
        self.bin = tmp / "bin"
        for folder in (self.backups / "env", self.coolify / "source", self.coolify / "ssh" / "keys",
                       self.coolify / "services" / "abc", self.coolify / "applications" / "big",
                       self.conf.parent, self.remotes, self.bin):
            folder.mkdir(parents=True, exist_ok=True)
        (self.coolify / "source" / ".env").write_text("APP_KEY=base64:test-key\n")
        (self.coolify / "ssh" / "keys" / "id.root@host.docker.internal").write_text("KEY\n")
        (self.coolify / "services" / "abc" / "docker-compose.yml").write_text("services: {}\n")
        (self.coolify / "services" / "abc" / ".env").write_text("SERVICE_PASSWORD=x\n")
        with open(self.coolify / "applications" / "big" / "build.tar", "wb") as big:
            big.truncate(2 * 1024 * 1024)  # over MAX_FILE_MB=1 below
        (self.coolify / "backups").mkdir()  # not a config folder: never taken
        (self.coolify / "backups" / "old.dmp").write_text("x")
        self.dump = self.backups / f"apex-{DAY}.dump"
        self.dump.write_bytes(b"PGDMP apex database")
        (self.backups / "env" / f".env-{DAY}").write_text("DATABASE_URL=postgresql://x\n")
        self.save({"live_db": "apex", "dbs": {"apex": {"tables": {"projects": 5, "tasks": 0},
                                                         "alembic": "f2c7d18a4e60"}},
                   "backup": {"tables": {"projects": 4, "tasks": 0}, "alembic": "f2c7d18a4e60"}})
        write_fake(self.bin / "docker", FAKE_DOCKER)
        for tool in ("psql", "pg_restore", "createdb", "dropdb"):
            write_fake(self.bin / tool, FAKE_PG)
        if not real_rclone:
            write_fake(self.bin / "rclone", FAKE_RCLONE)
            self.write_conf()

    def with_stacks(self):
        """Listmonk and Plausible set up and running, each started from its own folder."""
        dirs = {}
        for stack in ("listmonk", "plausible"):
            folder = self.tmp / "repo" / "infra" / stack
            folder.mkdir(parents=True)
            (folder / ".env").write_text(f"DB_PASSWORD={stack}-secret\n")
            dirs[f"{stack}-db"] = str(folder)
        self.save({**self.state(), "stack_dirs": dirs,
                   "stacks": {"listmonk": {"db": ["listmonk-db"], "listmonk": ["listmonk-app"]},
                              "plausible": {"db": ["plausible-db"], "events_db": ["plausible-events"]}},
                   "uploads": {"logo.png": "a picture"},
                   "events_tables": {"events_v2": 5000, "sessions_v2": 300, "schema_migrations": 1}})
        return self

    def save(self, state):
        self.fake_state.write_text(json.dumps(state))

    def state(self) -> dict:
        return json.loads(self.fake_state.read_text())

    def write_conf(self, offsite_type="crypt"):
        self.conf.write_text(
            "[gdrive]\ntype = drive\nscope = drive.file\n\n"
            f"[apex-offsite]\ntype = {offsite_type}\nremote = gdrive:APEX-offsite\n\n"
            f"[apex-local]\ntype = crypt\nremote = {self.backups / 'coolify'}\n")
        self.conf.chmod(0o600)

    def env(self, **extra) -> dict:
        return {**os.environ, "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                "APEX_BACKUP_ALLOW_USER": "1", "APEX_BACKUP_SETTINGS": str(self.tmp / "none.env"),
                "BACKUP_DAY": DAY,  # the day these tests started on, also when they run past midnight
                "BACKUP_FOLDER": str(self.backups), "COOLIFY_DATA": str(self.coolify),
                "RCLONE_CONFIG": str(self.conf), "STATE_DIR": str(self.state_dir),
                "MAX_FILE_MB": "1", "FAKE_STATE": str(self.fake_state), "FAKE_LOG": str(self.log),
                "FAKE_REMOTES": str(self.remotes), "APEX_DB_CONTAINER": "apexdb",
                "LOCAL_FOLDER": str(self.backups / "coolify"), **extra}

    def run(self, script: Path, *args, **extra) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(script), *args], env=self.env(**extra),
                              capture_output=True, text=True, timeout=120)

    def status(self, name="offsite.json") -> dict:
        return json.loads((self.state_dir / name).read_text())


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


def archive_names(path: Path) -> list[str]:
    with tarfile.open(path) as archive:
        return archive.getnames()


# ── The nightly off-site step ─────────────────────────────────────

def test_a_full_run(box):
    done = box.run(OFFSITE)
    assert done.returncode == 0, done.stderr
    day = box.drive / DAY
    assert sorted(p.name for p in day.iterdir()) == sorted(
        ["SHA256SUMS", f"apex-{DAY}.dump", f"coolify-{DAY}.tar.gz", f".env-{DAY}"])
    names = archive_names(day / f"coolify-{DAY}.tar.gz")
    assert "coolify-db.dump" in names and "data/source/.env" in names
    assert "data/ssh/keys/id.root@host.docker.internal" in names
    assert "data/services/abc/docker-compose.yml" in names
    assert "data/applications/big/build.tar" not in names  # over the size limit, only listed
    assert not any(name.startswith("data/backups") for name in names)
    with tarfile.open(day / f"coolify-{DAY}.tar.gz") as archive:
        skipped = archive.extractfile("SKIPPED-LARGE-FILES.txt").read().decode()
    assert "applications/big/build.tar" in skipped
    # The Coolify archive is on F: too, through the encrypted local remote
    assert (box.backups / "coolify" / f"coolify-{DAY}.tar.gz").exists()
    status = box.status()
    assert status["result"] == "ok" and status["day"] == DAY
    assert {f["name"] for f in status["files"]} >= {f"apex-{DAY}.dump", "SHA256SUMS"}
    assert stat.S_IMODE((box.state_dir / "offsite.json").stat().st_mode) == 0o644
    # The work folder is gone, and nothing secret was printed
    assert not list(box.state_dir.glob("work.*"))
    assert "APP_KEY" not in done.stdout + done.stderr and "base64:" not in done.stdout + done.stderr


def test_the_checksums_match_the_files(box):
    assert box.run(OFFSITE).returncode == 0
    check = subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=box.drive / DAY,
                           capture_output=True, text=True)
    assert check.returncode == 0, check.stdout


def test_refuses_a_remote_that_is_not_encrypted(box):
    box.write_conf(offsite_type="drive")
    done = box.run(OFFSITE)
    assert done.returncode == 1
    assert "apex-offsite is drive, not crypt" in done.stderr
    assert not (box.drive / DAY).exists()
    assert box.status()["result"] == "failed"
    assert "docker" not in box.log.read_text()  # stopped before reading anything


def test_refuses_an_rclone_config_others_can_read(box):
    box.conf.chmod(0o640)
    done = box.run(OFFSITE)
    assert done.returncode == 1 and "chmod 600" in done.stderr


def test_refuses_an_old_dump(box):
    old = time.time() - 30 * 3600
    os.utime(box.dump, (old, old))
    done = box.run(OFFSITE)
    assert done.returncode == 1
    assert "30 hours old" in box.status()["message"]
    assert not (box.drive / DAY).exists()


def test_no_dump_at_all(box):
    box.dump.unlink()
    done = box.run(OFFSITE)
    assert done.returncode == 1 and "no database dump" in box.status()["message"]


def test_the_env_copy_can_be_left_out(box):
    assert box.run(OFFSITE, INCLUDE_ENV_COPY="0").returncode == 0
    assert not (box.drive / DAY / f".env-{DAY}").exists()


def test_a_failed_coolify_dump_fails_the_run(box):
    box.save({**box.state(), "fail_pg_dump": True})
    done = box.run(OFFSITE)
    assert done.returncode != 0
    status = box.status()
    assert status["result"] == "failed" and "dumping Coolify's database" in status["message"]
    assert not (box.drive / DAY).exists()


def test_too_big_an_upload_is_not_sent(box):
    with open(box.dump, "ab") as dump:
        dump.truncate(3 * 1024 * 1024)
    done = box.run(OFFSITE, MAX_UPLOAD_MB="1")
    assert done.returncode == 1 and "over MAX_UPLOAD_MB" in box.status()["message"]
    assert not (box.drive / DAY).exists()


def test_a_rerun_with_another_dump_leaves_one_dump(box):
    yesterday = box.backups / "apex-2026-12-23.dump"
    yesterday.write_bytes(b"PGDMP older")
    box.dump.rename(box.backups / "apex-later.dump")  # only yesterday's is there at first
    os.utime(yesterday, (time.time() - 3600,) * 2)
    later = box.backups / "apex-later.dump"
    os.utime(later, (time.time() - 7200,) * 2)
    assert box.run(OFFSITE).returncode == 0
    assert (box.drive / DAY / "apex-2026-12-23.dump").exists()
    os.utime(later, None)  # now the newest
    done = box.run(OFFSITE)
    assert done.returncode == 0, done.stderr
    dumps = sorted(p.name for p in (box.drive / DAY).glob("apex-*.dump"))
    assert dumps == ["apex-later.dump"]
    assert box.run(RESTORE).returncode == 0


def test_a_broken_upload_keeps_the_earlier_day_whole(box):
    assert box.run(OFFSITE).returncode == 0
    before = {p.name: p.read_bytes() for p in (box.drive / DAY).iterdir()}
    box.dump.write_bytes(b"PGDMP a newer database")
    done = box.run(OFFSITE, FAKE_RCLONE_PARTIAL="copy")
    assert done.returncode != 0
    assert {p.name: p.read_bytes() for p in (box.drive / DAY).iterdir()} == before
    assert box.status()["result"] == "failed"
    assert box.run(RESTORE).returncode == 0
    # The next good run tidies the side folder and publishes the new set
    assert box.run(OFFSITE).returncode == 0
    assert (box.drive / DAY / f"apex-{DAY}.dump").read_bytes() == b"PGDMP a newer database"
    assert sorted(p.name for p in box.drive.iterdir()) == [DAY]


def test_a_stop_between_the_two_moves_is_repaired(box):
    assert box.run(OFFSITE).returncode == 0
    (box.drive / DAY).rename(box.drive / f"{DAY}.old")  # as if stopped right after the first move
    assert box.run(OFFSITE).returncode == 0
    assert sorted(p.name for p in box.drive.iterdir()) == [DAY]
    assert box.run(RESTORE).returncode == 0


def test_an_interrupted_day_is_put_back_on_a_later_day(box):
    box.drive.mkdir(parents=True)
    old = box.drive / "2026-12-20.old"  # stopped between its two moves on Dec 20
    old.mkdir()
    (old / "SHA256SUMS").write_text("")
    (box.drive / "2026-12-21.partial").mkdir()  # a broken upload on Dec 21
    assert box.run(OFFSITE).returncode == 0
    assert sorted(p.name for p in box.drive.iterdir()) == sorted(["2026-12-20", DAY])
    assert (box.drive / "2026-12-20" / "SHA256SUMS").exists()


def test_a_missing_app_key_fails_the_run(box):
    (box.coolify / "source" / ".env").unlink()
    done = box.run(OFFSITE)
    assert done.returncode == 1 and "APP_KEY" in box.status()["message"]
    assert not (box.drive / DAY).exists()
    assert box.run(OFFSITE, ALLOW_NO_APP_KEY="1").returncode == 0


def test_an_empty_app_key_file_fails_the_run(box):
    (box.coolify / "source" / ".env").write_text("")
    assert box.run(OFFSITE).returncode == 1


def test_linked_config_files_are_kept_as_their_contents(box):
    real = box.tmp / "elsewhere.env"
    real.write_text("APP_KEY=base64:linked\n")
    (box.coolify / "source" / ".env").unlink()
    (box.coolify / "source" / ".env").symlink_to(real)
    assert box.run(OFFSITE).returncode == 0
    with tarfile.open(box.drive / DAY / f"coolify-{DAY}.tar.gz") as archive:
        member = archive.getmember("data/source/.env")
        assert member.isfile()
        assert archive.extractfile(member).read() == b"APP_KEY=base64:linked\n"


# ── Listmonk and Plausible ────────────────────────────────────────

def members(path: Path) -> dict[str, bytes]:
    with tarfile.open(path) as archive:
        return {m.name: archive.extractfile(m).read() for m in archive.getmembers() if m.isfile()}


def test_the_stacks_are_backed_up(box):
    box.with_stacks()
    done = box.run(OFFSITE)
    assert done.returncode == 0, done.stderr
    day = box.drive / DAY
    assert {f"listmonk-{DAY}.tar.gz", f"plausible-{DAY}.tar.gz"} <= {p.name for p in day.iterdir()}
    listmonk = members(day / f"listmonk-{DAY}.tar.gz")
    assert listmonk["db.dump"] == b"PGDMP listmonk-db"
    assert listmonk[".env"] == b"DB_PASSWORD=listmonk-secret\n"
    with tarfile.open(fileobj=io.BytesIO(listmonk["uploads.tar"])) as uploads:
        assert uploads.extractfile("./logo.png").read() == b"a picture"
    plausible = members(day / f"plausible-{DAY}.tar.gz")
    assert plausible["db.dump"] == b"PGDMP plausible-db"
    assert plausible[".env"] == b"DB_PASSWORD=plausible-secret\n"
    assert plausible["events/events_v2.native"] == b"NATIVE plausible_events_db.events_v2"
    assert plausible["events/events_v2.sql"] == b"CREATE TABLE plausible_events_db.events_v2\n"
    assert plausible["events/ROWS.tsv"] == b"events_v2\t5000\nsessions_v2\t300\nschema_migrations\t1\n"
    assert "events/tables.txt" not in plausible
    # Each with its own database user, and on F: too
    calls = box.log.read_text()
    assert "exec listmonk-db pg_dump --format=custom --no-acl --no-owner --username=listmonk listmonk" in calls
    assert "exec plausible-db pg_dump --format=custom --no-acl --no-owner --username=plausible plausible_db" in calls
    assert {p.name for p in (box.backups / "coolify").iterdir()} == {
        f"coolify-{DAY}.tar.gz", f"listmonk-{DAY}.tar.gz", f"plausible-{DAY}.tar.gz"}
    status = box.status()
    assert status["result"] == "ok" and "not set up" not in status["message"]
    assert {f"listmonk-{DAY}.tar.gz", f"plausible-{DAY}.tar.gz"} <= {f["name"] for f in status["files"]}
    assert "secret" not in done.stdout + done.stderr
    assert box.run(RESTORE).returncode == 0


def test_stacks_that_are_not_set_up_are_named_in_the_status(box):
    done = box.run(OFFSITE)
    assert done.returncode == 0, done.stderr
    assert not list((box.drive / DAY).glob("listmonk-*")) and not list((box.drive / DAY).glob("plausible-*"))
    assert "not set up on this PC, so not backed up: listmonk plausible" in box.status()["message"]


def test_a_stack_that_is_set_up_but_stopped_fails_the_run(box):
    box.with_stacks()
    box.save({**box.state(), "stopped": ["plausible-events"]})
    done = box.run(OFFSITE)
    assert done.returncode == 1
    status = box.status()
    assert status["result"] == "failed" and "plausible stack's events_db is not running" in status["message"]
    assert not (box.drive / DAY).exists()
    # Left out on purpose, the rest goes
    done = box.run(OFFSITE, STACKS="listmonk")
    assert done.returncode == 0, done.stderr
    assert (box.drive / DAY / f"listmonk-{DAY}.tar.gz").exists()
    assert not (box.drive / DAY / f"plausible-{DAY}.tar.gz").exists()
    assert "not set up" not in box.status()["message"]


def test_no_stacks_at_all(box):
    box.with_stacks()
    assert box.run(OFFSITE, STACKS="").returncode == 0
    assert sorted(p.name for p in (box.drive / DAY).glob("*.tar.gz")) == [f"coolify-{DAY}.tar.gz"]
    assert "exec listmonk" not in box.log.read_text()


def test_an_unknown_stack_is_refused_before_anything_is_read(box):
    done = box.run(OFFSITE, STACKS="listmonk ghost")
    assert done.returncode == 1 and "STACKS names ghost" in done.stderr
    assert "docker" not in box.log.read_text()


def test_a_failed_stack_dump_fails_the_run(box):
    box.with_stacks()
    box.save({**box.state(), "fail_pg_dump_of": "listmonk-db"})
    done = box.run(OFFSITE)
    assert done.returncode != 0
    status = box.status()
    assert status["result"] == "failed" and "backing up the listmonk stack" in status["message"]
    assert not (box.drive / DAY).exists()


def test_a_stack_set_up_only_in_part_fails_the_run(box):
    box.with_stacks()
    state = box.state()
    state["stacks"]["listmonk"].pop("listmonk")
    box.save(state)
    done = box.run(OFFSITE)
    assert done.returncode == 1 and "the listmonk stack has no listmonk container" in box.status()["message"]


def test_two_containers_of_one_service_fail_the_run(box):
    box.with_stacks()
    state = box.state()
    state["stacks"]["plausible"]["db"].append("plausible-db-2")
    box.save(state)
    done = box.run(OFFSITE)
    assert done.returncode == 1 and "more than one db container" in box.status()["message"]


def test_clickhouse_without_tables_fails_the_run(box):
    box.with_stacks()
    box.save({**box.state(), "events_tables": {}})
    done = box.run(OFFSITE)
    assert done.returncode == 1 and "has no tables" in box.status()["message"]


def test_an_odd_clickhouse_table_name_never_reaches_a_query(box):
    box.with_stacks()
    box.save({**box.state(), "events_tables": {"events_v2": 1, "x; DROP TABLE events_v2": 0}})
    done = box.run(OFFSITE)
    assert done.returncode == 1 and "unexpected name" in box.status()["message"]
    assert "DROP" not in box.log.read_text()


def test_the_stacks_env_can_be_left_out(box):
    box.with_stacks()
    assert box.run(OFFSITE, INCLUDE_ENV_COPY="0").returncode == 0
    for stack in ("listmonk", "plausible"):
        assert ".env" not in members(box.drive / DAY / f"{stack}-{DAY}.tar.gz")


@pytest.mark.parametrize("how", ["missing", "empty"])
def test_a_stack_without_its_env_fails_the_run(box, how):
    box.with_stacks()
    env = box.tmp / "repo" / "infra" / "plausible" / ".env"
    if how == "missing":
        env.unlink()
    else:
        env.write_text("")
    done = box.run(OFFSITE)
    assert done.returncode == 1 and "plausible stack's .env is missing or empty" in box.status()["message"]
    assert not (box.drive / DAY).exists()


def test_a_linked_stack_env_is_kept_as_its_contents(box):
    box.with_stacks()
    real = box.tmp / "plausible-real.env"
    real.write_text("SECRET_KEY_BASE=linked\n")
    env = box.tmp / "repo" / "infra" / "plausible" / ".env"
    env.unlink()
    env.symlink_to(real)
    assert box.run(OFFSITE).returncode == 0
    assert members(box.drive / DAY / f"plausible-{DAY}.tar.gz")[".env"] == b"SECRET_KEY_BASE=linked\n"


def test_a_stack_taken_down_with_its_volumes_left_fails_the_run(box):
    box.save({**box.state(), "volumes": {"plausible": ["plausible_db", "plausible_events"]}})
    done = box.run(OFFSITE)
    assert done.returncode == 1
    assert "the plausible stack has its data volumes but no db container" in box.status()["message"]


def test_plausible_without_its_visits_table_fails_the_run(box):
    box.with_stacks()
    box.save({**box.state(), "events_tables": {"sessions_v2": 3}})
    done = box.run(OFFSITE)
    assert done.returncode == 1 and "no events_v2 table" in box.status()["message"]


def test_old_stack_archives_on_f_are_removed(box):
    box.with_stacks()
    old = box.backups / "coolify" / "plausible-2026-11-01.tar.gz"
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_bytes(b"old")
    os.utime(old, (time.time() - 30 * 86400,) * 2)
    assert box.run(OFFSITE).returncode == 0
    assert not old.exists()
    assert (box.backups / "coolify" / f"plausible-{DAY}.tar.gz").exists()
    # Also for a stack left out now: its old days still go
    old.write_bytes(b"old")
    os.utime(old, (time.time() - 30 * 86400,) * 2)
    assert box.run(OFFSITE, STACKS="listmonk").returncode == 0
    assert not old.exists()


def test_the_newest_archive_of_a_stack_always_stays_on_f(box):
    folder = box.backups / "coolify"
    folder.mkdir(parents=True, exist_ok=True)
    for day in ("2026-11-01", "2026-11-02"):  # a stack no longer backed up: only old archives
        (folder / f"listmonk-{day}.tar.gz").write_bytes(b"old")
        os.utime(folder / f"listmonk-{day}.tar.gz", (time.time() - 40 * 86400,) * 2)
    assert box.run(OFFSITE, STACKS="").returncode == 0
    assert sorted(p.name for p in folder.glob("listmonk-*")) == ["listmonk-2026-11-02.tar.gz"]


def test_a_stack_with_containers_but_no_db_fails_the_run(box):
    box.with_stacks()
    state = box.state()
    state["stacks"]["plausible"].pop("db")
    box.save(state)
    done = box.run(OFFSITE)
    assert done.returncode == 1
    assert "the plausible stack has containers but no db container" in box.status()["message"]
    assert "such as STACKS=listmonk" in box.status()["message"]


def test_rows_are_counted_before_they_are_read(box):
    box.with_stacks()
    assert box.run(OFFSITE).returncode == 0
    calls = box.log.read_text()
    assert (calls.index("SELECT count() FROM plausible_events_db.events_v2")
            < calls.index("SELECT * FROM plausible_events_db.events_v2"))


def test_one_offsite_run_at_a_time(box):
    assert box.run(OFFSITE).returncode == 0
    before = (box.state_dir / "offsite.json").read_text()
    holder = subprocess.Popen(["flock", str(box.state_dir / "offsite.lock"), "sleep", "30"])
    try:
        for _ in range(50):
            if subprocess.run(["flock", "-n", str(box.state_dir / "offsite.lock"),
                               "true"]).returncode != 0:
                break
            time.sleep(0.1)
        box.log.write_text("")
        done = box.run(OFFSITE)
        assert done.returncode == 1 and "another run is going" in done.stderr
        assert (box.state_dir / "offsite.json").read_text() == before
        assert "docker" not in box.log.read_text()
    finally:
        holder.kill()
        holder.wait()


def test_a_failed_listing_is_not_a_success(box):
    assert box.run(OFFSITE).returncode == 0
    done = box.run(OFFSITE, FAKE_RCLONE_FAIL="lsf-dirs")  # the listing of Drive's days
    assert done.returncode != 0
    status = box.status()
    assert status["result"] == "failed" and "tidying an earlier unfinished upload" in status["message"]
    assert (box.drive / DAY / "SHA256SUMS").exists()  # the earlier day stays
    # A failed listing of F: fails the run as well, before anything goes to Drive, also when
    # only the listing of old archives fails
    for failing in ("lsf", "lsf-old"):
        done = box.run(OFFSITE, FAKE_RCLONE_FAIL=failing)
        assert done.returncode != 0 and "removing old stack archives" in box.status()["message"]


def test_a_stop_from_systemd_is_recorded(box):
    assert box.run(OFFSITE).returncode == 0
    assert box.status()["result"] == "ok"
    box.save({**box.state(), "hang_pg_dump": True})
    run = subprocess.Popen(["bash", str(OFFSITE)], env=box.env(), stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, text=True)
    for _ in range(100):
        if box.log.exists() and box.log.read_text().count("pg_dump") >= 2:
            break
        time.sleep(0.1)
    run.terminate()
    _, err = run.communicate(timeout=90)
    assert run.returncode != 0
    status = box.status()
    assert status["result"] == "failed" and "SIGTERM" in status["message"]
    assert not list(box.state_dir.glob("work.*"))


def test_old_days_are_removed_but_the_newest_stay(box):
    box.drive.mkdir(parents=True)
    for day in ("2026-01-01", "2026-01-02", "2026-01-03", "notes"):
        (box.drive / day).mkdir()
    done = box.run(OFFSITE, BACKUP_DAY="2026-12-24", OFFSITE_KEEP_AT_LEAST="2")
    assert done.returncode == 0, done.stderr
    left = sorted(p.name for p in box.drive.iterdir())
    # today and the newest old one (keep at least 2); a folder that is not a day is never touched
    assert left == ["2026-01-03", "2026-12-24", "notes"]
    assert box.status()["pruned"] == ["2026-01-02", "2026-01-01"]


def test_a_young_old_day_stays(box):
    box.drive.mkdir(parents=True)
    (box.drive / "2026-12-20").mkdir()
    assert box.run(OFFSITE, BACKUP_DAY="2026-12-24", OFFSITE_KEEP_AT_LEAST="0").returncode == 0
    assert (box.drive / "2026-12-20").exists()


def test_old_coolify_archives_on_f_are_removed(box):
    local = box.backups / "coolify"
    local.mkdir()
    old = local / "coolify-2026-11-01.tar.gz"
    old.write_text("old")
    os.utime(old, (time.time() - 20 * 86400,) * 2)
    keep = local / "something-else"
    keep.write_text("x")
    os.utime(keep, (time.time() - 20 * 86400,) * 2)
    assert box.run(OFFSITE).returncode == 0
    assert not old.exists() and keep.exists()


# ── Setup ─────────────────────────────────────────────────────────

def test_setup_adds_both_encrypted_remotes_once(box):
    box.conf.write_text("[gdrive]\ntype = drive\nscope = drive.file\n")
    done = box.run(SETUP)
    assert done.returncode == 0, done.stderr
    text = box.conf.read_text()
    assert "[apex-offsite]\ntype = crypt\nremote = gdrive:APEX-offsite" in text
    assert f"[apex-local]\ntype = crypt\nremote = {box.backups / 'coolify'}" in text
    assert stat.S_IMODE(box.conf.stat().st_mode) == 0o600
    # The passwords are in the file only, never printed
    password = next(line for line in text.splitlines() if line.startswith("password = "))
    assert password.split(" = ")[1] not in done.stdout + done.stderr
    # A second run changes nothing: new passwords would lock out the old backups
    again = box.run(SETUP)
    assert again.returncode == 1 and "already exists" in again.stderr
    assert box.conf.read_text() == text


def test_setup_needs_the_drive_remote_first(box):
    box.conf.write_text("")
    done = box.run(SETUP)
    assert done.returncode == 1 and "no Google Drive remote named gdrive" in done.stderr


# ── The restore test ──────────────────────────────────────────────

@pytest.fixture
def backed_up(box):
    assert box.run(OFFSITE).returncode == 0
    box.log.write_text("")
    return box


def test_restore_test_passes(backed_up):
    box = backed_up
    done = box.run(RESTORE)
    assert done.returncode == 0, done.stdout + done.stderr
    assert f"PASSED: the off-site backup from {DAY} restores." in done.stdout
    calls = box.log.read_text()
    assert "pg_restore -U apex --no-owner --no-acl --exit-on-error -d apex_restore_test" in calls
    assert "docker exec -i coolify-db pg_restore --list" in calls
    # The live database is only read, and the scratch one is gone afterwards
    assert "-d apex " not in calls.replace("-d apex -c", "")
    assert not any(line.startswith(("pg_restore", "createdb", "dropdb")) and " apex\n" in line + "\n"
                   for line in calls.splitlines())
    assert "apex_restore_test" not in box.state()["dbs"]
    result = box.status("restore-test.json")
    assert result["result"] == "passed" and result["tables"] == 2 and result["rows"] == 4
    assert not list(box.state_dir.glob("restore.*"))


def test_restore_test_notes_missing_stacks(backed_up):
    done = backed_up.run(RESTORE)
    assert done.returncode == 0
    assert "note there is no listmonk archive" in done.stdout and "note there is no plausible archive" in done.stdout
    assert backed_up.status("restore-test.json")["stacks"] == 0


@pytest.fixture
def stacks_backed_up(box):
    box.with_stacks()
    assert box.run(OFFSITE).returncode == 0
    box.log.write_text("")
    return box


def rewrite(box, archive_name: str, drop: str = "", changed: dict[str, bytes] | None = None):
    """The archive on Drive without one of its files, or with files changed, with SHA256SUMS
    made to match."""
    folder = box.drive / DAY
    kept = {name: body for name, body in members(folder / archive_name).items() if name != drop}
    kept.update(changed or {})
    with tarfile.open(folder / archive_name, "w:gz") as archive:
        for name, body in kept.items():
            info = tarfile.TarInfo(name)
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))
    names = sorted(p.name for p in folder.iterdir() if p.name != "SHA256SUMS")
    (folder / "SHA256SUMS").write_text(subprocess.run(["sha256sum", *names], cwd=folder,
                                                      capture_output=True, text=True).stdout)


def test_restore_test_checks_the_stacks(stacks_backed_up):
    box = stacks_backed_up
    done = box.run(RESTORE)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "ok   listmonk's database dump reads" in done.stdout
    assert "ok   plausible's database dump reads" in done.stdout
    assert f"ok   listmonk-{DAY}.tar.gz holds Listmonk's uploads (1 files)" in done.stdout
    assert f"ok   plausible-{DAY}.tar.gz holds 3 ClickHouse tables, 5000 events" in done.stdout
    calls = box.log.read_text()
    # Only read, in each stack's own Postgres; nothing else of the stacks is run
    assert "docker exec -i listmonk-db pg_restore --list" in calls
    assert "docker exec -i plausible-db pg_restore --list" in calls
    assert "pg_dump" not in calls and "clickhouse-client" not in calls
    assert box.status("restore-test.json")["stacks"] == 2


def test_restore_test_notes_a_stack_db_that_is_not_running(stacks_backed_up):
    box = stacks_backed_up
    box.save({**box.state(), "stopped": ["listmonk-db"]})
    done = box.run(RESTORE)
    assert done.returncode == 0, done.stdout
    assert "note listmonk's database dump was not read" in done.stdout


@pytest.mark.parametrize("stack, drop, why", [
    ("listmonk", "db.dump", "has no database dump"),
    ("listmonk", "uploads.tar", "has no uploads"),
    ("plausible", "events/ROWS.tsv", "has no visits"),
    ("plausible", "events/events_v2.native", "lacks the rows or the make-up of the table events_v2"),
])
def test_restore_test_fails_on_an_incomplete_stack_archive(stacks_backed_up, stack, drop, why):
    rewrite(stacks_backed_up, f"{stack}-{DAY}.tar.gz", drop)
    done = stacks_backed_up.run(RESTORE)
    assert done.returncode == 1
    assert why in done.stdout and "PASSED" not in done.stdout


def test_restore_test_fails_without_plausibles_visits_table(stacks_backed_up):
    rewrite(stacks_backed_up, f"plausible-{DAY}.tar.gz", changed={"events/ROWS.tsv": b"sessions_v2\t300\n"})
    done = stacks_backed_up.run(RESTORE)
    assert done.returncode == 1 and "has no events_v2" in done.stdout


def test_restore_test_fails_when_it_cannot_look_for_a_stacks_postgres(stacks_backed_up):
    box = stacks_backed_up
    box.save({**box.state(), "fail_ps": True})
    done = box.run(RESTORE)
    assert done.returncode == 1 and "could not look for listmonk's Postgres" in done.stdout


def test_restore_test_fails_with_two_running_stack_databases(stacks_backed_up):
    box = stacks_backed_up
    state = box.state()
    state["stacks"]["plausible"]["db"].append("plausible-db-2")
    box.save(state)
    done = box.run(RESTORE)
    assert done.returncode == 1 and "more than one plausible db container is running" in done.stdout


def test_restore_test_fails_on_a_missing_row_count(stacks_backed_up):
    rewrite(stacks_backed_up, f"plausible-{DAY}.tar.gz",
            changed={"events/ROWS.tsv": b"events_v2\t\nsessions_v2\t300\nschema_migrations\t1\n"})
    done = stacks_backed_up.run(RESTORE)
    assert done.returncode == 1 and "no row count for events_v2" in done.stdout


def test_restore_test_reads_a_last_line_without_a_newline(stacks_backed_up):
    rewrite(stacks_backed_up, f"plausible-{DAY}.tar.gz",
            changed={"events/ROWS.tsv": b"sessions_v2\t300\nschema_migrations\t1\nevents_v2\t"})
    done = stacks_backed_up.run(RESTORE)
    assert done.returncode == 1 and "no row count for events_v2" in done.stdout


def test_restore_test_fails_on_an_empty_create_statement(stacks_backed_up):
    rewrite(stacks_backed_up, f"plausible-{DAY}.tar.gz", changed={"events/events_v2.sql": b""})
    done = stacks_backed_up.run(RESTORE)
    assert done.returncode == 1 and "no CREATE statement for events_v2" in done.stdout


def test_restore_test_fails_on_an_empty_rows_file(stacks_backed_up):
    rewrite(stacks_backed_up, f"plausible-{DAY}.tar.gz", changed={"events/events_v2.native": b""})
    done = stacks_backed_up.run(RESTORE)
    assert done.returncode == 1
    assert "empty rows file for events_v2, which had 5000 rows" in done.stdout


def test_restore_test_keep_leaves_the_scratch_database(backed_up):
    done = backed_up.run(RESTORE, "--keep", DAY)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "apex_restore_test" in backed_up.state()["dbs"]
    assert list(backed_up.state_dir.glob("restore.*"))


def test_restore_test_fails_on_a_changed_file(backed_up):
    with open(backed_up.drive / DAY / f"apex-{DAY}.dump", "ab") as dump:
        dump.write(b"changed")
    done = backed_up.run(RESTORE)
    assert done.returncode == 1 and "does not match SHA256SUMS" in done.stderr


def test_restore_test_fails_when_a_table_is_missing(backed_up):
    state = backed_up.state()
    state["dbs"]["apex"]["tables"]["ideas"] = 3
    backed_up.save(state)
    done = backed_up.run(RESTORE)
    assert done.returncode == 1
    assert "FAIL table ideas is in the live database but not in the backup" in done.stdout
    assert backed_up.status("restore-test.json")["result"] == "failed"


def test_restore_test_notes_an_empty_table_and_a_newer_migration(backed_up):
    state = backed_up.state()
    state["dbs"]["apex"]["tables"]["tasks"] = 7
    state["dbs"]["apex"]["alembic"] = "newer"
    backed_up.save(state)
    done = backed_up.run(RESTORE)
    assert done.returncode == 0, done.stdout
    assert "note table tasks is empty in the backup (7 rows live)" in done.stdout
    assert "a deploy since then?" in done.stdout


def test_restore_test_refuses_when_live_is_the_scratch_name(backed_up):
    backed_up.save({**backed_up.state(), "live_db": "apex_restore_test"})
    done = backed_up.run(RESTORE)
    assert done.returncode == 1 and "refusing" in done.stderr
    assert "createdb" not in backed_up.log.read_text()


def test_restore_test_needs_the_database_running(backed_up):
    backed_up.save({**backed_up.state(), "running": False})
    done = backed_up.run(RESTORE)
    assert done.returncode == 1 and "is not running" in done.stderr


def test_restore_test_records_an_early_failure_after_a_pass(backed_up):
    assert backed_up.run(RESTORE).returncode == 0
    assert backed_up.status("restore-test.json")["result"] == "passed"
    with open(backed_up.drive / DAY / f"coolify-{DAY}.tar.gz", "ab") as archive:
        archive.write(b"changed")
    assert backed_up.run(RESTORE).returncode == 1
    result = backed_up.status("restore-test.json")
    assert result["result"] == "failed" and "SHA256SUMS" in result["message"]


def test_restore_test_fails_when_the_live_counts_fail(backed_up):
    backed_up.save({**backed_up.state(), "fail_counts_of": "apex"})
    done = backed_up.run(RESTORE)
    assert done.returncode == 1 and "could not count the rows of the live database" in done.stderr
    assert "PASSED" not in done.stdout


def test_restore_test_runs_one_at_a_time(backed_up):
    backed_up.state_dir.mkdir(exist_ok=True)
    holder = subprocess.Popen(["flock", str(backed_up.state_dir / "restore-test.lock"),
                               "sleep", "30"])
    try:
        for _ in range(50):
            if subprocess.run(["flock", "-n", str(backed_up.state_dir / "restore-test.lock"),
                               "true"]).returncode != 0:
                break
            time.sleep(0.1)
        done = backed_up.run(RESTORE)
        assert done.returncode == 1 and "another apex-restore-test is running" in done.stderr
        assert "createdb" not in backed_up.log.read_text()
        result = backed_up.status("restore-test.json")
        assert result["result"] == "failed" and "another apex-restore-test" in result["message"]
    finally:
        holder.kill()
        holder.wait()


def test_restore_test_refuses_a_plain_sql_dump(backed_up):
    folder = backed_up.drive / DAY
    (folder / f"apex-{DAY}.dump").write_text("\\connect apex\ndrop table projects;\n")
    sums = subprocess.run(["sha256sum", f"apex-{DAY}.dump", f"coolify-{DAY}.tar.gz", f".env-{DAY}"],
                          cwd=folder, capture_output=True, text=True).stdout
    (folder / "SHA256SUMS").write_text(sums)
    done = backed_up.run(RESTORE)
    assert done.returncode == 1 and "not a custom-format dump" in done.stderr
    assert "psql -U apex -X -q -v ON_ERROR_STOP=1 -d apex_restore_test\n" not in backed_up.log.read_text()


def test_restore_test_bad_arguments(box):
    assert box.run(RESTORE, "--everything").returncode == 2


# ── With the real rclone, when it is installed ────────────────────

@pytest.mark.skipif(shutil.which("rclone") is None, reason="rclone is not installed")
def test_real_rclone_encrypts_everything_that_leaves(tmp_path):
    box = Box(tmp_path, real_rclone=True)
    drive = tmp_path / "drive"
    drive.mkdir()
    # A local folder stands in for Google Drive, so the setup script runs as it would
    box.conf.write_text(f"[gdrive]\ntype = alias\nremote = {drive}\n")
    box.conf.chmod(0o600)
    setup = box.run(SETUP, DRIVE_REMOTE="gdrive")
    assert setup.returncode == 1  # an alias is not a Drive remote: refused
    box.conf.write_text(f"[gdrive]\ntype = drive\n\n[fakedrive]\ntype = alias\nremote = {drive}\n")
    setup = box.run(SETUP)
    assert setup.returncode == 0, setup.stderr
    # Point the encrypted remote at the stand-in instead of Google
    box.conf.write_text(box.conf.read_text().replace("remote = gdrive:APEX-offsite",
                                                     "remote = fakedrive:APEX-offsite"))
    done = box.run(OFFSITE)
    assert done.returncode == 0, done.stderr
    again = box.run(OFFSITE)  # a rerun replaces the day through the side folders
    assert again.returncode == 0, again.stderr
    assert len([p for p in (drive / "APEX-offsite").iterdir()]) == 1
    stored = [p for p in (drive / "APEX-offsite").rglob("*") if p.is_file()]
    assert len(stored) == 4
    for path in stored:  # names and contents are encrypted
        assert DAY not in str(path) and "coolify" not in str(path) and "apex-" not in path.name
        assert b"PGDMP" not in path.read_bytes() and b"APP_KEY" not in path.read_bytes()
    local = [p for p in (box.backups / "coolify").rglob("*") if p.is_file()]
    assert len(local) == 1 and "coolify" not in local[0].name
    restore = box.run(RESTORE)
    assert restore.returncode == 0, restore.stdout + restore.stderr
    assert "PASSED" in restore.stdout


# ── The files themselves ──────────────────────────────────────────

@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck is not installed")
def test_shellcheck():
    done = subprocess.run(["shellcheck", *map(str, SCRIPTS)], capture_output=True, text=True)
    assert done.returncode == 0, done.stdout


def test_scripts_parse_and_are_executable():
    for script in SCRIPTS:
        assert subprocess.run(["bash", "-n", str(script)]).returncode == 0, script
        assert os.access(script, os.X_OK), script


def test_the_units():
    unit = (FOLDER / "apex-backup-offsite.service").read_text()
    assert "Type=oneshot" in unit and "ExecStart=/usr/local/bin/apex-backup-offsite" in unit
    drop_in = (FOLDER / "apex-backup.service.d" / "offsite.conf").read_text()
    assert "OnSuccess=apex-backup-offsite.service" in drop_in


def test_no_secrets_in_the_files():
    for path in FOLDER.rglob("*"):
        if path.is_file():
            text = path.read_text()
            assert "password = " not in text.replace("password = %s", ""), path
            assert "client_secret" not in text, path
