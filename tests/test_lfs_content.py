"""Git LFS content an agent writes survives its workspace (#335).

A patch holds a pointer for such a file; the bytes go to the source repository's LFS
store at capture. Real Git and real git-lfs, with no LFS server.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner
from conftest import FakeAgent, FakeRegistry
from test_fingerprint_versions import _session_store
from test_gate_keeps_candidate import _room_config
from test_run_progress import _agents, repo  # noqa: F401 - `repo` is a fixture
from test_stopped_work import TIMEOUT, run  # noqa: F401 - `run` is a fixture
from test_workflow import WorkflowAgent, _config

import syncmill.worktree as W
from syncmill.cli import cli
from syncmill.isolated_session import IsolatedSessionError
from syncmill.models import TaskStatus
from syncmill.rooms import RoomCoordinator
from syncmill.strategies import CompeteStrategy, PipelineStrategy
from syncmill.workflow import WorkflowCoordinator, WorkflowError
from syncmill.worktree import (
    LfsRuleAddedError,
    PatchCaptureError,
    WorktreePool,
    capture_changes,
    capture_repository_snapshot,
    git_apply_argv,
    repository_fingerprint,
)

HAS_LFS = shutil.which("git-lfs") is not None
pytestmark = pytest.mark.skipif(
    not HAS_LFS and not os.environ.get("CI"), reason="git-lfs is not installed"
)

OLD, NEW, ADDED = b"\0old" * 300, b"\0new" * 300, b"\0add" * 300
RULE = "*.bin filter=lfs diff=lfs merge=lfs -text\n"


@pytest.fixture(autouse=True)
def only_the_isolated_git_config(monkeypatch):
    """These tests write global Git settings, and two names beat ``HOME``. A CI image
    may also set up git-lfs for the whole system."""
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)


def _git(cwd, *args, **kwargs) -> bytes:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, **kwargs
    ).stdout


def _lfs_filter(repo_root: Path) -> None:
    for key, value in (
        ("clean", "git-lfs clean -- %f"),
        ("smudge", "git-lfs smudge -- %f"),
        ("process", "git-lfs filter-process"),
        ("required", "true"),
    ):
        _git(repo_root, "config", "--global", f"filter.lfs.{key}", value)


def _lfs(repo_root: Path) -> Path:
    """Put one committed LFS file into ``repo_root``."""
    _lfs_filter(repo_root)
    (repo_root / ".gitattributes").write_text(RULE)
    (repo_root / "old.bin").write_bytes(OLD)
    _git(repo_root, "add", "-A")
    _git(repo_root, "commit", "-qm", "lfs")
    return repo_root


@pytest.fixture
def lfs_repo(git_repo):
    return _lfs(git_repo)


def _stored(repo_root: Path) -> set[bytes]:
    store = repo_root / ".git" / "lfs" / "objects"
    return {p.read_bytes() for p in store.rglob("*") if p.is_file()}


def _edit(workdir: Path) -> None:
    (workdir / "old.bin").write_bytes(NEW)
    (workdir / "sub dir").mkdir(exist_ok=True)
    (workdir / "sub dir" / "ädded.bin").write_bytes(ADDED)


def _add_rule(workdir: Path) -> None:
    (workdir / ".gitattributes").write_text(RULE + "*.dat filter=lfs -text\n")
    (workdir / "n.dat").write_bytes(ADDED)


def _edited(root: Path) -> bool:
    return (root / "old.bin").read_bytes() == NEW and (
        root / "sub dir" / "ädded.bin"
    ).read_bytes() == ADDED


class Editor(FakeAgent):
    edit = staticmethod(_edit)

    def execute(self, prompt, workdir, timeout):
        self.edit(workdir)
        return super().execute(prompt, workdir, timeout)

    async def aexecute(self, prompt, workdir, timeout):
        return self.execute(prompt, workdir, timeout)


class RuleAdder(Editor):
    edit = staticmethod(_add_rule)


@pytest.fixture
def captured(git_repo, tmp_path):
    """The capture of an edited worktree of the repository."""

    def go(edit=_edit, source=git_repo, keep=True):
        snapshot = capture_repository_snapshot(source, "run-1", tmp_path / "ws")
        worktree = WorktreePool(source, "task0001", snapshot=snapshot).acquire("codex")
        edit(worktree.path)
        changes = capture_changes(
            worktree.path, worktree.base_commit, git_dir=worktree.git_dir,
            lfs_root=worktree.source_root if keep else None,
        )
        return changes.patch.encode("utf-8", errors="surrogateescape")

    return go


@pytest.mark.parametrize("strategy", [None, CompeteStrategy(), PipelineStrategy()])
def test_a_run_can_be_applied_after_its_workspace_is_gone(run, lfs_repo, strategy):  # noqa: F811
    before = repository_fingerprint(lfs_repo)
    result = run([Editor("codex")], strategy)

    assert result.status is TaskStatus.COMPLETED, result.error
    assert run.workspaces == []
    # Only the LFS store gained anything: the source is as it was until apply.
    assert repository_fingerprint(lfs_repo) == before
    assert (lfs_repo / "old.bin").read_bytes() == OLD
    run.store.apply(result.run_id, lfs_repo, before)
    assert _edited(lfs_repo)
    patch = run.store.patch(result.run_id)
    _git(lfs_repo, *git_apply_argv("--reverse")[1:], input=patch)
    assert repository_fingerprint(lfs_repo) == before


def test_a_stopped_attempt_keeps_its_content(run, lfs_repo):  # noqa: F811
    stopped = Editor("codex", status=TaskStatus.FAILED, error="stopped", failure_kind=TIMEOUT)
    assert run([stopped]).status is TaskStatus.FAILED
    assert {NEW, ADDED} <= _stored(lfs_repo)


@pytest.mark.parametrize("strategy", [None, CompeteStrategy(), PipelineStrategy()])
def test_a_rule_added_in_the_same_change_keeps_the_workspace(run, lfs_repo, strategy):  # noqa: F811
    result = run([RuleAdder("codex")], strategy)

    assert result.status is TaskStatus.FAILED
    assert "'n.dat' came under Git LFS in this change" in result.error
    (workspace,) = run.workspaces
    assert str(workspace) in result.error
    (kept,) = workspace.glob("worktrees/*/n.dat")
    assert kept.read_bytes() == ADDED


def test_git_leaves_a_pointer_when_the_rule_is_in_the_patch(captured, lfs_repo, monkeypatch):
    """Why that change is refused: git apply exits 0, even with the object there."""
    with monkeypatch.context() as patch:
        patch.setattr(W, "_keep_lfs_objects", lambda *_: None)
        diff = captured(_add_rule)
    oid = hashlib.sha256(ADDED).hexdigest()
    target = lfs_repo / ".git/lfs/objects" / oid[:2] / oid[2:4] / oid
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(ADDED)
    _git(lfs_repo, *git_apply_argv()[1:], input=diff)
    assert (lfs_repo / "n.dat").read_bytes().startswith(b"version https://git-lfs")


def test_continue_starts_from_the_content(monkeypatch, repo):  # noqa: F811
    _lfs(repo)
    parent = Editor("claude")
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
    seen = []

    class Child(FakeAgent):
        def execute(self, prompt, workdir, timeout):
            seen.append(_edited(workdir))
            return super().execute(prompt, workdir, timeout)

    child = Child("claude")
    child.execute_resume = lambda prompt, workdir, timeout, *_: child.execute(
        prompt, workdir, timeout
    )
    _agents(monkeypatch, child)
    result = CliRunner().invoke(cli, ["continue", run_id, "more"])
    assert seen == [True], result.output


def test_a_workflow_checks_only_its_final_node(lfs_repo, tmp_path):
    class Agent(WorkflowAgent):
        async def aexecute(self, prompt, workdir, timeout):
            # Only the final node's patch is ever applied.
            _add_rule(workdir) if "This is the final node" in prompt else _edit(workdir)
            return await super().aexecute(prompt, workdir, timeout)

    goal = "Implement one integrated change"
    coordinator = WorkflowCoordinator(_config(lfs_repo, tmp_path), FakeRegistry([Agent(goal)]))
    planned = coordinator.plan(goal)
    with pytest.raises(WorkflowError, match="retained for recovery at .*came under Git LFS"):
        coordinator.run(planned.workflow_id)
    assert _stored(lfs_repo) == {OLD}


def test_a_session_checkpoint_keeps_the_content(monkeypatch, lfs_repo, tmp_path):
    store = _session_store(monkeypatch, lfs_repo, tmp_path)
    session = store.create("claude")
    _edit(Path(session["worktree_path"]))
    assert store.checkpoint(session["session_id"])
    assert {NEW, ADDED} <= _stored(lfs_repo)
    _add_rule(Path(session["worktree_path"]))
    with pytest.raises(IsolatedSessionError, match="came under Git LFS") as exc:
        store.checkpoint(session["session_id"])
    assert session["worktree_path"] in str(exc.value)


def test_a_failed_room_member_keeps_its_own_error(lfs_repo, tmp_path):
    late = RuleAdder("claude", status=TaskStatus.FAILED, error="Timed out after 60s")
    coordinator = RoomCoordinator(_room_config(tmp_path, []), lfs_repo, agents=[late])
    try:
        room = coordinator.create("go", ["claude"])
        coordinator.run_round(room["id"])
        (candidate,) = coordinator.store.list_candidates(room["id"])
        assert candidate["state"] == "timeout"
        assert _stored(lfs_repo) == {OLD}
    finally:
        coordinator.close()


def test_moving_a_pointer_without_git_lfs_is_an_ordinary_change(captured, lfs_repo, monkeypatch):
    _git(lfs_repo, "config", "--global", "--remove-section", "filter.lfs")
    monkeypatch.setattr(W, "_lfs_store", lambda *_: pytest.fail("asked git-lfs"))

    def move(workdir):
        assert (workdir / "old.bin").read_bytes().startswith(b"version https://git-lfs")
        (workdir / "old.bin").rename(workdir / "moved.bin")

    # The source's own file has to be the pointer too, or it counts as an edit.
    (lfs_repo / "old.bin").write_bytes(_git(lfs_repo, "show", "HEAD:old.bin"))
    assert b"rename to moved.bin" in captured(move)


def test_an_ignored_rule_is_refused_too(captured, lfs_repo):
    """`git add` follows an ignored .gitattributes, which never reaches the patch."""

    def edit(workdir):
        (workdir / ".gitignore").write_text("cache/.gitattributes\n")
        (workdir / "cache").mkdir()
        (workdir / "cache" / ".gitattributes").write_text("*.dat filter=lfs -text\n")
        (workdir / "cache" / "n.dat").write_bytes(ADDED)

    with pytest.raises(LfsRuleAddedError, match="'cache/n.dat' came under Git LFS"):
        captured(edit)


def test_a_rule_the_source_turned_off_is_refused(captured, lfs_repo):
    """``.git/info/attributes`` is the source's own and not in the clone."""
    info = lfs_repo / ".git" / "info"
    info.mkdir(exist_ok=True)
    (info / "attributes").write_text("new.bin -filter\n")
    with pytest.raises(LfsRuleAddedError, match="'new.bin' came under Git LFS"):
        captured(lambda workdir: (workdir / "new.bin").write_bytes(NEW))


