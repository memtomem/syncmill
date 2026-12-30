"""``syncmill check``: run old and new side by side and say what broke.

The order of work, each step reading what the previous one left on disk:

    prepared pair -> scanners -> hunting tasks -> replay of every script
    -> judgement -> folding by cause -> ranking -> report

Agents only suggest. A difference is reported when its script was replayed here
and behaved differently every time (``Observation.regression``); it decides the
answer only when a judge, who did not see the hunter's reasoning, called it
accidental and somebody would notice it. Everything else that reproduced is
listed apart, never dropped.

A check directory is resumable. Its layout is the interface between this module
and whoever answers the prompts, an agent CLI or a person:

    pair.json  old/ new/ tools/ run   written by ``check_env``
    check.json scan.json observations.json   this module's state
    tasks/NN.md  tasks/judge-NN.md    prompts
    answers/NN.json                   answers, one per prompt, any text that
                                      contains the JSON object the prompt asks for
    answers/NN.partial.json           an answer that was cut off, once a whole one
                                      replaced it; its scripts are still replayed
    work/  judge/                     working directories of hunters and judges
    report.json report.md scripts/    the result

Agents get a prompt and a working directory and nothing else: no memory, no
other agent's answer. Hunters work next to a copy of the sources, so nothing
they edit can reach the trees the scripts are replayed on.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import json
import os
import re
import shutil
import subprocess
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from syncmill import check_env, check_hunt, check_replay, check_sandbox, check_scan
from syncmill.agents import AgentRunner, aexecute_each
from syncmill.artifacts import printable_name, printable_text
from syncmill.check_model import (
    CheckError,
    CheckReport,
    Finding,
    Observation,
    Outcome,
    Pair,
    Probe,
    Verdict,
)
from syncmill.config import CheckConfig
from syncmill.git_env import isolated_git_env
from syncmill.memory import run_async
from syncmill.models import FailureKind, TaskResult, TaskStatus
from syncmill.worktree import (
    WorkspaceError,
    _run_git,
    capture_repository_snapshot,
    fingerprint_matches,
    git_apply_argv,
)

STATE_VERSION = 1
#: ``agents``: agents hunt and judge. ``manual``: prompts are written and the
#: answers come from outside. ``scanners``: no prompts at all.
Mode = Literal["agents", "manual", "scanners"]

EXIT_CODES = {"no_break_found": 0, "breaks": 1, "incomplete": 2}

_DECIDE = "decide"  # the task that asks what would hold the release
_MAX_DECIDED = 20  # differences weighed in it; one prompt has room for no more
_HEAVY = (
    "old", "new", "tools", "optional", "work", "judge", "replay", "scan", ".work", "run",
)
_OUTPUT_SHOWN_CHARS = 4000
_COPY_FILE_MAX_BYTES = 5 * 1024 * 1024
#: Files that coding agents obey when they find them in a tree. The compared
#: packages may ship them, and there they are data.
_INSTRUCTION_FILES = {
    "claude.md", "claude.local.md", "agents.md", "agents.override.md", "gemini.md",
    ".claude", ".claude-plugin", ".codex", ".kimi", ".gemini", ".cursor", ".mcp.json", ".git",
    "__pycache__", "node_modules",
}
_DEAD_KINDS = {FailureKind.LAUNCH, FailureKind.PROVIDER_AUTH}


@dataclass(frozen=True)
class Tools:
    """What runs the compared code. Tests replace it; ``default_tools`` is real."""

    sandbox: Any
    scanners: tuple[tuple[str, Callable[..., list[Probe]]], ...]
    replay: Callable[..., list[Observation]]


def default_tools() -> Tools:
    return Tools(
        sandbox=check_sandbox.find_sandbox(),
        scanners=(
            ("names and signatures", check_scan.surface_probes),
            ("the old version's own tests", check_scan.old_test_probes),
        ),
        replay=check_replay.replay,
    )


@dataclass(frozen=True)
class Options:
    config: CheckConfig
    mode: Mode = "agents"
    agents: tuple[AgentRunner, ...] = ()
    keep: bool = False
    say: Callable[[str], None] = lambda message: None


@dataclass
class _Work:
    """What one invocation learns on the way to the report."""

    notes: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)  # any of these: not finished
    scans: list[str] = field(default_factory=list)  # scanners that finished
    dead: set[str] = field(default_factory=set)  # agents that cannot run at all
    denied: Counter[tuple[str, str]] = field(default_factory=Counter)


# ── Files ────────────────────────────────────────────────────────────────


def new_check_dir(parent: str | Path, name: str) -> Path:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.")[:60] or "check"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    try:
        root = Path(parent).expanduser().resolve() / f"{slug}-{stamp}-{uuid4().hex[:6]}"
        root.mkdir(parents=True, mode=0o700)
    except (OSError, RuntimeError) as exc:
        raise CheckError(f"cannot create a check directory under {parent}: {exc}") from exc
    return root


def _write(path: Path, text: str) -> None:
    """Replace ``path`` whole: an interrupted write must not leave half a state."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex[:8]}")
    try:
        temporary.write_text(text, encoding="utf-8", errors="replace")
        os.replace(temporary, path)
    finally:
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)


def _write_json(path: Path, value: object) -> None:
    _write(path, json.dumps(value, indent=2, ensure_ascii=True) + "\n")


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as exc:
        raise CheckError(f"cannot read {path}: {exc}") from exc


def _observation(data: dict) -> Observation:
    return Observation(
        probe=Probe(**data["probe"]),
        old=Outcome(**data["old"]),
        new=Outcome(**data["new"]),
        runs=data["runs"],
        stable=data["stable"],
        differs=data["differs"],
    )


