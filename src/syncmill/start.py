"""Pure helpers behind ``syncmill start`` on a real project (#171).

Nothing here asks a question, runs a command or writes a file: the CLI owns the
conversation and reuses the existing ``run``/``diff``/``apply`` commands. This
module finds verification-command candidates by reading well-known files, and
renders the confirmation screen shown before any agent starts (also what
``start --dry-run`` prints).
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shlex
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from syncmill.artifacts import printable_name

#: Read at most this much of a marker file; discovery never needs more.
_MAX_READ_BYTES = 1024 * 1024
_MAKE_TEST_TARGET = re.compile(r"^test\s*:", re.MULTILINE)
#: What `npm init` writes when there are no tests: not a verification command.
_NPM_PLACEHOLDER = "no test specified"


@dataclass(frozen=True)
class GateSuggestion:
    command: str
    source: str  # the file that suggested it, relative to the repository


def _read(path: Path) -> str | None:
    try:
        if not path.is_file() or path.is_symlink():
            return None
        with path.open("rb") as handle:
            return handle.read(_MAX_READ_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return None


def discover_gate_commands(repo: Path) -> list[GateSuggestion]:
    """Verification-command candidates from a fixed table of well-known files.

    Read-only: files are read, never executed, so discovery cannot run a
    repository script. The order is the table's, and a command appears once.

    A file counts only when a directory entry has exactly its name. Opening by
    name would not do: on a case-insensitive filesystem opening "makefile"
    finds "Makefile" (or "package.json" finds "PACKAGE.JSON"), and the
    suggestion would name a file that is not there (#249). Matching the
    entries keeps the source true to the disk and the result the same on
    every filesystem.
    """
    found: list[GateSuggestion] = []
    try:
        listed = {entry.name for entry in os.scandir(repo)}
    except OSError:
        listed = set()

    def read(name: str) -> str | None:
        return _read(repo / name) if name in listed else None

    def add(command: str, source: str) -> None:
        if all(s.command != command for s in found):
            found.append(GateSuggestion(command, source))

    pyproject = read("pyproject.toml")
    if pyproject is not None and "pytest" in pyproject:
        add("python -m pytest -q", "pyproject.toml")
    package = read("package.json")
    if package is not None:
        try:
            scripts = json.loads(package).get("scripts") or {}
        except (ValueError, AttributeError, RecursionError):
            scripts = {}
        test = scripts.get("test") if isinstance(scripts, dict) else None
        if isinstance(test, str) and test.strip() and _NPM_PLACEHOLDER not in test:
            add("npm test", "package.json")
    for name in ("GNUmakefile", "makefile", "Makefile"):  # GNU make's order
        text = read(name)
        if text is not None and _MAKE_TEST_TARGET.search(text):
            add("make test", name)
            break
    if read("Cargo.toml") is not None:
        add("cargo test", "Cargo.toml")
    if read("go.mod") is not None:
        add("go test ./...", "go.mod")
    return found


def example_gate_command(repo: Path) -> str:
    """The example shown where the user types a verification command.

    Only an example, never a suggestion with a number: whether pytest is in the
    environment ``uv run`` builds by default cannot be told from the files.
    ``--locked`` because a plain ``uv run`` updates a stale lock inside the
    throwaway checkout, and the check would pass for a lock the change does not
    contain.
    """
    try:
        listed = {entry.name for entry in os.scandir(repo)}
    except OSError:
        listed = set()
    if {"uv.lock", "pyproject.toml"} <= listed and _read(repo / "uv.lock") is not None:
        if "pytest" in (_read(repo / "pyproject.toml") or ""):
            return "uv run --locked python -m pytest -q"
    return "python -m pytest -q"


def _find_program(name: str) -> str | None:
    """Where a gate would find ``name``, ``""`` when that cannot be told, or
    ``None`` when no directory on PATH has it.

    A relative or empty PATH entry is looked up in the worktree, whose content
    is not known before the agents ran, so the answer is open from the first
    such entry on; an earlier directory that has the program settles it.
    """
    for directory in os.get_exec_path():
        if not os.path.isabs(directory):
            return ""
        found = shutil.which(name, path=directory)
        if found is not None:
            return found
    return None


def _is_own_environment(program: str) -> bool:
    """Whether ``program`` lies in the virtual environment running syncmill:
    ``uvx`` and ``uv run --project`` put that one first on PATH."""
    if sys.prefix == sys.base_prefix:
        return False
    try:
        return os.path.samefile(os.path.dirname(program), os.path.join(sys.prefix, "bin"))
    except OSError:
        return False


def gate_command_problem(command: str) -> str | None:
    """Why a verification command looks unable to run here, or ``None``.

    Advice, not a verdict: ``None`` means no known problem, never that the
    command will pass. Starts no process and imports nothing.
    """
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        return f"it cannot be parsed: {printable_name(str(exc))}"
    if not argv:
        return "it is empty"
    if "/" in argv[0]:
        return None  # relative to the worktree, or the user's own path
    program = _find_program(argv[0])
    if program is None:
        return f"{printable_name(argv[0])} was not found on PATH"
    if program and argv[:3] == ["python", "-m", "pytest"] and _is_own_environment(program):
        try:
            missing = importlib.util.find_spec("pytest") is None
        except ValueError:
            missing = False
        if missing:
            return "python here is the one running syncmill, and it has no pytest"
    return None


@dataclass(frozen=True)
class StartPlan:
    """Everything the confirmation screen states, decided before any agent runs."""

    mode: str  # "single" or "compare"
    agents: tuple[str, ...]
    timeouts: tuple[int, ...]  # seconds, parallel to ``agents``
    max_calls: int
    gate_commands: tuple[str, ...]
    gate_scope: str  # "config", "this run" or "none"
    repository: str
    dirty: int  # uncommitted paths included in the starting point
    memory: str
    # The configured ``[claude] permission_mode``, or None. Shown when claude is
    # one of ``agents``: the setting can come from the project's own file, so
    # the screen says it is on before anything runs.
    claude_permission_mode: str | None = None
    # One line per gate command that looks unable to run here.
    gate_problems: tuple[str, ...] = ()


def format_duration(seconds: int) -> str:
    if seconds % 3600 == 0:
        return f"{seconds // 3600} h"
    if seconds % 60 == 0:
        return f"{seconds // 60} min"
    return f"{seconds} s"


def render_start_plan(plan: StartPlan) -> str:
    """The screen shown before running (and by ``start --dry-run``)."""
    if plan.mode == "single":
        mode = "single agent"
    else:
        mode = f"compare {len(plan.agents)} candidates (Room), then pick one to apply"
    agents = ", ".join(
        f"{printable_name(aid)} (timeout {format_duration(t)})"
        for aid, t in zip(plan.agents, plan.timeouts)
    )
    if plan.gate_commands:
        scope = {
            "config": "from your [gate] settings",
            "this run": "this run only, not saved",
        }.get(plan.gate_scope, printable_name(plan.gate_scope))
        commands = "; ".join(printable_name(cmd) for cmd in plan.gate_commands)
        check = f"{commands}  ({scope})"
        for problem in plan.gate_problems:
            check += f"\n                 warning: {printable_name(problem)}"
    else:
        check = "none — the result will be unverified"
    repository = printable_name(plan.repository)
    if plan.dirty:
        repository += (
            f"\n                 includes {plan.dirty} uncommitted change(s); editing "
            "those files before applying can make the apply refuse"
        )
    calls = "call" if plan.max_calls == 1 else "calls"
    permissions = []
    if plan.claude_permission_mode and "claude" in plan.agents:
        permissions.append(
            "  Permissions    claude runs with Claude Code's "
            f"{printable_name(plan.claude_permission_mode)} mode "
            "([claude] permission_mode)"
        )
    return "\n".join([
        "Before running:",
        f"  Mode           {mode}",
        f"  Agents         {agents}",
        *permissions,
        f"  Agent calls    at most {plan.max_calls} {calls}",
        f"  Verification   {check}",
        f"  Repository     {repository}",
        f"  Memory         {printable_name(plan.memory)}",
        "  Cost           unknown (billed by each provider's own plan)",
    ])


@dataclass(frozen=True)
class Candidate:
    """One candidate of a room round, as `start` and the trial show it."""

    label: str  # A, B, ... in the round's order
    candidate_id: str
    agent_id: str
    verdict: str  # the gate verdict, or "not run" when no gate ran
    eligible: bool
    reason: str | None  # why it cannot be applied, when not eligible
    files: tuple[str, ...]
    patch_sha256: str | None = None  # the reviewed patch, to bind a selection to


def room_candidates(compare: dict) -> list[Candidate]:
    """The latest round's candidates from a ``room compare --json`` document.

    Raises ``ValueError`` when the document does not have that shape.
    """
    try:
        rows = compare["rounds"][-1]["candidates"]
        return [
            Candidate(
                label=chr(ord("A") + i),
                candidate_id=row["candidate_id"],
                agent_id=row["member_id"],
                verdict=(row.get("gate") or {}).get("verdict") or "not run",
                eligible=bool(row["eligible"]),
                reason=row.get("not_eligible_reason"),
                files=tuple(row.get("files_changed") or ()),
                patch_sha256=(row.get("patch") or {}).get("sha256"),
            )
            for i, row in enumerate(rows)
        ]
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError(f"could not read the comparison: {exc!r}") from exc


def candidate_lines(candidates: list[Candidate]) -> list[str]:
    """One aligned line per candidate: label, agent, verification, files."""
    lines = []
    for cand in candidates:
        if cand.verdict == "passed":
            status = "verification passed"
        elif cand.verdict == "not run":
            status = "not verified"
        else:
            status = f"verification {printable_name(cand.verdict).upper()}"
        if not cand.eligible and cand.reason and cand.verdict in ("passed", "not run"):
            status += f" ({printable_name(cand.reason)})"
        files = ", ".join(printable_name(f) for f in cand.files) or "-"
        label = printable_name(cand.label)
        agent_id = printable_name(cand.agent_id)
        lines.append(
            f"  {label}  {agent_id:<10} {status:<22} {files}"
        )
    return lines

