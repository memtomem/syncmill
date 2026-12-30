"""Run probes on both versions and say what really differs (``syncmill check``).

A probe counts as evidence only when every run on a side gives the same outcome
and the outcomes of the two sides differ. Runs differ on purpose in the one
thing a program must not depend on (the hash seed) and agree in everything else
(clock zone, locale, paths, dependencies).

Comparing works in two steps, so that noise is removed without hiding results:

1. Always replaced, because they can never be a result: memory addresses in
   default reprs, random temporary names, where the check directory is, and the
   frames of a printed traceback (its last line, the exception, stays).
2. Durations are replaced only when a side disagrees with itself. A function
   that formats "1.50s" is deterministic, so its output is compared as it is.
"""

from __future__ import annotations

import hashlib
import os
import re
import signal
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path

from .check_model import CheckError, Observation, Outcome, Pair, Probe, SideName
from .check_sandbox import Sandbox, SandboxResult, find_sandbox, worker_pool
from .terminal import echo

# Fixed, so that a check gives the same answer tomorrow. Not 0, which switches
# hash randomisation off.
_SEEDS = (1, 2718281828, 314159265, 1618033988, 4294967295)
_MAX_ERROR = 4000

_ALWAYS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bat 0x[0-9a-fA-F]{6,16}\b"), "at 0x..."),
    (re.compile(r"/tmp/tmp[a-z0-9_]{8}"), "/tmp/<temp>"),
    (re.compile(r"\bpytest-of-\w+/pytest-\d+"), "pytest-of-check/pytest-0"),
    # Frames show the insides of a version: they move with every edit.
    (
        re.compile(
            r"(Traceback \(most recent call last\):\n)(?:[ \t]+(?!\|).*\n|\[Previous line .*\n)+"
        ),
        r"\1",
    ),
    (re.compile(r'(File "[^"\n]*", line )\d+'), r"\1N"),
    (re.compile(r"([\w./<>-]+\.py:)\d+(?=:)"), r"\1N"),  # warnings and pytest
)
_DURATION = re.compile(
    r"(?<![\w.])\d+(?:\.\d+)?(?:e-?\d+)?\s?"
    r"(?:ns|us|\u00b5s|\u03bcs|ms|s|secs?|seconds?|milliseconds?|microseconds?)\b"
)

_EXCEPTION_RE = re.compile(r"[A-Za-z_][\w.]*(?:: .*)?$")
_GROUP_MEMBER_RE = re.compile(r"[\w.]*(?:Error|Exception|Group|Warning|Exit|Interrupt)(?::|$)")
_AFTERWARDS_RE = re.compile(r"^(?:Exception ignored|sys:1: |<sys>:0: )")


def error_of(stderr: str, exit_code: int) -> str:
    """The exception that ended a run, with its whole message.

    "" for a clean exit. Without an exception: the signal, or what the program
    said last.
    """
    if exit_code == 0:
        return ""
    lines = stderr.rstrip().splitlines()
    ends = next((i for i, line in enumerate(lines) if _AFTERWARDS_RE.match(line)), None)
    if ends:
        lines = lines[:ends]
    if any(line.startswith("  + Exception Group Traceback") for line in lines):
        bare = [re.sub(r"^[\s|+-]+", "", line) for line in lines if "|" in line[:80]]
        named = [line for line in bare if _GROUP_MEMBER_RE.match(line)]
        return "\n".join(named)[:_MAX_ERROR]
    starts = [i for i, line in enumerate(lines) if line.startswith("Traceback (most recent")]
    # A syntax error in the script itself has a "File" line but no header.
    at = starts[-1] + 1 if starts else next(
        (i for i, line in enumerate(lines) if line.startswith('  File "')), None
    )
    if at is not None:
        while at < len(lines) and (not lines[at] or lines[at][0] in " \t["):
            at += 1
        if at < len(lines) and _EXCEPTION_RE.match(lines[at]):
            return "\n".join(lines[at:])[:_MAX_ERROR]
    if exit_code > 128 and exit_code - 128 in {item.value for item in signal.Signals}:
        return f"Killed by {signal.Signals(exit_code - 128).name}"
    return next((line for line in reversed(lines) if line.strip()), "")[:_MAX_ERROR]


def outcome_of(done: SandboxResult) -> Outcome:
    if done.timed_out:
        error = "Did not finish in time"
    elif done.stopped:
        error = f"Stopped by the sandbox: {done.stopped}"
    else:
        error = error_of(done.stderr, done.exit_code)
    return Outcome(
        done.exit_code, done.stdout, error, done.timed_out, round(done.seconds, 3)
    )