def _load_observations(path: Path, key: str) -> list[Observation] | None:
    """Observations stored for the same ``key``, or None."""
    data = _read_json(path)
    if not isinstance(data, dict) or data.get("key") != key:
        return None
    try:
        return [_observation(item) for item in data["observations"]]
    except (KeyError, TypeError) as exc:
        raise CheckError(f"{path} is damaged; delete it to run that step again") from exc


def _save_observations(path: Path, key: str, seen: Sequence[Observation]) -> None:
    _write_json(path, {"key": key, "observations": [dataclasses.asdict(o) for o in seen]})


def _answer_path(root: Path, task_id: str) -> Path:
    return root / "answers" / f"{task_id}.json"


def _partial_id(task_id: str) -> str:
    return f"{task_id}.partial"


def _read_answer(root: Path, task_id: str) -> tuple[str, str]:
    """``(who, text)`` of an answer, ``("", "")`` when there is none. A file this
    module wrote names its agent; anything else was put there by hand."""
    path = _answer_path(root, task_id)
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return "", ""
    except OSError as exc:
        raise CheckError(f"cannot read {path}: {exc}") from exc
    with contextlib.suppress(ValueError, RecursionError):
        data = json.loads(text)
        if (
            isinstance(data, dict)
            and isinstance(data.get("agent"), str)
            and isinstance(data.get("output"), str)
        ):
            return data["agent"], data["output"]
    return "hand", text


def _save_prompt(root: Path, task_id: str, prompt: str) -> None:
    """Write a prompt. An answer to a different prompt under the same number is
    moved aside, so it can never be read as the answer to this one."""
    path = root / "tasks" / f"{task_id}.md"
    try:
        with path.open(encoding="utf-8", newline="") as file:  # keeps a carriage return
            same = file.read() == prompt
    except (OSError, ValueError):
        same = False
    if same:
        return
    answer = _answer_path(root, task_id)
    if answer.exists():
        os.replace(answer, answer.with_suffix(f".{uuid4().hex[:6]}.outdated"))
    _write(path, prompt)


def _readable_copy(source: Path, target: Path) -> None:
    """A copy to read and search, without links, huge files, and the files that
    agents would take instructions from."""

    def skipped(directory: str, names: list[str]) -> set[str]:
        out = set()
        for name in names:
            path = os.path.join(directory, name)
            if name.lower() in _INSTRUCTION_FILES or os.path.islink(path):
                out.add(name)
            elif os.path.isfile(path):
                if os.path.getsize(path) > _COPY_FILE_MAX_BYTES:
                    out.add(name)
            elif not os.path.isdir(path):
                out.add(name)  # a socket or a pipe
        return out

    if not target.exists():
        shutil.copytree(source, target, ignore=skipped)


def _workspace(path: Path) -> Path:
    """An agent's working directory, its own Git repository: Codex refuses to
    start outside one, and no agent then takes a parent repository for its own."""
    path.mkdir(parents=True, exist_ok=True)
    if not (path / ".git").exists():
        with contextlib.suppress(OSError):  # without Git an agent says so itself
            _run_git(
                ["git", "init", "-q"], cwd=str(path), env=isolated_git_env(), capture_output=True,
            )
    return path


# ── Asking agents ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Question:
    id: str
    prompt: str
    agents: tuple[AgentRunner, ...]  # in the order to try them
    cwd: Path


class _Recorder:
    """An agent that waits for a free slot and leaves its answer on disk the
    moment it has one, so an interrupted check keeps what was already paid for."""

    def __init__(self, agent: AgentRunner, slots: asyncio.Semaphore, root: Path, task_id: str,
                 usable: Callable[[str, str], bool]):
        self._agent = agent
        self._slots = slots
        self._root = root
        self._task_id = task_id
        self._usable = usable

    @property
    def agent_id(self) -> str:
        return self._agent.agent_id

    def execute(self, prompt: str, workdir: Path, timeout: int) -> TaskResult:
        raise NotImplementedError("a check only runs agents concurrently")

    async def aexecute(self, prompt: str, workdir: Path, timeout: int) -> TaskResult:
        async with self._slots:
            result = await self._agent.aexecute(prompt, workdir, timeout)
        if result.status is TaskStatus.COMPLETED:
            path = _answer_path(self._root, self._task_id)
            usable = self._usable(self._task_id, result.output)
            if usable and path.exists():
                os.replace(path, _answer_path(self._root, _partial_id(self._task_id)))
            if usable or not path.exists():
                _write_json(path, {"agent": self.agent_id, "output": result.output})
        return result