def test_a_rule_only_the_source_has_is_refused(captured, lfs_repo):
    """`continue`, `branch-from` and `--verify` apply the patch in clones without it."""
    info = lfs_repo / ".git" / "info"
    info.mkdir(exist_ok=True)
    (info / "attributes").write_text("*.dat filter=lfs -text\n")
    with pytest.raises(LfsRuleAddedError, match="'n.dat' came under Git LFS"):
        captured(_add_rule)


def test_an_object_that_vanished_fails_the_capture(captured, lfs_repo, monkeypatch):
    real, answers = W._lfs_store, []

    def gone(cwd, env):
        store = real(cwd, env)
        if not answers:  # the first one asked is the clone's
            shutil.rmtree(store)
        answers.append(store)
        return store

    monkeypatch.setattr(W, "_lfs_store", gone)
    with pytest.raises(PatchCaptureError, match="Git LFS object of .* is missing"):
        captured()
    assert _stored(lfs_repo) == {OLD}


def test_a_link_in_place_of_an_object_does_not_hide_the_store(git_repo, tmp_path):
    target = git_repo / "store" / "object"
    target.parent.mkdir()
    target.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(PatchCaptureError, match="lfs.storage is inside the checkout"):
        W._refuse_visible_store(target, git_repo, W.isolated_git_env())


