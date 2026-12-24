"""A provider CLI can finish normally after its own permission system refused
the agent's tool calls: Claude Code exits 0 with ``is_error`` false and lists
the refusals in ``permission_denials``.

These tests follow that from the transcript to what a person reads: the counts
on the result, the lines ``run`` prints, the reason text of a failure built
from several attempts, and ``start``'s offer to save the permission mode.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest
from click.testing import CliRunner
from conftest import FakeMemory, FakeWorktreePool

import syncmill.cli as cli_module
import syncmill.monitor as M
from syncmill import agents as A
from syncmill.agents import ClaudeAgent, CodexAgent, KimiCodeAgent
from syncmill.cli import cli
from syncmill.config import SyncmillConfig
from syncmill.models import (
    DENIED_TOOL_MAX_COUNT,
    DENIED_TOOL_MAX_NAMES,
    Task,
    TaskResult,
    TaskStatus,
    valid_denial_counts,
)
from syncmill.strategies import PipelineStrategy, RouteStrategy
from syncmill.teamfile import toml_path

FIXTURE = Path(__file__).parent / "fixtures" / "claude" / "json-permission-denied.json"
#: Every ``tool_input`` body in the fixture was replaced with this text.
SENTINEL = "TOOL-INPUT-BODY-MUST-NOT-LEAK"

NO_PATCH = (
    "[syncmill] No patch was captured from this run. If it is not set yet, "
    'permission_mode = "acceptEdits" under [claude] in syncmill.toml (or '
    "SYNCMILL_CLAUDE__PERMISSION_MODE=acceptEdits) lets Claude Code accept file "
    "changes inside a run's working directory."
)

#: What `claude -p --max-turns 2` printed (exit 1) when its tools were denied
#: until the turn limit: no ``result`` key, the reason in ``errors``.
TURN_LIMIT = json.dumps({
    "type": "result",
    "subtype": "error_max_turns",
    "is_error": True,
    "num_turns": 3,
    "errors": ["Reached maximum number of turns (2)"],
    "terminal_reason": "max_turns",
    "permission_denials": [
        {"tool_name": "Write", "tool_use_id": "t1", "tool_input": {"content": SENTINEL}},
        {"tool_name": "Bash", "tool_use_id": "t2", "tool_input": {"command": SENTINEL}},
    ],
})


def _claude(stdout: str, returncode: int = 0) -> TaskResult:
    return ClaudeAgent()._build_result(uuid4(), returncode, stdout, "", 1.0)


def _transcript(denials: object) -> str:
    return json.dumps({
        "type": "result", "subtype": "success", "is_error": False,
        "result": "done", "permission_denials": denials,
    })


# ── from the transcript to the result ─────────────────────────────────────


def test_a_real_denied_run_completes_and_carries_the_counts():
    result = _claude(FIXTURE.read_text())

    assert result.status is TaskStatus.COMPLETED  # the CLI said success
    assert result.error is None
    assert result.permission_denials == {"Write": 1, "Bash": 1, "Edit": 1}


def test_no_tool_input_reaches_the_result_or_what_is_printed(capsys, tmp_path):
    assert FIXTURE.read_text().count(SENTINEL) >= 3  # the fixture does hold bodies
    result = _claude(FIXTURE.read_text())
    result.patch = ""

    M.render_task_result(result)
    M.write_result(tmp_path, result)

    assert SENTINEL not in repr(result)
    assert SENTINEL not in capsys.readouterr().out
    stored = (tmp_path / "result.json").read_text()
    assert SENTINEL not in stored
    assert json.loads(stored)["permission_denials"] == {"Write": 1, "Bash": 1, "Edit": 1}


@pytest.mark.parametrize("denials", [None, [], {}, "Write", 3, True])
def test_a_value_that_lists_no_denials_gives_none(denials):
    assert _claude(_transcript(denials)).permission_denials is None


def test_a_transcript_without_the_key_gives_none():
    stdout = json.dumps({"type": "result", "is_error": False, "result": "done"})
    assert _claude(stdout).permission_denials is None


def test_a_name_that_is_not_a_plain_tool_name_counts_under_other():
    result = _claude(_transcript([
        {"tool_name": 5},
        "not a record",
        {"tool_name": "has a space"},
        {"tool_name": "x" * 65},
        {"tool_name": "\x1b[2J"},
        {},
        {"tool_name": "mcp__server__tool"},
    ]))

    assert result.permission_denials == {"other": 6, "mcp__server__tool": 1}
    assert valid_denial_counts(result.permission_denials) is not None


def test_a_full_record_still_keeps_an_edit_tool_apart():
    # Readers ask whether an edit was denied, so the names that came first
    # must not push an edit tool into the catch-all.
    crowd = [{"tool_name": f"tool{i}"} for i in range(30)]
    result = _claude(_transcript(
        [*crowd, {"tool_name": "Write"}, {"tool_name": "Write"}, {"tool_name": "Edit"}]
    ))
    counts = result.permission_denials

    assert counts is not None and counts["Write"] == 2 and counts["Edit"] == 1
    # Three entries are held back for the edit tools and one for the catch-all;
    # NotebookEdit's stays unused here.
    kept = DENIED_TOOL_MAX_NAMES - 4
    assert sorted(counts) == sorted(
        ["Edit", "Write", "other", *(f"tool{i}" for i in range(kept))]
    )
    assert counts["other"] == 30 - kept
    assert sum(counts.values()) == 33
    assert valid_denial_counts(counts) is not None
    assert A.edits_denied(counts) is True


def test_a_tool_denied_again_after_the_record_filled_counts_once_per_call():
    crowd = [{"tool_name": f"tool{i}"} for i in range(DENIED_TOOL_MAX_NAMES)]
    counts = _claude(_transcript([*crowd, *crowd])).permission_denials

    assert counts is not None and sum(counts.values()) == 2 * DENIED_TOOL_MAX_NAMES
    assert counts["tool0"] == 2  # kept its own entry both times


def test_stream_and_array_transcripts_read_the_same():
    events = [
        {"type": "system", "subtype": "init", "permissionMode": "default"},
        {"type": "assistant", "message": {"content": []}},
        {"type": "result", "subtype": "success", "is_error": False, "result": "done",
         "permission_denials": [{"tool_name": "Bash"}, {"tool_name": "Bash"}]},
    ]
    jsonl = "\n".join(json.dumps(event) for event in events)

    assert _claude(jsonl).permission_denials == {"Bash": 2}
    assert _claude(json.dumps(events)).permission_denials == {"Bash": 2}


def test_the_last_result_event_is_the_one_read():
    events = [
        {"type": "result", "is_error": False, "result": "first",
         "permission_denials": [{"tool_name": "Write"}]},
        {"type": "result", "is_error": False, "result": "second",
         "permission_denials": [{"tool_name": "Bash"}]},
    ]
    assert _claude(json.dumps(events)).permission_denials == {"Bash": 1}


def test_a_later_result_without_denials_clears_an_earlier_one():
    events = [
        {"type": "result", "is_error": False, "result": "first",
         "permission_denials": [{"tool_name": "Write"}]},
        {"type": "result", "is_error": False, "result": "second", "permission_denials": []},
    ]
    assert _claude(json.dumps(events)).permission_denials is None


def test_a_count_stops_at_the_bound_a_reader_accepts(monkeypatch):
    monkeypatch.setattr(A, "DENIED_TOOL_MAX_COUNT", 3)
    counts = _claude(_transcript([{"tool_name": "Bash"}] * 5)).permission_denials
    assert counts == {"Bash": 3}


def test_notebook_edit_is_an_edit_tool_even_after_the_record_filled(capsys):
    crowd = [{"tool_name": f"tool{i}"} for i in range(DENIED_TOOL_MAX_NAMES)]
    result = _claude(_transcript([*crowd, {"tool_name": "NotebookEdit"}]))
    result.patch = ""

    assert result.permission_denials["NotebookEdit"] == 1
    assert A.edits_denied(result.permission_denials) is True
    M.render_task_result(result)
    assert _lines(capsys)[-1] == NO_PATCH


def test_a_failed_call_keeps_its_denials():
    result = _claude(TURN_LIMIT, returncode=1)

    assert result.status is TaskStatus.FAILED
    assert result.permission_denials == {"Write": 1, "Bash": 1}


def test_a_parser_that_raises_does_not_break_the_result(monkeypatch):
    def boom(self, stdout):
        raise RuntimeError("parser bug")

    monkeypatch.setattr(ClaudeAgent, "_permission_denials_from_output", boom)
    result = _claude(FIXTURE.read_text())

    assert result.status is TaskStatus.COMPLETED
    assert result.permission_denials is None


def test_agents_with_no_measured_denial_shape_report_none():
    # Even a transcript that happens to carry the key: no hook, no guess.
    payload = _transcript([{"tool_name": "Write"}])
    for agent in (CodexAgent(), KimiCodeAgent()):
        assert agent._build_result(uuid4(), 0, payload, "", 1.0).permission_denials is None


@pytest.mark.parametrize("value", [
    None, "Write", ["Write"], {}, {"Write": True}, {"Write": 0}, {"Write": -1},
    {"Write": 1.5}, {"Write": "1"}, {"has a space": 1}, {"\x1b[2J": 1}, {1: 1},
    {"Write": DENIED_TOOL_MAX_COUNT + 1},
    {f"tool{i}": 1 for i in range(DENIED_TOOL_MAX_NAMES + 1)},
])
def test_only_a_plain_bounded_record_is_a_valid_one(value):
    assert valid_denial_counts(value) is None


# ── what `run` prints ─────────────────────────────────────────────────────


def _data(**overrides) -> dict:
    values = dict(
        task_id=uuid4(), agent_id="claude", status=TaskStatus.COMPLETED,
        output="agent text", exit_code=0, duration_seconds=1.5, patch="",
    )
    values.update(overrides)
    return M._result_to_json(TaskResult(**values))


def _lines(capsys) -> list[str]:
    return capsys.readouterr().out.splitlines()


def test_an_edit_denial_with_no_patch_says_what_was_denied_and_what_helps(capsys):
    code = M.render_result(_data(permission_denials={"Write": 1, "Bash": 2}))
    lines = _lines(capsys)

    assert code == 0
    # After the agent's own text, so a long answer cannot scroll it away.
    assert lines[-3:] == [
        "agent text",
        "[syncmill] claude reported 3 denied tool calls: Bash 2, Write 1.",
        NO_PATCH,
    ]


def test_one_denial_is_a_call_not_calls(capsys):
    M.render_result(_data(permission_denials={"Edit": 1}))
    assert "[syncmill] claude reported 1 denied tool call: Edit 1." in _lines(capsys)


def test_a_run_that_did_change_files_gets_the_first_line_only(capsys):
    M.render_result(_data(
        permission_denials={"Write": 1}, patch="diff --git a/x b/x\n", files_changed=["x"],
    ))
    lines = _lines(capsys)

    assert lines[-1] == "[syncmill] claude reported 1 denied tool call: Write 1."
    assert NO_PATCH not in lines


def test_a_denied_command_alone_is_not_blamed_on_the_edit_mode(capsys):
    # No denied edit, so nothing says the edit mode is what was missing
    # (measured: acceptEdits still denied a `python3` command).
    M.render_result(_data(permission_denials={"Bash": 1, "mcp__server__tool": 1}))
    lines = _lines(capsys)

    assert lines[-1] == (
        "[syncmill] claude reported 2 denied tool calls: Bash 1, mcp__server__tool 1."
    )
    assert NO_PATCH not in lines


def test_the_setting_is_named_only_for_claude(capsys):
    M.render_result(_data(agent_id="codex", permission_denials={"Write": 1}))
    lines = _lines(capsys)

    assert lines[-1] == "[syncmill] codex reported 1 denied tool call: Write 1."
    assert NO_PATCH not in lines


def test_a_failed_result_names_its_denials_after_the_error(capsys):
    code = M.render_result(_data(
        status=TaskStatus.FAILED, exit_code=1, error="boom", patch=None,
        permission_denials={"Write": 1},
    ))
    lines = _lines(capsys)

    assert code == 1
    assert lines == [
        "[syncmill] Failed", "boom",
        "[syncmill] claude reported 1 denied tool call: Write 1.",
    ]


def test_a_result_with_no_denied_call_serialises_and_prints_as_it_always_did(capsys):
    data = _data(files_changed=["x"], patch="diff --git a/x b/x\n")

    assert sorted(data) == [
        "agent_id", "duration_seconds", "error", "exit_code", "failure_kind",
        "files_changed", "gate_passed", "gate_summary", "output", "patch",
        "picked_first_completed", "status",
    ]
    assert M.render_result(data) == 0
    assert _lines(capsys) == [
        "[claude] Completed in 1.5s",
        "[syncmill] Unverified: no quality gate ran on this result. To check results, "
        "add commands under [gate] in syncmill.toml.",
        "[syncmill] Files changed: x",
        "",
        "agent text",
    ]


def test_a_patchless_result_with_no_denied_call_gets_no_new_line(capsys):
    M.render_result(_data())
    assert _lines(capsys)[-1] == "agent text"


@pytest.mark.parametrize("value", [
    "Write", ["Write"], {}, {"Write": True}, {"Write": 0}, {"Write": "1"},
    {"\x1b[2J": 1}, {"has a space": 1},
    {f"tool{i}": 1 for i in range(DENIED_TOOL_MAX_NAMES + 1)},
])
def test_a_result_json_holding_anything_else_prints_nothing(capsys, value):
    # result.json is read back unvalidated by the monitored OUTER.
    data = _data()
    data["permission_denials"] = value

    assert M.render_result(data) == 0
    out = capsys.readouterr().out
    assert "denied tool" not in out and "No patch" not in out and "\x1b" not in out


# ── a failure built from several attempts ─────────────────────────────────


def _fail_providers(monkeypatch, by_binary: dict[str, tuple[int, str, str]]) -> None:
    def fake_run(cmd, **kwargs):
        returncode, stdout, stderr = by_binary[cmd[0]]
        return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)

    monkeypatch.setattr(A, "_sync_run", fake_run)


def _strategy(strategy, agents) -> TaskResult:
    return strategy.execute(
        task=Task(prompt="do it"), agents=agents, memory=FakeMemory(),
        pool=FakeWorktreePool(), config=SyncmillConfig(),
    )


def test_a_route_failure_names_the_denials_beside_the_attempt(monkeypatch, capsys):
    _fail_providers(monkeypatch, {"claude": (1, TURN_LIMIT, "")})

    result = _strategy(RouteStrategy(), [ClaudeAgent()])

    assert result.status is TaskStatus.FAILED and result.agent_id == "none"
    assert result.error == (
        "All agents failed:\n"
        "  [claude] Stopped at the turn limit; to allow more, raise max_turns for claude (denied tool calls: Bash 1, Write 1)"
    )
    # The failure is a new result: the attempt's own field is not carried over,
    # so nothing is said twice.
    assert result.permission_denials is None
    assert M.render_task_result(result) == 1
    out = capsys.readouterr().out
    assert "(denied tool calls: Bash 1, Write 1)" in out
    assert "reported" not in out and SENTINEL not in out


def test_each_failed_attempt_keeps_its_own_reason(monkeypatch):
    _fail_providers(monkeypatch, {
        "claude": (1, TURN_LIMIT, ""),
        "codex": (2, "", "codex broke"),
    })

    result = _strategy(RouteStrategy(), [ClaudeAgent(), CodexAgent()])

    assert result.error == (
        "All agents failed:\n"
        "  [claude] Stopped at the turn limit; to allow more, raise max_turns for claude (denied tool calls: Bash 1, Write 1)\n"
        "  [codex] codex broke"
    )


def test_a_pipeline_stage_failure_names_the_denials(monkeypatch):
    _fail_providers(monkeypatch, {"claude": (1, TURN_LIMIT, "")})

    result = _strategy(PipelineStrategy(), [ClaudeAgent()])

    assert result.status is TaskStatus.FAILED and result.agent_id == "claude"
    assert result.error == (
        "Pipeline failed at stage 1/1 (claude): "
        "Stopped at the turn limit; to allow more, raise max_turns for claude (denied tool calls: Bash 1, Write 1)"
    )
    assert result.permission_denials is None


# ── the whole way, with a `claude` that behaves like the real one ─────────

_SUCCESS = {
    "type": "result", "subtype": "success", "is_error": False,
    "result": "wrote winner.txt", "permission_denials": [],
    "session_id": "99999999-0000-1111-2222-555555555555",
}


@pytest.fixture
def fake_claude(tmp_path, monkeypatch, git_repo):
    """A ``claude`` on PATH that answers as the real one was measured to:
    without ``--permission-mode acceptEdits`` it changes nothing and reports
    its denied tools; with it, it writes a file. Returns the argv log."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    argv_log = tmp_path / "claude-argv.jsonl"
    script = bin_dir / "claude"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "if args[:1] == ['auth']:\n"
        "    sys.exit(0)\n"
        f"pathlib.Path({str(argv_log)!r}).open('a').write(json.dumps(args) + '\\n')\n"
        "mode = args[args.index('--permission-mode') + 1] if '--permission-mode' in args else None\n"
        "if mode == 'acceptEdits':\n"
        "    pathlib.Path('winner.txt').write_text('fixed\\n')\n"
        f"    print(json.dumps({_SUCCESS!r}))\n"
        "else:\n"
        f"    print(pathlib.Path({str(FIXTURE)!r}).read_text())\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("SYNCMILL_AGENT_PRIORITY", '["claude"]')
    monkeypatch.setenv("SYNCMILL_WORKSPACE__ROOT", str(tmp_path / "workspaces"))
    monkeypatch.setenv("SYNCMILL_RUNS__ROOT", str(tmp_path / "runs"))
    # The real Supervisor runs; memory is not what these tests are about, so
    # it never reaches a real backend or an ambient MEMTOMEM_* setting.
    monkeypatch.setattr("syncmill.supervisor.SyncmillMemory", lambda _cfg: FakeMemory())
    # The project's own syncmill.toml, where `start` really saves: the file is
    # then part of the working tree a later run snapshots and applies to.
    monkeypatch.setitem(
        SyncmillConfig.model_config, "toml_file", str(git_repo / "syncmill.toml")
    )
    monkeypatch.chdir(git_repo)
    return argv_log