def _ask(
    root: Path, questions: Sequence[_Question], usable: Callable[[str, str], bool],
    timeout: int, options: Options, work: _Work,
) -> None:
    """Put every unanswered question to an agent, and to the next one when that
    fails. Answers land in ``answers/``; the caller reads them from there."""
    tried: dict[str, list[str]] = {q.id: [] for q in questions}
    failures: dict[str, FailureKind | None] = {}
    waiting = [q for q in questions if not usable(q.id, _read_answer(root, q.id)[1])]
    while waiting:
        picked: list[tuple[_Question, AgentRunner]] = []
        for question in waiting:
            before = tried[question.id]
            left = [a for a in question.agents if a.agent_id not in work.dead | set(before)]
            if not left and len(question.agents) == 1 and len(before) == 1:
                # One agent only: a second try is worth it when it answered in a
                # shape nobody can read, not when it could not run or ran out.
                if failures.get(question.id) is None and before[0] not in work.dead:
                    left = list(question.agents)
            if left:
                picked.append((question, left[0]))
        if not picked:
            return
        slots = asyncio.Semaphore(options.config.max_parallel)
        results = run_async(
            aexecute_each(
                [_Recorder(agent, slots, root, q.id, usable) for q, agent in picked],
                [q.prompt for q, _ in picked],
                [q.cwd for q, _ in picked],
                lambda agent_id: timeout,
                labels=[q.id for q, _ in picked],
            )
        )
        for (question, agent), result in zip(picked, results):
            tried[question.id].append(agent.agent_id)
            failures[question.id] = result.failure_kind
            for tool, count in (result.permission_denials or {}).items():
                work.denied[agent.agent_id, tool] += count
            if result.failure_kind in _DEAD_KINDS:
                work.dead.add(agent.agent_id)
            if result.status is not TaskStatus.COMPLETED:
                options.say(
                    f"{agent.agent_id} did not answer task {question.id}: "
                    f"{_line(result.error or 'no reason given', 200)}"
                )
        waiting = [
            q for q, _ in picked if not usable(q.id, _read_answer(root, q.id)[1])
        ]


def _count(number: int, noun: str) -> str:
    return f"{number:,} {noun}{'' if number == 1 else 's'}"


def _line(value: object, limit: int = 300) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


# ── The steps ────────────────────────────────────────────────────────────


def _replay(
    pair: Pair, probes: Sequence[Probe], tools: Tools, options: Options
) -> list[Observation]:
    if not probes:
        return []
    return tools.replay(
        pair, list(probes), tools.sandbox,
        options.config.replay_runs, options.config.replay_jobs,
    )


def _state(root: Path) -> dict:
    data = _read_json(root / "check.json")
    if (
        not isinstance(data, dict)
        or data.get("schema_version") != STATE_VERSION
        or data.get("mode") not in ("agents", "manual", "scanners")
    ):
        raise CheckError(f"not a check directory (or one that was never prepared): {root}")
    return data


def _scan(pair: Pair, tools: Tools, options: Options) -> list[Observation]:
    """Differences found without any model, replayed. Kept in ``scan.json``.

    Going on with a check runs the scans that did not finish again, and only
    those."""
    path = pair.root / "scan.json"
    before = _read_json(pair.root / "scans.json") or {}
    stored = _load_observations(path, "scan")
    if stored is not None and not before.get("problems"):
        return stored
    done = before.get("finished", []) if stored is not None else []
    probes: list[Probe] = []
    status: dict[str, list[str]] = {
        "finished": list(done), "problems": [], "notes": list(before.get("notes", [])) if done else [],
    }
    for title, scan in tools.scanners:
        if title in done:
            continue
        if scan is check_scan.old_test_probes and pair.released:
            # Authors publish what passes their own tests: 29 of 29 release
            # pairs gave nothing here. It pays off on a change under review.
            continue
        options.say(f"Scanning {title}")
        try:
            found = scan(pair, tools.sandbox)
        except Exception as exc:  # a scan reads what strangers wrote: any error is a gap
            why = _line(exc) if isinstance(exc, CheckError) else f"{type(exc).__name__}: {_line(exc)}"
            status["problems"].append(f"The scan of {title} did not finish: {why}")
            continue
        status["finished"].append(title)
        if scan is check_scan.surface_probes:
            status["notes"].extend(check_scan.scan_notes(pair))
        probes.extend(found)
    known = stored or []
    fresh = _distinct(probes, [o.probe for o in known])
    seen = [*known, *_replay(pair, fresh, tools, options)]
    _write_json(pair.root / "scans.json", status)
    _save_observations(path, "scan", seen)
    return seen


def _distinct(probes: Iterable[Probe], known: Iterable[Probe] = ()) -> list[Probe]:
    """One probe per script, the surest first copy winning; ids made unique."""
    have = {probe.code.strip() for probe in known}
    ids = {probe.id for probe in known}
    kept: dict[str, Probe] = {}
    for probe in probes:
        code = probe.code.strip()
        if code in have:
            continue
        if code in kept:
            if probe.confidence > kept[code].confidence:
                kept[code] = replace(probe, id=kept[code].id)
            continue
        name, number = probe.id, 2
        while name in ids:
            name, number = f"{probe.id}-{number}", number + 1
        ids.add(name)
        kept[code] = replace(probe, id=name)
    return list(kept.values())


def _write_tasks(pair: Pair, scanned: Sequence[Observation], options: Options) -> list[dict]:
    root = pair.root
    tasks = check_hunt.hunt_tasks(pair, scanned, options.config.max_tasks)
    if tasks:
        work = _workspace(root / check_hunt.WORK_DIR)
        for side in (pair.old, pair.new):
            _readable_copy(side.source, work / side.name)
        if pair.diff is not None and pair.diff.is_file():
            shutil.copyfile(pair.diff, work / "change.diff")
        check_env.write_runner(root)
        (root / "answers").mkdir(exist_ok=True)
    for task in tasks:
        _write(root / check_hunt.WORK_DIR / task.id / "part.diff", task.diff)
        _save_prompt(root, task.id, task.prompt)
    return [
        {"id": t.id, "title": t.title, "paths": list(t.paths), "shortened": t.shortened}
        for t in tasks
    ]


