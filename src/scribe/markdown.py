"""Writes a project's documents as markdown files, and reads them back.

In between, documents are plain data: {section: {field: value}}. A field that is missing has no
value or None; an empty list says that there is nothing to list, which is an answer too. In a file
those are "*Missing*" and "None". The values in a dict are text ("3.10" is not a number).

Reading a file back gives what was written, also after a person has edited it: the headings and the
table columns say what is what. Other text around them is not kept.
"""
import math
import re
from dataclasses import dataclass, field
from decimal import Decimal

import frontmatter
import yaml
from markdown_it import MarkdownIt

from src.scribe.schema import FILES, SCHEMA_VERSION, Field, Section, is_missing, load

MISSING, NOTHING = "*Missing*", "None"
ROOT_FILE = "APEX.md"
FIELD_COLUMNS = ("Field", "Value")
_SHORT = {"enum", "number", "bool", "date", "url"}  # these go in the table of a section

_HEADING = re.compile(r" {0,3}(#{1,3})[ \t]+(.+?)[ \t]*#*[ \t]*")
# A line of text that would read as one of our headings gets a backslash in front, as does one that
# has such backslashes already, so that they can be taken away again
_LIKE_HEADING = re.compile(r"^( {0,3})(\\*#{1,3}(?:[ \t]|$))", re.MULTILINE)
_ESCAPED_HEADING = re.compile(r"^( {0,3})\\(\\*#{1,3}(?:[ \t]|$))", re.MULTILINE)
_BULLET = re.compile(r"[-*+][ \t]+(.*)")
_FENCE = re.compile(r" {0,3}(`{3,}(?=[^`]*$)|~{3,})(.*)")  # the first or last line of a code block
# In a cell or a dict's entry, <br> is a line break and <br> in the text is &lt;br>. &#10; is a line
# break within an entry of a list, whose entries have <br> between them, and &#58; a colon in a name.
# Where the text itself has one of those, its & is &amp;
_BREAK = re.compile(r"<br ?/?>")
_SPECIAL = r"(?:lt;br ?/?>|#10;|#58;)"
_TO_CODE = re.compile(rf"<(?=br ?/?>)|&(?=(?:amp;)*{_SPECIAL})")
_CODED = re.compile(rf"<br ?/?>|&#10;|&#58;|&lt;(?=br ?/?>)|&amp;(?=(?:amp;)*{_SPECIAL})")
_tables = MarkdownIt("commonmark").enable("table")


@dataclass
class Parsed:
    data: dict[str, dict] = field(default_factory=dict)
    # What could not be read, in words without the text itself
    problems: list[str] = field(default_factory=list)
    apex_id: str | None = None


def _text(value) -> str:
    """Text as it can be in a file: one kind of line break, nothing a file can't hold."""
    text = str(value).replace("\r\n", "\n")
    text = "".join(c if c in "\n\t" or c.isprintable() or c == "\u200d" else " " for c in text)
    return text.strip()


def _coded(value) -> str:
    """Text on one line."""
    text = _TO_CODE.sub(lambda m: "&lt;" if m[0] == "<" else "&amp;", _text(value))
    return text.replace("\n", "<br>")


def _decoded(text: str) -> str:
    return _CODED.sub(lambda m: {"&#58;": ":", "&lt;": "<", "&amp;": "&"}.get(m[0], "\n"), text)


def _cell(value) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (float, Decimal)):
        number = f"{Decimal(str(value)):f}"  # never 1e-05
        # 1e30 is not the same number as 10**30
        return number + ".0" if isinstance(value, float) and "." not in number else number
    if isinstance(value, list):
        cell = "<br>".join(_cell(entry).replace("<br>", "&#10;") for entry in value)
        # One entry that says "None" is not an empty list
        return NOTHING if not value else cell + "<br>" if cell == NOTHING else cell
    return _coded(value).replace("|", "\\|")