def _argvs(argv_log: Path) -> list[list[str]]:
    return [json.loads(line) for line in argv_log.read_text().splitlines()]


def _run_id(output: str) -> str:
    return next(
        line.split(": ", 1)[1]
        for line in output.splitlines()
        if line.startswith("[syncmill] run:")
    )


def test_run_says_why_a_completed_claude_changed_nothing(fake_claude, git_repo):
    result = CliRunner().invoke(cli, ["run", "-a", "claude", "make it"])

    assert result.exit_code == 0, result.output  # the CLI said success
    lines = result.output.splitlines()
    denied = lines.index("[syncmill] claude reported 3 denied tool calls: Bash 1, Edit 1, Write 1.")
    assert lines[denied + 1] == NO_PATCH
    assert lines[denied + 2].startswith("[syncmill] run:")
    assert not any(line.startswith("[syncmill] apply:") for line in lines)
    assert "--permission-mode" not in _argvs(fake_claude)[0]
    assert SENTINEL not in result.output


def test_the_setting_from_the_environment_reaches_claude_and_yields_a_patch(
    fake_claude, git_repo, monkeypatch
):
    monkeypatch.setenv("SYNCMILL_CLAUDE__PERMISSION_MODE", "acceptEdits")

    result = CliRunner().invoke(cli, ["run", "-a", "claude", "make it"])

    assert result.exit_code == 0, result.output
    argv = _argvs(fake_claude)[0]
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
    assert "[syncmill] Files changed: winner.txt" in result.output
    assert "denied tool" not in result.output and NO_PATCH not in result.output
    assert not (git_repo / "winner.txt").exists()  # only `apply` touches the source