def _hunt(root: Path, tasks: Sequence[dict], options: Options, work: _Work) -> None:
    def usable(task_id: str, output: str) -> bool:
        return check_hunt.is_whole_answer(output)

    agents = options.agents
    questions = [
        _Question(
            id=task["id"],
            prompt=(root / "tasks" / f"{task['id']}.md").read_text(encoding="utf-8"),
            agents=agents[i % len(agents):] + agents[: i % len(agents)],
            cwd=root / check_hunt.WORK_DIR,
        )
        for i, task in enumerate(tasks)
    ]
    options.say(
        f"{_count(len(questions), 'hunting task')} for {', '.join(a.agent_id for a in agents)}, "
        f"up to {options.config.max_parallel} at a time"
    )
    _ask(root, questions, usable, options.config.hunt_timeout_seconds, options, work)


def _look_again(
    pair: Pair, tasks: Sequence[dict], options: Options, work: _Work
) -> list[dict]:
    """``tasks`` with the second look, which needs the first answers and is
    therefore written once they are all there."""
    root = pair.root
    path = root / "tasks" / f"{check_hunt.SECOND_LOOK}.md"
    entry = {"id": check_hunt.SECOND_LOOK, "title": "Second look", "paths": []}
    if not path.is_file():
        answers = [_read_answer(root, task["id"]) for task in tasks]
        if not all(check_hunt.is_hunt_answer(output) for _, output in answers):
            return list(tasks)
        found, covered, missed = [], [], []
        for who, output in answers:
            found += check_hunt.parse_probes(output, who)
            seen, unseen = check_hunt.parse_coverage(output)
            covered += seen
            missed += unseen
        task = check_hunt.second_look(pair, found, covered, missed)
        if task is None:
            return list(tasks)
        _write(root / check_hunt.WORK_DIR / task.id / "part.diff", task.diff)
        _save_prompt(root, task.id, task.prompt)
    if options.agents:
        # Best someone who did not write the first answers.
        wrote = Counter(_read_answer(root, task["id"])[0] for task in tasks)
        agents = tuple(sorted(options.agents, key=lambda a: wrote[a.agent_id]))
        _hunt(root, [entry], replace(options, agents=agents), work)
    return [*tasks, entry]


def _collect(root: Path, tasks: Sequence[dict], work: _Work) -> list[Probe]:
    """The probes in the answers. A task without a whole answer is a gap, even
    when the scripts that did arrive are used."""
    probes: list[Probe] = []
    gaps: dict[str, str] = {}
    for task in tasks:
        who, output = _read_answer(root, task["id"])
        if not check_hunt.is_hunt_answer(output):
            state = "could not be read" if output.strip() else "is missing"
            work.problems.append(f"{task['title']}: the answer to task {task['id']} {state}")
            continue
        if not check_hunt.is_whole_answer(output):
            work.problems.append(
                f"{task['title']}: the answer to task {task['id']} was cut off or is damaged; "
                "only the scripts that could be read were used"
            )
        found = check_hunt.parse_probes(output, who)
        earlier, partial = _read_answer(root, _partial_id(task["id"]))
        found += check_hunt.parse_probes(partial, earlier)
        probes.extend(
            replace(probe, id=f"{task['id']}-{number}") for number, probe in enumerate(found, 1)
        )
        for gap in check_hunt.parse_coverage(output)[1][:3]:
            gaps.setdefault(gap.casefold(), f"Not reached by an agent ({task['title']}): {gap}")
    work.notes.extend(gaps.values())
    return probes


def _hunter(probe: Probe) -> str:
    return probe.origin.partition("hunter:")[2]


def _signature(seen: Observation) -> tuple:
    """Two regressions with this in common are one difference seen twice."""
    if seen.new.error.strip():
        return ("error", seen.probe.area, seen.new.error.strip())
    return ("output", seen.probe.area, seen.old.stdout, seen.new.stdout)


def _judges_place(pair: Pair, seen: Sequence[Observation]) -> Path:
    """The judges' working directory, with every script they are shown."""
    place = _workspace(pair.root / check_hunt.JUDGE_DIR)
    for observation in seen:
        path = place / check_hunt.script_name(observation.probe)
        if not path.exists():
            _write(path, observation.probe.code)
    return place


