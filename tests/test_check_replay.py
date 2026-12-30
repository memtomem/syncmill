"""What counts as a difference between two versions, and what is noise."""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from syncmill import check_replay
from syncmill.check_env import load_pair, write_runner
from syncmill.check_model import CheckError, Outcome, Pair, Probe, Side
from syncmill.check_replay import compare, error_of, outcome_of, replay, run_command, run_probe
from syncmill.check_sandbox import Sandbox, SandboxResult


@pytest.fixture
def pair(tmp_path) -> Pair:
    root = tmp_path / "check"
    sides = []
    for name, version in (("old", "7.2.3"), ("new", "7.2.4")):
        (root / name / "src").mkdir(parents=True)
        sides.append(Side(name, version, root / name, Path(sys.executable), root / name / "src"))
    record = {
        "schema_version": 1, "name": "demo", "modules": ["demo"], "changed": [], "notes": [],
        "versions": {"old": "7.2.3", "new": "7.2.4"},
    }
    (root / "pair.json").write_text(json.dumps(record))
    (root / "announcement.md").write_text("")
    return Pair("demo", root, *sides, ("demo",), ())


class ScriptedSandbox(Sandbox):
    """Answers with what ``script(side, seed, call number)`` returns."""

    def __init__(self, script):
        super().__init__()
        self.script, self.calls = script, []

    def run(self, cmd, *, read, write=None, cwd=None, env=None, timeout=60):
        side, seed = read[0].name, env["PYTHONHASHSEED"]
        self.calls.append((side, seed, Path(cmd[1]).read_text()))
        answer = self.script(side, seed, sum(1 for c in self.calls if c[0] == side))
        return answer if isinstance(answer, SandboxResult) else SandboxResult(0, answer, "")


PROBE = Probe("p1", "title", "print(1)", "surface")


def _replay(pair, script, **how):
    box = ScriptedSandbox(script)
    return replay(pair, [PROBE], box, **how)[0], box


def _seen(pair, old, new):
    def outcome(value):
        return value if isinstance(value, Outcome) else Outcome(0, value, "")

    return compare(pair, PROBE, [outcome(i) for i in old], [outcome(i) for i in new])


# -- replay ------------------------------------------------------------------------


def test_a_real_difference_is_a_regression(pair):
    seen, box = _replay(pair, lambda side, *_: side)
    assert seen.regression and seen.runs == 3
    seeds = {side: [c[1] for c in box.calls if c[0] == side] for side in ("old", "new")}
    assert seeds["old"] == seeds["new"] and len(set(seeds["old"])) == 3
    assert {call[2] for call in box.calls} == {PROBE.code}


def test_no_difference_stops_after_one_run(pair):
    seen, box = _replay(pair, lambda *_: "same")
    assert (seen.stable, seen.differs, seen.runs, len(box.calls)) == (True, False, 1, 2)


def test_a_probe_that_fails_on_old_is_no_evidence(pair):
    seen, _ = _replay(
        pair, lambda side, *_: SandboxResult(1, "", "ValueError: x") if side == "old" else "ok"
    )
    assert seen.differs and not seen.regression and seen.runs == 1


@pytest.mark.parametrize("shaky", ["old", "new"])
def test_a_flaky_side_is_no_evidence(pair, shaky):
    seen, _ = _replay(pair, lambda side, seed, call: f"{side}{call if side == shaky else ''}")
    assert not seen.stable and not seen.regression


def test_hash_order_is_flaky_not_different(pair):
    seen, _ = _replay(pair, lambda side, seed, _: f"{{{seed}}}" if side == "new" else "{1, 2}")
    assert not seen.regression


def test_results_keep_the_order_of_the_probes(pair):
    probes = [Probe(f"p{i}", "", f"print({i})", "x") for i in range(20)]
    box = ScriptedSandbox(lambda side, *_: side)
    assert [o.probe.id for o in replay(pair, probes, box, jobs=8)] == [p.id for p in probes]


def test_timeouts_compare_equal_whatever_was_printed(pair):
    slow = [Outcome(124, f"{i}", "Did not finish in time", True) for i in range(3)]
    seen = _seen(pair, ["done"] * 3, slow)
    assert seen.regression and seen.new.timed_out


def test_run_probe_gives_the_raw_outcome(pair):
    box = ScriptedSandbox(lambda *_: "<object at 0x7f0011223344>")
    assert "0x7f0011223344" in run_probe(pair, "new", "x", box).stdout


