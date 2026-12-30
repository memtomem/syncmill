"""Shared records of the change checker (``syncmill check``).

The checker runs an OLD and a NEW version of the same code side by side and
answers one question: what does the new one break that nobody announced?
Everything below is plain data. ``check_env`` builds a ``Pair``, ``check_scan``
and ``check_hunt`` produce ``Probe``s, ``check_replay`` turns a probe into an
``Observation`` by running it, and ``check`` ranks the survivors into a
``CheckReport``.

Two rules hold everywhere:

- **A claim is never evidence.** Whatever an agent or a scanner says, a finding
  exists only if its probe was replayed here: it works on the old version, and
  gives a different result on the new one, every time.
- **Absence is never proof.** The report says what was tried and that no
  difference was found in it. No wording says "safe" or "proved".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

SideName = Literal["old", "new"]
Judgement = Literal["accidental", "intended", "unclear"]
Answer = Literal["breaks", "no_break_found", "incomplete"]

REPORT_SCHEMA_VERSION = 1


class CheckError(RuntimeError):
    """The check could not be carried out; the message is one user-facing line."""


@dataclass(frozen=True)
class Side:
    """One version, installed and readable. ``root`` holds both and is the only
    tree a probe can see besides its scratch directory."""

    name: SideName
    version: str
    root: Path
    python: Path  # interpreter of the environment this version is installed in
    source: Path  # readable source tree (tests included when the author ships them)


@dataclass(frozen=True)
class Pair:
    """The two versions plus what their author said about the change."""

    name: str
    root: Path  # the check directory; ``old``/``new`` live under it
    old: Side
    new: Side
    modules: tuple[str, ...]  # top-level import names present on either side
    changed: tuple[str, ...]  # source-relative paths that differ, code first
    announcement: str = ""  # changelog delta or commit messages, bounded
    diff: Path | None = None  # unified diff of the code, tests and docs excluded
    released: bool = False  # two published releases, not a change under review

    def side(self, name: SideName) -> Side:
        return self.old if name == "old" else self.new


@dataclass(frozen=True)
class Outcome:
    """One run of one probe on one side."""

    exit_code: int
    stdout: str
    error: str  # last traceback line, "" on a clean exit
    timed_out: bool = False
    seconds: float = 0.0

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


@dataclass(frozen=True)
class Probe:
    """A small self-contained script. It prints what a user would see and exits 0
    when the call works; the same bytes run on both sides."""

    id: str
    title: str  # what a user would notice, one plain line
    code: str
    origin: str  # "surface", "old-tests" or "hunter:<agent id>"
    area: str = ""  # module or function the difference comes from
    claim: str = ""  # why the author of the probe thinks it is an accident
    confidence: float = 0.5


@dataclass(frozen=True)
class Observation:
    """What actually happened when a probe was replayed."""

    probe: Probe
    old: Outcome
    new: Outcome
    runs: int
    stable: bool  # every run on a side agreed with the first
    differs: bool  # the normalised outcomes of the two sides differ

    @property
    def regression(self) -> bool:
        return self.stable and self.differs and self.old.ok


@dataclass(frozen=True)
class Verdict:
    judgement: Judgement
    reason: str
    severity: int = 0  # 0 (nobody would notice) .. 3 (common use broken)
    by: str = ""
    evidence: str = ""  # what shows "intended": announcement, new-tests or old-version
    chance: int | None = None  # per cent: a later release has to correct it


@dataclass(frozen=True)
class Finding:
    observation: Observation
    verdict: Verdict
    cause: str = ""  # findings sharing a cause are shown as one
    also: tuple[str, ...] = ()  # titles folded into this one


@dataclass(frozen=True)
class CheckReport:
    name: str
    old_version: str
    new_version: str
    answer: Answer
    breaks: tuple[Finding, ...]
    unclear: tuple[Finding, ...]
    intended: tuple[Finding, ...]
    tried: dict[str, int] = field(default_factory=dict)  # what was run, by kind
    notes: tuple[str, ...] = ()  # what was NOT covered, one line each
    minor: tuple[Finding, ...] = ()  # accidents nobody would hold the release for
    schema_version: int = REPORT_SCHEMA_VERSION