def _judge(
    pair: Pair, seen: Sequence[Observation], options: Options, work: _Work
) -> list[check_hunt.Judged]:
    """A verdict for every observation, in order."""
    unjudged = check_hunt.Judged(Verdict("unclear", "Nobody has judged this difference."))
    if not seen:
        return []
    if options.mode == "scanners":
        work.problems.append(
            f"Not judged, because no agent was asked: {_count(len(seen), 'reproduced difference')}"
        )
        return [unjudged] * len(seen)

    # Several hunters often find the same thing: one of each kind goes first.
    order = sorted(range(len(seen)), key=lambda i: -seen[i].probe.confidence)
    copies: Counter[tuple] = Counter()
    repeat = {}
    for i in order:
        repeat[i] = copies[_signature(seen[i])]
        copies[_signature(seen[i])] += 1
    order.sort(key=repeat.__getitem__)
    chosen = sorted(order[: options.config.max_judged])
    if len(chosen) < len(seen):
        # What is left out is the least likely, or more of the same: a gap to
        # name, not a reason to call the check unfinished.
        work.notes.append(
            f"Not judged, over the limit of {options.config.max_judged} ([check] max_judged): "
            + _count(len(seen) - len(chosen), "reproduced difference")
        )

    def judges(index: int) -> tuple[AgentRunner, ...]:
        """Another vendor's agent before the one that found the difference."""
        hunter = _hunter(seen[index].probe)
        preferred = options.config.judge_agent
        return tuple(
            sorted(options.agents, key=lambda a: (a.agent_id != preferred, a.agent_id == hunter))
        )

    groups: dict[tuple[str, ...], list[int]] = {}
    for index in chosen:
        groups.setdefault(tuple(a.agent_id for a in judges(index)), []).append(index)
    batches: dict[str, list[int]] = {}
    questions: list[_Question] = []
    cwd = _judges_place(pair, [seen[i] for i in chosen])
    for indexes in groups.values():
        for start in range(0, len(indexes), check_hunt.JUDGE_BATCH):
            batch = indexes[start : start + check_hunt.JUDGE_BATCH]
            task_id = f"judge-{len(batches) + 1:02d}"
            batches[task_id] = batch
            prompt = check_hunt.judge_task(pair, [seen[i] for i in batch])
            _save_prompt(pair.root, task_id, prompt)
            questions.append(_Question(task_id, prompt, judges(batch[0]), cwd))

    def verdicts(task_id: str, output: str, by: str = "") -> list[check_hunt.Judged | None]:
        batch = [seen[i] for i in batches[task_id]]
        return check_hunt.parse_verdicts(output, batch, pair, by)

    def usable(task_id: str, output: str) -> bool:
        return all(v is not None for v in verdicts(task_id, output))

    if options.agents:
        options.say(f"Judging {_count(len(chosen), 'reproduced difference')}")
        _ask(pair.root, questions, usable, options.config.judge_timeout_seconds, options, work)

    results = [unjudged] * len(seen)
    missing: list[str] = []
    own = 0
    for task_id, batch in batches.items():
        who, output = _read_answer(pair.root, task_id)
        for index, judged in zip(batch, verdicts(task_id, output, who)):
            if judged is None:
                if task_id not in missing:
                    missing.append(task_id)
                continue
            results[index] = judged
            own += who != "hand" and who == _hunter(seen[index].probe)
    if missing:
        work.problems.append(
            "Some reproduced differences are not judged yet: no complete answer to "
            + ", ".join(f"tasks/{task_id}.md" for task_id in missing)
        )
    if own:
        work.notes.append(
            f"Judged by the same agent that found it: {_count(own, 'difference')}; "
            "a second agent makes that judgement independent"
        )
    return results


def fold(findings: Sequence[Finding]) -> list[Finding]:
    """Findings ranked by severity, then confidence, those with one cause shown
    as one. Only findings judged alike are folded: an announced change and an
    accident may come from the same edit."""
    ranked = sorted(
        findings,
        key=lambda f: (
            -f.verdict.severity, -f.observation.probe.confidence, f.observation.probe.title
        ),
    )
    leaders: list[Finding] = []
    slot: dict[tuple, int] = {}
    for finding in ranked:
        judged = finding.verdict.judgement
        keys = [(judged, *_signature(finding.observation))]
        if finding.cause.strip():
            keys.append((judged, "cause", " ".join(finding.cause.casefold().split())))
        at = next((slot[key] for key in keys if key in slot), None)
        if at is None:
            at = len(leaders)
            leaders.append(finding)
        else:
            lead = leaders[at]
            title = finding.observation.probe.title
            if title != lead.observation.probe.title and title not in lead.also:
                leaders[at] = replace(lead, also=(*lead.also, title))
        for key in keys:
            slot.setdefault(key, at)
    return leaders


_READ = "parts of the change read by an agent"
_SAME = "scripts with the same result on both versions"
_DIFFERS = "scripts that worked on the old version and differ on the new one"


def _tried(
    scans: Sequence[str], scanned: Sequence[Observation], hunted: Sequence[Observation], read: int
) -> dict[str, int]:
    seen = [*scanned, *hunted]
    origins = Counter(o.probe.origin for o in scanned)
    tried = {
        f"scans finished ({' and '.join(scans)})": len(scans),
        _READ: read,
        "scripts from comparing names and signatures": origins.pop("surface", 0),
        "scripts from the old version's own tests": origins.pop("old-tests", 0),
        "scripts from other scans": sum(origins.values()),
        "scripts from agents": len(hunted),
        "runs in all, both versions": sum(o.runs * 2 for o in seen),
        _SAME: sum(
            o.stable and o.old.ok and not o.differs for o in seen
        ),
        _DIFFERS: sum(o.regression for o in seen),
        "scripts set aside: they did not work on the old version": sum(
            o.stable and not o.old.ok for o in seen
        ),
        "scripts set aside: different results from run to run": sum(not o.stable for o in seen),
    }
    return {name: count for name, count in tried.items() if count}