# -- noise and results -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("<A object at 0x7f0011223344>", "<A object at 0x7fffaabbccdd>"),
        ("wrote /tmp/tmpab12_x9z/f", "wrote /tmp/tmpzz99qq11/f"),
        ("{root}/old/venv/lib/a.py", "{root}/new/venv/lib/a.py"),
        ("demo 7.2.3 ready", "demo 7.2.4 ready"),
        ("Demo/7.2.3 x", "Demo/7.2.4 x"),
        ("{'version': '7.2.3'}", "{'version': '7.2.4'}"),
        ("__version__ = '7.2.3'", "__version__ = '7.2.4'"),
        ("demo-7.2.3.tar.gz", "demo-7.2.4.tar.gz"),
        (
            'Traceback (most recent call last):\n  File "a.py", line 3, in f\n    g()\nValueError: x\n',
            'Traceback (most recent call last):\n  File "b.py", line 9, in h\n    k()\n'
            '    ^^^\n  File "c.py", line 1, in k\nValueError: x\n',
        ),
    ],
)
def test_noise_is_not_a_difference(pair, old, new):
    root = str(pair.root)
    seen = _seen(pair, [old.replace("{root}", root)], [new.replace("{root}", root)])
    assert seen.stable and not seen.differs


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("1.50s", "1.5s"),  # a formatted duration can be the result
        ("took 3 ms", "took 4 ms"),
        ("0xff", "0xfe"),
        ("mask=0x7f0011223344", "mask=0x7f0011223345"),
        ("7.2.3", "7.2.3.dev0"),
        ("7.2.3", "7.2.4"),  # a bare number may be a result
        ("ratio 7.2.3", "ratio 7.2.4"),
        ("conversion 7.2.3", "conversion 7.2.4"),
        ("version 1.5", "version 2.5"),
        ("version 7.2.3+a", "version 7.2.4+b"),
        ("192.168.0.0", "192.168.0.255"),
        ("2024-01-02", "2024-02-01"),
        ("'d41d8cd98f00b204e9800998ecf8427e'", "'0cc175b9c0f1b6a831c399e269772661'"),
        ("7.2.4", "7.2.3"),
        ("a\n", "a"),
        ("{1, 2}", "{2, 1}"),
        ("Traceback (most recent call last):\n  x\nValueError: a",
         "Traceback (most recent call last):\n  x\nValueError: b"),
        ("/old/x", "/new/x"),
    ],
)
def test_results_stay_different(pair, old, new):
    assert _seen(pair, [old] * 3, [new] * 3).regression


def test_durations_are_noise_only_when_a_side_disagrees_with_itself(pair):
    seen = _seen(pair, ["done in 0.12s", "done in 0.15s"], ["done in 0.31s", "done in 0.3s"])
    assert seen.stable and not seen.differs
    seen = _seen(pair, ["ok in 0.12s", "ok in 0.15s"], ["bad in 0.31s", "bad in 0.3s"])
    assert seen.regression


def test_exit_code_type_and_message_are_part_of_the_outcome(pair):
    base = Outcome(1, "", "ValueError: a")
    for other in (
        Outcome(2, "", "ValueError: a"), Outcome(1, "", "TypeError: a"),
        Outcome(1, "", "ValueError: b"),
    ):
        assert _seen(pair, [base], [other]).differs
    assert not _seen(pair, [base], [base]).differs


def test_a_result_equal_to_the_version_numbers_counts(pair):
    pair = replace(
        pair, name="my(odd-name", old=replace(pair.old, version="1.0"),
        new=replace(pair.new, version="2.0"),
    )
    assert _seen(pair, ["1.0"] * 3, ["2.0"] * 3).regression
    assert _seen(pair, ["total: 1.0"] * 3, ["total: 2.0"] * 3).regression
    assert not _seen(pair, ["my(odd_name 1.0"], ["my(odd_name 2.0"]).differs


# -- the error line ------------------------------------------------------------------------

_TRACE = 'Traceback (most recent call last):\n  File "p.py", line 1, in <module>\n    f()\n'


@pytest.mark.parametrize(
    ("stderr", "code", "expected"),
    [
        (_TRACE + "ValueError: bad\n", 0, ""),
        ("p.py:1: DeprecationWarning: x\n" + _TRACE + "ValueError: bad\n", 1, "ValueError: bad"),
        (_TRACE + "KeyError\n", 1, "KeyError"),
        (_TRACE + "a.b.MyError: one\n  two\n\nthree\n", 1, "a.b.MyError: one\n  two\n\nthree"),
        (
            _TRACE + "KeyError: 1\n\nDuring handling of the above exception, another exception "
            "occurred:\n\n" + _TRACE + "TypeError: 2\n", 1, "TypeError: 2",
        ),
        (
            _TRACE + "ValueError: bad\nException ignored in: <x>\n" + _TRACE + "OSError: no\n",
            1, "ValueError: bad",
        ),
        ('  File "p.py", line 1\n    x =\n       ^\nSyntaxError: invalid syntax\n', 1,
         "SyntaxError: invalid syntax"),
        ("usage: p\np: error: no\n", 2, "p: error: no"),
        ("", 139, "Killed by SIGSEGV"),
        ("", 3, ""),
        (
            "  + Exception Group Traceback (most recent call last):\n"
            '  |   File "p.py", line 1, in <module>\n  | ExceptionGroup: many (2 sub-exceptions)\n'
            "  +-+---------------- 1 ----------------\n    | ValueError: a\n"
            "    +---------------- 2 ----------------\n    | KeyError: 'b'\n"
            "    +------------------------------------\n",
            1, "ExceptionGroup: many (2 sub-exceptions)\nValueError: a\nKeyError: 'b'",
        ),
    ],
)
def test_error_of(stderr, code, expected):
    assert error_of(stderr, code) == expected


