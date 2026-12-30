"""``syncmill check`` as a command: options, exit codes, what goes where."""

from __future__ import annotations

import json
import subprocess
import sys
import zlib
from pathlib import Path

import pytest
from click.testing import CliRunner
from conftest import FakeRegistry
from test_check import FOUND, VERDICTS, Hunter, run_both, surface
from test_check_hunt import make_pair

from syncmill import check as change_check
from syncmill import check_env, cli
from syncmill.check_model import CheckError, Probe
from syncmill.check_sandbox import Sandbox, SandboxResult
from syncmill.config import SyncmillConfig

ANNOUNCED = "2.0: label() now returns repr() of its argument"


@pytest.fixture
def world(monkeypatch, tmp_path):
    """Fake agents, a fake sandbox and a real pair wherever the command puts it."""
    from test_check import NEW, OLD

    monkeypatch.setenv("SYNCMILL_CHECK__ROOT", str(tmp_path / "checks"))
    state = {"agents": [Hunter("claude", FOUND, VERDICTS)], "scanners": (("names", surface),)}
    pairs = {}

    def prepare(root):
        pair = make_pair(
            root, {"demo/__init__.py": OLD}, {"demo/__init__.py": state.get("new", NEW)}, ANNOUNCED
        )
        pair.old.python.touch()
        pairs[root] = pair
        return pair

    def packages(name, old, new, root, *, sandbox):
        state["asked"] = (name, old, new)
        return prepare(root)

    def change(repo, base, head, root, *, sandbox, setup):
        state["asked"] = (repo, base, head, setup)
        return prepare(root)

    monkeypatch.setattr(cli, "prepare_packages", packages)
    monkeypatch.setattr(cli, "prepare_change", change)
    monkeypatch.setattr(check_env, "load_pair", lambda root: pairs[root])
    monkeypatch.setattr(check_env, "pair_notes", lambda pair: ())
    monkeypatch.setattr(check_env, "write_runner", lambda root: root / "run")
    monkeypatch.setattr(
        change_check, "default_tools",
        lambda: change_check.Tools(None, state["scanners"], run_both),
    )

    def registry(config):
        state["priority"] = config.agent_priority
        return FakeRegistry([a for a in state["agents"] if a.agent_id in config.agent_priority])

    monkeypatch.setattr(cli, "AgentRegistry", registry)
    state["dirs"] = lambda: sorted((tmp_path / "checks").iterdir())
    return state


def invoke(*args):
    return CliRunner().invoke(cli.cli, ["check", *map(str, args)])


PACKAGE = ("package", "demo", "1.0", "2.0")


def test_breaks_exit_1_with_the_answer_first(world):
    result = invoke(*PACKAGE)
    assert result.exit_code == 1, result.output
    assert world["asked"] == ("demo", "1.0", "2.0")
    assert "One thing that worked in demo 1.0 breaks in 2.0: Generators are refused." in (
        result.stdout
    )
    assert "TypeError" in result.stdout and "What was tried" in result.stdout


def test_nothing_found_exits_0(world):
    world["agents"] = [Hunter("claude")]
    world["scanners"] = ()
    result = invoke(*PACKAGE)
    assert result.exit_code == 0, result.output
    assert "No break worth holding the release for was found" in result.stdout


def test_a_failed_preparation_exits_2(world, monkeypatch):
    def fails(*args, **kwargs):
        raise CheckError("demo 2.0 is not on PyPI")

    monkeypatch.setattr(cli, "prepare_packages", fails)
    result = invoke(*PACKAGE)
    assert result.exit_code == 2
    assert "demo 2.0 is not on PyPI" in result.stderr


@pytest.mark.parametrize("error", [KeyError("x"), TypeError("x"), zlib.error("x")])
def test_an_unexpected_error_does_not_read_as_a_break(world, monkeypatch, error):
    def fails(*args, **kwargs):
        raise error

    monkeypatch.setattr(change_check, "_conclude", fails)
    result = invoke(*PACKAGE)
    assert result.exit_code == 2
    assert f"unexpected error ({type(error).__name__}" in result.stderr
    assert "Traceback" in result.stderr
    assert f"syncmill check finish {world['dirs']()[0]}" in result.stderr


def test_no_sandbox_exits_2_before_anything_is_created(world, monkeypatch, tmp_path):
    def fails():
        raise CheckError("install bubblewrap")

    monkeypatch.setattr(change_check, "default_tools", fails)
    result = invoke(*PACKAGE)
    assert result.exit_code == 2 and "install bubblewrap" in result.stderr
    assert not (tmp_path / "checks").exists()


def test_an_interrupt_exits_2_and_says_how_to_go_on(world):
    world["agents"] = [Hunter("claude", raises=KeyboardInterrupt())]
    result = invoke(*PACKAGE)
    assert result.exit_code == 2
    assert f"syncmill check finish {world['dirs']()[0]}" in result.stderr