@pytest.mark.parametrize("ignored", [False, True])
def test_a_store_inside_the_checkout_must_be_ignored(captured, git_repo, ignored):
    _lfs_filter(git_repo)
    _git(git_repo, "config", "lfs.storage", str(git_repo / "store"))
    (git_repo / ".gitattributes").write_text(RULE)
    (git_repo / ".gitignore").write_text("store/\n" if ignored else "x\n")
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-qm", "rule")
    before = repository_fingerprint(git_repo)

    def add(workdir):
        (workdir / "new.bin").write_bytes(NEW)

    def files():
        return [p.read_bytes() for p in (git_repo / "store").rglob("*") if p.is_file()]

    if ignored:
        captured(add, source=git_repo)
        assert files() == [NEW]
    else:
        with pytest.raises(PatchCaptureError, match="lfs.storage is inside the checkout"):
            captured(add, source=git_repo)
        assert files() == []
    assert repository_fingerprint(git_repo) == before


def test_an_unreadable_filter_setting_fails_the_capture(captured, lfs_repo, monkeypatch):
    real = W._run_git

    def timed_out(cmd, **kwargs):
        if cmd[1:3] == ["config", "--get-regexp"]:
            return subprocess.CompletedProcess(cmd, 124, b"", b"timed out")
        return real(cmd, **kwargs)

    monkeypatch.setattr(W, "_run_git", timed_out)
    with pytest.raises(PatchCaptureError, match="could not read the Git LFS filter setting"):
        captured()