def test_start_runs_nothing_when_the_permission_mode_changed_after_the_screen(
    fake_claude, git_repo, monkeypatch
):
    # Another process saves the mode while `start` waits at "Run it?". The
    # screen did not show it, so `run`, which loads its own config, must not start.
    monkeypatch.setattr(cli_module, "_start_is_interactive", lambda: True)
    real_confirm = cli_module.click.confirm

    def confirm(text, *args, **kwargs):
        if text == "Run it?":
            toml_path().write_text('[claude]\npermission_mode = "acceptEdits"\n')
            return True
        return real_confirm(text, *args, **kwargs)

    monkeypatch.setattr(cli_module.click, "confirm", confirm)
    result = CliRunner().invoke(
        cli, ["start", "--task", "make it", "-a", "claude"], input="2\n",
    )

    assert result.exit_code == 1, result.output
    assert "Permissions" not in result.output
    assert cli_module._PERMISSION_CHANGED in " ".join(result.output.split())
    assert not fake_claude.exists()  # claude was never launched


def test_start_runs_one_route_call_in_this_process_under_a_concurrent_default(
    fake_claude, git_repo, monkeypatch
):
    # A concurrent default strategy with the monitor configured would move the
    # run into tmux: a process that reloads the configuration and hands nothing
    # back, so no check and no offer. `start` runs the route plan it showed.
    monkeypatch.setenv("SYNCMILL_DEFAULT_STRATEGY", "compete")
    monkeypatch.setenv("SYNCMILL_MONITOR__ENABLED", "true")
    monkeypatch.setattr(cli_module, "_stdout_isatty", lambda: True)
    monkeypatch.setattr(cli_module, "tmux_available", lambda: True)

    def launched(*args, **kwargs):
        raise AssertionError("start handed its single-agent run to the monitor")

    monkeypatch.setattr(cli_module, "launch_monitored_run", launched)
    monkeypatch.setattr(cli_module, "_start_is_interactive", lambda: True)

    result = CliRunner().invoke(
        cli, ["start", "--task", "make it", "-a", "claude"], input="2\ny\nn\n",
    )

    assert result.exit_code == 0, result.output
    assert len(_argvs(fake_claude)) == 1
    assert "Claude Code denied claude's file edits" in result.output  # the offer was reached


