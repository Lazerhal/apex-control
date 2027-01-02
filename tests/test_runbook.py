"""RUNBOOK.md is followed when something is down, so what it names has to exist: a renamed service,
module, command or heading fails here instead of then. It runs none of the runbook's commands."""
import re
import subprocess
from pathlib import Path

import pytest

from src.supervisor import SERVICES

ROOT = Path(__file__).resolve().parent.parent
TEXT = (ROOT / "RUNBOOK.md").read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")
BLOCKS = re.findall(r"^ *```(\w*)\n(.*?)^ *```", TEXT, re.MULTILINE | re.DOTALL)
SHELL = [body for language, body in BLOCKS if language == "sh"]
CODE = "\n".join([body for _, body in BLOCKS]
                 + re.findall(r"`([^`\n]+)`", re.sub(r"^ *```.*?^ *```", "", TEXT,
                                                     flags=re.MULTILINE | re.DOTALL)))

# Named in the runbook, but no service or script: this repo, and rclone's two remotes
NOT_A_SCRIPT = {"apex-control", "apex-local", "apex-offsite"}
# From PR #152, which is still open. Once it is merged, infra/ has them: take this out then
NOT_MERGED_YET = {"apex-images", "apex-comfyui"}

# Deletes or replaces data, or stops everything at once
DANGEROUS = re.compile(r"dropdb|down -v|rm -rf|alembic downgrade|wsl --shutdown|> \.env|start apex-backup &&"
                       r"|RENAME TO apex_(?:before_restore|restored)|\bcp \S*\.env \S*\.env\b")


def anchors(markdown: str) -> set[str]:
    """The headings as GitHub links to them."""
    plain = re.sub(r"^ *```.*?^ *```", "", markdown, flags=re.MULTILINE | re.DOTALL)
    return {re.sub(r"[^\w\- ]", "", title.strip().lower()).replace(" ", "-")
            for title in re.findall(r"^#+ (.+)$", plain, re.MULTILINE)}


def test_every_link_leads_somewhere():
    links = re.findall(r"\]\(([^)]+)\)", TEXT)
    assert links
    for link in links:
        if link.startswith("https://"):
            continue
        name, _, anchor = link.partition("#")
        page = ROOT / (name or "RUNBOOK.md")
        assert page.is_file(), link
        if anchor:
            assert anchor in anchors(page.read_text(encoding="utf-8")), link


def test_every_service_and_script_exists():
    units = {name.removesuffix(".timer").removesuffix(".socket") for name in SERVICES}
    files = {path.name.split(".")[0] for path in (ROOT / "infra").rglob("apex-*")}
    named = set(re.findall(r"(?<![\w./~-])apex-[a-z]+(?:-[a-z]+)*", CODE))
    assert {"apex-api", "apex-rc", "apex-supervisor", "apex-restore-test"} <= named
    assert named - units - files - NOT_A_SCRIPT - NOT_MERGED_YET == set()


def test_every_module_script_and_folder_exists():
    modules = set(re.findall(r"-m (src[\w.]+)", CODE))
    assert modules
    for module in modules:
        path = ROOT / module.replace(".", "/")
        assert path.with_suffix(".py").is_file() or (path / "__main__.py").is_file(), module
    for name in re.findall(r"\bscripts/[\w.]+", CODE):
        assert (ROOT / name).is_file(), name
    for name in re.findall(r"repos/apex-control/((?:infra|src)[\w/-]*)", CODE):
        assert (ROOT / name).is_dir(), name


def test_austins_commands_are_the_readmes():
    known = set(re.findall(r"^([a-z]+) - ", README, re.MULTILINE))
    named = set(re.findall(r"^/([a-z]+)(?= |$)", CODE, re.MULTILINE)) - {"login", "mybots"}
    assert {"reboot", "resume", "gpu"} <= named
    assert named - known == set()


@pytest.mark.parametrize("number", range(len(SHELL)))
def test_the_shell_can_read_every_block(number):
    checked = subprocess.run(["bash", "-n"], input=SHELL[number], capture_output=True, text=True)
    assert checked.returncode == 0, checked.stderr


def test_a_warning_stands_above_what_deletes_or_overwrites():
    lines = TEXT.splitlines()
    found = [number for number, line in enumerate(lines) if DANGEROUS.search(line)]
    assert found
    for before, number in zip([-1, *found], found):
        # A warning counts once: the one above an earlier command says nothing of this one
        above = "\n".join(lines[max(before + 1, number - 12):number + 1]).lower()
        assert "warning" in above, lines[number]


def test_the_database_container_is_the_restore_tests():
    default = re.compile(r"\$\{APEX_DB_CONTAINER:-(\w+)\}")
    script = (ROOT / "infra/backup/apex-restore-test").read_text(encoding="utf-8")
    assert set(default.findall(TEXT)) == set(default.findall(script))


def test_what_a_deploy_says_is_what_the_script_prints():
    script = (ROOT / "infra/pc/apex-deploy").read_text(encoding="utf-8")
    steps = re.findall(r"`(== [^`]+)`", TEXT)
    assert len(steps) >= 4
    for said in [*steps, "The last deploy stopped before it was done", "-earlier-"]:
        assert said in TEXT and said in script, said