def test_the_users_diff_settings_do_not_matter(captured, lfs_repo):
    _git(lfs_repo, "config", "--global", "diff.orderFile", "/nonexistent/order")
    captured()
    assert {NEW, ADDED} <= _stored(lfs_repo)


@pytest.mark.parametrize("content", [b"", b"x" * len(NEW)], ids=["truncated", "same size"])
def test_a_damaged_object_is_replaced(captured, lfs_repo, content):
    oid = hashlib.sha256(NEW).hexdigest()
    broken = lfs_repo / ".git/lfs/objects" / oid[:2] / oid[2:4] / oid
    broken.parent.mkdir(parents=True)
    broken.write_bytes(content)
    captured()
    assert broken.read_bytes() == NEW


def test_an_unusable_store_answer_fails_the_capture(captured, lfs_repo, monkeypatch):
    real = W._run_git

    def empty(cmd, **kwargs):
        if cmd[1:] == ["lfs", "env"]:
            return subprocess.CompletedProcess(cmd, 0, b"LocalMediaDir=\n", b"")
        return real(cmd, **kwargs)

    monkeypatch.setattr(W, "_run_git", empty)
    with pytest.raises(PatchCaptureError, match="could not find the Git LFS object store"):
        captured()


def test_a_room_keeps_the_other_members_and_applies(lfs_repo, tmp_path):
    coordinator = RoomCoordinator(
        _room_config(tmp_path, []), lfs_repo, agents=[RuleAdder("claude"), Editor("codex")]
    )
    try:
        room = coordinator.create("go", ["claude", "codex"])
        assert coordinator.run_round(room["id"])["state"] == "awaiting_decision"
        rows = {c["member_id"]: c for c in coordinator.store.list_candidates(room["id"])}
        paths = {
            w["member_id"]: Path(w["path"])
            for w in coordinator.store.list_workspaces(room["id"])
        }
        (bad,) = [c for m, c in rows.items() if (paths[m] / "n.dat").exists()]
        (good,) = [c for c in rows.values() if c is not bad]
        assert (bad["state"], good["state"]) == ("failed", "completed")
        loaded = coordinator.store.load_candidate(bad["id"])
        assert not loaded["patch"]
        assert (paths[bad["member_id"]] / "n.dat").read_bytes() == ADDED

        # Branching builds a checkout from the patch.
        coordinator.run_round(room["id"], lineage="branch-from", base_candidate_id=good["id"])
        coordinator.store.select_candidate(room["id"], good["id"])
        coordinator.apply(room["id"])
        assert _edited(lfs_repo)
    finally:
        coordinator.close()


