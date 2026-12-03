#!/usr/bin/env python3
"""Keep a GitHub issue and its OpenSpec change in step, and check the change is built test-first.

    python3 .opencode/skills/sdd/scripts/sdd.py [--root DIR] <command> [options]

The issue is the source of truth. Its body carries the change's proposal, delta specs, design
and tasks between invisible markers; openspec/changes/<id>/ on the branch <n>-<id> is a mirror
written from it, and only tasks.md gains local progress there (ticks, notes, local sections).

  init                    set up openspec/ (openspec init --tools none) and add the layer's rules
  body [--change ID]      print the issue body for a change (--out FILE to write it)
  branch N                print the branch for issue N: <n>-<change-id>
  skip-specs ID [--off]   mark a change as needing no delta specs (a pure refactor), or undo it
  pull N                  write the mirror of issue N, keeping the progress already in tasks.md
  diff N                  show where the mirror and issue N differ (ticks and notes ignored)
  stale (N | --all)       report why an open issue's change may no longer apply
  status [--brief]        where the work stands, read from disk and git only
  check [--change ID] [--base BRANCH] [--remote] [--issue N]
                          format and traceability; with --base, ticks, commit discipline and
                          tests; with --remote, drift from the issue
  tokenomics N            append this issue's round count and a cumulative token/cost snapshot
                          (from `opencode stats`) to tokenomics.md, flagging a cost far above
                          recent history
  stop-gate               the Stop hook: exit 2 when work that claims to be done fails a check

Every problem is one line; the exit status is 1 if there is any.
"""

from __future__ import annotations

import argparse
import ast
import datetime as dt
import difflib
import functools
import importlib.util
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from types import ModuleType

SKILL = Path(__file__).resolve().parents[1]
RULES_FILE = SKILL / "openspec-rules.yaml"
RULES_MARKER = "# python-multiagent-system rules"
CHECK_WIKI = SKILL.parent / "project-wiki" / "scripts" / "check_wiki.py"
INSTALL = (
    "npm install -g @fission-ai/openspec@latest (Node 20.19+) or brew install openspec"
)

ARTIFACTS = ("proposal.md", "design.md", "tasks.md")
SKIP_SPECS_LINE = "skip_specs: true"
LOCAL_SECTIONS = ("## Replies to review", "## Wiki gaps")
MAX_ROUNDS = 3
MAX_BODY = 65536
BUDGET_MULTIPLIER = 3
BUDGET_MIN_SAMPLE = 3
MAX_TESTS_PER_CODE = 3
MAX_GREEN_LINES = 200
WARN_CHANGE_LINES = 250
MAX_CHANGE_LINES = 500
MAX_SCENARIOS = 10
REFUSED = "Archive would refuse"
CONFIG_FILES = ("pyproject.toml", "setup.cfg", "pytest.ini", "tox.ini", "uv.lock")
KIND_OF = {"red": "test", "guard": "guard", "green": "code", "remove": "remove"}
PRODUCTION_SUFFIXES = (".py", ".pyi", ".ts", ".tsx", ".js", ".mjs", ".cjs")
STRICT_SELECT = "B,C90,PLR0911,PLR0912,PLR0913,PLR0915,SIM"
CLOSING_MARKER = "# end of python-multiagent-system rules"

CHANGE_MARK = re.compile(r"<!-- openspec:change ([a-z0-9][a-z0-9-]*) -->")
FILE_OPEN = "<!-- openspec:file {} -->"
FILE_CLOSE = "<!-- /openspec:file -->"
FILE_BLOCK = re.compile(
    r"<!-- openspec:file (\S+) -->(.*?)<!-- /openspec:file -->", re.S
)
SPEC_PATH = re.compile(r"^specs/[a-z0-9][a-z0-9_-]*(?:/[a-z0-9][a-z0-9_-]*)*/spec\.md$")
BRANCH = re.compile(r"^(\d+)-([a-z0-9][a-z0-9-]*)$")
GROUP = re.compile(r"^## (\d+)\.\s+(.+?)\s*$")
TASK = re.compile(r"^- \[\s*([xX]?)\s*\]\s+(\d+)\.(\d+)\s+(.*?)\s*$")
KIND = re.compile(r"^\[(test|guard|code|remove)\]")
TEST_ID = re.compile(r"`([^`\s]+\.py::[^`\s]+)`")
SCENARIO_REF = re.compile(r"— Scenario:\s*(.+?)\s*$")
NOTE = re.compile(r"\s+— (?:red|BLOCKED):.*$")
DELTA = re.compile(r"^## (ADDED|MODIFIED|REMOVED|RENAMED) Requirements\s*$")
REQUIREMENT = re.compile(r"^### Requirement:\s*(.+?)\s*$")
SCENARIO = re.compile(r"^#### Scenario:\s*(.+?)\s*$")
FILES_ENTRY = re.compile(r"^- `([^`]+)`\s+[—-]\s+(modify|new)\b")
VERDICT = re.compile(r"^\*\*Verdict:\*\*\s*(APPROVED|CHANGES_REQUESTED)\b", re.M)
ROUND_ROW = re.compile(r"^\|\s*\d+\s*\|\s*(APPROVED|CHANGES_REQUESTED)\s*\|", re.M)
TOKENOMICS_ROW = re.compile(
    r"^\|\s*#(\d+)\s*\|\s*([a-z0-9][a-z0-9-]*)\s*\|\s*(\S+)\s*\|\s*(\d+)\s*\|"
    r"\s*(\d+)\s*\|\s*(\d+)\s*\|\s*([\d.]+)\s*\|\s*([+-][\d.]+)\s*\|\s*$",
    re.M,
)
FLOW = re.compile(
    r"^(red|guard|green|remove|spec|wiki)\(#(\d+)(?:-(\d+)\.(\d+))?\): \S"
)
SCHEMA = re.compile(r"(?m)^schema:\s*(\S+)")
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
RENAME_ARROW = re.compile(r"\{(.*) => (.*)\}")
SIZE_EXCEPTION = re.compile(r"(?m)^## Size exception\s*\n+(.*?)(?=\n## |\Z)", re.S)
SIZE_PATTERNS = ("production lines, more than", "scenarios, more than")


class SddError(Exception):
    """A failure the user can act on, printed as one line."""


@dataclass
class Task:
    group: int
    number: str
    done: bool
    kind: str | None
    text: str
    test_id: str | None
    scenario: str | None
    line: int


@dataclass
class Group:
    number: int
    title: str
    tasks: list[Task] = field(default_factory=list)

    @property
    def requirement(self) -> str | None:
        if self.title.startswith("Requirement:"):
            return self.title.removeprefix("Requirement:").strip()
        return None


@dataclass
class Requirement:
    op: str
    name: str
    capability: str
    scenarios: list[str] = field(default_factory=list)


@dataclass
class Commit:
    sha: str
    subject: str
    body: str
    files: list[str]


@dataclass
class TokenomicsRow:
    issue: int
    change_id: str
    date: str
    rounds: int
    tokens_in: int
    tokens_out: int
    cost: float
    delta: float

    def render(self) -> str:
        return (
            f"| #{self.issue} | {self.change_id} | {self.date} | {self.rounds} | "
            f"{self.tokens_in} | {self.tokens_out} | {self.cost:.2f} | {self.delta:+.2f} |\n"
        )


# --- text --------------------------------------------------------------------------------


def tidy(text: str) -> str:
    """Line endings, trailing spaces and surrounding blank lines normalised."""
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").split("\n")]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines) + "\n" if lines else ""


