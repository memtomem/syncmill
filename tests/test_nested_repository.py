"""A nested Git repository an agent creates is never lost silently (#336).

A patch records one as a commit id without the files, and ``git apply`` turns
that into an empty directory with exit code 0. Real Git throughout.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner
from conftest import FakeAgent, FakeRegistry
from test_fingerprint_versions import _session_store
from test_gate_keeps_candidate import _room_config
from test_run_progress import _agents, repo  # noqa: F401 - `repo` is a fixture
from test_stopped_work import Writer, run  # noqa: F401 - `run` is a fixture
from test_v2_workflow import _pending_artifact
from test_workflow import WorkflowAgent, _config

import syncmill.worktree as W
from syncmill.artifacts import ArtifactError
from syncmill.cli import cli
from syncmill.isolated_session import IsolatedSessionError
from syncmill.models import TaskStatus
from syncmill.rooms import RoomCoordinator, RoomError
from syncmill.strategies import CompeteStrategy, PipelineStrategy
from syncmill.workflow import WorkflowCoordinator, WorkflowError
from syncmill.worktree import NESTED_REPOSITORY, patch_adds_gitlink, repository_fingerprint


def _nest(workdir: Path) -> None:
    nested = workdir / "nested"
    nested.mkdir()
    (nested / "x").write_text("work\n")
    for args in (
        ["init", "-q"],
        ["add", "-A"],
        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "n"],
    ):
        subprocess.run(["git", *args], cwd=nested, check=True, capture_output=True)


class Nester(Writer):
    def execute(self, prompt, workdir, timeout):
        _nest(workdir)
        return super().execute(prompt, workdir, timeout)


GITLINK = (
    "diff --git a/nested b/nested\nnew file mode 160000\nindex 0000000..a05f810\n"
    "--- /dev/null\n+++ b/nested\n@@ -0,0 +1 @@\n"
    "+Subproject commit a05f810c529aac615296c48721646ad83f21b102\n"
)


@pytest.mark.parametrize(
    ("patch", "adds"),
    [
        (GITLINK, True),
        ("old mode 100644\nnew mode 160000\n", True),
        ("index a05f810..b05f810 160000\n", True),
        ("deleted file mode 160000\nindex a05f810..0000000\n", False),
        # The same text as a file's content is prefixed inside a hunk.
        ("@@ -0,0 +1 @@\n+new file mode 160000\n", False),
    ],
)
def test_which_patches_need_a_nested_repositorys_files(patch, adds):
    assert patch_adds_gitlink(patch.encode()) is adds


@pytest.mark.parametrize("strategy", [None, CompeteStrategy(), PipelineStrategy()])
def test_a_run_keeps_the_workspace(run, strategy):  # noqa: F811
    result = run([Nester("codex", ok=True)], strategy)
    (workspace,) = run.workspaces
    assert result.status is TaskStatus.FAILED
    assert result.error == f"{NESTED_REPOSITORY}; recovery workspace: {workspace}"
    assert (result.agent_id, result.duration_seconds) == ("codex", 0.01)
    (kept,) = workspace.glob("worktrees/*/nested/x")
    assert kept.read_text() == "work\n"
    assert run.memory.shared == []
    assert W.sweep_orphaned_workspaces(workspace.parent, older_than=-1) == 0


def test_a_workflow_keeps_the_workspace_of_its_final_node(git_repo, tmp_path):
    class Agent(WorkflowAgent):
        async def aexecute(self, prompt, workdir, timeout):
            if "This is the final node" in prompt:
                _nest(workdir)
            return await super().aexecute(prompt, workdir, timeout)

    goal = "Implement one integrated change"
    coordinator = WorkflowCoordinator(_config(git_repo, tmp_path), FakeRegistry([Agent(goal)]))
    planned = coordinator.plan(goal)
    with pytest.raises(WorkflowError, match="nested Git repository.*retained for recovery at"):
        coordinator.run(planned.workflow_id)
    (kept,) = (tmp_path / "workspaces").glob("*/worktrees/*/nested/x")
    assert kept.read_text() == "work\n"


def test_a_session_checkpoint_is_refused(monkeypatch, git_repo, tmp_path):
    store = _session_store(monkeypatch, git_repo, tmp_path)
    session = store.create("claude")
    worktree = Path(session["worktree_path"])
    _nest(worktree)
    with pytest.raises(IsolatedSessionError, match="nested Git repository") as exc:
        store.checkpoint(session["session_id"])
    assert str(worktree) in str(exc.value)
    assert store.load(session["session_id"])["checkpoints"] == []
    # Both ways out it names work: moved away, or without .git an ordinary directory.
    assert "Move it out of" in str(exc.value)
    (worktree / "nested").rename(tmp_path / "moved")
    assert store.checkpoint(session["session_id"])
    (tmp_path / "moved").rename(worktree / "nested")
    shutil.rmtree(worktree / "nested" / ".git")
    assert store.checkpoint(session["session_id"])


def test_apply_refuses_an_artifact_stored_before_the_check(git_repo, tmp_path):
    store, _ = _pending_artifact(tmp_path, git_repo, patch=GITLINK)
    with pytest.raises(ArtifactError, match="nested Git repository"):
        store.validate_applicable("run-1")  # before a detached worker starts
    with pytest.raises(ArtifactError, match="nested Git repository"):
        store.apply("run-1", git_repo, repository_fingerprint(git_repo))
    assert not (git_repo / "nested").exists()
    assert store.load("run-1").manifest["state"] == "pending"


def test_continue_refuses_an_artifact_stored_before_the_check(
    monkeypatch, repo, tmp_path  # noqa: F811
):
    parent = Nester("claude", ok=True)
    real = parent.execute

    def with_session(*args, **kwargs):
        done = real(*args, **kwargs)
        done.provider_session_id = "session-1"
        return done

    parent.execute = with_session
    with monkeypatch.context() as patch:
        patch.setattr("syncmill.supervisor.patch_adds_gitlink", lambda _: False)
        _agents(patch, parent)
        first = CliRunner().invoke(cli, ["run", "p"])
    assert first.exit_code == 0, first.output
    (run_id,) = [
        line.split("run: ")[1] for line in first.stdout.splitlines() if "] run: " in line
    ]
    child = FakeAgent("claude")
    _agents(monkeypatch, child)

    result = CliRunner().invoke(cli, ["continue", run_id, "more"])

    assert result.exit_code == 1
    assert f"cannot continue run {run_id}: {NESTED_REPOSITORY}" in result.output
    assert child.calls == []
    listed = CliRunner().invoke(cli, ["runs", "list"]).output
    assert [line.split()[1] for line in listed.splitlines() if run_id in line] == ["pending"]


def test_a_room_neither_branches_from_nor_applies_it(git_repo, tmp_path):
    class Agent(FakeAgent):
        async def aexecute(self, prompt, workdir, timeout):
            _nest(workdir)
            return self.execute(prompt, workdir, timeout)

    coordinator = RoomCoordinator(_room_config(tmp_path, []), git_repo, agents=[Agent("claude")])
    try:
        room = coordinator.create("go", ["claude"])
        coordinator.run_round(room["id"])
        (candidate,) = coordinator.store.list_candidates(room["id"])
        cid = candidate["id"]
        worktree = Path(coordinator.store.list_workspaces(room["id"])[0]["path"])

        with pytest.raises(RoomError, match="cannot branch from .*nested Git repository"):
            coordinator.run_round(room["id"], lineage="branch-from", base_candidate_id=cid)
        assert (worktree / "nested" / "x").read_text() == "work\n"

        coordinator.store.select_candidate(room["id"], cid)
        with pytest.raises(RoomError, match="cannot apply .*nested Git repository"):
            coordinator.apply(room["id"])
        assert coordinator.store.get_room(room["id"])["state"] == "selected"
        assert (worktree / "nested" / "x").read_text() == "work\n"
        assert not (git_repo / "nested").exists()
    finally:
        coordinator.close()