def test_a_gate_adds_nothing_to_the_source(lfs_repo, tmp_path):
    script = "open('gate.bin', 'wb').write(b'gate' * 300)"
    gate = [subprocess.list2cmdline([sys.executable, "-c", script])]
    coordinator = RoomCoordinator(
        _room_config(tmp_path, gate), lfs_repo, agents=[Editor("claude")]
    )
    try:
        room = coordinator.create("go", ["claude"])
        assert coordinator.run_round(room["id"])["state"] == "awaiting_decision"
        (candidate,) = coordinator.store.list_candidates(room["id"])
        assert candidate["state"] == "completed"
        # Rebuilt from the patch, so the gate had written its file.
        (kept,) = tmp_path.glob("**/kept/*/gate.bin")
        assert kept.read_bytes() == b"gate" * 300
        assert _stored(lfs_repo) == {OLD, NEW, ADDED}
    finally:
        coordinator.close()


def test_a_pointer_that_is_the_file_itself_is_left_alone(captured, lfs_repo):
    real = _git(lfs_repo, "show", "HEAD:old.bin")
    pointer = real.replace(b"0", b"1")  # of content nobody has

    def write(workdir):
        (workdir / "doc.md").write_bytes(real.replace(b"\n", b"\r\n"))
        with (workdir / ".gitattributes").open("a") as rules:
            rules.write("*.md text eol=crlf\n")
        (workdir / "copy.bin").write_bytes(pointer)

    assert b"+oid sha256:" in captured(write)
    assert _stored(lfs_repo) == {OLD}


def test_an_object_whose_bytes_do_not_match_is_refused(captured, lfs_repo, monkeypatch):
    real = W._copy_lfs_object

    def damaged(source, target, oid, size):
        os.chmod(source, 0o644)
        source.write_bytes(b"x" * size)
        real(source, target, oid, size)

    monkeypatch.setattr(W, "_copy_lfs_object", damaged)
    with pytest.raises(PatchCaptureError, match="Git LFS object .* is damaged"):
        captured()
    assert _stored(lfs_repo) == {OLD}  # no partial file either


def test_an_object_that_cannot_be_copied_fails_the_capture(captured, lfs_repo, monkeypatch):
    def full(*_):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(W.os, "fsync", full)
    with pytest.raises(PatchCaptureError, match="No space left"):
        captured()
    assert _stored(lfs_repo) == {OLD}


def test_a_comparing_capture_writes_nothing(captured, lfs_repo):
    assert b"+oid sha256:" in captured(keep=False)
    assert _stored(lfs_repo) == {OLD}


def test_a_linked_worktree_uses_the_store_of_its_repository(captured, lfs_repo, tmp_path):
    linked = tmp_path / "linked"
    _git(lfs_repo, "worktree", "add", "-q", "-b", "side", str(linked))

    captured(source=linked)
    assert _stored(lfs_repo) == {OLD, NEW, ADDED}


def test_an_object_already_there_is_not_written_again(captured, lfs_repo, monkeypatch):
    def copy_old(workdir):
        shutil.copy(workdir / "old.bin", workdir / "same.bin")
        (workdir / "other.bin").write_bytes(OLD)

    monkeypatch.setattr(W, "_copy_lfs_object", lambda *_: pytest.fail("copied"))
    assert captured(copy_old)