#: A script that starts with this line runs with the package's optional
#: dependencies and mypy importable. Without it they are absent, as they are
#: for a user who installed only the package.
OPTIONAL_MARK = b"# with: optional packages\n"


def _place(pair: Pair, code: str) -> Path:
    """The probe as a file, always at the same path for the same code, so that a
    path in its output is equal on both sides and in every run."""
    data = code.encode("utf-8", "surrogatepass")
    folder = pair.root / "replay" / hashlib.sha256(data).hexdigest()[:16]
    path = folder / "probe.py"
    folder.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_file() or path.read_bytes() != data:
        handle, pending = tempfile.mkstemp(dir=folder)
        with open(handle, "wb") as out:
            out.write(data)
        os.replace(pending, path)
    return path


def _execute(
    pair: Pair, side: SideName, path: Path, sandbox: Sandbox, seed: int, timeout: int
) -> SandboxResult:
    here = pair.side(side)
    read, env = [here.root, path.parent], {"PYTHONHASHSEED": str(seed)}
    optional = pair.root / "optional"
    if optional.is_dir() and path.read_bytes().startswith(OPTIONAL_MARK):
        read.append(optional)
        env["PYTHONPATH"] = str(optional)
    return sandbox.run(
        [str(here.python), str(path)], read=read, env=env, timeout=timeout,
    )


def run_probe(
    pair: Pair, side: SideName, code: str, sandbox: Sandbox, *,
    seed: int = 1, timeout: int = 30,
) -> Outcome:
    """One raw run of ``code`` on one side (not normalised)."""
    return outcome_of(_execute(pair, side, _place(pair, code), sandbox, seed, timeout))


def normaliser(pair: Pair) -> Callable[[str], str]:
    """Replace what can never be a result (step 1 of the module docstring)."""
    places = [
        (re.escape(str(pair.root / side)) + r"(?=[/\s'\":,)\]]|$)", "<side>")
        for side in ("old", "new")
    ] + [(re.escape(str(pair.root / "replay")) + r"/[0-9a-f]{16}", "<probe>")]
    # macOS has no private /tmp: the scratch directory has a random name there.
    places.append((r"(?:/private)?/[\w/+.-]*/syncmill-check-\w{8}", "/tmp"))
    rules = [(re.compile(pattern), text) for pattern, text in places]

    def clean(text: str) -> str:
        for pattern, value in (*rules, *_ALWAYS):
            text = pattern.sub(value, text)
        return text

    return clean


Key = tuple[int, bool, str, str]


def _key(outcome: Outcome, clean: Callable[[str], str]) -> Key:
    if outcome.timed_out:  # how far it got in the time is chance
        return (outcome.exit_code, True, "", outcome.error)
    return (outcome.exit_code, False, clean(outcome.stdout), clean(outcome.error))


def _without_durations(key: Key) -> Key:
    return (key[0], key[1], _DURATION.sub("<time>", key[2]), _DURATION.sub("<time>", key[3]))


def _names_only_its_version(pair: Pair, old: Key, new: Key) -> bool:
    """True when the sides differ only in saying which version they are.

    The number must be exactly the side's own and follow the package's name or
    the word "version"; anywhere else (a bare ``1.0``) it may be a result.
    """
    names = {pair.name.partition("[")[0], *pair.modules, *(m.split(".")[0] for m in pair.modules)}
    known = "|".join(
        "[-_.]+".join(re.escape(part) for part in re.split(r"[-_.]+", name) if part)
        for name in sorted(names) if name.strip("-_.")
    )
    before = rf"(?i:(?<![A-Za-z0-9])(?:{known}|_*version_*))[\s'\":=/,(@-]{{1,5}}v?"

    def blank(text: str, version: str) -> str:
        return re.sub(rf"({before}){re.escape(version)}(?![\w+]|\.\d)", r"\1<version>", text)

    def key(value: Key, version: str) -> Key:
        return (value[0], value[1], blank(value[2], version), blank(value[3], version))

    return key(old, pair.old.version) == key(new, pair.new.version)


def _bounded(outcome: Outcome, clean: Callable[[str], str]) -> Outcome:
    return replace(outcome, stdout=clean(outcome.stdout), error=clean(outcome.error))