def _entry(name, value) -> str:
    """An entry of a dict. The first colon with a space behind it ends the name."""
    return _escaped(re.sub(r":(?=\s|<br>)", "&#58;", _coded(name)) + f": {_cell(value)}")


def _table(titles, rows) -> str:
    lines = [titles, ["---"] * len(titles), *rows]
    return "\n".join("| " + " | ".join(line) + " |" for line in lines)


def _in_table(section: Section, spec: Field) -> bool:
    return spec.type in _SHORT or section.name == "project-identity"


def _escaped(value) -> str:
    return _LIKE_HEADING.sub(r"\1\\\2", _text(value))


def _unescaped(text: str) -> str:
    return _ESCAPED_HEADING.sub(r"\1\2", text).strip()


def _block(spec: Field, value) -> str:
    """A field with a heading of its own."""
    if spec.type == "string":
        return _escaped(value)
    if not value:
        return NOTHING
    if spec.type == "dict":
        return "\n".join(f"- {_entry(k, v)}" for k, v in value.items())
    if spec.item == "row":
        return _table([c.title for c in spec.columns],
                      [[_cell(row.get(c.name)) for c in spec.columns] for row in value])
    return "\n".join("- " + _escaped(entry).replace("\n", "\n  ") for entry in value)


def write_section(section: Section, values: dict, wanted: list[str]) -> str:
    """One section. A field that is missing is shown if it is one of the wanted ones."""
    rows, blocks = [], []
    for spec in section.fields.values():
        value, in_table = values.get(spec.name), _in_table(section, spec)
        if not is_missing(value):
            shown = _cell(value) if in_table else _block(spec, value)
        elif spec.name in wanted:
            shown = MISSING
        else:
            continue
        if in_table:
            rows.append([spec.title, shown])
        else:
            blocks.append(f"### {spec.title}\n\n{shown}")
    if rows:
        blocks.insert(0, _table(FIELD_COLUMNS, rows))
    return "\n\n".join([f"## {section.title}", *blocks])


def write(data: dict[str, dict], project_type: str, stage: str) -> dict[str, str]:
    """The project's files: {path: text}. A file nothing is known or asked about is left out."""
    sections, files = load(), {}
    identity = data.get("project-identity", {})
    for path, names in FILES.items():
        parts = [write_section(sections[name], data.get(name) or {},
                               sections[name].wanted(project_type, stage))
                 for name in names if sections[name].applies(project_type)
                 and (data.get(name) or sections[name].needed(project_type, stage))]
        if parts:
            head = yaml.safe_dump({"apex_id": identity.get("apex_id"),
                                   "schema_version": SCHEMA_VERSION}, sort_keys=False)
            name = _one_line(identity.get("name") or "Project")
            files[path] = "\n\n".join([f"---\n{head}---", f"# {name}", *parts]) + "\n"
    files[ROOT_FILE] = _root(data, files)
    return files


def _one_line(value) -> str:
    return " ".join(_text(value).split())


def _root(data: dict[str, dict], files: dict[str, str]) -> str:
    """APEX.md, which a reader opens first. It repeats the other files and is never read back."""
    def get(section, name, otherwise=MISSING):
        value = (data.get(section) or {}).get(name)
        return otherwise if is_missing(value) else _escaped(value)
    links = [("Repo", get("repo-access", "github_repo")),
             ("Live URL", get("project-summary", "live_url", "")), ("Docs", "./docs/")]
    others = [path for path in ("docs/handoff.md", "docs/tasks.md", "docs/known-issues.md",
                                "docs/tech-stack.md", "docs/integrations.md") if path in files]
    session = [get("handoff", name, "") for name in ("last_session_date", "last_session_tool")]
    parts = [
        f"# {_one_line(get('project-identity', 'name', 'Project'))}",
        "\n".join([f"**APEX ID:** {get('project-identity', 'apex_id')}  ",
                   f"**Type:** {get('project-identity', 'type')} | "
                   f"**Stage:** {get('project-identity', 'stage')}  ",
                   f"**Last updated:** {get('project-identity', 'last_updated')} | "
                   f"**Last session:** {' via '.join(filter(None, session)) or 'none yet'}"]),
        "*Written by APEX from docs/. Changes here are lost: change the files in docs/.*",
        "## What this is\n\n" + get("project-summary", "short_description"),
        "## Current status\n\n" + get("project-summary", "status_note"),
        "## Immediate next steps\n\n" + get("handoff", "next_model_should"),
        "## What's blocked\n\n" + get("handoff", "what_is_blocked"),
        "## Key links\n\n" + "\n".join(f"- {name}: {url}" for name, url in links if url),
    ]
    if others:
        parts.append("## Read next\n\n" + " → ".join(others))
    return "\n\n".join(parts) + "\n"