def split_sections(text: str) -> tuple[list[str], dict[str, list[str]]]:
    """tasks.md without its local sections, and the local sections apart."""
    kept: list[str] = []
    local: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in tidy(text).splitlines():
        if line.startswith("## "):
            title = line.strip()
            current = local.setdefault(title, []) if title in LOCAL_SECTIONS else None
            if current is not None:
                continue
        (current if current is not None else kept).append(line)
    return kept, local


def canonical_tasks(text: str) -> str:
    """tasks.md as the issue holds it: no ticks, no notes, no local sections."""
    kept, _ = split_sections(text)
    out = []
    for line in kept:
        if task := TASK.match(line):
            line = f"- [ ] {task[2]}.{task[3]} {NOTE.sub('', task[4])}"
        out.append(line)
    return tidy("\n".join(out))


def merge_progress(issue_tasks: str, local_tasks: str) -> str:
    """The issue's tasks with the ticks, notes and local sections already made on the branch.

    A task keeps its progress when its description is unchanged, even if it was renumbered.
    """
    progress: dict[str, tuple[bool, str]] = {}
    kept, local = split_sections(local_tasks)
    for line in kept:
        if task := TASK.match(line):
            description = NOTE.sub("", task[4])
            note = task[4][len(description) :]
            progress[description] = (bool(task[1]), note)
    out = []
    for line in canonical_tasks(issue_tasks).splitlines():
        task = TASK.match(line)
        if task and task[4] in progress:
            done, note = progress[task[4]]
            line = f"- [{'x' if done else ' '}] {task[2]}.{task[3]} {task[4]}{note}"
        out.append(line)
    for title in LOCAL_SECTIONS:
        if title in local:
            out += ["", title, *local[title]]
    return tidy("\n".join(out))


def comparable(path: str, text: str) -> str:
    return canonical_tasks(text) if path == "tasks.md" else tidy(text)


# --- the issue body ----------------------------------------------------------------------


def ordered(paths: list[str]) -> list[str]:
    rank = {"proposal.md": 0, "design.md": 2, "tasks.md": 3}
    return sorted(paths, key=lambda path: (rank.get(path, 1), path))


def change_files(cdir: Path) -> dict[str, str]:
    """The files a change carries in its issue, as the issue holds them."""
    files = {}
    for name in ARTIFACTS:
        path = cdir / name
        if path.is_file():
            files[name] = comparable(name, path.read_text())
    for spec in sorted((cdir / "specs").glob("**/spec.md")):
        files[spec.relative_to(cdir).as_posix()] = tidy(spec.read_text())
    return files


def render_body(change_id: str, files: dict[str, str]) -> str:
    parts = [
        f"<!-- openspec:change {change_id} -->",
        f"OpenSpec change `{change_id}`. This issue is its source of truth: change it with "
        "`/update-issue`, never in the branch's mirror.",
    ]
    for path in ordered(list(files)):
        parts += [
            "---",
            f"**`{path}`**",
            FILE_OPEN.format(path),
            files[path].rstrip("\n"),
            FILE_CLOSE,
        ]
    return "\n\n".join(parts) + "\n"


def parse_body(body: str) -> tuple[str, dict[str, str]]:
    body = body.replace("\r\n", "\n")
    ids = CHANGE_MARK.findall(body)
    if not ids:
        raise SddError("the issue body has no `<!-- openspec:change <id> -->` marker")
    if len(ids) > 1:
        raise SddError("the issue body has more than one openspec:change marker")
    files: dict[str, str] = {}
    for path, text in FILE_BLOCK.findall(body):
        if "<!-- openspec:file " in text:
            raise SddError(f"the issue body does not close the block before {path}")
        if path in files:
            raise SddError(f"the issue body carries {path} twice")
        if path not in ARTIFACTS and not SPEC_PATH.match(path):
            raise SddError(f"the issue body carries an unexpected file: {path}")
        files[path] = comparable(path, text)
    if body.count("<!-- openspec:file ") != len(files):
        raise SddError("the issue body has an openspec:file block that is never closed")
    missing = [name for name in ARTIFACTS if name not in files]
    if missing:
        raise SddError(f"the issue body has no {', '.join(missing)}")
    return ids[0], files


# --- tasks and deltas --------------------------------------------------------------------


def parse_tasks(text: str) -> list[Group]:
    groups: list[Group] = []
    current: Group | None = None
    for number, line in enumerate(text.splitlines(), 1):
        if heading := GROUP.match(line):
            current = Group(int(heading[1]), heading[2])
            groups.append(current)
        elif line.startswith("## "):
            current = None
        elif current is not None and (task := TASK.match(line)):
            description = NOTE.sub("", task[4])
            kind = KIND.match(description)
            test_id = TEST_ID.search(description)
            scenario = SCENARIO_REF.search(description)
            current.tasks.append(
                Task(
                    group=int(task[2]),
                    number=f"{task[2]}.{task[3]}",
                    done=bool(task[1]),
                    kind=kind[1] if kind else None,
                    text=description,
                    test_id=test_id[1] if test_id else None,
                    scenario=scenario[1] if scenario else None,
                    line=number,
                )
            )
    return groups


def all_tasks(groups: list[Group]) -> list[Task]:
    return [task for group in groups for task in group.tasks]


def parse_deltas(cdir: Path) -> list[Requirement]:
    requirements: list[Requirement] = []
    for spec in sorted((cdir / "specs").glob("**/spec.md")):
        capability = spec.parent.relative_to(cdir / "specs").as_posix()
        op: str | None = None
        current: Requirement | None = None
        for line in spec.read_text().splitlines():
            if line.startswith("## "):
                delta = DELTA.match(line)
                op, current = (delta[1] if delta else None), None
            elif op in ("ADDED", "MODIFIED", "REMOVED") and (
                req := REQUIREMENT.match(line)
            ):
                current = Requirement(op, req[1], capability)
                requirements.append(current)
            elif current is not None and (scenario := SCENARIO.match(line)):
                current.scenarios.append(scenario[1])
    return requirements


def design_files(text: str) -> list[tuple[str, str]] | None:
    """The `## Files` entries of a design, or None when the section is missing."""
    entries: list[tuple[str, str]] = []
    inside = found = False
    for line in text.splitlines():
        if line.startswith("## "):
            inside = line.strip() == "## Files"
            found = found or inside
        elif inside and (entry := FILES_ENTRY.match(line.strip())):
            entries.append((entry[1], entry[2]))
    return entries if found else None


def format_problems(cdir: Path) -> list[str]:
    problems = [
        f"{cdir.name}: no {name}" for name in ARTIFACTS if not (cdir / name).is_file()
    ]
    design = cdir / "design.md"
    if design.is_file() and not design_files(design.read_text()):
        problems.append(
            "design.md: no `## Files` section listing - `path` — modify or - `path` — new"
        )
    if has_skip_specs(cdir) and any(cdir.glob("specs/**/spec.md")):
        problems.append(
            f"{cdir.name}: skip_specs is set but specs/ has delta files: "
            "sdd.py skip-specs --off, or remove them"
        )
    return problems


def _task_kind_problems(group: Group) -> list[str]:
    problems = []
    for task in group.tasks:
        where = f"tasks.md:{task.line}: task {task.number}"
        if task.kind is None:
            problems.append(
                f"{where} has no kind: start it with [test], [guard], [code] or [remove]"
            )
        if task.group != group.number:
            problems.append(f"{where} sits under group {group.number}")
        if task.kind in ("test", "guard") and not task.test_id:
            problems.append(f"{where} names no test as `path.py::test_name`")
        if task.kind == "test" and not group.requirement:
            problems.append(f"{where} is a [test] outside a `Requirement:` group")
    return problems


