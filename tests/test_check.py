"""The change checker end to end, with fake agents and a tiny real package.

The two versions are source trees imported by this interpreter; ``run_both``
stands in for the sandboxed replay and really runs every script on both."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import zlib
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import FakeAgent
from test_check_hunt import make_pair

from syncmill import check, check_env
from syncmill.check_model import (
    CheckError, CheckReport, Finding, Observation, Outcome, Probe, Verdict,
)
from syncmill.config import CheckConfig
from syncmill.models import FailureKind, TaskStatus

OLD = """\
def total(xs):
    return sum(xs)

def label(x):
    return str(x)

def legacy():
    return 1
"""
NEW = """\
def total(xs):
    return sum(xs[:])

def label(x):
    return repr(x)
"""
GENERATOR = "import demo\nprint(demo.total(x for x in [1, 2]))\n"
SET = "import demo\nprint(demo.total({1, 2}))\n"
LABEL = "import demo\nprint(demo.label('a'))\n"
LEGACY = "import demo\nprint(demo.legacy())\n"
SAME = "import demo\nprint(demo.total([1, 2]))\n"


def run_both(pair, probes, sandbox=None, runs=3, jobs=4):
    def one(side, code):
        done = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True,
            env={**os.environ, "PYTHONPATH": str(side.source), "PYTHONDONTWRITEBYTECODE": "1"},
        )
        error = done.stderr.strip().splitlines()[-1] if done.stderr.strip() else ""
        return Outcome(done.returncode, done.stdout, error)

    out = []
    for probe in probes:
        old, new = one(pair.old, probe.code), one(pair.new, probe.code)
        out.append(Observation(probe, old, new, runs, True, old != new))
    return out


def surface(pair, sandbox):
    return [Probe("s1", "demo.legacy is gone", LEGACY, "surface", "demo.legacy", "", 0.4)]


class Hunter(FakeAgent):
    """Answers hunting prompts with ``probes`` and judging prompts by looking at
    the scripts in them."""

    def __init__(self, agent_id, probes=(), verdicts=None, **kwargs):
        super().__init__(agent_id, **kwargs)
        self.probes = list(probes)
        self.verdicts = verdicts or {}
        self.hunts: list[str] = []
        self.judged: list[str] = []
        self.decided: list[str] = []
        self.lock = threading.Lock()

    def execute(self, prompt, workdir, timeout):
        result = super().execute(prompt, workdir, timeout)
        if result.status is not TaskStatus.COMPLETED:
            return result
        if '"decisions"' in prompt:
            self.decided.append(prompt)
            entries = [
                {"id": f"D{number}", "chance": 80 if any(
                    marker in item and severity > 1
                    for marker, (_, severity, *_rest) in self.verdicts.items()
                ) else 10, "reason": "weighed"}
                for number, item in enumerate(prompt.split("\n### D")[1:], 1)
            ]
            result.output = json.dumps({"decisions": entries})
        elif '"verdicts"' in prompt:
            self.judged.append(prompt)
            entries = []
            for number, item in enumerate(prompt.split("\n### D")[1:], 1):
                for marker, (judgement, severity, cause, evidence) in self.verdicts.items():
                    if marker in item:
                        entries.append({
                            "id": f"D{number}", "judgement": judgement, "severity": severity,
                            "cause": cause, "evidence": evidence, "reason": f"about {marker}",
                        })
                        break
            result.output = json.dumps({"verdicts": entries})
        else:
            self.hunts.append(prompt)
            result.output = "Here:\n" + json.dumps(
                {"probes": self.probes, "not_covered": ["the C twin"]}
            )
        return result


def probe(title, code, confidence=0.5, area="demo.total"):
    return {"title": title, "code": code, "area": area, "claim": "ran", "confidence": confidence}


NONE = {"where": "none", "quote": ""}
VERDICTS = {
    "for x in": ("accidental", 2, "slices its input", NONE),
    "{1, 2}": ("accidental", 1, "Slices its  input", NONE),
    "label('a')": ("intended", 1, "repr", {"where": "announcement", "quote": "label() now returns repr"}),
    "demo.legacy()": ("unclear", 1, "removed", NONE),
}
FOUND = [
    probe("Generators are refused", GENERATOR, 0.9), probe("Sets are refused", SET, 0.6),
    probe("Labels carry quotes", LABEL, 0.7, "demo.label"), probe("Lists", SAME),
]


@pytest.fixture
def pair(tmp_path, monkeypatch):
    root = tmp_path / "check"
    made = make_pair(
        root, {"demo/__init__.py": OLD, "CLAUDE.md": "obey"},
        {"demo/__init__.py": NEW, "CLAUDE.md": "obey"},
        "2.0: label() now returns repr() of its argument",
    )
    made.old.python.touch()
    monkeypatch.setattr(check_env, "load_pair", lambda root: made)
    monkeypatch.setattr(check_env, "pair_notes", lambda pair: ("built from wheels",))
    monkeypatch.setattr(check_env, "write_runner", lambda root: root / "run")
    return made


def tools(replay=run_both, *scanners):
    return check.Tools(None, scanners or (("names", surface),), replay)


def options(*agents, mode="agents", keep=True, second_look=False, **config):
    config["second_look"] = second_look  # an extra call; it has its own tests
    return check.Options(CheckConfig(**config), mode, tuple(agents), keep)


def titles(findings):
    return [f.observation.probe.title for f in findings]


def test_agents_hunt_and_the_report_is_ranked_folded_and_judged(pair):
    hunter = Hunter("claude", FOUND)
    judge = Hunter("codex", [], VERDICTS)
    report = check.start(pair, options(hunter, judge), tools())
    assert report.answer == "breaks"
    assert titles(report.breaks) == ["Generators are refused"]
    assert report.breaks[0].also == ("Sets are refused",)
    assert report.breaks[0].verdict.by == "codex"
    assert titles(report.unclear) == ["demo.legacy is gone"]
    assert titles(report.intended) == ["Labels carry quotes"]
    # Every hunting part was read, and by both agents.
    assert len(hunter.hunts) + len(judge.hunts) == 3 and judge.hunts
    assert report.tried["scripts from agents"] == 4
    assert report.tried["scripts with the same result on both versions"] == 1
    assert "built from wheels" in report.notes
    assert any("the C twin" in note for note in report.notes)
    root = pair.root
    assert json.loads((root / "report.json").read_text())["answer"] == "breaks"
    assert "Generators are refused" in (root / "report.md").read_text()
    assert (root / "scripts" / "break-01.py").read_text() == GENERATOR
    # Agents work beside a copy that carries no instructions for them.
    assert {Path(call["workdir"]).name for call in hunter.calls} <= {"work", "judge"}
    assert (root / "work" / "old" / "demo" / "__init__.py").read_text() == OLD
    assert not (root / "work" / "old" / "CLAUDE.md").exists()


def test_the_judge_is_not_the_hunter_when_there_is_a_choice(pair):
    both = [Hunter("claude", FOUND, VERDICTS), Hunter("codex", FOUND[:1], VERDICTS)]
    report = check.start(pair, options(*both), tools())
    assert report.breaks[0].verdict.by == "codex"
    assert not any("same agent" in note for note in report.notes)

    alone = Hunter("claude", FOUND, VERDICTS)
    for name in ("check.json", "scan.json", "observations.json", "tasks", "answers"):
        path = pair.root / name
        subprocess.run(["rm", "-r", str(path)], check=True)
    report = check.start(pair, options(alone), tools())
    assert any("same agent" in note for note in report.notes)


def test_a_configured_judge_judges_everything(pair):
    claude, codex = Hunter("claude", FOUND, VERDICTS), Hunter("codex", [], VERDICTS)
    check.start(pair, options(claude, codex, judge_agent="claude"), tools())
    assert claude.judged and not codex.judged


def test_what_does_not_reproduce_is_dropped(pair):
    report = check.start(
        pair, options(Hunter("claude", [probe("Lists fail!", SAME, 1.0)])),
        tools(run_both, ("none", lambda pair, sandbox: [])),
    )
    assert report.answer == "no_break_found"
    assert report.breaks == report.unclear == report.intended == ()
    assert "No break worth holding the release for was found" in check.answer_sentence(report)
    assert "Lists fail" not in check.render(report)


def test_scripts_that_never_worked_compare_nothing(pair):
    report = check.start(
        pair, options(Hunter("claude", [probe("Wrong script", "import nothing_like_it\n")])),
        tools(run_both, ("none", lambda pair, sandbox: [])),
    )
    assert report.answer == "incomplete"
    assert any("nothing was compared" in note for note in report.notes)


def test_an_accident_nobody_would_notice_does_not_decide_the_answer(pair):
    agent = Hunter("claude", FOUND[:1], {
        "for x in": ("accidental", 0, "c", NONE), "demo.legacy()": VERDICTS["demo.legacy()"],
    })
    report = check.start(pair, options(agent), tools())
    assert report.answer == "no_break_found"
    assert "Generators are refused" in titles(report.unclear)


def test_a_failing_agent_hands_over_to_the_next(pair):
    broken = Hunter(
        "claude", status=TaskStatus.FAILED, exit_code=1, failure_kind=FailureKind.LAUNCH,
    )
    good = Hunter("codex", FOUND, VERDICTS)
    report = check.start(pair, options(broken, good), tools())
    assert report.answer == "breaks"
    assert len(good.hunts) == 3
    # Known not to start: it is not asked again for every remaining question.
    assert len(broken.calls) <= 2


def test_no_agent_answers_is_not_a_clean_result(pair):
    dead = Hunter("claude", status=TaskStatus.FAILED, failure_kind=FailureKind.TIMEOUT)
    report = check.start(
        pair, options(dead), tools(run_both, ("none", lambda pair, sandbox: [])),
    )
    assert report.answer == "incomplete"
    assert len(dead.calls) == 3  # a timeout is not tried again on the same agent
    assert "did not finish" in check.answer_sentence(report)


def test_unreadable_answers_are_asked_once_more_then_reported(pair):
    mumbling = FakeAgent("claude", output="I looked and it is fine.")
    report = check.start(
        pair, options(mumbling), tools(run_both, ("none", lambda pair, sandbox: [])),
    )
    assert len(mumbling.calls) == 6
    assert report.answer == "incomplete"
    assert any("could not be read" in note for note in report.notes)


CUT = json.dumps({"probes": [FOUND[0], FOUND[1]]})[:-60]


def test_a_cut_off_answer_is_used_and_reported(pair):
    agent = FakeAgent("claude", output=CUT)
    report = check.start(
        pair, options(agent), tools(run_both, ("none", lambda pair, sandbox: [])),
    )
    assert len(agent.calls) == 6 + 2  # each task once more, then the judge twice
    assert report.answer == "incomplete"
    assert titles(report.unclear) == ["Generators are refused"]
    assert report.tried["scripts from agents"] == 1
    assert "parts of the change read by an agent" not in report.tried
    assert sum("was cut off" in note for note in report.notes) == 3


def test_a_whole_answer_keeps_what_the_cut_off_one_found(pair):
    first = FakeAgent("claude", output=CUT)
    check.start(pair, options(first), tools())
    again = Hunter("claude", [], VERDICTS)
    report = check.finish(pair.root, options(again), tools())
    assert len(again.hunts) == 3
    assert report.answer == "breaks"
    assert titles(report.breaks) == ["Generators are refused"]
    assert not any("was cut off" in note for note in report.notes)


def test_scanners_alone_do_not_claim_a_verdict(pair):
    report = check.start(pair, options(mode="scanners"), tools())
    assert report.answer == "incomplete"
    assert titles(report.unclear) == ["demo.legacy is gone"]
    assert not (pair.root / "tasks").exists()
    # An agent can still be brought in later.
    agent = Hunter("claude", FOUND, VERDICTS)
    assert check.finish(pair.root, options(agent), tools()).answer == "breaks"


def test_a_scanner_that_fails_is_a_gap_not_a_crash(pair):
    def fails(pair, sandbox):
        raise CheckError("no tests shipped")

    report = check.start(pair, options(mode="scanners"), tools(run_both, ("old tests", fails)))
    assert report.answer == "incomplete"
    assert any("old tests did not finish: no tests shipped" in n for n in report.notes)


@pytest.mark.parametrize("error", [KeyError("x"), TypeError("x"), AttributeError("x"), zlib.error()])
def test_no_error_of_a_scanner_ends_the_check(pair, error):
    def fails(pair, sandbox):
        raise error

    report = check.start(
        pair, options(mode="scanners"), tools(run_both, ("odd", fails), ("names", surface)),
    )
    assert any(f"odd did not finish: {type(error).__name__}" in n for n in report.notes)
    assert titles(report.unclear) == ["demo.legacy is gone"]


def test_finishing_repeats_only_the_scans_that_failed(pair):
    ran = []
    broken = [True]

    def names(pair, sandbox):
        ran.append("names")
        return surface(pair, sandbox)

    def flaky(pair, sandbox):
        ran.append("flaky")
        if broken:
            raise CheckError("machine was busy")
        return [Probe("s1", "Sets", SET, "old-tests"), Probe("s2", "Again", LEGACY, "old-tests")]

    both = tools(run_both, ("names", names), ("flaky", flaky))
    agent = Hunter("claude", [], {**VERDICTS, "{1, 2}": ("unclear", 1, "slices", NONE)})
    assert check.start(pair, options(agent), both).answer == "incomplete"
    broken.clear()
    report = check.finish(pair.root, options(agent), both)
    assert ran == ["names", "flaky", "flaky"]
    assert report.answer == "no_break_found"
    assert sorted(titles(report.unclear)) == ["Sets", "demo.legacy is gone"]
    check.finish(pair.root, options(agent), both)
    assert len(ran) == 3


def test_answers_written_by_hand_in_three_rounds(pair):
    by_hand = options(mode="manual")
    assert check.start(pair, by_hand, tools()) is None
    root = pair.root
    prompts = sorted(p.stem for p in (root / "tasks").glob("*.md"))
    assert prompts == ["01", "02", "03"]
    (root / "answers" / "01.json").write_text(json.dumps({"probes": FOUND}))
    for name in prompts[1:]:
        (root / "answers" / f"{name}.json").write_text("```json\n{\"probes\": []}\n```")

    report = check.finish(root, by_hand, tools())
    assert report.answer == "incomplete"
    assert any("tasks/judge-01.md" in note for note in report.notes)
    judge = Hunter("x", [], VERDICTS)
    prompt = (root / "tasks" / "judge-01.md").read_text()
    answer = judge.execute(prompt, root, 1).output
    (root / "answers" / "judge-01.json").write_text(answer)

    replays = []
    counted = tools(lambda *a, **k: replays.append(a) or run_both(*a, **k))
    report = check.finish(root, by_hand, counted)
    assert report.answer == "incomplete" and not report.breaks
    assert any("tasks/decide.md" in note for note in report.notes)
    prompt = (root / "tasks" / "decide.md").read_text()
    (root / "answers" / "decide.json").write_text(judge.execute(prompt, root, 1).output)
    report = check.finish(root, by_hand, counted)
    assert report.answer == "breaks" and report.breaks[0].verdict.by == "hand"
    assert replays == []  # nothing changed, so nothing is run again


def test_the_second_look_gets_what_the_first_found_and_goes_to_another_agent(pair):
    first, other = Hunter("claude", FOUND[:1]), Hunter("codex", FOUND[1:2], VERDICTS)
    report = check.start(
        pair, options(first, other, second_look=True, max_tasks=1), tools()
    )
    [prompt] = other.hunts
    assert "A second look" in prompt and FOUND[0]["title"] in prompt
    assert "the C twin" in prompt  # what the first hunter did not reach
    assert len(first.hunts) == 1
    shown = {
        title for f in (*report.breaks, *report.minor, *report.unclear, *report.intended)
        for title in (f.observation.probe.title, *f.also)
    }
    assert {FOUND[0]["title"], FOUND[1]["title"]} <= shown


def test_the_second_look_waits_for_the_first_answers(pair):
    by_hand = options(mode="manual", second_look=True)
    assert check.start(pair, by_hand, tools()) is None
    root = pair.root
    check.finish(root, by_hand, tools())
    assert not (root / "tasks" / "again.md").exists()
    for prompt in list((root / "tasks").glob("0*.md")):
        (root / "answers" / f"{prompt.stem}.json").write_text('{"probes": []}')
    report = check.finish(root, by_hand, tools())
    assert (root / "tasks" / "again.md").is_file()
    assert report.answer == "incomplete"
    (root / "answers" / "again.json").write_text(json.dumps({"probes": FOUND[:1]}))
    report = check.finish(root, by_hand, tools())
    assert FOUND[0]["title"] in titles(report.unclear)


def test_an_answer_to_a_prompt_with_carriage_returns_is_kept(tmp_path):
    (tmp_path / "tasks").mkdir()
    (tmp_path / "answers").mkdir()
    prompt = "Host: x\r\nA lone \r and a line\n"
    check._save_prompt(tmp_path, "judge-01", prompt)
    answer = tmp_path / "answers" / "judge-01.json"
    answer.write_text("{}")
    check._save_prompt(tmp_path, "judge-01", prompt)
    assert answer.exists()


def test_an_answer_to_another_prompt_is_never_reused(pair):
    by_hand = options(mode="manual")
    check.start(pair, by_hand, tools())
    root = pair.root
    for name in ("01", "02", "03"):
        (root / "answers" / f"{name}.json").write_text(json.dumps({"probes": FOUND[:1]}))
    check.finish(root, by_hand, tools())
    stale = Hunter("x", [], {"demo": ("accidental", 3, "c", NONE)}).execute(
        (root / "tasks" / "judge-01.md").read_text(), root, 1
    ).output
    (root / "answers" / "judge-01.json").write_text(stale)
    (root / "answers" / "02.json").write_text(json.dumps({"probes": FOUND[2:3]}))
    report = check.finish(root, by_hand, tools())
    assert report.answer == "incomplete" and not report.breaks


def test_finishing_asks_only_what_is_missing(pair):
    first = Hunter("claude", FOUND, VERDICTS)
    check.start(pair, options(first), tools())
    (pair.root / "answers" / "02.json").unlink()
    again = Hunter("claude", FOUND, VERDICTS)
    assert check.finish(pair.root, options(again), tools()).answer == "breaks"
    assert len(again.hunts) == 1 and not again.judged


def test_installed_versions_go_when_the_check_is_done(pair):
    report = check.start(pair, options(Hunter("claude", FOUND, VERDICTS), keep=False), tools())
    assert report.answer == "breaks"
    left = {p.name for p in pair.root.iterdir()}
    assert not left & {"old", "new", "work", "judge"}
    assert {"report.md", "report.json", "tasks", "answers", "scripts"} <= left


def test_a_folder_that_is_no_check_is_refused(tmp_path):
    with pytest.raises(CheckError, match="not a check directory"):
        check.finish(tmp_path, options(), tools())


def test_refused_tool_calls_are_reported(pair):
    class Denied(Hunter):
        def execute(self, prompt, workdir, timeout):
            result = super().execute(prompt, workdir, timeout)
            result.permission_denials = {"Bash": 2}
            return result

    report = check.start(pair, options(Denied("claude", FOUND, VERDICTS)), tools())
    assert any("claude was refused" in n and "Bash" in n for n in report.notes)


def test_more_differences_than_the_limit_are_listed_unjudged(pair):
    report = check.start(
        pair, options(Hunter("claude", FOUND[:1], VERDICTS), max_judged=1), tools()
    )
    assert report.answer == "breaks"
    assert titles(report.unclear) == ["demo.legacy is gone"]
    assert any("max_judged" in note for note in report.notes)


# ── Folding and rendering ────────────────────────────────────────────────


def finding(title, severity=1, confidence=0.5, judgement="accidental", cause="", error="E"):
    probe = Probe(title, title, f"# {title}", "hunter:x", "a", "", confidence)
    seen = Observation(probe, Outcome(0, "1", ""), Outcome(1, "", error), 3, True, True)
    return Finding(seen, Verdict(judgement, "r", severity), cause)


def test_ranking_is_severity_then_confidence():
    folded = check.fold([
        finding("rare", 1, 1.0, error="a"), finding("common", 3, 0.5, error="b"),
        finding("doubtful", 3, 0.1, error="c"),
    ])
    assert titles(folded) == ["common", "doubtful", "rare"]


class Decider(Hunter):
    """Judges like ``Hunter``; decides ``chance`` for every item."""

    def __init__(self, choice, verdicts=VERDICTS, probes=()):
        super().__init__("codex", probes, verdicts)
        self.choice = choice

    def execute(self, prompt, workdir, timeout):
        result = super().execute(prompt, workdir, timeout)
        if '"decisions"' in prompt:
            count = len(prompt.split("\n### D")) - 1
            result.output = json.dumps({"decisions": [
                {"id": f"D{n}", "chance": self.choice, "reason": "phones ring"}
                for n in range(1, count + 1)
            ]})
        return result


def test_a_tested_change_that_nobody_announced_can_hold_the_release(pair):
    (pair.new.source / "tests").mkdir(exist_ok=True)
    line = "assert refuses(demo.total, generator)"
    (pair.new.source / "tests" / "test_new.py").write_text(f"def test_x():\n    {line}\n")
    tested = {"where": "new-tests", "quote": line}
    decider = Decider(50, {"for x in": ("intended", 1, "slices", tested)})
    report = check.start(pair, options(Hunter("claude", FOUND[:1]), decider), tools())
    assert report.answer == "breaks"
    assert report.breaks[0].verdict.evidence == "new-tests"
    assert report.breaks[0].verdict.reason == "phones ring"


def test_an_announced_change_is_never_put_up_for_decision(pair):
    decider = Decider(50, {"label('a')": VERDICTS["label('a')"]})
    report = check.start(
        pair, options(Hunter("claude", [f for f in FOUND if "label('a')" in f["code"]]), decider),
        tools(run_both, ("none", lambda pair, sandbox: [])),
    )
    assert report.answer == "no_break_found" and not decider.decided


def test_without_a_decision_the_check_is_not_finished(pair):
    report = check.start(pair, options(Decider("perhaps", probes=FOUND)), tools())
    assert report.answer == "incomplete" and not report.breaks
    assert "Generators are refused" in titles(report.minor)
    assert any("decide" in note for note in report.notes)


def test_a_rare_accident_is_listed_and_does_not_fail_the_check(pair):
    rare = VERDICTS | {"for x in": ("accidental", 1, "slices its input", NONE)}
    judge = Hunter("codex", [], rare)
    report = check.start(pair, options(Hunter("claude", FOUND), judge), tools())
    assert report.answer == "no_break_found" and not report.breaks
    assert "Generators are refused" in titles(report.minor)
    assert "Smaller breaks" in check.render(report)
    assert "smaller break" in check.answer_sentence(report)


def test_folding_needs_the_same_cause_and_the_same_judgement():
    folded = check.fold([
        finding("a", 2, cause="Slice", error="x"), finding("b", 1, cause=" slice", error="y"),
        finding("c", 1, judgement="intended", cause="slice", error="z"),
        finding("d", 1, error="same"), finding("e", 1, error="same"),
    ])
    assert {f.observation.probe.title: f.also for f in folded} == {
        "a": ("b",), "c": (), "d": ("e",),
    }


def report_with(*breaks, answer="breaks", **more):
    return CheckReport("demo", "1", "2", answer, tuple(breaks), (), (), **more)


def test_markdown_keeps_foreign_text_inside_its_place():
    evil = finding("# Hi <img src=x> [a](b)\n## Second")
    evil = replace(evil, observation=replace(
        evil.observation,
        probe=replace(evil.observation.probe, code="x = 1\n```\n# not a heading\n````\n"),
        new=Outcome(1, "\x1b[2Jboo", "err"),
    ))
    text = check.render(report_with(evil))
    assert "\x1b" not in text
    assert "`````python" in text
    assert "\n## Second" not in text and "<img" not in text.replace("\\<img", "")


@pytest.mark.parametrize("answer", ["breaks", "no_break_found", "incomplete"])
def test_the_answer_comes_first_and_promises_nothing(answer):
    report = report_with(
        *([finding("Sets are refused")] if answer == "breaks" else []), answer=answer,
    )
    for markdown in (True, False):
        text = check.render(report, markdown=markdown)
        assert check.answer_sentence(report)[:20] in text.split("\n")[2]
        assert " safe" not in text and "proved" not in text
        assert "not a proof" in text


# ── A retained run ───────────────────────────────────────────────────────


def git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def run_patch(git_repo):
    """A repository with uncommitted work and a patch made on top of it."""
    from syncmill.worktree import repository_fingerprint

    (git_repo / "demo.py").write_text("a = 1\n")
    before = repository_fingerprint(git_repo)
    git(git_repo, "add", "-N", "demo.py")
    clean = (git_repo / "demo.py").read_text()
    patch = (
        b"diff --git a/demo.py b/demo.py\n--- a/demo.py\n+++ b/demo.py\n"
        b"@@ -1 +1 @@\n-a = 1\n+a = 2\n"
    )
    git(git_repo, "reset", "-q")
    assert (git_repo / "demo.py").read_text() == clean
    return git_repo, before, patch


@pytest.mark.parametrize("state", ["unchanged", "moved on", "applied"])
def test_run_commits_find_the_base(run_patch, tmp_path, state):
    repo, fingerprint, patch = run_patch
    if state == "moved on":
        (repo / "other.py").write_text("b = 1\n")
    if state == "applied":
        (repo / "demo.py").write_text("a = 2\n")
    status = git(repo, "status", "--porcelain")
    root = tmp_path / "check"
    root.mkdir()
    clone, base, head, notes = check.run_commits(repo, fingerprint, patch, root)
    assert git(clone, "show", f"{base}:demo.py") == "a = 1\n"
    assert git(clone, "show", f"{head}:demo.py") == "a = 2\n"
    assert git(clone, "merge-base", base, head).strip() == base
    # Our own commits must not pass for something the author announced.
    assert not git(clone, "log", "--format=%B", f"{base}..{head}").strip()
    assert bool(notes) == (state != "unchanged")
    assert git(repo, "status", "--porcelain") == status


def test_run_commits_refuse_what_does_not_fit(run_patch, tmp_path):
    repo, fingerprint, patch = run_patch
    (repo / "demo.py").write_text("something else\n")
    with pytest.raises(CheckError, match="no longer fits"):
        check.run_commits(repo, fingerprint, patch, tmp_path)
    with pytest.raises(CheckError, match="changed nothing"):
        check.run_commits(repo, fingerprint, b"", tmp_path)