@pytest.mark.parametrize(
    "args, message",
    [
        (("-a", "gemini"), "unknown agent: gemini"),
        (("-a", "none", "-a", "claude"), "cannot be combined"),
        (("-a", "codex"), "disabled in the configuration: codex"),
        (("--tasks-only", "-a", "claude"), "--tasks-only asks no agent"),
        (("--output", "/nonexistent/dir/report.md"), "is not a directory"),
    ],
)
def test_wrong_options_exit_2_and_create_nothing(world, tmp_path, args, message):
    result = invoke(*PACKAGE, *args)
    assert result.exit_code == 2
    assert message in result.stderr
    assert not (tmp_path / "checks").exists()


def test_chosen_agents_replace_the_priority(world):
    world["agents"].append(Hunter("codex", [], VERDICTS))
    assert invoke(*PACKAGE, "-a", "codex", "-a", "claude").exit_code == 1
    assert world["priority"] == ["codex", "claude"]


def test_scanners_only(world):
    result = invoke(*PACKAGE, "--agent", "none")
    assert result.exit_code == 2
    assert "demo.legacy is gone" in result.stdout
    assert not world["agents"][0].calls


def test_json_and_output(world, tmp_path):
    target = tmp_path / "report.md"
    result = invoke(*PACKAGE, "--json", "--output", tmp_path / "report.json")
    assert json.loads(result.stdout)["answer"] == "breaks"
    assert json.loads((tmp_path / "report.json").read_text()) == json.loads(result.stdout)
    assert invoke(*PACKAGE, "--output", target).exit_code == 1
    assert target.read_text().startswith("# demo ")
    again = invoke(*PACKAGE, "--output", target)
    assert again.exit_code == 2 and "already exists" in again.stderr


def test_keep(world):
    invoke(*PACKAGE, "--keep")
    [root] = world["dirs"]()
    assert (root / "old").is_dir()


def test_tasks_only_then_finish(world):
    result = invoke(*PACKAGE, "--tasks-only")
    assert result.exit_code == 0, result.output
    [root] = world["dirs"]()
    assert f"syncmill check finish {root}" in result.stdout
    assert not world["agents"][0].calls
    for prompt in list((root / "tasks").glob("*.md")):
        (root / "answers" / f"{prompt.stem}.json").write_text(json.dumps({"probes": FOUND}))
    again = invoke("finish", root)
    assert again.exit_code == 2 and "Second look" in again.stdout
    (root / "answers" / "again.json").write_text('{"probes": []}')

    open_end = invoke("finish", root)
    assert open_end.exit_code == 2 and not world["agents"][0].calls
    assert "tasks/judge-01.md" in open_end.stdout

    done = invoke("finish", root, "--agent", "claude")
    assert done.exit_code == 1, done.output
    assert world["agents"][0].judged and not world["agents"][0].hunts


def test_finish_refuses_another_directory(world, tmp_path):
    result = invoke("finish", tmp_path)
    assert result.exit_code == 2 and "not a check directory" in result.stderr


def test_change_reads_the_repository_it_is_given(world, git_repo):
    sub = git_repo / "sub"
    sub.mkdir()
    result = invoke("change", "--repo", sub, "--base", "HEAD~1", "--setup", "make x")
    assert result.exit_code == 1, result.output
    assert world["asked"] == (git_repo.resolve(), "HEAD~1", None, ["make x"])


def test_change_outside_a_repository_exits_2(world, tmp_path):
    assert invoke("change", "--repo", tmp_path).exit_code == 2


def test_an_unknown_run_exits_2(world, git_repo, monkeypatch):
    monkeypatch.setenv("SYNCMILL_RUNS__ROOT", str(git_repo.parent / "runs"))
    result = invoke("run", "nope", "--repo", git_repo)
    assert result.exit_code == 2 and "nope" in result.stderr


def test_a_broken_configuration_exits_2(world, monkeypatch, tmp_path):
    monkeypatch.setenv("SYNCMILL_CHECK__MAX_TASKS", "0")
    assert invoke(*PACKAGE).exit_code == 2
    monkeypatch.delenv("SYNCMILL_CHECK__MAX_TASKS")
    toml = tmp_path / "typo.toml"
    toml.write_text("[check]\nmax_task = 3\n")
    monkeypatch.setitem(SyncmillConfig.model_config, "toml_file", str(toml))
    result = invoke(*PACKAGE)
    assert result.exit_code == 2 and "max_task" in result.stderr


def test_terminal_output_is_escaped(world):
    world["scanners"] = (
        ("names", lambda pair, sandbox: [
            Probe("x", "bad \x1b[31m title", "import demo\ndemo.legacy()\n", "surface")
        ]),
    )
    result = invoke(*PACKAGE, "--agent", "none")
    assert "bad" in result.stdout and "\x1b" not in result.stdout


# ── A retained run, prepared for real ────────────────────────────────────