def _decide(
    pair: Pair, findings: Sequence[Finding], options: Options, work: _Work
) -> tuple[tuple[Finding, ...], tuple[Finding, ...]]:
    """Which findings would hold the release, and all the others.

    The judge says whether a difference was meant. Whether it matters is another
    question, asked once for the whole list: seen one by one, rare and serious
    look like rare and harmless. A change the author meant and tested but did
    not announce is on the list too, because users only read the announcement."""
    asked = [
        f for f in findings
        if f.verdict.severity and (
            f.verdict.judgement != "intended" or f.verdict.evidence == "new-tests"
        )
    ]
    asked.sort(key=lambda f: (
        f.verdict.judgement != "accidental", -f.verdict.severity, -f.observation.probe.confidence,
    ))
    if len(asked) > _MAX_DECIDED:
        work.notes.append(
            f"Not weighed, over the limit of {_MAX_DECIDED}: "
            + _count(len(asked) - _MAX_DECIDED, "less likely difference")
        )
        asked = asked[:_MAX_DECIDED]
    if not asked:
        return (), tuple(findings)
    place = _judges_place(pair, [f.observation for f in asked])
    prompt = check_hunt.decide_task(pair, asked)
    _save_prompt(pair.root, _DECIDE, prompt)

    def usable(task_id: str, output: str) -> bool:
        return all(check_hunt.parse_decisions(output, len(asked)))

    if options.agents:
        options.say(f"Deciding whether {_count(len(asked), 'difference')} would hold the release")
        # Best someone new to the case, then a judge, last the hunter.
        judged = Counter(f.verdict.by for f in asked)
        hunted = Counter(_hunter(f.observation.probe) for f in asked)
        agents = sorted(options.agents, key=lambda a: (hunted[a.agent_id], judged[a.agent_id]))
        question = _Question(_DECIDE, prompt, tuple(agents), place)
        _ask(pair.root, [question], usable, options.config.judge_timeout_seconds, options, work)
    decisions = check_hunt.parse_decisions(_read_answer(pair.root, _DECIDE)[1], len(asked))
    if not all(decisions):
        work.problems.append(
            f"Nobody has decided yet what would hold the release: no complete answer to "
            f"tasks/{_DECIDE}.md"
        )
    held, rest = [], [f for f in findings if f not in asked]
    for finding, decision in zip(asked, decisions):
        if decision is None:
            rest.append(finding)
            continue
        verdict = replace(finding.verdict, chance=decision.chance)
        holds = decision.chance >= options.config.hold_at
        if holds or verdict.judgement == "accidental":
            verdict = replace(verdict, reason=decision.reason or verdict.reason)
        (held if holds else rest).append(replace(finding, verdict=verdict))
    for group in (held, rest):
        group.sort(key=lambda f: -(f.verdict.chance or 0))
    return tuple(held), tuple(rest)


def _conclude(
    pair: Pair, tasks: Sequence[dict], scanned: Sequence[Observation], tools: Tools,
    options: Options, work: _Work,
) -> CheckReport:
    root = pair.root
    hunting = options.mode != "scanners"
    probes = _collect(root, tasks, work) if hunting else []
    probes = _distinct(probes, [o.probe for o in scanned])
    key = hashlib.sha256(
        json.dumps([dataclasses.asdict(p) for p in probes], sort_keys=True).encode()
    ).hexdigest()
    hunted = _load_observations(root / "observations.json", key)
    if hunted is None:
        if probes:
            options.say(f"Replaying {_count(len(probes), 'script')} from agents on both versions")
        hunted = _replay(pair, probes, tools, options)
        _save_observations(root / "observations.json", key, hunted)

    regressions = [o for o in (*scanned, *hunted) if o.regression]
    findings = [
        Finding(seen, judged.verdict, judged.cause)
        for seen, judged in zip(regressions, _judge(pair, regressions, options, work))
    ]

    if probes and not any(o.stable and o.old.ok for o in (*scanned, *hunted)):
        work.problems.append(
            "None of the scripts worked on the old version, so nothing was compared"
        )
    breaks, others = _decide(pair, fold(findings), options, work)

    def group(wanted: Callable[[Verdict], bool]) -> tuple[Finding, ...]:
        return tuple(f for f in others if wanted(f.verdict))

    read = sum(check_hunt.is_whole_answer(_read_answer(root, t["id"])[1]) for t in tasks)
    shortened = sum(bool(t.get("shortened")) for t in tasks)
    if shortened and hunting:
        work.notes.append(
            f"The change is large: {shortened} of {len(tasks)} tasks could show only a shortened "
            "diff and left the rest to be read from files ([check] max_tasks splits it further)"
        )
    for (agent, tool), count in sorted(work.denied.items()):
        work.notes.append(
            f"{agent} was refused {_count(count, f'{tool} call')} by its own permission settings, "
            "so it may have written its scripts without trying them"
        )
    if not hunting:
        work.notes.append("No agent read the change; only what the scanners compare was tried")
    elif not tasks:
        work.notes.append("No code differs between the two versions, so no agent was asked")
    return CheckReport(
        name=pair.name,
        old_version=pair.old.version,
        new_version=pair.new.version,
        answer="breaks" if breaks else "incomplete" if work.problems else "no_break_found",
        breaks=breaks,
        unclear=group(
            lambda v: v.judgement == "unclear" or (v.judgement == "accidental" and not v.severity)
        ),
        intended=group(lambda v: v.judgement == "intended"),
        minor=group(lambda v: v.judgement == "accidental" and v.severity > 0),
        tried=_tried(work.scans, scanned, hunted, read),
        notes=tuple(dict.fromkeys((*work.problems, *work.notes))),
    )


def start(
    pair: Pair, options: Options, tools: Tools, *, notes: Sequence[str] = ()
) -> CheckReport | None:
    """Check a freshly prepared pair. ``None`` in manual mode: the prompts are
    written and ``finish`` goes on once the answers are there."""
    _write_json(
        pair.root / "check.json",
        {
            "schema_version": STATE_VERSION,
            "mode": options.mode,
            # What the caller calls the two sides, which pair.json may not know.
            "shown": [pair.name, pair.old.version, pair.new.version],
            "notes": list(notes),
        },
    )
    return _advance(pair, options, tools, stop_after_tasks=options.mode == "manual")


def finish(root: Path, options: Options, tools: Tools) -> CheckReport:
    """Go on from what ``root`` holds. Answers that are there are used; missing
    ones are asked of ``options.agents``, and are gaps when there are none."""
    root = root.expanduser().resolve()
    state = _state(root)
    pair = check_env.load_pair(root)
    try:
        name, old, new = state["shown"]
    except (KeyError, TypeError, ValueError) as exc:
        raise CheckError(f"{root / 'check.json'} is damaged; start the check again") from exc
    pair = replace(
        pair, name=name, old=replace(pair.old, version=old), new=replace(pair.new, version=new),
    )
    if not (pair.old.python.exists() and pair.new.python.exists()):
        raise CheckError(
            f"{root} no longer holds the two installed versions (kept only with --keep, "
            "or while a check is unfinished); start the check again"
        )
    report = _advance(pair, options, tools)
    assert report is not None
    return report