def test_start_offers_the_setting_after_a_denied_run_and_the_next_start_uses_it(
    fake_claude, git_repo, monkeypatch
):
    monkeypatch.setattr(cli_module, "_start_is_interactive", lambda: True)
    first = CliRunner().invoke(
        cli, ["start", "--task", "make it", "-a", "claude"],
        input="2\ny\ny\n",  # no verification; run it; save the setting
    )

    assert first.exit_code == 0, first.output
    assert "Permissions" not in first.output  # nothing is configured yet
    assert "There is no change to apply." in first.output
    assert "Claude Code denied claude's file edits (Edit 1, Write 1)" in first.output
    assert f'Saved [claude] permission_mode = "acceptEdits" in {toml_path()}' in first.output
    assert (
        "Run the task again to use it: syncmill start --task 'make it' -a claude"
        in first.output
    )
    assert toml_path() == git_repo / "syncmill.toml"  # the project's own file
    assert 'permission_mode = "acceptEdits"' in toml_path().read_text()
    assert len(_argvs(fake_claude)) == 1  # nothing was run again

    monkeypatch.setattr(cli_module, "_start_is_interactive", lambda: False)
    second = CliRunner().invoke(cli, ["start", "--task", "make it", "-a", "claude", "--yes"])

    assert second.exit_code == 0, second.output
    assert (
        "  Permissions    claude runs with Claude Code's acceptEdits mode "
        "([claude] permission_mode)" in second.output
    )
    argvs = _argvs(fake_claude)
    assert len(argvs) == 2
    assert "--permission-mode" not in argvs[0]
    assert argvs[1][argvs[1].index("--permission-mode") + 1] == "acceptEdits"
    # The saved file is an uncommitted change the second run starts from.
    assert "includes 1 uncommitted change(s)" in second.output
    assert "[syncmill] Files changed: winner.txt" in second.output
    assert "Claude Code denied" not in second.output
    first_run, second_run = _run_id(first.output), _run_id(second.output)
    assert first_run != second_run
    assert f"[syncmill] apply: syncmill apply {second_run}" in second.output

    applied = CliRunner().invoke(cli, ["apply", second_run])
    assert applied.exit_code == 0, applied.output
    assert (git_repo / "winner.txt").read_text() == "fixed\n"