def _slice_problems(group: Group) -> list[str]:
    """A [test]/[guard] task with no later [code] task of its group, and over-sized slices."""
    problems = []
    kinds = [task.kind for task in group.tasks]
    code_positions = [i for i, kind in enumerate(kinds) if kind == "code"]
    late = [
        task.number
        for i, task in enumerate(group.tasks)
        if task.kind in ("test", "guard")
        and any(position < i for position in code_positions)
        and not any(position > i for position in code_positions)
    ]
    if late:
        problems.append(
            f"tasks.md: group {group.number}: {', '.join(late)} come after a [code] task"
        )
    since_code = 0
    for task in group.tasks:
        if task.kind == "test":
            since_code += 1
        elif task.kind == "code":
            if since_code > MAX_TESTS_PER_CODE:
                problems.append(
                    f"[code] task {task.number} follows {since_code} [test] tasks, "
                    f"more than {MAX_TESTS_PER_CODE}"
                )
            since_code = 0
    return problems


def _group_problems(group: Group, names: list[str]) -> list[str]:
    problems = _task_kind_problems(group) + _slice_problems(group)
    if group.requirement and group.requirement not in names:
        problems.append(
            f"tasks.md: group {group.number} names '{group.requirement}', which no delta spec has"
        )
    return problems


def _requirement_problems(req: Requirement, group: Group | None) -> list[str]:
    if group is None:
        return [
            f"specs/{req.capability}/spec.md: '{req.name}' has no "
            f"`## N. Requirement: {req.name}` group in tasks.md"
        ]
    if req.op == "REMOVED":
        if any(task.kind == "remove" for task in group.tasks):
            return []
        return [
            f"tasks.md: group {group.number}: removed '{req.name}' has no [remove] task"
        ]
    problems = []
    named = [task.scenario for task in group.tasks if task.kind == "test"]
    for scenario in req.scenarios:
        count = named.count(scenario)
        if count != 1:
            problems.append(
                f"tasks.md: group {group.number}: scenario '{scenario}' has {count} [test] "
                "tasks, expected one"
            )
    for scenario in sorted({s or "" for s in named} - set(req.scenarios)):
        problems.append(
            f"tasks.md: group {group.number}: a [test] task names "
            f"{repr(scenario) if scenario else 'no scenario'}, not one of '{req.name}'"
        )
    if not any(task.kind == "code" for task in group.tasks):
        problems.append(
            f"tasks.md: group {group.number}: '{req.name}' has no [code] task"
        )
    return problems


def traceability(cdir: Path) -> list[str]:
    groups = parse_tasks((cdir / "tasks.md").read_text())
    requirements = parse_deltas(cdir)
    problems: list[str] = []
    names = [req.name for req in requirements]
    for name in sorted({name for name in names if names.count(name) > 1}):
        problems.append(
            f"specs: requirement '{name}' appears twice: group names must be unique"
        )
    total_scenarios = sum(len(req.scenarios) for req in requirements)
    if total_scenarios > MAX_SCENARIOS:
        problems.append(f"{total_scenarios} scenarios, more than {MAX_SCENARIOS}")
    by_name = {group.requirement: group for group in groups if group.requirement}
    for group in groups:
        problems += _group_problems(group, names)
    for req in requirements:
        problems += _requirement_problems(req, by_name.get(req.name))
    return problems


# --- tools -------------------------------------------------------------------------------


def run(
    cmd: list[str], cwd: Path, timeout: float | None = None
) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "DO_NOT_TRACK": "1", "OPENSPEC_NO_UPDATE_CHECK": "1"}
    try:
        return subprocess.run(
            cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env
        )
    except FileNotFoundError as err:
        raise SddError(f"{cmd[0]} not found") from err


def git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return run(["git", "-C", str(root), *args], root)


def current_branch(root: Path) -> str | None:
    done = git(root, "rev-parse", "--abbrev-ref", "HEAD")
    return done.stdout.strip() if done.returncode == 0 else None


def default_branch(root: Path) -> str:
    done = git(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if done.returncode == 0 and done.stdout.strip():
        return done.stdout.strip().removeprefix("origin/")
    for name in ("main", "master"):
        if (
            git(
                root, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}"
            ).returncode
            == 0
        ):
            return name
    return "main"


def on_branch(root: Path) -> tuple[int, str] | None:
    match = BRANCH.match(current_branch(root) or "")
    return (int(match[1]), match[2]) if match else None


def change_path(root: Path, change_id: str) -> Path | None:
    changes = root / "openspec" / "changes"
    if (changes / change_id).is_dir():
        return changes / change_id
    archived = sorted((changes / "archive").glob(f"????-??-??-{change_id}"))
    return archived[-1] if archived else None


def schema_name(root: Path) -> str:
    config = root / "openspec" / "config.yaml"
    match = SCHEMA.search(config.read_text()) if config.is_file() else None
    return match[1] if match else "spec-driven"


def has_skip_specs(cdir: Path) -> bool:
    meta = cdir / ".openspec.yaml"
    return meta.is_file() and SKIP_SPECS_LINE in meta.read_text().splitlines()


def set_skip_specs(cdir: Path, schema: str, on: bool) -> None:
    """Add or remove `skip_specs: true` in a change's .openspec.yaml, keeping its other lines.

    A change needs this when it has no delta specs — a pure refactor, tooling or docs — so
    OpenSpec accepts it with zero deltas instead of rejecting it as empty.
    """
    meta = cdir / ".openspec.yaml"
    lines = meta.read_text().splitlines() if meta.is_file() else [f"schema: {schema}"]
    lines = [line for line in lines if line.strip() != SKIP_SPECS_LINE]
    if on:
        lines.append(SKIP_SPECS_LINE)
    meta.write_text("\n".join(lines) + "\n")


def write_change(cdir: Path, files: dict[str, str], schema: str) -> None:
    """Write a change's files; a change with no delta specs is marked skip_specs for OpenSpec."""
    if cdir.is_dir():
        for path in [
            *ARTIFACTS,
            *(p.relative_to(cdir).as_posix() for p in cdir.glob("specs/**/spec.md")),
        ]:
            if path not in files and (cdir / path).is_file():
                (cdir / path).unlink()
        for folder in sorted(cdir.glob("specs/**"), reverse=True):
            if folder.is_dir() and not any(folder.iterdir()):
                folder.rmdir()
    for path, text in files.items():
        target = cdir / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    has_specs = any(path.startswith("specs/") for path in files)
    if not has_specs:
        set_skip_specs(cdir, schema, on=True)
    elif has_skip_specs(cdir):
        set_skip_specs(cdir, schema, on=False)


def gh_issue(root: Path, number: int, fields: str) -> dict:
    if not shutil.which("gh"):
        raise SddError("gh not found: install the GitHub CLI and run gh auth login")
    done = run(["gh", "issue", "view", str(number), "--json", fields], root)
    if done.returncode:
        raise SddError(f"gh issue view {number}: {done.stderr.strip() or 'failed'}")
    return json.loads(done.stdout)


def issue_change(root: Path, number: int) -> tuple[str, dict[str, str]]:
    return parse_body(gh_issue(root, number, "body")["body"])