def stored_mode(root: Path) -> Mode:
    return _state(root.expanduser().resolve())["mode"]


def _advance(
    pair: Pair, options: Options, tools: Tools, *, stop_after_tasks: bool = False
) -> CheckReport | None:
    root = pair.root
    state = _state(root)
    work = _Work(notes=[*check_env.pair_notes(pair), *state.get("notes", [])])
    scanned = _scan(pair, tools, options)
    scans = _read_json(root / "scans.json") or {}
    work.problems.extend(scans.get("problems", []))
    work.notes.extend(scans.get("notes", []))
    work.scans = scans.get("finished", [])
    tasks = state.get("tasks")
    if options.mode == "scanners":
        tasks = []  # not recorded: `finish` with an agent can still hunt
    elif tasks is None:
        tasks = _write_tasks(pair, scanned, options)
        _write_json(root / "check.json", {**state, "tasks": tasks})
    if stop_after_tasks and tasks:
        return None
    if tasks and options.agents:
        _hunt(root, tasks, options, work)
    if tasks and options.config.second_look:
        tasks = _look_again(pair, tasks, options, work)
    report = _conclude(pair, tasks, scanned, tools, options, work)
    _write_report(root, report)
    if report.answer != "incomplete" and not options.keep:
        _tidy(root)
    return report


def _tidy(root: Path) -> None:
    """Remove the installed versions and working copies; the prompts, answers,
    scripts and report stay."""
    for name in _HEAVY:
        path = root / name
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
        else:
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)


# ── Comparing a retained run with its base ───────────────────────────────


def run_commits(
    repo: Path, fingerprint: object, patch: bytes, place: Path
) -> tuple[Path, str, str, list[str]]:
    """``(repository, base, head, notes)`` for a run's patch, built in a private
    clone under ``place``; ``repo`` itself is only read. ``place`` is not the
    check directory: ``check_env.prepare_change`` wants that one empty.

    The base is the source as it is now when it still matches the run, or when
    the patch still fits; the source without the patch when it was applied."""
    if not patch.strip():
        raise CheckError("this run changed nothing, so there is nothing to compare")
    notes: list[str] = []
    try:
        unchanged = fingerprint_matches(repo, fingerprint)
        snapshot = capture_repository_snapshot(repo, "source", place)
    except (WorkspaceError, OSError, ValueError, subprocess.SubprocessError) as exc:
        raise CheckError(f"cannot read the repository of this run: {exc}") from exc
    control = snapshot.control_repo

    def patched(*flags: str) -> tuple[str, str] | None:
        """The captured source and the same with the patch applied, as two
        commits, the state without the patch being the other one's parent."""
        index = snapshot.run_root / "check.index"
        index.unlink(missing_ok=True)
        env = isolated_git_env({
            "GIT_INDEX_FILE": str(index),
            "GIT_AUTHOR_NAME": "syncmill", "GIT_AUTHOR_EMAIL": "syncmill@local",
            "GIT_COMMITTER_NAME": "syncmill", "GIT_COMMITTER_EMAIL": "syncmill@local",
        })

        def git(*argv: str, data: bytes | None = None) -> subprocess.CompletedProcess:
            return _run_git(
                list(argv), cwd=str(control), env=env, input=data, capture_output=True,
            )

        if git("git", "read-tree", snapshot.commit).returncode != 0:
            raise CheckError("cannot read the captured source of this run")
        if git(*git_apply_argv("--cached", *flags), data=patch).returncode != 0:
            return None
        written = git("git", "write-tree")
        trees = [f"{snapshot.commit}^{{tree}}", written.stdout.decode().strip()]
        if flags:
            trees.reverse()
        parent = snapshot.source_head
        commits = []
        for tree in trees:
            # No message: it would be read as what the author said about the change.
            made = git("git", "commit-tree", tree, "-p", parent, "-m", "")
            if written.returncode != 0 or made.returncode != 0:
                raise CheckError("cannot record this run's patch for the comparison")
            parent = made.stdout.decode().strip()
            commits.append(parent)
        return commits[0], commits[1]

    commits = patched()
    if commits is not None:
        if not unchanged:
            notes.append(
                "The source changed since this run; its patch was compared on the current source"
            )
        return control, *commits, notes
    commits = None if unchanged else patched("--reverse")
    if commits is not None:
        notes.append(
            "The run is already applied; the current source was compared with itself "
            "without the run's patch"
        )
        return control, *commits, notes
    raise CheckError("the source changed since this run, and its patch no longer fits")


# ── The report ───────────────────────────────────────────────────────────


def answer_sentence(report: CheckReport) -> str:
    """The answer first, in one sentence, without promising more than was seen."""
    old, new = report.old_version, report.new_version
    if report.answer == "breaks":
        first = report.breaks[0].observation.probe.title.rstrip(".")
        count = len(report.breaks)
        lead = (
            f"One thing that worked in {report.name} {old} breaks"
            if count == 1
            else f"{count} things that worked in {report.name} {old} break"
        )
        return f"{lead} in {new}{', the first' if count > 1 else ''}: {first}."
    if report.answer == "incomplete":
        why = next(iter(report.notes), "a step is missing").rstrip(".")
        return (
            f"The check of {report.name} {old} to {new} did not finish, and what it covered "
            f"shows no such break ({why})."
            if not report.unclear
            else f"The check of {report.name} {old} to {new} did not finish: "
            f"{_count(len(report.unclear), 'reproduced difference')} not settled."
        )
    listed = [
        _count(len(group), noun)
        for group, noun in ((report.minor, "smaller break"), (report.unclear, "open difference"))
        if group
    ]
    also = f"; {' and '.join(listed)} listed below" if listed else ""
    top = max((f.verdict.chance or 0 for f in (*report.minor, *report.unclear)), default=0)
    if top:
        also += f", at most a {top}% chance that one has to be corrected later"
    basis = ", ".join(
        f"{name}: {report.tried[name]:,}" for name in (_READ, _SAME, _DIFFERS)
        if report.tried.get(name)
    )
    return (
        f"No break worth holding the release for was found in {report.name} {old} to {new}"
        f"{f' ({basis})' if basis else ''}{also}."
    )