def test_outcome_names_the_limit():
    done = SandboxResult(125, "", "", stopped="more than 5 processes")
    assert outcome_of(done).error == "Stopped by the sandbox: more than 5 processes"


# -- ./run ------------------------------------------------------------------------------------


def _run(pair, monkeypatch, args, script=lambda side, *_: f"{side} says hi\n"):
    box = ScriptedSandbox(script)
    monkeypatch.setattr(check_replay, "find_sandbox", lambda: box)
    return run_command(str(pair.root), args)


def test_runner_runs_one_side(pair, monkeypatch, capsys):
    (pair.root / "try.py").write_text("print(1)")
    monkeypatch.chdir(pair.root)
    assert _run(pair, monkeypatch, ["old", "try.py"]) == 0
    seen = capsys.readouterr()
    assert seen.out == "old says hi\n" and "[old 7.2.3: exit 0" in seen.err


def test_runner_compares_both(pair, monkeypatch, capsys):
    (pair.root / "try.py").write_text("print(1)")
    monkeypatch.chdir(pair.root)
    assert _run(pair, monkeypatch, ["both", "try.py"]) == 0
    assert "=== differs, in all 3 runs" in capsys.readouterr().out
    _run(pair, monkeypatch, ["both", "try.py"], lambda *_: "x")
    assert "=== same" in capsys.readouterr().out


def test_runner_reads_no_file_outside_the_check(pair, monkeypatch, tmp_path, capsys):
    (tmp_path / "secret.txt").write_text("hunter2")
    (pair.root / "link.py").symlink_to(tmp_path / "secret.txt")
    monkeypatch.chdir(pair.root)
    for name in ("../secret.txt", "link.py", str(tmp_path / "secret.txt")):
        assert _run(pair, monkeypatch, ["old", name]) == 2
        seen = capsys.readouterr()
        assert "must be inside" in seen.err and "hunter2" not in seen.out + seen.err


@pytest.mark.parametrize("args", [[], ["old"], ["left", "a.py"], ["old", "a.py", "soon"]])
def test_runner_usage(pair, monkeypatch, capsys, args):
    assert _run(pair, monkeypatch, args) == 2
    assert "usage: ./run" in capsys.readouterr().err


def test_runner_file_is_executable_and_names_its_directory(pair):
    path = write_runner(pair.root)
    text = path.read_text()
    assert path.stat().st_mode & 0o111 and text.startswith("#!/bin/sh\n")
    assert str(pair.root) in text and " -I -c " in text


def test_load_pair_needs_a_prepared_directory(tmp_path):
    with pytest.raises(CheckError, match="no prepared check"):
        load_pair(tmp_path)


def test_the_run_helper_shows_control_characters_instead_of_sending_them(monkeypatch, tmp_path, capsys):
    from syncmill import check_env

    script = tmp_path / "x.py"
    script.write_text("pass")
    pair = type("P", (), {"root": tmp_path, "side": lambda self, name: type("S", (), {"version": "1"})()})()
    monkeypatch.setattr(check_env, "load_pair", lambda root: pair)
    monkeypatch.setattr(check_replay, "find_sandbox", lambda: None)
    monkeypatch.setattr(check_replay, "_place", lambda pair, code: script)
    monkeypatch.setattr(
        check_replay, "_execute",
        lambda *a: check_replay.SandboxResult(0, "ok\x1b[2J\n", "e\x1b]0;x\x07", 0.1),
    )
    check_replay.run_command(str(tmp_path), ["old", str(script)])
    out, err = capsys.readouterr()
    assert "\x1b" not in out + err and "ok" in out


def test_only_a_script_that_asks_gets_the_optional_packages(pair):
    (pair.root / "optional").mkdir()
    seen = []

    class Box:
        def run(self, cmd, *, read, env, timeout):
            seen.append((pair.root / "optional" in read, "PYTHONPATH" in env))
            return SandboxResult(0, "", "")

    check_replay.run_probe(pair, "old", "import boto3\n", Box())
    check_replay.run_probe(pair, "old", "# with: optional packages\nimport boto3\n", Box())
    assert seen == [(False, False), (True, True)]