class NoSandbox(Sandbox):
    """Only byte-compiling asks for a sandbox here, and it may do nothing."""

    def with_limits(self, **limits):
        return self

    def run(self, cmd, **kwargs):
        return SandboxResult(0, "", "")


def offline_uv(args, root, *, timeout=300, stdin=""):
    """uv without an index: real empty environments, nothing to install."""
    if args[0] == "venv":
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", args[-1]], check=True)
    elif args[:2] == ["pip", "compile"]:
        Path(args[args.index("-o") + 1]).write_text("")
    elif "--target" in args:
        Path(args[args.index("--target") + 1]).mkdir()
    return ""


def run_installed(pair, probes, sandbox, runs, jobs):
    """Replay with the environments the preparation made, on their own paths."""
    from syncmill.check_model import Observation, Outcome

    def one(side, code):
        done = subprocess.run(
            [str(side.python), "-I", "-c", code], capture_output=True, text=True, cwd=side.root,
        )
        error = (done.stderr.strip().splitlines() or [""])[-1]
        return Outcome(done.returncode, done.stdout, error)

    seen = [(p, one(pair.old, p.code), one(pair.new, p.code)) for p in probes]
    return [Observation(p, old, new, runs, True, old != new) for p, old, new in seen]


@pytest.fixture
def retained(monkeypatch, tmp_path, git_repo):
    """A project with uncommitted work and a stored run that changes it; only
    PyPI, the sandbox and the scanners are not the real ones."""
    from syncmill.artifacts import ArtifactStore
    from syncmill.models import Task, TaskResult, TaskStatus
    from syncmill.project import project_id
    from syncmill.worktree import repository_fingerprint

    monkeypatch.setenv("SYNCMILL_CHECK__ROOT", str(tmp_path / "checks"))
    monkeypatch.setenv("SYNCMILL_RUNS__ROOT", str(tmp_path / "runs"))
    monkeypatch.setattr(check_env, "_uv", offline_uv)
    script = "import demo\nprint(demo.total(x for x in [1, 2]))\n"
    monkeypatch.setattr(
        change_check, "default_tools",
        lambda: change_check.Tools(
            NoSandbox(),
            (("names", lambda pair, sandbox: [Probe("s1", "Generators", script, "surface")]),),
            run_installed,
        ),
    )
    (git_repo / "demo.py").write_text("def total(xs):\n    return sum(xs)\n")
    patch = (
        "diff --git a/demo.py b/demo.py\n--- a/demo.py\n+++ b/demo.py\n@@ -1,2 +1,2 @@\n"
        " def total(xs):\n-    return sum(xs)\n+    return sum(xs[:])\n"
    )
    task = Task(prompt="speed up total")
    store = ArtifactStore(tmp_path / "runs", project_id(git_repo, None))
    store.save(
        run_id="run-1", task=task, repo_root=git_repo, snapshot_commit="head", strategy="route",
        source_fingerprint=repository_fingerprint(git_repo),
        result=TaskResult(task.id, "claude", TaskStatus.COMPLETED, "ok", 0, 0.1, patch=patch),
    )
    return git_repo


@pytest.mark.parametrize("state", ["pending", "applied"])
def test_check_run_prepares_and_compares_a_real_run(retained, tmp_path, state):
    if state == "applied":
        (retained / "demo.py").write_text("def total(xs):\n    return sum(xs[:])\n")
    before = (retained / "demo.py").read_text()
    result = invoke("run", "run-1", "--repo", retained, "--agent", "none", "--json", "--keep")
    assert result.exit_code == 2, result.output  # reproduced, and nobody judged it
    report = json.loads(result.stdout)
    [found] = [f["observation"] for f in report["unclear"]]
    assert found["old"]["stdout"] == "3\n"
    assert found["new"]["error"].startswith("TypeError")
    assert (report["old_version"], report["new_version"]) == ("source", "run run-1")
    assert any("already applied" in note for note in report["notes"]) == (state == "applied")
    # One check directory, and nothing of the private clone beside or inside it.
    [root] = (tmp_path / "checks").iterdir()
    assert not (root / "source").exists()
    assert (root / "announcement.md").read_text() == ""
    assert (retained / "demo.py").read_text() == before
    # `finish` finds everything it needs in that directory.
    again = invoke("finish", root, "--agent", "none", "--json")
    assert json.loads(again.stdout)["unclear"] == report["unclear"]


def test_a_run_that_cannot_be_prepared_leaves_no_clone(retained, tmp_path, monkeypatch):
    def refuses(args, root, **kwargs):
        raise CheckError("no index")

    monkeypatch.setattr(check_env, "_uv", refuses)
    result = invoke("run", "run-1", "--repo", retained, "--agent", "none")
    assert result.exit_code == 2 and "no index" in result.stderr
    assert not [p for p in (tmp_path / "checks").iterdir() if p.name.startswith(".source-")]