def report_dict(report: CheckReport) -> dict:
    return {"summary": answer_sentence(report), **dataclasses.asdict(report)}


_MD_ACTIVE = re.compile(r"([\\`*_\[\]<>#|~!&])")


def _shown_output(outcome: Outcome) -> str:
    parts = [outcome.stdout.rstrip("\n")] if outcome.stdout.strip() else []
    if outcome.error.strip():
        parts.append(outcome.error.strip())
    if outcome.timed_out:
        parts.append(f"(stopped after {outcome.seconds:.0f} seconds)")
    elif outcome.exit_code and not outcome.error.strip():
        parts.append(f"(exit code {outcome.exit_code})")
    text = "\n".join(parts) or "(no output)"
    if len(text) <= _OUTPUT_SHOWN_CHARS:
        return text
    return f"{text[:_OUTPUT_SHOWN_CHARS]}\n(shortened; {len(text):,} characters in all)"


def render(report: CheckReport, *, markdown: bool = True) -> str:
    """The report as Markdown, or as plain text for a terminal. Titles, reasons,
    scripts and outputs come from agents and packages, so in Markdown they are
    escaped inline and fenced as blocks."""

    def inline(value: object) -> str:
        text = printable_name(_line(value, 600))
        return _MD_ACTIVE.sub(r"\\\1", text) if markdown else text

    def block(text: str, language: str = "") -> list[str]:
        body = printable_text(text.rstrip("\n"))
        if not markdown:
            return ["", *(f"    {line}" for line in body.split("\n")), ""]
        longest = max((len(run) for run in re.findall(r"`+", body)), default=0)
        fence = "`" * max(3, longest + 1)
        return ["", fence + language, *body.split("\n"), fence, ""]

    def heading(level: int, text: str) -> list[str]:
        if markdown:
            return ["", f"{'#' * level} {text}", ""]
        return ["", text, *(["-" * min(len(text), 78)] if level < 3 else [])]

    def details(finding: Finding) -> list[str]:
        seen, verdict = finding.observation, finding.verdict
        by = f" (judged by {inline(verdict.by)})" if verdict.by else ""
        lines = [f"{inline(verdict.reason) or 'No reason given.'}{by}"]
        if verdict.chance is not None:
            lines += ["", f"Estimated chance that a later release has to correct it: "
                          f"{verdict.chance}%."]
        if finding.also:
            lines += ["", "Same cause:", *(f"- {inline(title)}" for title in finding.also)]
        return [
            *lines,
            "", "Script:", *block(seen.probe.code, "python"),
            f"Result on {inline(report.old_version)}:", *block(_shown_output(seen.old), "text"),
            f"Result on {inline(report.new_version)}:", *block(_shown_output(seen.new), "text"),
        ]

    title = f"{inline(report.name)} {inline(report.old_version)} to {inline(report.new_version)}"
    out = [f"# {title}" if markdown else title, "", inline(answer_sentence(report))]
    if report.breaks:
        out += heading(2, "What breaks")
        for number, finding in enumerate(report.breaks, 1):
            out += heading(3, f"{number}. {inline(finding.observation.probe.title)}")
            out += details(finding)
    if report.minor:
        out += heading(2, "Smaller breaks")
        out += ["Accidents too, but nothing to hold the release for. They do not change the answer."]
        for finding in report.minor:
            out += heading(3, inline(finding.observation.probe.title))
            out += details(finding)
    if report.unclear:
        out += heading(2, "Different, and not counted as a break")
        out += ["These reproduced too. Nobody could show that they were meant, or that anyone "
                "would mind."]
        for finding in report.unclear:
            out += heading(3, inline(finding.observation.probe.title))
            out += details(finding)
    if report.intended:
        out += heading(2, "Different on purpose")
        for finding in report.intended:
            more = f" (and {len(finding.also)} more like it)" if finding.also else ""
            out.append(
                f"- {inline(finding.observation.probe.title)}{more}: "
                f"{inline(finding.verdict.reason)}"
            )
    out += heading(2, "What was tried")
    out += [f"- {name}: {count:,}" for name, count in report.tried.items()] or ["- nothing"]
    out += heading(2, "What was not covered")
    out += [f"- {inline(note)}" for note in report.notes]
    out.append("- Anything no script above exercises: this is a record of what was tried, "
               "not a proof that the rest works")
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip("\n") + "\n"


def _write_report(root: Path, report: CheckReport) -> None:
    _write_json(root / "report.json", report_dict(report))
    _write(root / "report.md", render(report))
    scripts = root / "scripts"
    shutil.rmtree(scripts, ignore_errors=True)
    for kind, findings in (("break", report.breaks), ("unclear", report.unclear)):
        for number, finding in enumerate(findings, 1):
            _write(scripts / f"{kind}-{number:02d}.py", finding.observation.probe.code)
