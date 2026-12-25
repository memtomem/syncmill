"""A captured patch rebuilds the agent's files, whatever ``git diff`` settings say (#334).

``git diff`` follows settings a user makes for reading: colors, an external diff
program, a text conversion, other prefixes. Each test sets one in the isolated
``~/.gitconfig`` (or the environment), captures a change and applies the patch
to an untouched clone.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from syncmill.cli import cli
from syncmill.strategies.base import _git_diff_excerpt
from syncmill.worktree import capture_changes, git_apply_argv

TEXT = "".join(f"line {n}\n\n" for n in range(20))

#: Settings that left a patch unusable or incomplete before the options were fixed.
SPOILING = {
    "diff.external": "[diff]\nexternal = echo\n",
    "color.ui": "[color]\nui = always\n",
    "color.diff": "[color]\ndiff = always\n",
    "diff.noprefix": "[diff]\nnoprefix = true\n",
    "diff.srcPrefix": "[diff]\nsrcPrefix = x/y/\ndstPrefix = z/w/\n",
    "diff.context": "[diff]\ncontext = 0\n",
    "diff.orderFile": "[diff]\norderFile = /nonexistent/order\n",
    "textconv": '[diff "words"]\ntextconv = tr a-z A-Z <\n',
    "driver command": '[diff "words"]\ncommand = echo\n',
}


@pytest.fixture(autouse=True)
def only_the_test_git_settings(monkeypatch, isolated_home):
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in ("GIT_EXTERNAL_DIFF", "GIT_DIFF_OPTS"):
        monkeypatch.delenv(name, raising=False)


def _git(cwd: Path, *args: str, **kwargs) -> bytes:
    return subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@t.test", *args],
        cwd=cwd, check=True, capture_output=True, **kwargs,
    ).stdout


@pytest.fixture
def edited(tmp_path) -> tuple[Path, Path]:
    """A source repository and a clone of it holding an agent's edits."""
    source = tmp_path / "source"
    source.mkdir()
    _git(source, "init", "-q")
    (source / ".gitattributes").write_text("*.txt diff=words\n")
    (source / "a.txt").write_text(TEXT)
    (source / "old name.txt").write_text(TEXT * 2)
    (source / "b.bin").write_bytes(b"\0one" * 50)
    _git(source, "add", "-A")
    _git(source, "commit", "-qm", "base")
    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(source), str(work))
    (work / "a.txt").write_text(TEXT.replace("line 7\n", "line seven\n"))
    (work / "old name.txt").rename(work / "new name.txt")
    (work / "b.bin").write_bytes(b"\0two" * 60)
    (work / "new.sh").write_text("echo hi\n")
    (work / "new.sh").chmod(0o755)
    return source, work


def _capture(work: Path) -> bytes:
    changes = capture_changes(work, git_dir=None)
    assert changes.files == ("a.txt", "b.bin", "new name.txt", "new.sh")
    return changes.patch.encode("utf-8", errors="surrogateescape")


def _assert_rebuilds(source: Path, work: Path, patch: bytes) -> None:
    subprocess.run(git_apply_argv("--index"), cwd=source, input=patch, check=True)
    _git(work, "add", "-A")
    assert _git(source, "write-tree") == _git(work, "write-tree")
    assert (source / "a.txt").read_bytes() == (work / "a.txt").read_bytes()
    assert (source / "b.bin").read_bytes() == (work / "b.bin").read_bytes()


def test_the_options_change_nothing_under_default_settings(edited):
    _, work = edited
    patch = _capture(work)
    _git(work, "add", "-A")
    assert patch == _git(work, "diff", "--cached", "--binary", "HEAD")


@pytest.mark.parametrize("setting", SPOILING)
def test_a_setting_does_not_change_the_patch(edited, isolated_home, setting):
    source, work = edited
    default = _capture(work)
    (isolated_home / ".gitconfig").write_text(SPOILING[setting])
    patch = _capture(work)
    assert patch == default
    _assert_rebuilds(source, work, patch)