# ── Reading ───────────────────────────────────────────────────────

def _value(spec: Field, text: str):
    """A short value from a file. What doesn't fit its type stays text, for validate.py to find."""
    text = text.strip()
    if text in ("", MISSING):
        return None
    if spec.type == "bool":
        return {"yes": True, "true": True, "no": False, "false": False}.get(text.lower(), text)
    if spec.type == "number":
        plain = text.replace(",", "").removeprefix("$")
        # 400: as long as a float can get
        if re.fullmatch(r"-?\d{1,400}(\.\d{1,400})?", plain) and math.isfinite(float(plain)):
            return float(plain) if "." in plain else int(plain)
    if spec.type == "enum":
        return next((v for v in spec.values if v == text.lower()), text)
    return text


def _read_table(text: str) -> tuple[list[str], list[list[str]]] | None:
    """(column titles, rows) of the first table, the cells as they are in the file."""
    rows, row = [], None
    for token in _tables.parse(text):
        if token.type == "tr_open":
            row = []
        elif token.type == "inline" and row is not None:
            row.append(token.content.strip())
        elif token.type == "tr_close":
            rows.append(row)
            row = None
        elif token.type == "table_close":
            return rows[0], rows[1:]
    return None


def _read_list(text: str) -> list[str]:
    entries = []
    for line in text.splitlines():
        if bullet := _BULLET.fullmatch(line):
            entries.append([bullet[1]])
        elif entries:
            entries[-1].append(line.removeprefix("  "))
    return [entry for lines in entries if (entry := _unescaped("\n".join(lines)))]


def _read_rows(spec: Field, text: str, where: str, problems: list[str]) -> list[dict] | None:
    table = _read_table(text)
    if table is None:
        problems.append(f"{where}: no table found")
        return None
    columns = {c.title.casefold(): c for c in spec.columns}
    found = [columns.get(title.casefold()) for title in table[0]]
    if None in found:
        problems.append(f"{where}: a column is not one of {', '.join(c.title for c in spec.columns)}")
    rows = []
    for cells in table[1]:
        row = {}
        for column, cell in zip(found, cells):
            if column is None:
                continue
            if column.type == "list":
                value = [entry for part in _BREAK.split(cell) if (entry := _decoded(part).strip())]
                value = [] if cell == NOTHING else value or None
            else:
                value = _value(column, _decoded(cell))
            if value is not None:
                row[column.name] = value
        if row:
            rows.append(row)
    return rows


def _read_block(spec: Field, text: str, where: str, problems: list[str]):
    text = text.strip("\n").rstrip()
    if text.strip() in ("", MISSING):
        return None
    if spec.type == "string":
        return _unescaped(text)
    if spec.type in _SHORT:  # someone gave it a heading instead of a table row
        return _value(spec, text)
    if text.strip().rstrip(".").casefold() == NOTHING.casefold():
        return {} if spec.type == "dict" else []
    if spec.item == "row":
        return _read_rows(spec, text, where, problems)
    entries = _read_list(text)
    if not entries:
        problems.append(f"{where}: no list found")
        return None
    if spec.type == "dict":
        pairs = [re.split(r":(?:\s|$)", entry, maxsplit=1) for entry in entries]
        if not all(len(pair) == 2 for pair in pairs):
            problems.append(f"{where}: an entry is not written as \"name: value\"")
        return {_decoded(pair[0]).strip(): _decoded(pair[1].replace("\\|", "|")).strip()
                for pair in pairs if len(pair) == 2}
    return entries


