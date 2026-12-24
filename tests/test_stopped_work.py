"""The edits of an agent stopped at a limit are kept beside its failed run."""

from __future__ import annotations

import json
import os
import subprocess

import pytest
from click.testing import CliRunner
from conftest import FakeAgent, FakeGate, FakeMemory, FakeRegistry

import syncmill.artifacts as artifacts
import syncmill.supervisor as S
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
        (manifest,) = [
            path for path in (tmp_path / "runs").glob("*/runs/*/manifest.json")
            if path.parent.name == result.run_id
        ]
        go.dir = manifest.parent
        go.store = ArtifactStore(tmp_path / "runs", manifest.parents[2].name)
        return result

    return go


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
    assert f"syncmill diff {result.run_id} --stopped 1" in result.error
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
    run([Writer("codex", kind=TIMEOUT)])
    saved = json.loads((run.dir / "result.json").read_text())
    assert "unfinished" not in saved["error"]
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


def _lock_busy(monkeypatch):
    real = ArtifactStore.keep_stopped

    def keep(self, *args):
        def busy(*a, **k):
            assert k == {"blocking": False}
            raise artifacts.ApplyLockBusy("busy")
        monkeypatch.setattr(self, "apply_lock", busy)
        return real(self, *args)
    monkeypatch.setattr(ArtifactStore, "keep_stopped", keep)


def _pruned(monkeypatch):
    real = ArtifactStore.keep_stopped

    def keep(self, run_id, *args):
        for path in (self.root / run_id).iterdir():
            if path.name != "manifest.json":
                path.unlink()
        manifest = self.root / run_id / "manifest.json"
        saved = manifest.read_bytes()
        manifest.unlink()
        try:
            return real(self, run_id, *args)
        finally:
            assert not list((self.root / run_id).iterdir())
            manifest.write_bytes(saved)  # for the fixture's lookup
    monkeypatch.setattr(ArtifactStore, "keep_stopped", keep)


def _no_time(monkeypatch):
    monkeypatch.setattr(S, "_STOPPED_CAPTURE_START_SECONDS", 0.0)


@pytest.mark.parametrize(
    "breakage", [_capture_fails, _too_large, _write_fails, _lock_busy, _pruned, _no_time]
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
])
def test_a_damaged_entry_is_refused_but_the_run_still_lists(run, changes):
    result = run([Writer("codex", kind=TIMEOUT)])
    _edit_entry(run, **changes)
    with pytest.raises(ArtifactError, match="damaged"):
        run.store.stopped_patch(result.run_id, 1)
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
    with pytest.raises(ArtifactError, match="cannot add"):
        run.store.keep_stopped(result.run_id, 1, "codex", b"other", 1)
    assert run.store.stopped_patch(result.run_id, 1) == before


def test_only_a_failed_run_takes_unfinished_work(run):
    result = run([Writer("codex", ok=True)])
    with pytest.raises(ArtifactError, match="not failed"):
        run.store.keep_stopped(result.run_id, 1, "codex", b"patch", 1)
    assert not list(run.dir.glob("stopped-*"))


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