def compare(
    pair: Pair, probe: Probe, old: Sequence[Outcome], new: Sequence[Outcome]
) -> Observation:
    """Decide ``stable`` and ``differs`` from the runs of both sides."""
    clean = normaliser(pair)
    before = [_key(item, clean) for item in old]
    after = [_key(item, clean) for item in new]
    stable = len(set(before)) == 1 and len(set(after)) == 1
    if not stable:
        before = [_without_durations(key) for key in before]
        after = [_without_durations(key) for key in after]
        stable = len(set(before)) == 1 and len(set(after)) == 1
    differs = before[0] != after[0] and not _names_only_its_version(pair, before[0], after[0])
    return Observation(
        probe, _bounded(old[0], clean), _bounded(new[0], clean), min(len(old), len(new)),
        stable, differs,
    )


def replay(
    pair: Pair, probes: Sequence[Probe], sandbox: Sandbox, runs: int = 3,
    jobs: int = 4, *, timeout: int = 30,
) -> list[Observation]:
    """Replay every probe on both sides; same order as ``probes``.

    One run each settles most probes: when the first runs agree, or the old
    version does not manage the probe at all, more runs cannot make it evidence.
    ``Observation.runs`` says how many there were.
    """

    def one(probe: Probe) -> Observation:
        path = _place(pair, probe.code)
        sides: dict[SideName, list[Outcome]] = {"old": [], "new": []}
        for index in range(max(runs, 1)):
            seed = _SEEDS[index % len(_SEEDS)] + index // len(_SEEDS)
            for side, seen in sides.items():
                done = _execute(pair, side, path, sandbox, seed % 2**32, timeout)
                seen.append(outcome_of(done))
            seen_so_far = compare(pair, probe, sides["old"], sides["new"])
            if index == 0 and not (seen_so_far.differs and seen_so_far.old.ok):
                return seen_so_far
            if not seen_so_far.stable:
                return seen_so_far
        return seen_so_far

    with worker_pool(jobs) as pool:
        return list(pool.map(one, probes))


# -- ./run in a check directory --------------------------------------------------

_USAGE = "usage: ./run old|new|both script.py [seconds]"


def run_command(root: str, args: Sequence[str]) -> int:
    """What ``<root>/run`` does: try one script on one side, or on both."""
    from .check_env import load_pair

    if len(args) not in (2, 3) or args[0] not in ("old", "new", "both"):
        echo(_USAGE, err=True)
        return 2
    try:
        timeout = min(max(int(args[2]), 1), 600) if len(args) == 3 else 30
        pair = load_pair(Path(root))
        code = _script_text(pair.root, args[1])
        sandbox = find_sandbox()
        if args[0] == "both":
            return _run_both(pair, code, sandbox, timeout)
        side: SideName = "old" if args[0] == "old" else "new"
        done = _execute(pair, side, _place(pair, code), sandbox, 1, timeout)
    except ValueError:
        echo(_USAGE, err=True)
        return 2
    except CheckError as exc:
        echo(f"run: {exc}", err=True)
        return 2
    echo(done.stdout, nl=False)
    echo(done.stderr, nl=False, err=True)
    how = outcome_of(done).error if done.timed_out or done.stopped else ""
    echo(
        f"[{side} {pair.side(side).version}: exit {done.exit_code}, "
        f"{done.seconds:.1f} s{', ' + how if how else ''}]", err=True,
    )
    return done.exit_code


def _script_text(root: Path, name: str) -> str:
    """The script, only from inside the check directory: the command may be
    allowed to an agent without asking, and must not read files elsewhere."""
    path = Path(os.path.realpath(name))
    if root not in path.parents:
        raise CheckError(f"The script must be inside {root}.")
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise CheckError(f"Cannot read {name}: {exc}") from exc


def _run_both(pair: Pair, code: str, sandbox: Sandbox, timeout: int) -> int:
    probe = Probe("run", "", code, "by hand")
    seen = replay(pair, [probe], sandbox, timeout=timeout)[0]
    for side, outcome in (("old", seen.old), ("new", seen.new)):
        echo(f"--- {side} {pair.side(side).version}: exit {outcome.exit_code}")
        echo("\n".join(filter(None, [outcome.stdout.rstrip(), outcome.error])))
    if not seen.stable:
        echo("=== unstable: runs on one side disagree, so this shows nothing")
    elif not seen.differs:
        echo("=== same on both sides (version numbers and addresses aside)")
    elif seen.regression:
        echo(f"=== differs, in all {seen.runs} runs: works on old, not the same on new")
    else:
        echo("=== differs, but it already fails on old")
    return 0