_UNKNOWN = object()


def _headings(lines: list[str], level: int, titles) -> list[str | None]:
    """For each line the heading of that level it is, or None. In a code block there are none, but
    a heading that is one of the titles ends it: someone forgot to."""
    names, fence, inside = [], None, []
    for number, line in enumerate(lines):
        heading, mark = _HEADING.fullmatch(line), _FENCE.fullmatch(line)
        name = heading[2].casefold() if heading and len(heading[1]) == level else None
        names.append(name)
        if name in titles:
            fence = None
        elif fence is None:
            if mark:
                fence, inside = mark[1], []
        elif name:
            inside.append(number)
        elif mark and mark[1].startswith(fence) and not mark[2].strip():
            for n in inside:
                names[n] = None
            fence = None
    return names


def _read_section(section: Section, lines: list[str], problems: list[str]) -> dict:
    titles = {spec.title.casefold(): spec for spec in section.fields.values()}
    blocks, current = {None: []}, None
    for line, heading in zip(lines, _headings(lines, 3, titles)):
        if heading:
            current = titles.get(heading, _UNKNOWN)
            if current is _UNKNOWN:
                # Not added to the field before it: it may well be a misspelled field
                problems.append(f"{section.title}: a heading is not one of its fields")
            elif current in blocks:
                problems.append(f"{section.title}: {current.title} is there twice")
            blocks[current] = []
        else:
            blocks[current].append(line)
    blocks.pop(_UNKNOWN, None)
    values = {}
    if table := _read_table("\n".join(blocks.pop(None))):
        for cells in table[1]:
            spec = titles.get(cells[0].casefold())
            if spec is None:
                problems.append(f"{section.title}: a row of the first table is not a known field")
            else:
                values[spec.name] = _value(spec, _decoded(cells[1]) if len(cells) > 1 else "")
    for spec, block in blocks.items():
        values[spec.name] = _read_block(spec, "\n".join(block), f"{section.title}, {spec.title}",
                                        problems)
    return values


def parse(files: dict[str, str]) -> Parsed:
    """The data in a project's files. A section or field that is in no file is not in the data
    either: it was not looked at. One that is marked as missing is there as None."""
    result, ids, sections = Parsed(), set(), load()
    for path, names in FILES.items():
        if path not in files:
            continue
        try:
            meta, body = frontmatter.parse(files[path].replace("\r\n", "\n"))
        except (yaml.YAMLError, ValueError):  # ValueError: e.g. a date that can't be
            result.problems.append(f"{path}: the part between the --- lines is not valid YAML")
            continue
        if isinstance(meta.get("apex_id"), str):
            ids.add(meta["apex_id"])
        titles = {sections[name].title.casefold(): name for name in names}
        blocks, current, lines = {}, None, body.split("\n")
        for line, heading in zip(lines, _headings(lines, 2, titles)):
            if heading:
                current = titles.get(heading)
                if current is None:
                    result.problems.append(f"{path}: a heading is not one of its sections")
                    continue
                if current in blocks:
                    result.problems.append(f"{path}: {sections[current].title} is there twice")
                blocks[current] = []
            elif current:
                blocks[current].append(line)
        if not blocks:
            result.problems.append(f"{path}: none of its sections were found")
        for name, lines in blocks.items():
            result.data[name] = _read_section(sections[name], lines, result.problems)
    if len(ids) > 1:
        result.problems.append("the files belong to different projects")
    elif ids:
        result.apex_id = ids.pop()
    return result
