"""What `run` and `continue` say while the agents work and after a Ctrl-C (#171).

The strategies are real with fake agents; the CLI cases replace the Supervisor's
`run`, or an agent, so no provider is ever called.
"""

from __future__ import annotations

import shlex
import tracemalloc
from pathlib import Path

import pytest
from click.testing import CliRunner
from conftest import (
    FakeAgent,
    FakeBreaker,
    FakeGate,
    FakeMemory,
    FakeRegistry,
    FakeWorktreePool,
)

import syncmill.worktree as worktree_module
from syncmill.cli import cli
from syncmill.config import SyncmillConfig
from syncmill.models import Task, TaskStatus
from syncmill.strategies import base
from syncmill.strategies.base import progress_to
from syncmill.strategies.pipeline import PipelineStrategy
from syncmill.strategies.route import RouteStrategy
from syncmill.supervisor import Supervisor

FAILED = TaskStatus.FAILED


@pytest.fixture(autouse=True)
def no_capture(monkeypatch, request):
    """The strategy cases run on fake worktrees; the commands use real Git."""
    if "repo" not in request.fixturenames:
        monkeypatch.setattr(
            base, "capture_changes",
            lambda *args, **kwargs: worktree_module.CapturedChanges([], ""),
        )


def _execute(strategy, agents, *, gate=None, breaker=None, timeout=2700):
    config = SyncmillConfig()
    for agent in agents:
        config.agent_config(agent.agent_id).timeout_seconds = timeout
    return strategy.execute(
        Task(prompt="p"), agents, FakeMemory(), FakeWorktreePool(), config,
        gate=gate, breaker=breaker,
    )


class _Logged(FakeAgent):
    """Writes its own call into the same list as the progress lines."""

    def __init__(self, agent_id, log, **kwargs):
        super().__init__(agent_id, **kwargs)
        self._log = log

    def execute(self, *args, **kwargs):
        self._log.append(f"<{self.agent_id} runs>")
        return super().execute(*args, **kwargs)


# ── the strategies ───────────────────────────────────────────────────────


def test_route_names_each_agent_its_limit_and_why_the_next_one_runs():
    log: list[str] = []
    agents = [
        _Logged("claude", log, status=FAILED, error="usage limit reached", exit_code=1),
        _Logged("codex", log),
        _Logged("kimi-code", log),
    ]

    with progress_to(log.append):
        result = _execute(RouteStrategy(), agents, timeout=90)

    assert result.agent_id == "codex"
    assert log == [
        "claude started (limit 90 s)",
        "<claude runs>",
        "claude failed: usage limit reached; trying codex",
        "codex started (limit 90 s)",
        "<codex runs>",
    ]


def test_the_last_failure_is_left_to_the_final_result():
    log: list[str] = []
    agents = [FakeAgent("claude", status=FAILED, error="no", exit_code=1)]

    with progress_to(log.append):
        result = _execute(RouteStrategy(), agents)

    assert log == ["claude started (limit 45 min)"]
    assert "no" in result.error


def test_a_gate_rejection_is_a_reason_too():
    log: list[str] = []

    with progress_to(log.append):
        _execute(
            RouteStrategy(), [FakeAgent("claude"), FakeAgent("codex")],
            gate=FakeGate(passes=False),
        )

    assert log[1].startswith("claude failed: quality gate failed: ")
    assert log[1].endswith("; trying codex")


@pytest.mark.parametrize(
    "error, shown",
    [
        (None, "exit code 7"),
        ("", "exit code 7"),
        (" \n\t\n", "exit code 7"),
        ("\n  first line  \nsecond", "first line"),
        ("x" * 200, "x" * 200),
        ("x" * 201, "x" * 200 + "…"),
        ("carriage\rreturn", "carriage"),
    ],
)
def test_the_reason_is_one_bounded_line(error, shown):
    log: list[str] = []
    agents = [
        FakeAgent("claude", status=FAILED, error=error, exit_code=7), FakeAgent("codex"),
    ]

    with progress_to(log.append):
        result = _execute(RouteStrategy(), agents)

    assert result.agent_id == "codex"
    assert log[1] == f"claude failed: {shown}; trying codex"