def validate(root: Path, change_id: str) -> list[str]:
    """openspec validate --strict, where an archive refusal counts as an error."""
    exe = shutil.which("openspec")
    if not exe:
        return [f"cannot validate {change_id}: openspec CLI not found ({INSTALL})"]
    done = run([exe, "validate", change_id, "--strict", "--json"], root)
    try:
        items = json.loads(done.stdout)["items"]
    except (json.JSONDecodeError, KeyError, TypeError):
        text = (done.stderr or done.stdout).strip().splitlines()
        return [f"openspec validate {change_id}: {text[0] if text else 'no output'}"]
    problems = []
    for item in items:
        for issue in item.get("issues", []):
            if issue.get("level") != "INFO" or REFUSED in issue.get("message", ""):
                problems.append(
                    f"openspec: {issue.get('path', '')}: {issue.get('message', '')}"
                )
        if not item.get("valid", False) and not problems:
            problems.append(f"openspec validate {change_id}: invalid")
    return problems


def validate_files(root: Path, change_id: str, files: dict[str, str]) -> list[str]:
    """Validate a change that is not on disk, against a copy of the living specs."""
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "openspec"
        specs = root / "openspec" / "specs"
        if specs.is_dir():
            shutil.copytree(specs, home / "specs")
        else:
            (home / "specs").mkdir(parents=True)
        config = root / "openspec" / "config.yaml"
        if config.is_file():
            shutil.copy(config, home / "config.yaml")
        write_change(home / "changes" / change_id, files, schema_name(root))
        return validate(Path(tmp), change_id)


@functools.cache
def check_wiki() -> ModuleType | None:
    """The project-wiki checker, whose symbol_defined this script reuses."""
    spec = importlib.util.spec_from_file_location("check_wiki", CHECK_WIKI)
    if not CHECK_WIKI.is_file() or spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def symbol_defined(text: str, name: str) -> bool:
    module = check_wiki()
    if module is not None:
        return module.symbol_defined(text, name)
    return (
        re.search(rf"(?m)^\s*(?:async\s+)?def\s+{re.escape(name)}\b", text) is not None
    )


# --- review ------------------------------------------------------------------------------


def review_state(cdir: Path) -> tuple[str | None, int]:
    """The reviewer's last verdict and how many rounds asked for changes."""
    path = cdir / "review.md"
    if not path.is_file():
        return None, 0
    text = path.read_text()
    verdict = VERDICT.search(text)
    rounds = sum(1 for row in ROUND_ROW.findall(text) if row == "CHANGES_REQUESTED")
    return (verdict[1] if verdict else None), rounds


# --- tokenomics ----------------------------------------------------------------------------

TOKENOMICS_HEADER = """\
# Tokenomics

Cumulative project-wide token and cost snapshots from `opencode stats --project . --all --cost
--json`, recorded once per issue at its local-PR step (`sdd.py tokenomics`). This layer never
counts tokens itself: `opencode stats` and `opencode session export` are the source of truth,
and this file only keeps a history of their numbers to compare across time — a cheaper model, a
caching change, a different round cap.

`Δ cost` is this row's cumulative cost minus the previous row's: exact when issues are worked
one at a time, a shared estimate when two overlap on parallel branches the same day.

| Issue | Change | Date | Rounds | Tokens in | Tokens out | Cum. cost | Δ cost |
|---|---|---|---|---|---|---|---|
"""


def read_tokenomics(path: Path) -> list[TokenomicsRow]:
    if not path.is_file():
        return []
    rows = []
    for match in TOKENOMICS_ROW.finditer(path.read_text()):
        issue, change_id, date, rounds, tokens_in, tokens_out, cost, delta = (
            match.groups()
        )
        rows.append(
            TokenomicsRow(
                int(issue),
                change_id,
                date,
                int(rounds),
                int(tokens_in),
                int(tokens_out),
                float(cost),
                float(delta),
            )
        )
    return rows


def write_tokenomics(path: Path, rows: list[TokenomicsRow]) -> None:
    path.write_text(TOKENOMICS_HEADER + "".join(row.render() for row in rows))


def budget_flag(previous: list[TokenomicsRow], delta: float) -> str | None:
    """A one-line warning when `delta` is far above recent history, or None.

    Needs at least BUDGET_MIN_SAMPLE prior issues before it says anything, so a cold start
    never flags; a run with a wrong or missing cost (delta <= 0) is dropped from the sample.
    """
    sample = [row.delta for row in previous if row.delta > 0]
    if len(sample) < BUDGET_MIN_SAMPLE:
        return None
    middle = statistics.median(sample)
    if middle <= 0 or delta <= middle * BUDGET_MULTIPLIER:
        return None
    return (
        f"tokenomics: this issue cost {delta / middle:.1f}x the median of the last "
        f"{len(sample)} issues ({middle:.2f}) — worth a look"
    )


# --- commits -----------------------------------------------------------------------------


def is_test_file(path: str) -> bool:
    name = PurePosixPath(path).name
    return (
        path.startswith(("tests/", "test/"))
        or (name.startswith("test_") and name.endswith(".py"))
        or name.endswith("_test.py")
        or name == "conftest.py"
    )


def task_slices(groups: list[Group]) -> dict[str, str]:
    """Each task's slice id: the number of the [code] task that closes its slice.

    Tasks after a group's last [code] task get no entry; traceability already flags them.
    """
    mapping: dict[str, str] = {}
    for group in groups:
        pending: list[str] = []
        for task in group.tasks:
            if task.kind == "code":
                for number in pending:
                    mapping[number] = task.number
                mapping[task.number] = task.number
                pending = []
            else:
                pending.append(task.number)
    return mapping


def numstat_path(raw: str) -> str:
    """The new path of a `git diff --numstat -M` third field, rename arrows resolved."""
    match = RENAME_ARROW.search(raw)
    if match:
        return raw[: match.start()] + match[2] + raw[match.end() :]
    return raw.rpartition(" => ")[2] if " => " in raw else raw


def production_lines(numstat_output: str) -> int:
    """Added plus deleted lines of the production source files a numstat listing names."""
    total = 0
    for line in numstat_output.splitlines():
        fields = line.split("\t")
        if len(fields) != 3:
            continue
        added, deleted, raw_path = fields
        if added == "-" or deleted == "-":
            continue
        path = numstat_path(raw_path)
        if PurePosixPath(path).suffix not in PRODUCTION_SUFFIXES or is_test_file(path):
            continue
        total += int(added) + int(deleted)
    return total


def commit_production_lines(root: Path, sha: str) -> int:
    done = git(
        root, "diff-tree", "--root", "--no-commit-id", "--numstat", "-M", "-r", sha
    )
    return production_lines(done.stdout)


def change_production_lines(root: Path, base: str) -> int:
    done = git(root, "diff", "--numstat", "-M", f"{base}...HEAD")
    return production_lines(done.stdout)


def size_exception(cdir: Path) -> str | None:
    """The text of design.md's `## Size exception` section, or None when absent or empty."""
    design = cdir / "design.md"
    if not design.is_file():
        return None
    match = SIZE_EXCEPTION.search(design.read_text())
    text = match[1].strip() if match else ""
    return text or None


def is_size_problem(problem: str) -> bool:
    return any(pattern in problem for pattern in SIZE_PATTERNS)


def apply_size_exception(
    cdir: Path, problems: list[str]
) -> tuple[list[str], list[str]]:
    """Size problems become `note: size exception: ...` notes when design.md approves one."""
    reason = size_exception(cdir)
    if reason is None:
        return problems, []
    kept, notes = [], []
    for problem in problems:
        if is_size_problem(problem):
            notes.append(f"note: size exception: {problem}")
        else:
            kept.append(problem)
    return kept, notes


