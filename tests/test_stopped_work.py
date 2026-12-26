"""The edits of an agent stopped at a limit are kept beside its failed run."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import threading
from pathlib import Path

import pytest
from click.testing import CliRunner
from conftest import FakeAgent, FakeGate, FakeMemory, FakeRegistry

import syncmill.artifacts as artifacts
import syncmill.supervisor as S
import syncmill.worktree as W
from syncmill.agents import CodexAgent
from syncmill.artifacts import ArtifactError, ArtifactStore, stopped_patch_name
from syncmill.cli import cli
from syncmill.config import SyncmillConfig
from syncmill.models import FailureKind, Task, TaskStatus
from syncmill.monitor import _result_to_json, render_result
from syncmill.strategies import CompeteStrategy, PipelineStrategy, RouteStrategy


class Writer(FakeAgent):
    """Writes a file into its worktree, then returns its scripted result."""

    def __init__(self, agent_id, *, writes=None, kind=None, ok=False):
        super().__init__(
            agent_id,
            status=TaskStatus.COMPLETED if ok else TaskStatus.FAILED,
            error=None if ok else "stopped",
            exit_code=0 if ok else 1,
            failure_kind=kind,
        )
        self.writes = {f"{agent_id}.txt": "half done\n"} if writes is None else writes

    def execute(self, prompt, workdir, timeout):
        for name, text in self.writes.items():
            (workdir / name).write_text(text)
        return super().execute(prompt, workdir, timeout)


TIMEOUT, TURNS = FailureKind.TIMEOUT, FailureKind.TURN_LIMIT


@pytest.fixture
def run(git_repo, tmp_path):
    """Run agents through the real Supervisor, snapshot, pool and store."""

    def go(agents, strategy=None, **kwargs):
        config = SyncmillConfig(
            repo_root=str(git_repo),
            workspace={"root": str(tmp_path / "workspaces")},
            runs={"root": str(tmp_path / "runs")},
        )
        sup = S.Supervisor.__new__(S.Supervisor)
        sup._config, sup._registry = config, FakeRegistry(agents)
        sup._memory = go.memory = FakeMemory()
        sup._breaker = sup._matcher = sup._board = None
        sup._strategy = strategy or RouteStrategy()
        sup.last_report_path = None
        result = sup.run(Task(prompt="go"), **kwargs)
        go.supervisor = sup
        go.workspaces = list((tmp_path / "workspaces").glob("*"))
        (runs,) = (tmp_path / "runs").glob("*/runs")
        go.dir = runs / result.run_id
        go.store = ArtifactStore(tmp_path / "runs", runs.parent.name)
        return result

    return go


def _command(result):
    return shlex.split(result.error.split("To see it: ")[1].splitlines()[0])


def _entries(run):
    return json.loads((run.dir / "manifest.json").read_text()).get("stopped_work")


@pytest.mark.parametrize("kind", [TIMEOUT, TURNS])
def test_route_keeps_a_stopped_attempts_diff(run, git_repo, kind):
    result = run([Writer("codex", kind=kind)])
    assert result.status is TaskStatus.FAILED
    assert result.patch is None and result.files_changed == []
    patch = run.store.stopped_patch(result.run_id, 1)
    assert b"+half done" in patch
    (entry,) = _entries(run)
    assert (entry["index"], entry["agent_id"], entry["files_changed_count"]) == (1, "codex", 1)
    assert "stopped" in result.error
    assert "codex's unfinished work was kept (1 file, not applied)" in result.error
    assert _command(result) == [
        "syncmill", "diff", result.run_id, "--stopped", "1"
    ]
    assert run.store.patch(result.run_id) == b""
    assert run.memory.shared == []
    assert run.workspaces == []  # kept as a diff, so the workspace still goes
    subprocess.run(["git", "apply", "--check"], cwd=git_repo, input=patch, check=True)


def test_a_real_process_killed_at_the_timeout_leaves_its_work(run, tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "codex"
    fake.write_text("#!/bin/sh\necho 'half done' > codex.txt\nexec sleep 60\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("SYNCMILL_CODEX__TIMEOUT_SECONDS", "2")
    result = run([CodexAgent(SyncmillConfig().codex)])
    assert result.failure_kind is TIMEOUT
    assert b"+half done" in run.store.stopped_patch(result.run_id, 1)


def test_the_saved_result_keeps_the_original_error(run):
    result = run([Writer("codex", kind=TIMEOUT)])
    saved = json.loads((run.dir / "result.json").read_text())
    assert saved["error"] == "All agents failed:\n  [codex] stopped"
    assert result.error.startswith(saved["error"] + "\ncodex's unfinished work was kept")
    assert "half done" not in json.dumps(saved)


def test_a_mixed_failure_keeps_only_the_stopped_attempts(run):
    # The aggregate failure_kind is None here; the attempts' own kinds decide.
    result = run([Writer("claude"), Writer("codex", kind=TIMEOUT)])
    assert result.failure_kind is None
    assert run.store.stopped_indexes(result.run_id) == [2]


def test_the_same_agent_twice_gets_two_numbers(run):
    result = run([
        Writer("codex", kind=TIMEOUT, writes={"a.txt": "one\n"}),
        Writer("codex", kind=TIMEOUT, writes={"b.txt": "two\n"}),
    ])
    assert b"+one" in run.store.stopped_patch(result.run_id, 1)
    assert b"+two" in run.store.stopped_patch(result.run_id, 2)


def test_compete_keeps_every_stopped_competitor(run):
    result = run([Writer("claude", kind=TIMEOUT), Writer("codex", kind=TURNS)], CompeteStrategy())
    assert run.store.stopped_indexes(result.run_id) == [1, 2]
    assert b"claude.txt" in run.store.stopped_patch(result.run_id, 1)
    assert b"codex.txt" in run.store.stopped_patch(result.run_id, 2)


def test_pipeline_keeps_the_cumulative_tree_at_the_stopped_stage(run):
    result = run([Writer("claude", ok=True), Writer("codex", kind=TIMEOUT)], PipelineStrategy())
    patch = run.store.stopped_patch(result.run_id, 2)
    assert b"claude.txt" in patch and b"codex.txt" in patch
    assert _entries(run)[0]["agent_id"] == "codex"


@pytest.mark.parametrize("strategy", [RouteStrategy, CompeteStrategy])
def test_nothing_is_kept_when_another_agent_wins(run, strategy):
    result = run([Writer("claude", kind=TIMEOUT), Writer("codex", ok=True)], strategy())
    assert result.status is TaskStatus.COMPLETED and result.error is None
    assert _entries(run) is None
    assert not list(run.dir.glob("stopped-*"))


@pytest.mark.parametrize("agent", [
    Writer("codex"),
    Writer("codex", kind=FailureKind.LAUNCH),
    Writer("codex", kind=TIMEOUT, writes={}),
])
def test_other_failures_and_clean_trees_keep_nothing(run, agent):
    result = run([agent])
    assert _entries(run) is None
    assert "unfinished" not in result.error
    assert run.workspaces == []


def test_a_continuation_keeps_only_work_beyond_its_parents_patch(run):
    parent = run([Writer("codex", ok=True)])
    seed = run.store.patch(parent.run_id)
    untouched = run([Writer("codex", kind=TIMEOUT, writes={})], seed_patch=seed)
    assert _entries(run) is None and "unfinished" not in untouched.error
    edited = run([Writer("codex", kind=TIMEOUT, writes={"more.txt": "x\n"})], seed_patch=seed)
    patch = run.store.stopped_patch(edited.run_id, 1)
    assert b"more.txt" in patch and b"codex.txt" in patch


def _capture_fails(monkeypatch):
    def fail(*args, **kwargs):
        raise S.PatchCaptureError("no capture")
    monkeypatch.setattr(S, "capture_changes", fail)


def _too_large(monkeypatch):
    monkeypatch.setattr(artifacts, "STOPPED_PATCH_MAX_BYTES", 10)


def _write_fails(monkeypatch):
    real = artifacts.ArtifactIO.write

    def write(self, path, data):
        if path.name.startswith("stopped-"):
            raise OSError("disk full")
        return real(self, path, data)
    monkeypatch.setattr(artifacts.ArtifactIO, "write", write)


def _no_time(monkeypatch):
    monkeypatch.setattr(S, "_STOPPED_CAPTURE_START_SECONDS", 0.0)


@pytest.mark.parametrize(
    "breakage", [_capture_fails, _too_large, _write_fails, _no_time]
)
def test_the_workspace_is_kept_when_the_diff_cannot_be(run, monkeypatch, breakage):
    breakage(monkeypatch)
    result = run([Writer("codex", kind=TIMEOUT)])
    assert result.status is TaskStatus.FAILED
    assert result.failure_kind is TIMEOUT
    assert result.error.startswith("All agents failed:")
    assert _entries(run) is None
    (workspace,) = run.workspaces
    assert f"recovery workspace: {workspace}" in result.error
    assert run.supervisor.recovery_workspace == workspace
    assert (workspace / ".syncmill-recovery").exists()
    assert [p.read_text() for p in workspace.glob("worktrees/*/codex.txt")] == ["half done\n"]
    assert json.loads((run.dir / "manifest.json").read_text())["state"] == "failed"


def test_a_workspace_without_its_marker_is_not_called_safe(run, monkeypatch, tmp_path):
    real = Path.write_text

    def full_disk(self, *args, **kwargs):
        if self.name == ".syncmill-recovery":
            raise OSError("No space left on device")
        return real(self, *args, **kwargs)

    _capture_fails(monkeypatch)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_text", full_disk)
        result = run([Writer("codex", kind=TIMEOUT)])
    (workspace,) = run.workspaces
    assert result.error.endswith(
        f"recovery workspace: {workspace}. Copy what you need now: a later run may delete it."
    )
    # It is true: once the owner is gone, the next run's sweep takes it.
    monkeypatch.setattr(W, "_process_is_alive", lambda pid: False)
    assert W.sweep_orphaned_workspaces(tmp_path / "workspaces") == 1


def _save_fails(monkeypatch):
    def fail(self, **kwargs):
        raise OSError("No space left on device")

    monkeypatch.setattr(ArtifactStore, "save", fail)


def _winner_capture_fails(monkeypatch):
    def fail(*args, **kwargs):
        raise W.PatchCaptureError("no capture")

    monkeypatch.setattr("syncmill.strategies.base.capture_changes", fail)


@pytest.mark.parametrize("breakage", [_save_fails, _winner_capture_fails])
@pytest.mark.parametrize("marked", [True, False])
def test_a_lost_result_says_whether_its_workspace_is_safe(
    run, monkeypatch, tmp_path, breakage, marked
):
    real = Path.write_text

    def full_disk(self, *args, **kwargs):
        if self.name == ".syncmill-recovery" and not marked:
            raise OSError("No space left on device")
        return real(self, *args, **kwargs)

    breakage(monkeypatch)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_text", full_disk)
        result = run([Writer("codex", ok=True)])
    (workspace,) = run.workspaces
    assert result.status is TaskStatus.FAILED
    expected = f"recovery workspace: {workspace}"
    if not marked:
        expected += f". {W.COPY_NOW}"
    assert result.error.endswith(expected)
    monkeypatch.setattr(W, "_process_is_alive", lambda pid: False)
    assert W.sweep_orphaned_workspaces(tmp_path / "workspaces") == (0 if marked else 1)


def test_a_run_pruned_meanwhile_is_not_recreated(run, monkeypatch):
    real = ArtifactStore.keep_stopped

    def keep(self, run_id, *args):
        assert self.prune(0) == [run_id]
        return real(self, run_id, *args)
    monkeypatch.setattr(ArtifactStore, "keep_stopped", keep)
    result = run([Writer("codex", kind=TIMEOUT)])
    assert "recovery workspace: " in result.error
    assert not run.dir.exists()
    assert len(run.workspaces) == 1


def test_a_busy_store_lock_is_not_waited_for(run):
    result = run([Writer("codex")])
    held, release = threading.Event(), threading.Event()
    other = ArtifactStore(run.store.root.parents[1], run.store.root.parent.name)

    def hold():
        with other.apply_lock():
            held.set()
            release.wait(30)
    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert held.wait(10)
        outcome = []

        def write():
            try:
                run.store.keep_stopped(result.run_id, 1, "codex", b"patch", 1)
            except Exception as exc:
                outcome.append(exc)
        writer = threading.Thread(target=write, daemon=True)
        writer.start()
        writer.join(10)
        assert not writer.is_alive(), "waited for the lock"
        assert isinstance(outcome[0], artifacts.ApplyLockBusy)
    finally:
        release.set()
        holder.join()
    assert _entries(run) is None


class Nested(Writer):
    """Leaves an edited Git repository inside its worktree."""

    def execute(self, prompt, workdir, timeout):
        inner = workdir / "inner"
        inner.mkdir()
        identity = ["-c", "user.name=t", "-c", "user.email=t@t.test"]
        subprocess.run(["git", "init", "-q"], cwd=inner, check=True)
        subprocess.run(
            ["git", *identity, "commit", "-q", "--allow-empty", "-m", "x"], cwd=inner, check=True
        )
        (inner / "work.txt").write_text("only copy\n")
        return super().execute(prompt, workdir, timeout)


def test_a_nested_repository_keeps_the_workspace(run):
    # A patch records only the nested commit id, so its files would be lost.
    result = run([Nested("codex", kind=TIMEOUT)])
    assert "nested Git repository" in result.error
    assert _entries(run) is None
    (workspace,) = run.workspaces
    (kept,) = workspace.glob("worktrees/*/inner/work.txt")
    assert kept.read_text() == "only copy\n"


def test_one_unsaved_diff_does_not_stop_the_next(run, monkeypatch):
    real = ArtifactStore.keep_stopped

    def keep(self, run_id, index, *args):
        if index == 1:
            raise ArtifactError("refused")
        return real(self, run_id, index, *args)
    monkeypatch.setattr(ArtifactStore, "keep_stopped", keep)
    result = run([Writer("claude", kind=TIMEOUT), Writer("codex", kind=TIMEOUT)])
    assert run.store.stopped_indexes(result.run_id) == [2]
    assert len(run.workspaces) == 1


def test_apply_still_refuses_the_run(run, git_repo):
    result = run([Writer("codex", kind=TIMEOUT)])
    with pytest.raises(ArtifactError, match="not pending"):
        run.store.apply(result.run_id, git_repo, None)
    assert not (git_repo / "codex.txt").exists()


def test_pruning_the_run_removes_its_unfinished_work(run):
    result = run([Writer("codex", kind=TIMEOUT)])
    assert run.store.prune(0) == [result.run_id]
    assert not run.dir.exists()


def _edit_entry(run, **changes):
    path = run.dir / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["stopped_work"][0].update(changes)
    path.write_text(json.dumps(manifest))


@pytest.mark.parametrize("changes", [
    {"index": 0}, {"index": True}, {"index": "1"}, {"patch_bytes": 0},
    {"patch_bytes": -1}, {"patch_bytes": 2**40}, {"patch_sha256": None},
    {"agent_id": None}, {"files_changed_count": -1}, {"files_changed_count": True},
])
def test_a_damaged_entry_is_refused_but_the_run_still_lists(run, changes):
    result = run([Writer("codex", kind=TIMEOUT)])
    _edit_entry(run, **changes)
    with pytest.raises(ArtifactError, match="damaged"):
        run.store.stopped_patch(result.run_id, 1)
    # Nor may a later diff join a list its own reader would then refuse.
    with pytest.raises(ArtifactError, match="damaged"):
        run.store.keep_stopped(result.run_id, 2, "claude", b"patch", 1)
    assert not (run.dir / stopped_patch_name(2)).exists()
    listing = run.store.list_detailed()
    assert [a.run_id for a in listing.artifacts] == [result.run_id]
    assert listing.skipped == []


@pytest.mark.parametrize("value", [{}, "x", [1]])
def test_a_damaged_list_is_refused(run, value):
    result = run([Writer("codex", kind=TIMEOUT)])
    path = run.dir / "manifest.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "stopped_work": value}))
    with pytest.raises(ArtifactError, match="damaged"):
        run.store.stopped_indexes(result.run_id)


@pytest.mark.parametrize("data", [b"", b"short", None])
def test_changed_bytes_are_refused(run, data):
    result = run([Writer("codex", kind=TIMEOUT)])
    path = run.dir / stopped_patch_name(1)
    original = path.read_bytes()
    path.write_bytes(original.replace(b"half", b"HALF") if data is None else data)
    with pytest.raises(ArtifactError, match="was changed"):
        run.store.stopped_patch(result.run_id, 1)
    path.write_bytes(original + b"more")
    with pytest.raises(ArtifactError, match="was changed"):
        run.store.stopped_patch(result.run_id, 1)


@pytest.mark.parametrize("link", [os.symlink, os.link])
def test_a_linked_file_is_refused(run, tmp_path, link):
    result = run([Writer("codex", kind=TIMEOUT)])
    path = run.dir / stopped_patch_name(1)
    outside = tmp_path / "outside"
    outside.write_bytes(path.read_bytes())
    path.unlink()
    link(outside, path)
    with pytest.raises(ArtifactError):
        run.store.stopped_patch(result.run_id, 1)


def test_the_same_attempt_is_not_overwritten(run):
    result = run([Writer("codex", kind=TIMEOUT)])
    before = run.store.stopped_patch(result.run_id, 1)
    with pytest.raises(ArtifactError, match="already kept"):
        run.store.keep_stopped(result.run_id, 1, "codex", b"other", 1)
    assert run.store.stopped_patch(result.run_id, 1) == before


def test_only_a_failed_run_takes_unfinished_work(run):
    result = run([Writer("codex", ok=True)])
    with pytest.raises(ArtifactError, match="not failed"):
        run.store.keep_stopped(result.run_id, 1, "codex", b"patch", 1)
    assert not list(run.dir.glob("stopped-*"))


@pytest.mark.parametrize("index, patch, count", [(0, b"p", 1), (1, b"", 1), (1, b"p", -1)])
def test_an_entry_the_reader_would_refuse_is_not_written(run, index, patch, count):
    result = run([Writer("codex")])
    with pytest.raises(ArtifactError, match="damaged"):
        run.store.keep_stopped(result.run_id, index, "codex", patch, count)
    assert _entries(run) is None
    assert not list(run.dir.glob("stopped-*"))


@pytest.mark.parametrize("setting", [
    ("diff.external", "echo"), ("color.diff", "always"), ("diff.noprefix", "true"),
    ("diff.upper.textconv", "tr a-z A-Z <"),
])
def test_git_settings_do_not_spoil_the_kept_diff(
    run, git_repo, tmp_path, monkeypatch, setting
):
    (git_repo / ".gitattributes").write_text("*.txt diff=upper\n")
    home = tmp_path / "git-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    subprocess.run(["git", "config", "--file", home / ".gitconfig", *setting], check=True)
    result = run([Writer("codex", kind=TIMEOUT)])
    patch = run.store.stopped_patch(result.run_id, 1)
    subprocess.run(["git", "apply", "--whitespace=nowarn"], cwd=git_repo, input=patch, check=True)
    assert (git_repo / "codex.txt").read_bytes() == b"half done\n"


def test_diff_prints_the_stored_bytes_and_points_to_them(run, monkeypatch):
    result = run([Writer("codex", kind=TIMEOUT)])
    monkeypatch.setattr("syncmill.cli._project_artifacts", lambda repo: (None, None, run.store))
    plain = CliRunner().invoke(cli, ["diff", result.run_id])
    assert plain.exit_code == 0 and plain.stdout == ""
    assert f"syncmill diff {result.run_id} --stopped 1" in plain.stderr
    shown = CliRunner().invoke(cli, ["diff", result.run_id, "--stopped", "1"])
    assert shown.exit_code == 0 and shown.stderr == ""
    assert shown.stdout_bytes == (run.dir / stopped_patch_name(1)).read_bytes()
    missing = CliRunner().invoke(cli, ["diff", result.run_id, "--stopped", "2"])
    assert missing.exit_code == 1 and "(kept: 1)" in missing.stderr
    assert CliRunner().invoke(cli, ["diff", result.run_id, "--stopped", "0"]).exit_code == 2


def test_a_damaged_record_does_not_fail_a_plain_diff(run, monkeypatch):
    result = run([Writer("codex", kind=TIMEOUT)])
    _edit_entry(run, patch_bytes=0)
    monkeypatch.setattr("syncmill.cli._project_artifacts", lambda repo: (None, None, run.store))
    plain = CliRunner().invoke(cli, ["diff", result.run_id])
    assert plain.exit_code == 0 and plain.stdout == ""
    assert "Could not look for unfinished work" in plain.stderr
    asked = CliRunner().invoke(cli, ["diff", result.run_id, "--stopped", "1"])
    assert asked.exit_code == 1 and "damaged" in asked.stderr


def test_the_printed_command_works_from_another_directory(
    run, git_repo, tmp_path, monkeypatch
):
    monkeypatch.setenv("SYNCMILL_RUNS__ROOT", str(tmp_path / "runs"))
    monkeypatch.setattr(S.Supervisor, "project_repo", git_repo)  # as `run --repo` sets
    result = run([Writer("codex", kind=TIMEOUT)])
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    shown = CliRunner().invoke(cli, _command(result)[1:])
    assert shown.exit_code == 0 and "+half done" in shown.stdout
    hint = CliRunner().invoke(cli, ["diff", result.run_id, "--repo", str(git_repo)])
    follow = shlex.split(hint.stderr.split("was kept: ")[1])
    assert CliRunner().invoke(cli, follow[1:]).stdout == shown.stdout


@pytest.mark.parametrize("selected", [True, False])
def test_run_prints_a_command_for_the_project_it_used(
    git_repo, tmp_path, monkeypatch, selected
):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "codex").write_text("#!/bin/sh\necho 'half done' > codex.txt\nexec sleep 60\n")
    (bin_dir / "codex").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("SYNCMILL_RUNS__ROOT", str(tmp_path / "runs"))
    monkeypatch.setenv("SYNCMILL_WORKSPACE__ROOT", str(tmp_path / "workspaces"))
    monkeypatch.chdir(tmp_path if selected else git_repo)
    args = ["run", "go", "-a", "codex", "-t", "2"]
    result = CliRunner().invoke(cli, [*args, "--repo", "repo"] if selected else args)
    command = shlex.split(result.output.split("To see it: ")[1].splitlines()[0])
    assert command[5:] == (["--repo", str(git_repo.resolve())] if selected else [])
    assert "+half done" in CliRunner().invoke(cli, command[1:]).stdout


def test_continue_refuses_the_run(run, git_repo, tmp_path, monkeypatch):
    monkeypatch.setenv("SYNCMILL_RUNS__ROOT", str(tmp_path / "runs"))
    result = run([Writer("codex", kind=TIMEOUT)])
    path = run.dir / "manifest.json"
    manifest = json.loads(path.read_text())
    # Everything a continuation needs except the state.
    path.write_text(json.dumps({
        **manifest, "agent_id": "codex", "provider_session_id": "session-1"
    }))
    refused = CliRunner().invoke(
        cli, ["continue", result.run_id, "more", "--repo", str(git_repo)]
    )
    assert refused.exit_code == 1
    assert "cannot continue a run in state 'failed'" in refused.output


def test_bytes_that_are_not_text_survive(run, git_repo):
    class Binary(Writer):
        def execute(self, prompt, workdir, timeout):
            (workdir / "latin.txt").write_bytes(b"caf\xe9\n")
            (workdir / "blob.bin").write_bytes(b"\x00\xff\xfe")
            return super().execute(prompt, workdir, timeout)

    result = run([Binary("codex", kind=TIMEOUT, writes={})])
    patch = run.store.stopped_patch(result.run_id, 1)
    subprocess.run(["git", "apply"], cwd=git_repo, input=patch, check=True)
    assert (git_repo / "latin.txt").read_bytes() == b"caf\xe9\n"
    assert (git_repo / "blob.bin").read_bytes() == b"\x00\xff\xfe"


def test_the_notice_reaches_the_shared_renderer(run, capsys):
    # The monitored outer process renders this same JSON.
    result = run([Writer("codex", kind=TIMEOUT)])
    render_result(_result_to_json(result))
    assert f"syncmill diff {result.run_id} --stopped 1" in capsys.readouterr().out


def test_a_gate_rejection_after_a_stop_keeps_the_stopped_attempt(run, monkeypatch):
    monkeypatch.setattr(S, "build_gate", lambda *a, **k: FakeGate(passes=False))
    result = run([Writer("claude", kind=TIMEOUT), Writer("codex", ok=True)])
    assert result.status is TaskStatus.FAILED
    assert run.store.stopped_indexes(result.run_id) == [1]