def test_pipeline_numbers_its_stages():
    log: list[str] = []

    with progress_to(log.append):
        _execute(PipelineStrategy(), [_Logged("claude", log), _Logged("codex", log)])

    assert log == [
        "stage 1 of 2: claude started (limit 45 min)",
        "<claude runs>",
        "stage 2 of 2: codex started (limit 45 min)",
        "<codex runs>",
    ]


@pytest.mark.parametrize("strategy", [RouteStrategy(), PipelineStrategy()])
def test_an_agent_with_an_open_circuit_is_named(strategy):
    log: list[str] = []

    with progress_to(log.append):
        _execute(
            strategy, [FakeAgent("claude"), FakeAgent("codex")],
            breaker=FakeBreaker(open_agents={"claude"}),
        )

    assert log[0] == "claude skipped: its circuit breaker is open"
    assert len(log) == 2 and "codex started" in log[1]


@pytest.mark.parametrize("strategy", [RouteStrategy(), PipelineStrategy()])
def test_every_agent_skipped_is_said_too(strategy):
    log: list[str] = []

    with progress_to(log.append):
        result = _execute(
            strategy, [FakeAgent("claude")], breaker=FakeBreaker(open_agents={"claude"}),
        )

    assert result.status is FAILED
    assert log == ["claude skipped: its circuit breaker is open"]


def test_a_huge_error_is_not_split_into_lines():
    error = "\n" * 1000 + "boom\n" * 1_000_000
    failed = Task(prompt="p")
    result = base.TaskResult(
        task_id=failed.id, agent_id="claude", status=FAILED, output="", exit_code=1,
        duration_seconds=0.0, error=error,
    )
    log: list[str] = []

    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        with progress_to(log.append):
            base._progress_fallback(result, "claude", "codex")
        peak = tracemalloc.get_traced_memory()[1] - before
    finally:
        if not tracing:
            tracemalloc.stop()

    assert log == ["claude failed: boom; trying codex"]
    assert peak < 1_000_000  # splitting this error takes tens of megabytes


def test_a_broken_listener_does_not_fail_the_run():
    def broken(message):
        raise OSError("closed")

    with progress_to(broken):
        assert _execute(RouteStrategy(), [FakeAgent("claude")]).agent_id == "claude"


def test_ctrl_c_in_the_listener_stops_the_run_and_the_listener_is_removed():
    agent = FakeAgent("claude")

    def interrupted(message):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        with progress_to(interrupted):
            _execute(RouteStrategy(), [agent])
    assert agent.calls == []
    # Nobody listens any more, so this one runs.
    assert _execute(RouteStrategy(), [agent]).status is TaskStatus.COMPLETED


# ── the commands ─────────────────────────────────────────────────────────


@pytest.fixture
def repo(monkeypatch, git_repo, tmp_path):
    """`run` in a real repository, with fake agents and in-memory stores."""
    monkeypatch.chdir(git_repo)
    monkeypatch.setenv("SYNCMILL_WORKSPACE__ROOT", str(tmp_path / "ws"))
    monkeypatch.setenv("SYNCMILL_RUNS__ROOT", str(tmp_path / "runs"))
    return git_repo


def _agents(monkeypatch, *agents):
    real = Supervisor.__init__

    def init(self, config, *args, **kwargs):
        real(self, config, *args, **kwargs)
        self._registry = FakeRegistry(list(agents))
        self._memory = FakeMemory()

    monkeypatch.setattr(Supervisor, "__init__", init)


def test_progress_goes_to_stderr_escaped_and_leaves_stdout_alone(monkeypatch, repo):
    _agents(
        monkeypatch,
        FakeAgent("claude", status=FAILED, error="bad\x1b[2Jthing", exit_code=1),
        FakeAgent("codex"),
    )

    result = CliRunner().invoke(cli, ["run", "p"])

    assert result.exit_code == 0, result.output
    lines = [x for x in result.stderr.splitlines() if "started" in x or "failed" in x]
    assert lines == [
        "[syncmill] claude started (limit 45 min)",
        "[syncmill] claude failed: bad\\x1b[2Jthing; trying codex",
        "[syncmill] codex started (limit 45 min)",
    ]
    assert "started" not in result.stdout and "claude failed" not in result.stdout