def changed_production_files(root: Path, base: str) -> list[str]:
    """The production .py files the change modified, and that still exist."""
    done = git(root, "diff", "--name-only", "-M", "--diff-filter=d", f"{base}...HEAD")
    return [
        path
        for path in done.stdout.splitlines()
        if path.endswith(".py") and not is_test_file(path) and (root / path).is_file()
    ]


def added_rows(root: Path, base: str, path: str) -> set[int]:
    """The new-file row numbers `<base>...HEAD` added to one file."""
    done = git(root, "diff", "-U0", "-M", f"{base}...HEAD", "--", path)
    rows: set[int] = set()
    line_no = 0
    for raw in done.stdout.splitlines():
        if raw.startswith("@@"):
            match = HUNK.match(raw)
            line_no = int(match[1]) if match else 0
        elif raw.startswith(("+++", "---")):
            continue
        elif raw.startswith("+"):
            rows.add(line_no)
            line_no += 1
    return rows


def function_spans(source: str) -> list[tuple[int, int]]:
    """Each function's (def line, last line), including async functions."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    return [
        (node.lineno, node.end_lineno or node.lineno)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def ruff_command() -> list[str] | None:
    if shutil.which("ruff"):
        return ["ruff"]
    if shutil.which("uv"):
        return ["uv", "run", "ruff"]
    return None


def strict_violations(root: Path, base: str) -> list[str]:
    """Ruff's strict rules on the production .py files the change touched.

    Reports only a violation whose own rows, or whose function's span when the violation
    sits on that function's def line, contain a row the change added.
    """
    paths = changed_production_files(root, base)
    if not paths:
        return []
    exe = ruff_command()
    if exe is None:
        return ["cannot run the strict rules: ruff not found (uv not found either)"]
    done = run(
        [*exe, "check", "--select", STRICT_SELECT, "--output-format", "json", *paths],
        root,
    )
    try:
        items = json.loads(done.stdout)
    except json.JSONDecodeError:
        text = (done.stderr or done.stdout).strip().splitlines()
        return [
            f"ruff check --select {STRICT_SELECT}: {text[0] if text else 'no output'}"
        ]
    problems = []
    added_cache: dict[str, set[int]] = {}
    spans_cache: dict[str, list[tuple[int, int]]] = {}
    for item in items:
        path = item.get("filename", "")
        if path not in added_cache:
            added_cache[path] = added_rows(root, base, path)
            spans_cache[path] = function_spans((root / path).read_text())
        added = added_cache[path]
        row = item.get("location", {}).get("row", 0)
        end_row = item.get("end_location", {}).get("row", row)
        own = any(line in added for line in range(row, end_row + 1))
        spanned = any(
            start == row and any(start <= line <= finish for line in added)
            for start, finish in spans_cache[path]
        )
        if own or spanned:
            problems.append(
                f"{path}:{row}: {item.get('code', '')} {item.get('message', '')}"
            )
    return problems


def history(root: Path, base: str) -> list[Commit]:
    done = git(
        root,
        "log",
        "--reverse",
        "--no-merges",
        "--format=%H%x1f%s%x1f%b%x1e",
        f"{base}..HEAD",
    )
    if done.returncode:
        raise SddError(f"cannot read git history {base}..HEAD: {done.stderr.strip()}")
    commits = []
    for record in done.stdout.split("\x1e"):
        record = record.strip("\n")
        if not record:
            continue
        sha, subject, body = record.split("\x1f")
        files = git(
            root, "diff-tree", "--root", "--no-commit-id", "--name-only", "-r", sha
        )
        commits.append(Commit(sha[:7], subject, body, files.stdout.splitlines()))
    return commits


@dataclass
class DisciplineContext:
    root: Path
    issue: int
    tasks: dict[str, Task]
    slices: dict[str, str]
    tasks_file: str
    first: dict[tuple[str, int, str], int] = field(default_factory=dict)


@dataclass
class TaskCommit:
    commit: Commit
    index: int
    task: Task
    prefix: str
    group_number: int
    slice_id: str


def _spec_or_wiki_problems(
    label: str, commit: Commit, prefix: str, flow: re.Match[str]
) -> list[str]:
    home = "openspec/" if prefix == "spec" else "wiki/"
    outside = [
        path
        for path in commit.files
        if not path.startswith(home)
        and not (prefix == "spec" and path == "tokenomics.md")
    ]
    problems = []
    if flow[3]:
        problems.append(f"{label}: a {prefix} commit names the issue, not a task")
    if outside:
        problems.append(f"{label}: touches {', '.join(outside)}, outside {home}")
    return problems


def _red_commit_problems(
    ctx: DisciplineContext, label: str, tc: TaskCommit, configs: list[str]
) -> list[str]:
    problems = []
    other = [
        path
        for path in tc.commit.files
        if not is_test_file(path)
        and path != ctx.tasks_file
        and path not in configs
        and not path.startswith("openspec/")
    ]
    if other:
        problems.append(
            f"{label}: a {tc.prefix} commit touches tests and tasks.md only, not {', '.join(other)}"
        )
    key = ("green", tc.group_number, tc.slice_id)
    if key in ctx.first and "Review: round" not in tc.commit.body:
        problems.append(
            f"{label}: changes a test of group {tc.group_number} after its green commit "
            "without citing `Review: round k #n`"
        )
    ctx.first.setdefault(("test", tc.group_number, tc.slice_id), tc.index)
    return problems


def _green_commit_problems(
    ctx: DisciplineContext, label: str, tc: TaskCommit
) -> list[str]:
    problems = []
    tests = [path for path in tc.commit.files if is_test_file(path)]
    if tests:
        problems.append(
            f"{label}: a green commit never touches a test: {', '.join(tests)}"
        )
    lines = commit_production_lines(ctx.root, tc.commit.sha)
    if lines > MAX_GREEN_LINES:
        problems.append(
            f"{label}: changes {lines} production lines, more than {MAX_GREEN_LINES}"
        )
    ctx.first.setdefault(("green", tc.group_number, tc.slice_id), tc.index)
    return problems


def _task_commit_problems(
    ctx: DisciplineContext, label: str, tc: TaskCommit
) -> tuple[list[str], list[str]]:
    problems: list[str] = []
    notes: list[str] = []
    if tc.task.kind != KIND_OF[tc.prefix]:
        problems.append(
            f"{label}: task {tc.task.number} is [{tc.task.kind}]; "
            f"{tc.prefix} is for [{KIND_OF[tc.prefix]}]"
        )
    spec_files = [
        path
        for path in tc.commit.files
        if path.startswith("openspec/") and path != ctx.tasks_file
    ]
    if spec_files:
        problems.append(
            f"{label}: changes {', '.join(spec_files)}: only spec(#{ctx.issue}) commits do"
        )
    configs = [
        path for path in tc.commit.files if PurePosixPath(path).name in CONFIG_FILES
    ]
    if configs:
        notes.append(
            f"note: {label} changes {', '.join(configs)}: check it skips or deselects nothing"
        )
    if tc.prefix in ("red", "guard"):
        problems += _red_commit_problems(ctx, label, tc, configs)
    elif tc.prefix == "green":
        problems += _green_commit_problems(ctx, label, tc)
    return problems, notes


def _flow_commit_problems(
    ctx: DisciplineContext, commit: Commit, index: int
) -> tuple[list[str], list[str], str | None]:
    """Problems and notes for one commit; the task number it names, if any."""
    label = f"commit {commit.sha} '{commit.subject}'"
    flow = FLOW.match(commit.subject)
    if not flow:
        return (
            [
                f"{label}: not a flow commit: red|guard|green|remove|spec|wiki(#{ctx.issue}…)"
            ],
            [],
            None,
        )
    prefix, number = flow[1], int(flow[2])
    problems = (
        [f"{label}: names #{number}, this branch is #{ctx.issue}"]
        if number != ctx.issue
        else []
    )
    if prefix in ("spec", "wiki"):
        return problems + _spec_or_wiki_problems(label, commit, prefix, flow), [], None
    if not flow[3]:
        return [*problems, f"{label}: names no task (#{ctx.issue}-N.k)"], [], None
    number_text, group_number = f"{flow[3]}.{flow[4]}", int(flow[3])
    task = ctx.tasks.get(number_text)
    if task is None:
        return [*problems, f"{label}: task {number_text} is not in tasks.md"], [], None
    slice_id = ctx.slices.get(number_text, number_text)
    tc = TaskCommit(commit, index, task, prefix, group_number, slice_id)
    found, notes = _task_commit_problems(ctx, label, tc)
    return problems + found, notes, number_text


def _red_before_green_problems(
    groups: list[Group], ctx: DisciplineContext
) -> list[str]:
    problems = []
    for group in groups:
        for code_number in {t.number for t in group.tasks if t.kind == "code"}:
            red = ctx.first.get(("test", group.number, code_number))
            green = ctx.first.get(("green", group.number, code_number))
            tested = any(
                ctx.slices.get(t.number) == code_number and t.kind in ("test", "guard")
                for t in group.tasks
            )
            if tested and green is not None and (red is None or red > green):
                problems.append(
                    f"group {group.number}: its first green commit comes before its red one"
                )
    return problems


def discipline(
    root: Path, groups: list[Group], issue: int, change_id: str, base: str
) -> tuple[list[str], list[str]]:
    """Commit discipline on base..HEAD: problems, and notes for the reviewer."""
    ctx = DisciplineContext(
        root=root,
        issue=issue,
        tasks={task.number: task for task in all_tasks(groups)},
        slices=task_slices(groups),
        tasks_file=f"openspec/changes/{change_id}/tasks.md",
    )
    problems: list[str] = []
    notes: list[str] = []
    named: set[str] = set()
    for index, commit in enumerate(history(root, base)):
        found, commit_notes, number_text = _flow_commit_problems(ctx, commit, index)
        problems += found
        notes += commit_notes
        if number_text:
            named.add(number_text)
    problems += _red_before_green_problems(groups, ctx)
    for task in ctx.tasks.values():
        if task.done and task.number not in named:
            problems.append(
                f"tasks.md:{task.line}: task {task.number} is ticked but no commit names it"
            )
    return problems, notes


def missing_tests(root: Path, groups: list[Group]) -> list[str]:
    problems = []
    for task in all_tasks(groups):
        if task.kind in ("test", "guard") and task.test_id:
            path, _, symbol = task.test_id.partition("::")
            name = symbol.split("::")[-1].split("[")[0]
            source = root / path
            if not source.is_file():
                problems.append(f"tasks.md:{task.line}: {task.test_id}: no such file")
            elif not symbol_defined(source.read_text(), name):
                problems.append(
                    f"tasks.md:{task.line}: {task.test_id}: not defined there"
                )
    return problems


def tracked_changes(root: Path) -> list[str]:
    """Active changes committed to the current branch."""
    done = git(root, "ls-files", "openspec/changes")
    ids = set()
    for path in done.stdout.splitlines():
        parts = PurePosixPath(path).parts
        if len(parts) > 3 and parts[2] != "archive":
            ids.add(parts[2])
    return sorted(ids)


def drift(root: Path, number: int, change_id: str, cdir: Path) -> list[str]:
    issue_id, files = issue_change(root, number)
    if issue_id != change_id:
        return [f"drift: issue #{number} carries change {issue_id}, not {change_id}"]
    local = change_files(cdir)
    problems = []
    for path in ordered(sorted(set(files) | set(local))):
        if path not in local:
            problems.append(f"drift: issue #{number} has {path}, the mirror does not")
        elif path not in files:
            problems.append(f"drift: the mirror has {path}, issue #{number} does not")
        elif local[path] != files[path]:
            problems.append(
                f"drift: {path} differs from issue #{number}: sdd.py diff {number}"
            )
    return problems


def _unarchived_change_problems(root: Path) -> list[str]:
    if current_branch(root) != default_branch(root):
        return []
    return [
        f"{default_branch(root)} has the active change {cid}: it was merged without "
        "`openspec archive`"
        for cid in tracked_changes(root)
    ]


def _base_check_problems(
    root: Path, cdir: Path, change_id: str, issue: int | None, base: str
) -> tuple[list[str], list[str]]:
    on = on_branch(root)
    if issue is None or not on or on[1] != change_id:
        return [
            f"--base needs the change's branch <n>-{change_id}, not {current_branch(root)}"
        ], []
    if not (cdir / "tasks.md").is_file():
        return [], []
    groups = parse_tasks((cdir / "tasks.md").read_text())
    problems = [
        f"tasks.md:{task.line}: task {task.number} is not ticked"
        for task in all_tasks(groups)
        if not task.done
    ]
    found, notes = discipline(root, groups, issue, change_id, base)
    problems += found + missing_tests(root, groups)
    total = change_production_lines(root, base)
    if total > MAX_CHANGE_LINES:
        problems.append(
            f"the change adds and deletes {total} production lines, more than {MAX_CHANGE_LINES}"
        )
    elif total > WARN_CHANGE_LINES:
        notes.append(
            f"note: the change adds and deletes {total} production lines, "
            f"more than {WARN_CHANGE_LINES}"
        )
    problems += strict_violations(root, base)
    verdict, _ = review_state(cdir)
    log = root / "wiki" / "log.md"
    if verdict == "APPROVED" and (
        not log.is_file() or f"#{issue} · {change_id}" not in log.read_text()
    ):
        problems.append(
            f"wiki/log.md has no line for #{issue} · {change_id}: call wiki-generator"
        )
    return problems, notes


def run_check(
    root: Path,
    change_id: str | None,
    base: str | None = None,
    remote: bool = False,
    issue: int | None = None,
) -> tuple[list[str], list[str]]:
    problems = _unarchived_change_problems(root)
    notes: list[str] = []
    if change_id is None:
        if base or remote:
            raise SddError(
                "no change: pass --change or work on its <n>-<change-id> branch"
            )
        return problems, notes
    cdir = change_path(root, change_id)
    if cdir is None:
        raise SddError(f"no change {change_id} in openspec/changes/")
    problems += format_problems(cdir)
    if (cdir / "tasks.md").is_file():
        problems += traceability(cdir)
    if cdir.parent.name != "archive":
        problems += validate(root, change_id)
    on = on_branch(root)
    issue = issue or (on[0] if on and on[1] == change_id else None)
    if base:
        found, notes = _base_check_problems(root, cdir, change_id, issue, base)
        problems += found
    if remote:
        if issue is None:
            raise SddError(
                "--remote needs the issue: pass --issue N or work on its branch"
            )
        problems += drift(root, issue, change_id, cdir)
    problems, exempted = apply_size_exception(cdir, problems)
    return problems, notes + exempted


# --- commands ----------------------------------------------------------------------------


def rules_block_range(text: str) -> tuple[int, int] | None:
    """The (start, end) line indices of the layer's rules block in config.yaml, if present.

    end is the closing marker line, or the file's last line when the block predates it.
    """
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if RULES_MARKER in line), None)
    if start is None:
        return None
    end = next(
        (i for i in range(start, len(lines)) if lines[i].strip() == CLOSING_MARKER),
        len(lines) - 1,
    )
    return start, end


def cmd_init(args: argparse.Namespace) -> int:
    root = args.root
    if (root / "openspec").is_dir():
        print("openspec/ already exists: keeping its configuration")
    else:
        exe = shutil.which("openspec")
        if not exe:
            raise SddError(f"openspec CLI not found: {INSTALL}")
        done = run([exe, "init", "--tools", "none", "--no-animation", str(root)], root)
        if done.returncode:
            raise SddError(
                f"openspec init failed: {(done.stderr or done.stdout).strip()}"
            )
        print("openspec init --tools none: created openspec/")
    config = root / "openspec" / "config.yaml"
    text = config.read_text() if config.is_file() else "schema: spec-driven\n"
    new_rules = RULES_FILE.read_text()
    block = rules_block_range(text)
    if block is not None:
        start, end = block
        lines = text.splitlines()
        current = "\n".join(lines[start : end + 1]) + "\n"
        if tidy(current) == tidy(new_rules):
            print("openspec/config.yaml already has this layer's rules")
            return 0
        config.write_text(
            "\n".join(
                lines[:start] + new_rules.rstrip("\n").split("\n") + lines[end + 1 :]
            )
            + "\n"
        )
        print("refreshed this layer's rules in openspec/config.yaml")
        return 0
    if re.search(r"(?m)^(rules|operations):", text):
        print(
            "openspec/config.yaml has rules of its own: merge this block into it by hand\n"
        )
        print(new_rules)
        return 1
    config.write_text(text.rstrip("\n") + "\n\n" + new_rules)
    print("added this layer's rules to openspec/config.yaml")
    return 0


def cmd_body(args: argparse.Namespace) -> int:
    on = on_branch(args.root)
    change_id = args.change or (on[1] if on else None)
    if change_id is None:
        raise SddError("pass --change ID")
    cdir = args.root / "openspec" / "changes" / change_id
    if not cdir.is_dir():
        raise SddError(f"no change {change_id} in openspec/changes/")
    missing = format_problems(cdir)
    if missing:
        raise SddError("; ".join(missing))
    body = render_body(change_id, change_files(cdir))
    if len(body) > MAX_BODY:
        raise SddError(
            f"the body is {len(body)} characters, over GitHub's {MAX_BODY}: split the change"
        )
    if args.out:
        args.out.write_text(body)
        print(f"wrote {args.out}")
    else:
        sys.stdout.write(body)
    return 0


def cmd_branch(args: argparse.Namespace) -> int:
    change_id, _ = issue_change(args.root, args.issue)
    print(f"{args.issue}-{change_id}")
    return 0


def cmd_skip_specs(args: argparse.Namespace) -> int:
    root = args.root
    cdir = root / "openspec" / "changes" / args.change
    if not cdir.is_dir():
        raise SddError(f"no change {args.change} in openspec/changes/")
    if not args.off and any(cdir.glob("specs/**/spec.md")):
        raise SddError(
            f"{args.change} has delta specs under specs/: remove them first, "
            "or leave skip_specs off"
        )
    set_skip_specs(cdir, schema_name(root), on=not args.off)
    print(f"{args.change}: skip_specs {'off' if args.off else 'on'}")
    return 0


def cmd_pull(args: argparse.Namespace) -> int:
    root = args.root
    change_id, files = issue_change(root, args.issue)
    cdir = root / "openspec" / "changes" / change_id
    if (cdir / "tasks.md").is_file():
        files["tasks.md"] = merge_progress(
            files["tasks.md"], (cdir / "tasks.md").read_text()
        )
    write_change(cdir, files, schema_name(root))
    print(
        f"pulled #{args.issue} into openspec/changes/{change_id}/ ({len(files)} files)"
    )
    expected = f"{args.issue}-{change_id}"
    if current_branch(root) != expected:
        print(
            f"note: you are on {current_branch(root)}; this change belongs on {expected}"
        )
    return 0


def cmd_diff(args: argparse.Namespace) -> int:
    root = args.root
    change_id, files = issue_change(root, args.issue)
    cdir = root / "openspec" / "changes" / change_id
    if not cdir.is_dir():
        raise SddError(
            f"no mirror of #{args.issue} in openspec/changes/{change_id}/: sdd.py pull {args.issue}"
        )
    local = change_files(cdir)
    drifted = 0
    for path in ordered(sorted(set(files) | set(local))):
        if local.get(path) == files.get(path):
            continue
        drifted += 1
        sys.stdout.writelines(
            difflib.unified_diff(
                files.get(path, "").splitlines(keepends=True),
                local.get(path, "").splitlines(keepends=True),
                f"issue #{args.issue}/{path}",
                f"mirror/{path}",
            )
        )
    print(
        f"mirror matches #{args.issue}"
        if not drifted
        else f"drift: {drifted} file(s) differ"
    )
    return 1 if drifted else 0


def stale_reasons(root: Path, issue: dict) -> tuple[str, list[str]]:
    change_id, files = parse_body(issue["body"])
    reasons = []
    if issue.get("state", "OPEN") != "OPEN":
        reasons.append(f"the issue is {issue['state'].lower()}")
    reasons += [
        problem.removeprefix("openspec: ")
        for problem in validate_files(root, change_id, files)
    ]
    for path, mode in design_files(files["design.md"]) or []:
        if mode == "modify" and not (root / path).exists():
            reasons.append(f"design.md modifies {path}, which no longer exists")
    for spec in files:
        if spec.startswith("specs/"):
            living = "openspec/" + spec
            done = git(
                root,
                "log",
                f"--since={issue['createdAt']}",
                "--format=%h %s",
                "--",
                living,
            )
            changed = done.stdout.strip().splitlines()
            if changed:
                reasons.append(
                    f"{living} changed since the issue was written: {changed[0]}"
                )
    return change_id, reasons


def cmd_stale(args: argparse.Namespace) -> int:
    root = args.root
    fields = "number,title,body,state,createdAt"
    if args.all:
        if not shutil.which("gh"):
            raise SddError("gh not found: install the GitHub CLI and run gh auth login")
        done = run(
            [
                "gh",
                "issue",
                "list",
                "--state",
                "open",
                "--limit",
                "200",
                "--json",
                fields,
            ],
            root,
        )
        if done.returncode:
            raise SddError(f"gh issue list: {done.stderr.strip() or 'failed'}")
        issues = [
            i
            for i in json.loads(done.stdout)
            if CHANGE_MARK.search(i.get("body") or "")
        ]
    else:
        issues = [gh_issue(root, args.issue, fields)]
    stale = 0
    for issue in issues:
        try:
            change_id, reasons = stale_reasons(root, issue)
        except SddError as err:
            change_id, reasons = "?", [str(err)]
        stale += bool(reasons)
        verdict = "stale: " + "; ".join(reasons) if reasons else "still applies"
        print(f"#{issue['number']}  {change_id}  {verdict}")
    if args.all and not issues:
        print("no open issue carries an OpenSpec change")
    return 1 if stale else 0


def cmd_status(args: argparse.Namespace) -> int:
    root = args.root
    has_openspec = (root / "openspec").is_dir()
    on = on_branch(root)
    if args.brief and not has_openspec and not on:
        return 0
    lines = []
    if not has_openspec:
        lines.append("openspec/ is not set up: run sdd.py init")
    else:
        if not shutil.which("openspec"):
            lines.append(f"openspec CLI not found: {INSTALL}")
        config = root / "openspec" / "config.yaml"
        if config.is_file() and RULES_MARKER not in config.read_text():
            lines.append(
                "openspec/config.yaml lacks this layer's rules: run sdd.py init"
            )
    current = None
    if on:
        issue, current = on
        cdir = root / "openspec" / "changes" / current
        if (cdir / "tasks.md").is_file():
            tasks = all_tasks(parse_tasks((cdir / "tasks.md").read_text()))
            done = sum(task.done for task in tasks)
            parts = [f"#{issue} {current}", f"tasks {done}/{len(tasks)}"]
            following = next((task for task in tasks if not task.done), None)
            if following:
                text = (
                    following.text
                    if len(following.text) <= 70
                    else following.text[:69] + "…"
                )
                parts.append(f"next {following.number} {text}")
            verdict, rounds = review_state(cdir)
            if verdict:
                parts.append(f"review {verdict}, {rounds}/{MAX_ROUNDS} rounds")
            lines.append(" · ".join(parts))
            blocked = cdir / "BLOCKED.md"
            if blocked.is_file():
                reason = next(
                    (
                        line
                        for line in blocked.read_text().splitlines()
                        if line.strip() and not line.startswith("#")
                    ),
                    "",
                )
                lines.append(f"BLOCKED: {reason.strip()}")
            lines.append(f"resume with /implement-issue {issue}")
        elif change_path(root, current):
            lines.append(
                f"#{issue} {current} is archived on this branch: the PR carries it"
            )
        else:
            lines.append(
                f"#{issue} {current}: no mirror yet; start with /implement-issue {issue}"
            )
    changes = root / "openspec" / "changes"
    others = (
        sorted(
            p.name
            for p in changes.iterdir()
            if p.is_dir() and p.name not in ("archive", current)
        )
        if changes.is_dir()
        else []
    )
    if others:
        lines.append("other changes in openspec/changes/: " + ", ".join(others))
    for line in lines:
        print(f"SDD: {line}" if args.brief else line)
    if not args.brief and not lines:
        print("nothing in progress")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    on = on_branch(args.root)
    change_id = args.change or (on[1] if on else None)
    problems, notes = run_check(
        args.root, change_id, args.base, args.remote, args.issue
    )
    for line in problems + notes:
        print(line)
    print(f"check: {len(problems)} problem(s)" if problems else "check ok")
    return 1 if problems else 0


def cmd_tokenomics(args: argparse.Namespace) -> int:
    root = args.root
    on = on_branch(root)
    if not on or on[0] != args.issue:
        raise SddError(
            f"not on branch {args.issue}-<change-id>: switch to it before recording tokenomics"
        )
    issue, change_id = on
    _, rounds = review_state(root / "openspec" / "changes" / change_id)
    exe = shutil.which("opencode")
    if not exe:
        raise SddError("opencode CLI not found: https://opencode.ai")
    done = run([exe, "stats", "--project", ".", "--all", "--cost", "--json"], root)
    if done.returncode:
        raise SddError(f"opencode stats failed: {(done.stderr or done.stdout).strip()}")
    try:
        stats = json.loads(done.stdout)
    except json.JSONDecodeError as err:
        raise SddError(f"opencode stats did not return JSON: {err}") from err
    path = root / "tokenomics.md"
    rows = read_tokenomics(path)
    cost = float(stats.get("cost", 0))
    previous = rows[-1].cost if rows else 0.0
    row = TokenomicsRow(
        issue=issue,
        change_id=change_id,
        date=dt.date.today().isoformat(),
        rounds=rounds,
        tokens_in=int(stats.get("tokens", {}).get("input", 0)),
        tokens_out=int(stats.get("tokens", {}).get("output", 0)),
        cost=cost,
        delta=cost - previous,
    )
    write_tokenomics(path, [*rows, row])
    print(
        f"tokenomics: #{issue} {change_id} — {rounds} round(s), "
        f"{row.delta:+.2f} (cumulative {cost:.2f})"
    )
    flag = budget_flag(rows, row.delta)
    if flag:
        print(flag)
    return 0


def cmd_stop_gate(args: argparse.Namespace) -> int:
    data: dict = {}
    if not sys.stdin.isatty():
        try:
            data = json.loads(sys.stdin.read() or "{}")
        except json.JSONDecodeError:
            data = {}
    if data.get("stop_hook_active"):
        return 0
    root = args.root
    on = on_branch(root)
    if not on:
        return 0
    issue, change_id = on
    cdir = root / "openspec" / "changes" / change_id
    if not (cdir / "tasks.md").is_file() or (cdir / "BLOCKED.md").is_file():
        return 0
    tasks = all_tasks(parse_tasks((cdir / "tasks.md").read_text()))
    verdict, _ = review_state(cdir)
    if any(not task.done for task in tasks) and verdict != "APPROVED":
        return 0
    failures = []
    try:
        problems, _ = run_check(root, change_id, default_branch(root))
    except SddError as err:
        problems = [str(err)]
    if problems:
        failures.append(
            "sdd.py check --base:\n" + "\n".join(f"  {p}" for p in problems[:15])
        )
    elif not shutil.which("uv"):
        print("stop-gate: uv not found, so the suite was not run", file=sys.stderr)
        return 0
    else:
        for cmd in (["uv", "run", "ruff", "check", "."], ["uv", "run", "pytest", "-q"]):
            try:
                done = run(cmd, root, timeout=540)
            except subprocess.TimeoutExpired:
                failures.append(f"{' '.join(cmd)} timed out")
                break
            if done.returncode:
                tail = (done.stdout + done.stderr).strip().splitlines()[-15:]
                failures.append(
                    f"{' '.join(cmd)} failed:\n" + "\n".join(f"  {t}" for t in tail)
                )
                break
    if not failures:
        return 0
    print(
        f"#{issue} {change_id} is marked as done but fails its checks:\n"
        + "\n".join(failures)
        + "\nFix it, or block it (BLOCKED.md, label and issue comment) before stopping.",
        file=sys.stderr,
    )
    return 2


COMMANDS = {
    "init": cmd_init,
    "body": cmd_body,
    "branch": cmd_branch,
    "skip-specs": cmd_skip_specs,
    "pull": cmd_pull,
    "diff": cmd_diff,
    "stale": cmd_stale,
    "status": cmd_status,
    "check": cmd_check,
    "tokenomics": cmd_tokenomics,
    "stop-gate": cmd_stop_gate,
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--root", type=Path, default=Path("."), help="the project root")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init")
    body = sub.add_parser("body")
    body.add_argument("--change")
    body.add_argument("--out", type=Path)
    for name in ("branch", "pull", "diff", "tokenomics"):
        sub.add_parser(name).add_argument("issue", type=int)
    skip_specs = sub.add_parser("skip-specs")
    skip_specs.add_argument("change")
    skip_specs.add_argument("--off", action="store_true")
    stale = sub.add_parser("stale")
    which = stale.add_mutually_exclusive_group(required=True)
    which.add_argument("issue", type=int, nargs="?")
    which.add_argument("--all", action="store_true")
    sub.add_parser("status").add_argument("--brief", action="store_true")
    check = sub.add_parser("check")
    check.add_argument("--change")
    check.add_argument("--base")
    check.add_argument("--remote", action="store_true")
    check.add_argument("--issue", type=int)
    sub.add_parser("stop-gate")
    args = parser.parse_args(argv)
    args.root = args.root.resolve()
    try:
        return COMMANDS[args.command](args)
    except SddError as err:
        print(f"error: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
