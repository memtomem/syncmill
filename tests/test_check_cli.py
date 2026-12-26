"""``syncmill check`` as a command: options, exit codes, what goes where."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner
from conftest import FakeRegistry
from test_check import FOUND, VERDICTS, Hunter, run_both, surface
from test_check_hunt import make_pair

from syncmill import check as change_check
from syncmill import check_env, cli
from syncmill.check_model import CheckError, Probe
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
    assert "No break that ordinary use would hit was found" in result.stdout


def test_a_failed_preparation_exits_2(world, monkeypatch):
    def fails(*args, **kwargs):
        raise CheckError("demo 2.0 is not on PyPI")

    monkeypatch.setattr(cli, "prepare_packages", fails)
    result = invoke(*PACKAGE)
    assert result.exit_code == 2
    assert "demo 2.0 is not on PyPI" in result.stderr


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
    for prompt in (root / "tasks").glob("*.md"):
        (root / "answers" / f"{prompt.stem}.json").write_text(json.dumps({"probes": FOUND}))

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