def _interrupted(monkeypatch, *args):
    _agents(monkeypatch, FakeAgent("claude", raises=KeyboardInterrupt()))
    result = CliRunner().invoke(cli, ["run", "p", *args])
    assert result.exit_code == 1
    assert result.stderr.rstrip().endswith("Aborted!")
    return result.stderr


def _command(stderr):
    (line,) = [x for x in stderr.splitlines() if x.startswith("Delete them")]
    argv = shlex.split(line.split(": ", 1)[1])
    assert argv[0] == "syncmill"
    return argv[1:]


def test_ctrl_c_names_the_work_and_a_command_that_deletes_it(monkeypatch, repo, tmp_path):
    stderr = _interrupted(monkeypatch)

    (workspace,) = (tmp_path / "ws").iterdir()
    assert "Interrupted. No agent changes were applied to your checkout." in stderr
    assert f"are under {workspace / 'worktrees'}" in stderr
    assert _command(stderr) == ["recover", "--discard", workspace.name]
    done = CliRunner().invoke(cli, _command(stderr))
    assert done.exit_code == 0, done.output
    assert not workspace.exists()


def test_the_command_repeats_repo(monkeypatch, repo, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    stderr = _interrupted(monkeypatch, "--repo", str(repo))

    (workspace,) = (tmp_path / "ws").iterdir()
    assert _command(stderr) == [
        "recover", "--discard", workspace.name, "--repo", str(repo),
    ]
    assert CliRunner().invoke(cli, _command(stderr)).exit_code == 0
    assert not workspace.exists()


def test_the_command_has_a_home_relative_repo_expanded(monkeypatch, repo, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.setenv("HOME", str(repo.parent))

    stderr = _interrupted(monkeypatch, "--repo", f"~/{repo.name}")

    assert _command(stderr)[-2:] == ["--repo", str(repo)]
    assert CliRunner().invoke(cli, _command(stderr)).exit_code == 0
    assert list((tmp_path / "ws").iterdir()) == []


def test_an_unreadable_workspace_does_not_replace_the_ctrl_c(monkeypatch, repo):
    real = Path.is_file

    def denied(self):
        if self.name == worktree_module._RECOVERY_MARKER:
            raise PermissionError(13, "Permission denied")
        return real(self)

    monkeypatch.setattr(Path, "is_file", denied)

    assert "Copy what you need now" in _interrupted(monkeypatch)


def test_a_command_that_looks_elsewhere_deletes_nothing(monkeypatch, repo, tmp_path):
    # `run` reads the current directory's file, `recover` the repository root's.
    monkeypatch.setitem(SyncmillConfig.model_config, "toml_file", "syncmill.toml")
    monkeypatch.delenv("SYNCMILL_WORKSPACE__ROOT")
    sub = repo / "sub"
    sub.mkdir()
    (repo / "syncmill.toml").write_text(f'[workspace]\nroot = "{tmp_path / "root-ws"}"\n')
    (sub / "syncmill.toml").write_text(f'[workspace]\nroot = "{tmp_path / "sub-ws"}"\n')
    monkeypatch.chdir(sub)

    stderr = _interrupted(monkeypatch)

    (workspace,) = (tmp_path / "sub-ws").iterdir()
    assert f"are under {workspace / 'worktrees'}" in stderr
    refused = CliRunner().invoke(cli, _command(stderr))
    assert refused.exit_code == 1
    assert "no retained workspace named" in refused.output
    assert workspace.is_dir()


def test_after_a_ctrl_c_no_configuration_is_read_and_no_git_runs(
    monkeypatch, repo, tmp_path
):
    """Either could keep a stopped run waiting (Git's timeout is ten minutes)."""
    workspace = tmp_path / "ws" / "run-1"
    workspace.mkdir(parents=True)
    (workspace / worktree_module._RECOVERY_MARKER).write_text("")

    def waits(*args, **kwargs):
        raise AssertionError("the Ctrl-C handler must not wait")

    def stopped(self, *args, **kwargs):
        self.recovery_workspace = workspace
        for name in ("load_project_config", "SyncmillConfig", "_run_git"):
            monkeypatch.setattr(f"syncmill.cli.{name}", waits)
        monkeypatch.setattr("subprocess.Popen", waits)
        raise KeyboardInterrupt

    monkeypatch.setattr(Supervisor, "run", stopped)
    result = CliRunner().invoke(cli, ["run", "p"])

    assert isinstance(result.exception, SystemExit), result.exception
    assert _command(result.stderr) == ["recover", "--discard", "run-1"]


def test_a_workspace_without_its_marker_is_not_called_safe(monkeypatch, repo, tmp_path):
    real = Path.write_text

    def full_disk(self, *args, **kwargs):
        if self.name == worktree_module._RECOVERY_MARKER:
            raise OSError("No space left on device")
        return real(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_text", full_disk)
        stderr = _interrupted(patch)

    assert "Copy what you need now: a later run may delete it." in stderr
    assert "--discard" not in stderr
    # It is true: once the owner is gone, the next run's sweep takes it.
    monkeypatch.setattr(worktree_module, "_process_is_alive", lambda pid: False)
    assert worktree_module.sweep_orphaned_workspaces(tmp_path / "ws") == 1


def test_ctrl_c_without_a_workspace_adds_nothing(monkeypatch, repo):
    def stopped(self, *args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(Supervisor, "run", stopped)
    result = CliRunner().invoke(cli, ["run", "p"])

    assert result.exit_code == 1
    assert "Interrupted" not in result.output


def test_continue_reports_progress_and_explains_a_ctrl_c(monkeypatch, repo, tmp_path):
    parent = FakeAgent("claude")
    real = parent.execute

    def with_session(*args, **kwargs):
        done = real(*args, **kwargs)
        done.provider_session_id = "session-1"
        return done

    parent.execute = with_session
    with monkeypatch.context() as patch:
        _agents(patch, parent)
        first = CliRunner().invoke(cli, ["run", "p"])
    assert first.exit_code == 0, first.output
    (run_id,) = [
        line.split("run: ")[1] for line in first.stdout.splitlines() if "] run: " in line
    ]
    _agents(monkeypatch, FakeAgent("claude", raises=KeyboardInterrupt()))

    result = CliRunner().invoke(cli, ["continue", run_id, "more"])

    assert result.exit_code == 1
    assert "[syncmill] claude started (limit 45 min)" in result.stderr
    (workspace,) = (tmp_path / "ws").iterdir()
    assert _command(result.stderr) == ["recover", "--discard", workspace.name]


@pytest.mark.parametrize("marked", [True, False])
def test_a_failed_save_says_whether_the_kept_workspace_is_safe(
    monkeypatch, repo, tmp_path, marked
):
    real = Path.write_text

    def full_disk(self, *args, **kwargs):
        if self.name == worktree_module._RECOVERY_MARKER and not marked:
            raise OSError(28, "No space left on device")
        return real(self, *args, **kwargs)

    def fail_save(self, **kwargs):
        raise OSError(28, "No space left on device")

    _agents(monkeypatch, FakeAgent("claude"))
    monkeypatch.setattr("syncmill.artifacts.ArtifactStore.save", fail_save)
    monkeypatch.setattr(Path, "write_text", full_disk)

    result = CliRunner().invoke(cli, ["run", "p"])

    assert result.exit_code == 1
    (workspace,) = (tmp_path / "ws").iterdir()
    lines = result.output.splitlines()
    at = lines.index(f"[syncmill] recovery workspace retained: {workspace}")
    after = lines[at + 1:at + 2]
    assert (after == [f"[syncmill] {worktree_module.COPY_NOW}"]) is not marked