@pytest.mark.parametrize("setting", [
    "[diff]\nrenames = false\n",
    "[diff]\nrenames = copies\n",
    "[diff]\nrenameLimit = 1\n",
    "[diff]\nsuppressBlankEmpty = true\n",
    "[diff]\ninterHunkContext = 9\n",
    "[core]\nquotePath = false\n",
    "[core]\nabbrev = 20\n",
])
def test_a_setting_that_only_reshapes_a_patch_does_not_change_it(
    tmp_path, isolated_home, setting
):
    """The patch would still apply, but rooms compare captures byte for byte."""
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q")
    for name, text in (("a", TEXT), ("one", TEXT * 2), ("two", TEXT * 3), ("\u00e9", "x\n")):
        (work / f"{name}.txt").write_text(text)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "base")
    # Two hunks a few lines apart, a copy of the changed file, two edited renames.
    (work / "a.txt").write_text(
        TEXT.replace("line 3\n", "three\n").replace("line 9\n", "nine\n")
    )
    (work / "copy.txt").write_text(TEXT + "copied\n")
    for name, text in (("one", TEXT * 2), ("two", TEXT * 3)):
        (work / f"{name}.txt").unlink()
        (work / f"new-{name}.txt").write_text(text + "more\n")
    (work / "\u00e9.txt").write_text("y\n")
    default = capture_changes(work, git_dir=None)
    assert default.patch.count("rename from ") == 2

    (isolated_home / ".gitconfig").write_text(setting)

    assert capture_changes(work, git_dir=None) == default


@pytest.mark.parametrize("name, value", [
    ("GIT_EXTERNAL_DIFF", "echo"), ("GIT_DIFF_OPTS", "-u0"),
])
def test_a_diff_variable_does_not_change_the_patch(edited, monkeypatch, name, value):
    source, work = edited
    default = _capture(work)
    monkeypatch.setenv(name, value)
    patch = _capture(work)
    assert patch == default
    _assert_rebuilds(source, work, patch)


@pytest.mark.parametrize("setting", ["ignoreSubmodules = all", "submodule = log"])
def test_a_nested_repository_stays_visible(edited, isolated_home, setting):
    _, work = edited
    nested = work / "nested"
    nested.mkdir()
    _git(nested, "init", "-q")
    (nested / "x").write_text("work\n")
    _git(nested, "add", "-A")
    _git(nested, "commit", "-qm", "nested")
    (isolated_home / ".gitconfig").write_text(f"[diff]\n{setting}\n")
    changes = capture_changes(work, git_dir=None)
    assert "nested" in changes.files
    assert "new file mode 160000" in changes.patch


def _expected_excerpt(work: Path) -> str:
    _git(work, "add", "-A")
    return (
        _git(work, "diff", "--cached", "--stat", "HEAD")
        + _git(work, "diff", "--cached", "HEAD")
    ).decode()


@pytest.mark.parametrize("setting", [None, "diff.external", "diff.context", "textconv"])
def test_the_judge_reads_the_stat_and_the_diff_once(edited, isolated_home, setting):
    _, work = edited
    expected = _expected_excerpt(work)
    assert expected.count("+line seven") == 1
    if setting:
        (isolated_home / ".gitconfig").write_text(SPOILING[setting])
    assert _git_diff_excerpt(work) == expected


def test_a_diff_variable_does_not_change_what_the_judge_reads(edited, monkeypatch):
    _, work = edited
    expected = _expected_excerpt(work)
    monkeypatch.setenv("GIT_DIFF_OPTS", "-u0")
    assert _git_diff_excerpt(work) == expected


@pytest.mark.parametrize("setting", ["diff.external", "color.ui", "diff.noprefix"])
def test_a_successful_run_can_be_applied(
    git_repo, isolated_home, tmp_path, monkeypatch, setting
):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    message = json.dumps(
        {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}}
    )
    (bin_dir / "codex").write_text(
        f"#!/bin/sh\necho 'the work' > made.txt\necho '{message}'\n"
    )
    (bin_dir / "codex").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("SYNCMILL_RUNS__ROOT", str(tmp_path / "runs"))
    monkeypatch.setenv("SYNCMILL_WORKSPACE__ROOT", str(tmp_path / "workspaces"))
    (isolated_home / ".gitconfig").write_text(SPOILING[setting])
    monkeypatch.chdir(git_repo)

    ran = CliRunner().invoke(cli, ["run", "go", "-a", "codex"])
    assert ran.exit_code == 0, ran.output
    (manifest,) = (tmp_path / "runs").rglob("manifest.json")
    applied = CliRunner().invoke(cli, ["apply", manifest.parent.name])

    assert applied.exit_code == 0, applied.output
    assert (git_repo / "made.txt").read_text() == "the work\n"
