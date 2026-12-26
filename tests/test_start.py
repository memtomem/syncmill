"""`syncmill start` on a real project (#171): readiness, the confirmation
screen, `--dry-run`, verification choice and the single-agent run → diff →
apply follow-through.

Hermetic: agent readiness is a fake, and the `run`/`diff`/`apply` commands that
`start` invokes are replaced by recorders, so no agent, provider or apply runs.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import click
import pytest
from click.testing import CliRunner

import syncmill.cli as cli_module
import syncmill.start as start_module
from syncmill.cli import AgentReadiness, cli
from syncmill.config import SyncmillConfig
from syncmill.start import (
    StartPlan,
    discover_gate_commands,
    example_gate_command,
    gate_command_problem,
    render_start_plan,
)
from syncmill.teamfile import (
    TeamFileError,
    claude_permission_mode_in_file,
    load_config_at,
    set_claude_accept_edits,
    set_gate_commands,
    toml_path,
)


def _ready(*ids, missing=(), logged_out=()):
    rows = [
        AgentReadiness(a, known=True, enabled=True, binary=f"/bin/{a}",
                       authenticated=True, ready=True, problem=None)
        for a in ids
    ]
    rows += [
        AgentReadiness(a, known=True, enabled=True, binary=None, authenticated=False,
                       ready=False, problem=f"enabled agent binary not found: {a}")
        for a in missing
    ]
    rows += [
        AgentReadiness(a, known=True, enabled=True, binary=f"/bin/{a}",
                       authenticated=False, ready=False, problem=f"{a} is not authenticated")
        for a in logged_out
    ]
    return rows


@pytest.fixture
def project(monkeypatch, git_repo):
    monkeypatch.chdir(git_repo)
    monkeypatch.setenv("SYNCMILL_REPO_ROOT", str(git_repo))
    return git_repo


@pytest.fixture
def calls(monkeypatch):
    """Record what `start` invokes instead of running agents or applying."""
    # Every program is found, so no test depends on what this machine has.
    monkeypatch.setattr(start_module, "_find_program", lambda name: f"/stub/{name}")
    seen: dict[str, list] = {"run": [], "diff": [], "apply": []}

    def fake_run(**kwargs):
        seen["run"].append({**kwargs, "gate_env": os.environ.get("SYNCMILL_GATE__COMMANDS")})
        click.get_current_context().meta[cli_module._START_RUN_META] = ("RUN-1", True)

    def fake_diff(**kwargs):
        seen["diff"].append(kwargs)

    def fake_apply(**kwargs):
        seen["apply"].append({**kwargs, "gate_env": os.environ.get("SYNCMILL_GATE__COMMANDS")})

    monkeypatch.setattr(cli_module.run, "callback", fake_run)
    monkeypatch.setattr(cli_module.diff_run, "callback", fake_diff)
    monkeypatch.setattr(cli_module.apply_run, "callback", fake_apply)
    return seen


def _start(monkeypatch, args, *, ready, interactive=False, input=None):
    monkeypatch.setattr(cli_module, "agent_readiness", lambda config: ready)
    monkeypatch.setattr(cli_module, "_start_is_interactive", lambda: interactive)
    return CliRunner().invoke(cli, ["start", *args], input=input)


def test_dry_run_shows_the_screen_and_runs_nothing(monkeypatch, project, calls):
    result = _start(
        monkeypatch, ["--task", "add type hints", "--dry-run"],
        ready=_ready("codex", "claude", missing=["kimi"]),
    )

    assert result.exit_code == 0, result.output
    assert "Mode           single agent" in result.output
    assert "Agents         codex (timeout 45 min)" in result.output
    assert "Agent calls    at most 1 call" in result.output
    assert "Verification   none — the result will be unverified" in result.output
    assert f"Repository     {project}" in result.output
    assert "Cost           unknown" in result.output
    assert "Nothing was run (--dry-run)." in result.output
    assert "kimi: not installed" in result.output  # why it is not used
    assert calls["run"] == []


def _assert_project_steps_as_lines(output: str, first: str) -> None:
    """The refusal and the steps it points at each sit on their own line: the
    error boundary escapes a one-line message's LF to a visible ``\\x0a``."""
    assert "\\x0a" not in output
    assert output.splitlines() == [f"Error: {first}", *cli_module._PROJECT_STEPS.splitlines()]


def test_without_a_terminal_it_needs_task_and_yes(monkeypatch, project, calls):
    no_task = _start(monkeypatch, ["-a", "codex"], ready=_ready("codex"))
    assert no_task.exit_code == 1 and "start needs --task" in no_task.output
    _assert_project_steps_as_lines(no_task.output, "start needs --task without a terminal.")

    no_yes = _start(monkeypatch, ["--task", "t"], ready=_ready("codex"))
    assert no_yes.exit_code == 1 and "start needs --yes" in no_yes.output
    assert calls["run"] == []

    ran = _start(monkeypatch, ["--task", "t", "--yes"], ready=_ready("codex"))
    assert ran.exit_code == 0, ran.output
    assert [(c["prompt"], c["agent"]) for c in calls["run"]] == [("t", "codex")]
    assert calls["diff"] == calls["apply"] == []  # nobody to ask; run printed the commands


def test_bare_start_without_a_terminal_explains_instead_of_asking(monkeypatch, project, calls):
    result = _start(monkeypatch, [], ready=_ready("codex"))

    assert result.exit_code == 1
    _assert_project_steps_as_lines(
        result.output,
        "start needs a terminal to ask what you want to do. Use "
        "`syncmill start --trial` for the offline walkthrough.",
    )
    assert calls["run"] == []


def test_no_ready_agent_points_at_the_trial(monkeypatch, project, calls):
    result = _start(
        monkeypatch, ["--task", "t"], ready=_ready(missing=["codex"], logged_out=["claude"])
    )

    assert result.exit_code == 1
    assert "No agent is ready to run:" in result.output
    assert "codex: not installed" in result.output
    assert "claude: not logged in" in result.output
    assert "syncmill start --trial" in result.output


def test_agent_choices_are_checked_before_anything_runs(monkeypatch, project, calls):
    lonely = _start(monkeypatch, ["--task", "t", "--compare"], ready=_ready("codex"))
    assert lonely.exit_code == 1 and "nothing to compare" in lonely.output

    unready = _start(monkeypatch, ["--task", "t", "-a", "kimi-code"], ready=_ready("codex"))
    assert unready.exit_code == 2 and "kimi-code is not ready" in unready.output

    same = _start(monkeypatch, ["--task", "t", "-a", "codex", "-a", "codex"],
                  ready=_ready("codex", "claude"))
    assert same.exit_code == 2 and "two different agents" in same.output
    assert calls["run"] == []


def test_one_ready_agent_is_offered_as_a_single_run(monkeypatch, project, calls):
    result = _start(
        monkeypatch, [], ready=_ready("codex"), interactive=True,
        input="2\nfix it\n2\nn\n",  # project; task; no verification; don't run
    )

    assert result.exit_code == 0, result.output
    assert "Only codex is ready, so this is a single-agent run." in result.output
    assert "Nothing was run." in result.output
    assert calls["run"] == []


def test_interactive_run_saves_the_gate_then_shows_and_applies(monkeypatch, project, calls):
    (project / "pyproject.toml").write_text('[tool.pytest.ini_options]\naddopts = "-q"\n')

    result = _start(
        monkeypatch, ["--task", "fix the bug"], ready=_ready("codex", "claude"),
        interactive=True,
        # one agent; first suggested check; save it; run; show diff; apply
        input="1\n1\ny\ny\ny\ny\n",
    )

    assert result.exit_code == 0, result.output
    assert "1) python -m pytest -q   <- pyproject.toml" in result.output
    assert "Verification   python -m pytest -q  (from your [gate] settings)" in result.output
    assert "[gate]" in toml_path().read_text()
    assert calls["run"][0]["agent"] == "codex"
    assert calls["run"][0]["gate_env"] is None  # saved, so the file carries it
    assert calls["diff"] == [
        {"run_id": "RUN-1", "repo": cli_module.Path("."), "stopped": None}
    ]
    assert calls["apply"][0]["verify"] is True


def test_a_single_agent_run_is_the_route_plan_the_screen_showed(
    monkeypatch, project, calls
):
    # Whatever the configuration names as the default strategy: the screen said
    # one agent and at most one call, and that is a route run.
    toml_path().write_text(
        'default_strategy = "decompose"\ndefault_team = "crew"\n'
        '[teams.crew]\nagents = ["codex"]\nstrategy = "council"\n'
    )
    monkeypatch.setenv("SYNCMILL_MONITOR__ENABLED", "true")

    result = _start(monkeypatch, ["--task", "t", "--yes"], ready=_ready("codex"))

    assert result.exit_code == 0, result.output
    assert "Agent calls    at most 1 call" in result.output
    assert [call["strategy"] for call in calls["run"]] == ["route"]


def test_a_gate_for_this_run_only_reaches_run_and_apply_but_not_the_file(
    monkeypatch, project, calls
):
    result = _start(
        monkeypatch, ["--task", "t", "-a", "codex"], ready=_ready("codex"),
        interactive=True,
        input="1\npython -m unittest\nn\ny\nn\ny\n",  # type a command; don't save
    )

    assert result.exit_code == 0, result.output
    assert "(this run only, not saved)" in result.output
    assert json.loads(calls["run"][0]["gate_env"]) == ["python -m unittest"]
    assert json.loads(calls["apply"][0]["gate_env"]) == ["python -m unittest"]
    assert "SYNCMILL_GATE__COMMANDS" not in os.environ
    assert not toml_path().exists()


def test_a_configured_gate_is_used_without_asking(monkeypatch, project, calls):
    monkeypatch.setenv("SYNCMILL_GATE__COMMANDS", json.dumps(["make check"]))

    result = _start(monkeypatch, ["--task", "t", "--dry-run"], ready=_ready("codex"))

    assert "Verification   make check  (from your [gate] settings)" in result.output
    assert "How should each result be verified?" not in result.output


def test_uncommitted_changes_are_named_on_the_screen(monkeypatch, project, calls):
    (project / "README.md").write_text("edited\n")
    (project / "new.txt").write_text("new\n")

    result = _start(monkeypatch, ["--task", "t", "--dry-run"], ready=_ready("codex"))

    assert "includes 2 uncommitted change(s)" in result.output


def test_declining_the_apply_names_the_command(monkeypatch, project, calls):
    result = _start(
        monkeypatch, ["--task", "t"], ready=_ready("codex"), interactive=True,
        input="2\ny\nn\nn\n",  # no verification; run; no diff; no apply
    )

    assert result.exit_code == 0, result.output
    assert "Apply it to your repository? (unverified)" in result.output
    assert "Not applied. Later: syncmill apply RUN-1" in result.output
    assert calls["apply"] == []


# ── after a run whose edits Claude Code denied ───────────────────────────

OFFER = "Claude Code denied claude's file edits"


def _denied(monkeypatch, denials, *, patch=False):
    """Make the recorded `run` end as a run with these denied tools would."""

    def fake_run(**kwargs):
        meta = click.get_current_context().meta
        meta[cli_module._START_RUN_META] = ("RUN-1", patch)
        meta[cli_module._START_DENIALS_META] = denials

    monkeypatch.setattr(cli_module.run, "callback", fake_run)


def test_a_denied_edit_offers_the_setting_and_names_the_command_to_run_again(
    monkeypatch, project, calls
):
    _denied(monkeypatch, {"Write": 2, "Bash": 1})

    result = _start(
        monkeypatch, ["--task", "fix the bug", "-a", "claude"], ready=_ready("claude"),
        interactive=True, input="2\ny\ny\n",  # no verification; run; save it
    )

    assert result.exit_code == 0, result.output
    assert "There is no change to apply." in result.output
    # Only the denied edit tools are named: they are the cue for the offer.
    assert f"{OFFER} (Write 2), and no patch was captured." in result.output
    assert "unless it is git-ignored, a run made before now can no longer be applied" in (
        " ".join(result.output.split())
    )
    assert f'Saved [claude] permission_mode = "acceptEdits" in {toml_path()}' in result.output
    assert (
        "Run the task again to use it: "
        "syncmill start --task 'fix the bug' -a claude" in result.output
    )
    assert claude_permission_mode_in_file(toml_path()) == "acceptEdits"
    assert calls["diff"] == calls["apply"] == []


def test_declining_the_offer_saves_nothing(monkeypatch, project, calls):
    _denied(monkeypatch, {"Edit": 1})

    result = _start(
        monkeypatch, ["--task", "t", "-a", "claude"], ready=_ready("claude"),
        interactive=True, input="2\ny\nn\n",
    )

    assert result.exit_code == 0, result.output
    assert OFFER in result.output and "Not saved." in result.output
    assert not toml_path().exists()


def test_without_a_terminal_nothing_is_asked_or_saved(monkeypatch, project, calls):
    _denied(monkeypatch, {"Write": 1})

    result = _start(
        monkeypatch, ["--task", "t", "-a", "claude", "--yes"], ready=_ready("claude")
    )

    assert result.exit_code == 0, result.output
    assert "There is no change to apply." in result.output
    assert OFFER not in result.output and not toml_path().exists()


@pytest.mark.parametrize(
    ("agent", "denials"),
    [
        ("claude", {"Bash": 3}),  # commands only: no denied edit to point at
        ("claude", {"mcp__server__tool": 1}),
        ("claude", None),  # an answer that needed no edit
        ("claude", {"Write": True}),  # not a record `run` could have left
        ("codex", {"Write": 1}),  # the setting is claude's
    ],
)
def test_no_offer_unless_claudes_own_edits_were_denied(
    monkeypatch, project, calls, agent, denials
):
    _denied(monkeypatch, denials)

    result = _start(
        monkeypatch, ["--task", "t", "-a", agent], ready=_ready("claude", "codex"),
        interactive=True, input="2\ny\n",
    )

    assert result.exit_code == 0, result.output
    assert "There is no change to apply." in result.output
    assert OFFER not in result.output and not toml_path().exists()


def test_a_run_that_left_a_patch_goes_on_to_the_diff_not_the_offer(
    monkeypatch, project, calls
):
    _denied(monkeypatch, {"Write": 1}, patch=True)

    result = _start(
        monkeypatch, ["--task", "t", "-a", "claude"], ready=_ready("claude"),
        interactive=True, input="2\ny\nn\nn\n",  # run; no diff; no apply
    )

    assert result.exit_code == 0, result.output
    assert OFFER not in result.output
    assert "Not applied. Later: syncmill apply RUN-1" in result.output


def test_a_mode_that_is_already_on_is_shown_before_running_and_not_offered_again(
    monkeypatch, project, calls
):
    monkeypatch.setenv("SYNCMILL_CLAUDE__PERMISSION_MODE", "acceptEdits")
    _denied(monkeypatch, {"Write": 1})  # e.g. a write outside the working directory

    result = _start(
        monkeypatch, ["--task", "t", "-a", "claude"], ready=_ready("claude"),
        interactive=True, input="2\ny\n",
    )

    assert result.exit_code == 0, result.output
    assert (
        "  Permissions    claude runs with Claude Code's acceptEdits mode "
        "([claude] permission_mode)" in result.output
    )
    assert OFFER not in result.output and not toml_path().exists()


def test_a_key_the_file_already_holds_is_not_offered_again(monkeypatch, project, calls):
    # The environment outranks the file, so the file's value is not in effect.
    # Saving it a second time could not change that.
    toml_path().write_text('[claude]\npermission_mode = "acceptEdits"\n')
    monkeypatch.setenv("SYNCMILL_CLAUDE", '{"permission_mode": null}')
    before = toml_path().read_text()
    _denied(monkeypatch, {"Write": 1})

    result = _start(
        monkeypatch, ["--task", "t", "-a", "claude"], ready=_ready("claude"),
        interactive=True, input="2\ny\n",
    )

    assert result.exit_code == 0, result.output
    assert "Permissions" not in result.output  # not in effect, so not claimed
    assert OFFER not in result.output
    assert toml_path().read_text() == before


def test_the_rerun_command_keeps_the_lessons_that_were_held_back(
    monkeypatch, project, calls
):
    _denied(monkeypatch, {"Write": 1})

    result = _start(
        monkeypatch,
        ["--task", "t", "-a", "claude", "--skip-lesson", "L-1", "--skip-lesson", "L-2",
         "--no-lessons"],
        ready=_ready("claude"), interactive=True, input="2\ny\ny\n",
    )

    assert result.exit_code == 0, result.output
    # Without them, copying the command would send lessons this run left out.
    assert (
        "Run the task again to use it: syncmill start --task t -a claude "
        "--skip-lesson L-1 --skip-lesson L-2 --no-lessons" in result.output
    )


def test_a_save_the_environment_overrides_is_reported_as_not_in_effect(
    monkeypatch, project, calls
):
    # An explicit null in the environment outranks the file, which holds no key
    # yet: the save succeeds and changes nothing, so no rerun is suggested.
    monkeypatch.setenv("SYNCMILL_CLAUDE", '{"permission_mode": null}')
    _denied(monkeypatch, {"Write": 1})

    result = _start(
        monkeypatch, ["--task", "t", "-a", "claude"], ready=_ready("claude"),
        interactive=True, input="2\ny\ny\n",
    )

    assert result.exit_code == 0, result.output
    assert claude_permission_mode_in_file(toml_path()) == "acceptEdits"
    assert "It is not in effect: the environment also sets [claude] permission_mode" in (
        result.output
    )
    assert "Run the task again" not in result.output


@pytest.mark.parametrize("denials", [{"NotebookEdit": 1}, {"Edit": 2, "Bash": 1}])
def test_every_edit_tool_is_a_cue_for_the_offer(monkeypatch, project, calls, denials):
    _denied(monkeypatch, denials)

    result = _start(
        monkeypatch, ["--task", "t", "-a", "claude"], ready=_ready("claude"),
        interactive=True, input="2\ny\nn\n",
    )

    assert result.exit_code == 0, result.output
    assert OFFER in result.output and "Bash" not in result.output.split(OFFER)[1]


def test_a_refused_save_is_a_clean_error(monkeypatch, project, calls):
    _denied(monkeypatch, {"Write": 1})

    def refuse(path):
        raise TeamFileError("cannot write the config")

    monkeypatch.setattr(cli_module, "set_claude_accept_edits", refuse)
    result = _start(
        monkeypatch, ["--task", "t", "-a", "claude"], ready=_ready("claude"),
        interactive=True, input="2\ny\ny\n",
    )

    assert result.exit_code == 1
    assert "Error: cannot write the config" in result.output
    assert "Run the task again" not in result.output


def test_the_permission_line_is_only_for_a_plan_that_runs_claude():
    def screen(agents, mode):
        return render_start_plan(StartPlan(
            mode="single", agents=agents, timeouts=(300,) * len(agents), max_calls=1,
            gate_commands=(), gate_scope="none", repository="/r", dirty=0, memory="/m",
            claude_permission_mode=mode,
        ))

    line = (
        "  Permissions    claude runs with Claude Code's acceptEdits mode "
        "([claude] permission_mode)"
    )
    shown = screen(("claude",), "acceptEdits").splitlines()
    assert shown[2] == "  Agents         claude (timeout 5 min)" and shown[3] == line
    assert "Permissions" not in screen(("claude",), None)
    assert "Permissions" not in screen(("codex",), "acceptEdits")


# ── saving the setting ───────────────────────────────────────────────────


def test_set_claude_accept_edits_keeps_comments_and_other_settings(tmp_path):
    path = tmp_path / "syncmill.toml"
    path.write_text("# my config\n[claude]\n# keep me\nmax_turns = 12\n")

    set_claude_accept_edits(path)

    text = path.read_text()
    assert "# my config" in text and "# keep me" in text and "max_turns = 12" in text
    assert 'permission_mode = "acceptEdits"' in text
    fresh = tmp_path / "new.toml"
    set_claude_accept_edits(fresh)
    assert fresh.read_text().strip() == '[claude]\npermission_mode = "acceptEdits"'
    # What it writes is a value the config accepts.
    assert load_config_at(path).claude.permission_mode == "acceptEdits"


def test_set_claude_accept_edits_never_replaces_another_value(tmp_path):
    path = tmp_path / "syncmill.toml"
    path.write_text('[claude]\npermission_mode = "somethingElse"\n')
    before = path.read_text()

    with pytest.raises(TeamFileError, match="already sets"):
        set_claude_accept_edits(path)
    assert path.read_text() == before

    same = tmp_path / "same.toml"
    same.write_text('[claude]\npermission_mode = "acceptEdits"\n')
    set_claude_accept_edits(same)  # the same value: nothing to refuse
    assert claude_permission_mode_in_file(same) == "acceptEdits"


def test_set_claude_accept_edits_never_replaces_a_symlinked_config(tmp_path):
    # The write replaces the path itself: a link to a shared config would
    # become a private copy of it.
    shared = tmp_path / "shared.toml"
    shared.write_text("# shared by several checkouts\n[claude]\nmax_turns = 12\n")
    link = tmp_path / "syncmill.toml"
    link.symlink_to(shared)

    with pytest.raises(TeamFileError, match="is a symbolic link"):
        set_claude_accept_edits(link)

    assert link.is_symlink() and link.resolve() == shared.resolve()
    assert shared.read_text() == "# shared by several checkouts\n[claude]\nmax_turns = 12\n"


def test_the_files_own_permission_mode_is_read_without_the_environment(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("SYNCMILL_CLAUDE__PERMISSION_MODE", "acceptEdits")
    assert claude_permission_mode_in_file(tmp_path / "absent.toml") is None

    no_table = tmp_path / "scalar.toml"
    no_table.write_text("claude = 3\n")
    assert claude_permission_mode_in_file(no_table) is None

    no_key = tmp_path / "no-key.toml"
    no_key.write_text("[claude]\nmax_turns = 12\n")
    assert claude_permission_mode_in_file(no_key) is None

    broken = tmp_path / "broken.toml"
    broken.write_text("[claude\n")
    with pytest.raises(TeamFileError, match="cannot parse"):
        claude_permission_mode_in_file(broken)


def test_init_force_keeps_a_saved_permission_mode(git_repo):
    from syncmill.project import initialize_project

    set_claude_accept_edits(git_repo / "syncmill.toml")

    initialize_project(git_repo, force=True)

    assert claude_permission_mode_in_file(git_repo / "syncmill.toml") == "acceptEdits"


# ── pure helpers ─────────────────────────────────────────────────────────


def test_discovery_reads_known_files_and_never_runs_them(tmp_path):
    canary = tmp_path / "ran"
    (tmp_path / "pyproject.toml").write_text('[project]\ndependencies = ["pytest"]\n')
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test": f"touch {canary}"}}))
    (tmp_path / "Makefile").write_text(f"build:\n\ttrue\ntest:\n\ttouch {canary}\n")
    (tmp_path / "Cargo.toml").write_text("[package]\n")
    (tmp_path / "go.mod").write_text("module x\n")

    found = discover_gate_commands(tmp_path)

    assert [(s.command, s.source) for s in found] == [
        ("python -m pytest -q", "pyproject.toml"),
        ("npm test", "package.json"),
        ("make test", "Makefile"),
        ("cargo test", "Cargo.toml"),
        ("go test ./...", "go.mod"),
    ]
    assert not canary.exists()


@pytest.mark.parametrize("name", ["Makefile", "makefile", "GNUmakefile"])
def test_discovery_names_the_makefile_as_it_is_stored(tmp_path, monkeypatch, name):
    """#249: on a case-insensitive filesystem opening "makefile" finds
    "Makefile". Opening is made case-insensitive here so the check holds on
    every filesystem: the source must still be the name on disk."""
    import syncmill.start as start_module

    (tmp_path / name).write_text("test:\n\ttrue\n")
    real = start_module._read

    def case_insensitive(path):
        for entry in path.parent.iterdir():
            if entry.name.lower() == path.name.lower():
                return real(entry)
        return None

    monkeypatch.setattr(start_module, "_read", case_insensitive)
    assert [(s.command, s.source) for s in discover_gate_commands(tmp_path)] == [
        ("make test", name)
    ]


@pytest.mark.parametrize(
    "stored, body",
    [
        ("PYPROJECT.TOML", '[project]\ndependencies = ["pytest"]\n'),
        ("Package.json", json.dumps({"scripts": {"test": "jest"}})),
        ("MAKEFILE", "test:\n\ttrue\n"),
        ("cargo.toml", "[package]\n"),
        ("GO.MOD", "module x\n"),
    ],
)
def test_discovery_ignores_a_file_whose_name_differs_only_in_case(
    tmp_path, monkeypatch, stored, body
):
    """A well-known file stored under another capitalization is not that file:
    opening by name would find it on a case-insensitive filesystem only, and
    the suggestion would name a file that is not on disk (#249)."""
    import syncmill.start as start_module

    (tmp_path / stored).write_text(body)
    real = start_module._read

    def case_insensitive(path):
        for entry in path.parent.iterdir():
            if entry.name.lower() == path.name.lower():
                return real(entry)
        return None

    monkeypatch.setattr(start_module, "_read", case_insensitive)
    assert discover_gate_commands(tmp_path) == []


def test_discovery_skips_placeholders_and_symlinks(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps(
        {"scripts": {"test": 'echo "Error: no test specified" && exit 1'}}
    ))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "go.mod").write_text("module x\n")
    (tmp_path / "go.mod").symlink_to(elsewhere / "go.mod")
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n")  # no pytest

    assert discover_gate_commands(tmp_path) == []


def test_set_gate_commands_keeps_comments_and_other_settings(tmp_path):
    path = tmp_path / "syncmill.toml"
    path.write_text("# my config\n[gate]\n# keep me\ntimeout_seconds = 99\n")

    set_gate_commands(path, ["python -m pytest -q"])

    text = path.read_text()
    assert "# my config" in text and "# keep me" in text and "timeout_seconds = 99" in text
    assert 'commands = ["python -m pytest -q"]' in text
    fresh = tmp_path / "new.toml"
    set_gate_commands(fresh, ["make test"])
    assert fresh.read_text().strip() == '[gate]\ncommands = ["make test"]'


def test_render_start_plan_for_a_comparison():
    text = render_start_plan(StartPlan(
        mode="compare", agents=("codex", "claude"), timeouts=(1800, 90),
        max_calls=2, gate_commands=(), gate_scope="none", repository="/r",
        dirty=0, memory="/m",
    ))
    assert "Mode           compare 2 candidates (Room), then pick one to apply" in text
    assert "Agents         codex (timeout 30 min), claude (timeout 90 s)" in text
    assert "Agent calls    at most 2 calls" in text


def test_git_status_failure_is_a_clean_error(monkeypatch, tmp_path, calls):
    not_a_repo = tmp_path / "plain"
    not_a_repo.mkdir()
    monkeypatch.chdir(not_a_repo)
    monkeypatch.setenv("SYNCMILL_REPO_ROOT", str(not_a_repo))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))

    result = _start(monkeypatch, ["--task", "t", "--dry-run"], ready=_ready("codex"))

    assert result.exit_code == 1
    assert "not a Git repository" in result.output
    assert subprocess.run(["git", "status"], cwd=not_a_repo, capture_output=True).returncode != 0


# ── two-candidate comparison (Room) ──────────────────────────────────────


def _doc(*rows):
    """A minimal `room compare --json` document for the latest round."""
    return {"room": {"room_id": "ROOM-1", "revision": 3}, "rounds": [{"candidates": [
        {"candidate_id": cid, "member_id": agent, "eligible": eligible,
         "not_eligible_reason": None if eligible else "quality gate failed",
         "gate": {"verdict": verdict}, "files_changed": ["calc.py"],
         "patch": {"sha256": f"sha-{cid}"}}
        for cid, agent, verdict, eligible in rows
    ]}]}


@pytest.fixture
def room(monkeypatch, calls):
    """A fake coordinator plus recorders for the room commands `start` invokes."""
    state = {"created": [], "rounds": [], "doc": _doc(
        ("CAND-A", "codex", "passed", True), ("CAND-B", "claude", "passed", True),
    ), "create_error": None, "selected": [], "config": SyncmillConfig(),
        "kept": [], "copies_made": []}

    class Coordinator:
        store = object()
        repo_root = "."

        def create(self, prompt, agent_ids):
            if state["create_error"]:
                raise cli_module.RoomError(state["create_error"])
            state["created"].append((prompt, list(agent_ids)))
            return {"id": "ROOM-1"}

        def kept_checkouts(self, room_id):
            return list(state["kept"])

        def run_round(self, room_id, prompt, lessons=()):
            state["rounds"].append((room_id, prompt))
            state["lessons"] = list(lessons)
            state["kept"].extend(state["copies_made"])

        def resumes_with_lesson_history(self, room_id, **kwargs):
            return False

        def select(self, room_id, candidate_id, **kwargs):
            state["selected"].append((room_id, candidate_id, kwargs))

        def close(self):
            pass

    # A real config (board off by default): `start` also holds the round to
    # the permission mode its screen showed.
    monkeypatch.setattr(
        cli_module, "_room_coordinator",
        lambda repo: (repo, state["config"], Coordinator()),
    )
    monkeypatch.setattr(cli_module, "build_room_comparison", lambda *a, **k: "comparison")
    monkeypatch.setattr(cli_module, "comparison_to_dict", lambda comparison: state["doc"])
    for name in ("diff", "select", "apply"):
        calls[f"room_{name}"] = []
    monkeypatch.setattr(cli_module.room_diff, "callback", lambda **k: calls["room_diff"].append(k))
    monkeypatch.setattr(cli_module.room_select, "callback", lambda **k: calls["room_select"].append(k))
    monkeypatch.setattr(cli_module.room_apply, "callback", lambda **k: calls["room_apply"].append(k))
    return state


def test_a_comparison_starts_nothing_when_the_permission_mode_changed_after_the_screen(
    monkeypatch, project, calls, room
):
    # The coordinator is built from a config loaded after the screen. One that
    # gives claude another mode than the screen showed creates no room.
    monkeypatch.setenv("SYNCMILL_ROOMS__ENABLED", "true")
    room["config"] = SyncmillConfig(claude={"permission_mode": "acceptEdits"})

    result = _start(
        monkeypatch, ["--task", "t", "-a", "codex", "-a", "claude", "--yes"],
        ready=_ready("codex", "claude"),
    )

    assert result.exit_code == 1
    assert "Permissions" not in result.output  # the screen showed no mode
    assert cli_module._PERMISSION_CHANGED in " ".join(result.output.split())
    assert room["created"] == [] and room["rounds"] == []


def test_a_comparison_whose_permission_mode_is_as_shown_runs(
    monkeypatch, project, calls, room
):
    monkeypatch.setenv("SYNCMILL_ROOMS__ENABLED", "true")
    monkeypatch.setenv("SYNCMILL_CLAUDE__PERMISSION_MODE", "acceptEdits")
    room["config"] = SyncmillConfig(claude={"permission_mode": "acceptEdits"})

    result = _start(
        monkeypatch, ["--task", "t", "-a", "codex", "-a", "claude", "--yes"],
        ready=_ready("codex", "claude"),
    )

    assert result.exit_code == 0, result.output
    assert (
        "  Permissions    claude runs with Claude Code's acceptEdits mode "
        "([claude] permission_mode)" in result.output
    )
    assert room["rounds"] == [("ROOM-1", None)]


def test_compare_without_a_terminal_shows_candidates_and_the_commands(
    monkeypatch, project, calls, room
):
    monkeypatch.setenv("SYNCMILL_ROOMS__ENABLED", "true")
    monkeypatch.setenv("SYNCMILL_GATE__COMMANDS", json.dumps(["make check"]))

    result = _start(monkeypatch, ["--task", "fix it", "--compare", "--yes"],
                    ready=_ready("codex", "claude"))

    assert result.exit_code == 0, result.output
    assert "Agent calls    at most 2 calls" in result.output
    assert room["created"] == [("fix it", ["codex", "claude"])]
    assert room["rounds"] == [("ROOM-1", None)]
    assert "  A  codex      verification passed" in result.output
    assert "Review: syncmill room diff CAND-A" in result.output
    assert "Select: syncmill room select ROOM-1 CAND-A" in result.output
    assert "Apply:  syncmill room apply ROOM-1 --verify" in result.output
    assert room["selected"] == calls["room_apply"] == []


def test_compare_says_where_a_rebuilt_checkout_was_copied(monkeypatch, project, calls, room):
    monkeypatch.setenv("SYNCMILL_ROOMS__ENABLED", "true")
    room["copies_made"] = ["/workspaces/room-ROOM-1-1/kept/codex-abc-1"]

    result = _start(monkeypatch, ["--task", "fix it", "--compare", "--yes"],
                    ready=_ready("codex", "claude"))

    assert result.exit_code == 0, result.output
    assert "The copy is in /workspaces/room-ROOM-1-1/kept/codex-abc-1" in result.output


def test_compare_at_a_terminal_picks_shows_and_applies(monkeypatch, project, calls, room):
    monkeypatch.setenv("SYNCMILL_ROOMS__ENABLED", "true")

    result = _start(
        monkeypatch, ["--task", "fix it"], ready=_ready("codex", "claude"), interactive=True,
        # compare; no verification; run; candidate B; show; apply
        input="2\n2\ny\nB\ny\ny\n",
    )

    assert result.exit_code == 0, result.output
    assert "Apply B to your repository? (unverified)" in result.output
    assert calls["room_diff"] == [{"candidate_id": "CAND-B", "repo": cli_module.Path(".")}]
    # bound to what was reviewed: the compared revision and B's patch digest
    assert room["selected"] == [("ROOM-1", "CAND-B", {
        "expected_revision": 3, "expected_patch_sha256": "sha-CAND-B", "surface": "cli",
    })]
    assert "Selected B (claude)." in result.output
    assert "Apply separately" not in result.output
    assert calls["room_apply"][0]["verify"] is False
    assert calls["run"] == []


def test_compare_with_three_ready_agents_lets_you_pick_the_pair(
    monkeypatch, project, calls, room
):
    monkeypatch.setenv("SYNCMILL_ROOMS__ENABLED", "true")

    result = _start(
        monkeypatch, ["--task", "t"], ready=_ready("codex", "claude", "kimi-code"),
        interactive=True, input="2\nclaude,kimi-code\n2\nn\n",  # ...then don't run
    )

    assert result.exit_code == 0, result.output
    assert "Agents         claude (timeout 45 min), kimi-code (timeout 45 min)" in result.output
    assert room["created"] == []


def test_rooms_off_are_turned_on_only_after_a_yes(monkeypatch, project, calls, room):
    result = _start(
        monkeypatch, ["--task", "t", "--compare"], ready=_ready("codex", "claude"),
        interactive=True, input="y\n2\ny\nq\n",  # turn on; no check; run; decide later
    )

    assert result.exit_code == 0, result.output
    assert "Comparing needs Rooms, which are off." in result.output
    text = toml_path().read_text()
    assert "[rooms]" in text and "enabled = true" in text
    assert "Details: syncmill room compare ROOM-1" in result.output


def test_declining_rooms_falls_back_to_one_agent(monkeypatch, project, calls, room):
    result = _start(
        monkeypatch, ["--task", "t", "--compare"], ready=_ready("codex", "claude"),
        interactive=True, input="n\n2\ny\nn\nn\n",  # no rooms; no check; run; no diff; no apply
    )

    assert result.exit_code == 0, result.output
    assert "Running one agent (codex) instead." in result.output
    assert [c["agent"] for c in calls["run"]] == ["codex"]
    assert room["created"] == [] and not toml_path().exists()


def test_rooms_off_without_a_terminal_is_a_clear_error(monkeypatch, project, calls, room):
    result = _start(monkeypatch, ["--task", "t", "--compare", "--yes"],
                    ready=_ready("codex", "claude"))

    assert result.exit_code == 1
    assert "Comparing needs Rooms, which are off" in result.output
    assert room["created"] == []


def test_dry_run_notes_that_rooms_would_be_turned_on(monkeypatch, project, calls, room):
    result = _start(monkeypatch, ["--task", "t", "--compare", "--dry-run"],
                    ready=_ready("codex", "claude"))

    assert result.exit_code == 0, result.output
    assert "Rooms are off: running this would first ask to turn them on" in result.output
    assert room["created"] == []


def test_no_eligible_candidate_says_so(monkeypatch, project, calls, room):
    monkeypatch.setenv("SYNCMILL_ROOMS__ENABLED", "true")
    room["doc"] = _doc(("CAND-A", "codex", "failed", False), ("CAND-B", "claude", "failed", False))

    result = _start(monkeypatch, ["--task", "t", "--compare"], ready=_ready("codex", "claude"),
                    interactive=True, input="2\ny\n")

    assert result.exit_code == 0, result.output
    assert "No candidate can be applied." in result.output
    assert "syncmill room close ROOM-1" in result.output
    assert room["selected"] == []


def test_a_room_error_is_a_clean_message(monkeypatch, project, calls, room):
    monkeypatch.setenv("SYNCMILL_ROOMS__ENABLED", "true")
    room["create_error"] = "project already has an active room"

    result = _start(monkeypatch, ["--task", "t", "--compare", "--yes"],
                    ready=_ready("codex", "claude"))

    assert result.exit_code == 1
    assert "Error: project already has an active room" in result.output


def test_start_runs_only_from_the_repository_root(monkeypatch, project, calls):
    sub = project / "src"
    sub.mkdir()
    monkeypatch.chdir(sub)

    result = _start(monkeypatch, ["--task", "t", "--dry-run"], ready=_ready("codex"))

    assert result.exit_code == 1
    assert f"Run syncmill start from the repository root: {project}" in result.output


def test_start_plan_and_candidate_lines_sanitize_control_characters(tmp_path):
    from syncmill.start import Candidate, candidate_lines

    plan = StartPlan(
        mode="single",
        agents=("codex\nforged",),
        timeouts=(60,),
        max_calls=1,
        gate_commands=("pytest\x1b[31m",),
        gate_scope="this run\ninjected",
        repository="/repo\nFakeLine",
        dirty=0,
        memory="local\r\nFake",
    )
    rendered = render_start_plan(plan)
    assert "\x1b" not in rendered
    assert "\\x0a" in rendered
    assert "FakeLine" in rendered and "\nFakeLine" not in rendered

    lines = candidate_lines([
        Candidate(
            label="A\nX",
            candidate_id="c1",
            agent_id="codex\x1b[2J",
            verdict="passed",
            eligible=False,
            reason="bad\nreason",
            files=("ok.py", "evil\nfile.py"),
        )
    ])
    assert len(lines) == 1
    assert "\n" not in lines[0]
    assert "\x1b" not in lines[0]
    assert "\\x0a" in lines[0]

    # Deeply nested package.json does not crash discover_gate_commands
    (tmp_path / "package.json").write_text("{" * 5000 + "}" * 5000, encoding="utf-8")
    assert discover_gate_commands(tmp_path) == []


# ── a verification command that cannot run here ──────────────────────────


def _only_programs(monkeypatch, *names):
    monkeypatch.setattr(
        start_module, "_find_program", lambda n: f"/stub/{n}" if n in names else None
    )


def _stub(directory, name):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    # Shell built-ins only: the tests narrow PATH, where `touch` is not found
    # and a started program would leave no trace.
    path.write_text('#!/bin/sh\n: > "${0%/*}/ran"\n')
    path.chmod(0o755)
    return path


def _assert_never_started(stub):
    """No trace yet, and starting it under the same PATH does leave one."""
    ran = stub.parent / "ran"
    assert not ran.exists()
    subprocess.run([str(stub)], check=True)
    assert ran.exists()


def test_a_suggestion_whose_program_is_missing_is_not_the_default(
    monkeypatch, project, calls
):
    (project / "pyproject.toml").write_text("pytest\n")
    (project / "Makefile").write_text("test:\n\ttrue\n")
    _only_programs(monkeypatch, "make")

    result = _start(
        monkeypatch, ["--task", "t"], ready=_ready("codex"), interactive=True,
        input="\nn\nn\n",  # Enter takes the default; don't save; don't run
    )

    assert result.exit_code == 0, result.output
    assert (
        "1) python -m pytest -q   <- pyproject.toml"
        "  (may not run: python was not found on PATH)"
    ) in result.output
    assert "2) make test   <- Makefile\n" in result.output
    assert "Verification   make test  (this run only, not saved)" in result.output
    assert "Use it anyway?" not in result.output


def test_with_no_runnable_suggestion_the_default_is_typing_a_command(
    monkeypatch, project, calls
):
    (project / "pyproject.toml").write_text("pytest\n")
    (project / "uv.lock").write_text("version = 1\n")
    _only_programs(monkeypatch, "uv")

    result = _start(
        monkeypatch, ["--task", "t"], ready=_ready("codex"), interactive=True,
        input="\nuv run --locked python -m pytest -q\nn\nn\n",
    )

    assert result.exit_code == 0, result.output
    assert "e.g. uv run --locked python -m pytest -q)" in result.output
    assert "Verification   uv run --locked python -m pytest -q  (this run" in result.output


def test_a_declined_command_returns_to_the_menu_and_is_not_used(
    monkeypatch, project, calls
):
    (project / "pyproject.toml").write_text("pytest\n")
    _only_programs(monkeypatch, "make")

    replaced = _start(
        # --yes answers "Run it?" only, not this question
        monkeypatch, ["--task", "t", "--yes"], ready=_ready("codex"), interactive=True,
        # suggestion, declined; typed, declined; typed, saved; no diff; no apply
        input="1\nn\n2\nnope\nn\n2\nmake check\ny\nn\nn\n",
    )

    assert replaced.exit_code == 0, replaced.output
    assert replaced.output.count("Use it anyway?") == 2
    assert "This command may not run: nope was not found on PATH." in replaced.output
    assert load_config_at(toml_path()).gate.commands == ["make check"]
    assert len(calls["run"]) == 1


def test_declining_then_skipping_runs_without_verification(monkeypatch, project, calls):
    (project / "pyproject.toml").write_text("pytest\n")
    _only_programs(monkeypatch)

    result = _start(
        monkeypatch, ["--task", "t"], ready=_ready("codex"), interactive=True,
        input="1\nn\n3\ny\nn\nn\n",
    )

    assert result.exit_code == 0, result.output
    assert "Verification   none" in result.output
    assert not toml_path().exists()
    assert calls["run"][0]["gate_env"] is None


def test_a_command_can_be_used_anyway_and_the_screen_still_warns(
    monkeypatch, project, calls
):
    _only_programs(monkeypatch)

    result = _start(
        monkeypatch, ["--task", "t"], ready=_ready("codex"), interactive=True,
        input="1\nlater\ny\nn\ny\nn\nn\n",
    )

    assert result.exit_code == 0, result.output
    assert "warning: later: later was not found on PATH" in result.output
    assert json.loads(calls["run"][0]["gate_env"]) == ["later"]


@pytest.mark.parametrize("blank", ["", "   "])
def test_a_blank_command_returns_to_the_menu(monkeypatch, project, calls, blank):
    result = _start(
        monkeypatch, ["--task", "t"], ready=_ready("codex"), interactive=True,
        input=f"1\n{blank}\n2\nn\n",
    )

    assert result.exit_code == 0, result.output
    assert result.output.count("How should each result be verified?") == 2
    assert "Verification   none" in result.output


@pytest.mark.parametrize("flag, runs", [("--dry-run", 0), ("--yes", 1)])
def test_a_configured_gate_that_cannot_run_warns_and_does_not_block(
    monkeypatch, project, calls, flag, runs
):
    toml_path().write_text('[gate]\ncommands = ["make test", "absent --all"]\n')
    _only_programs(monkeypatch, "make")

    result = _start(monkeypatch, ["--task", "t", flag], ready=_ready("codex"))

    assert result.exit_code == 0, result.output
    assert "warning: absent --all: absent was not found on PATH" in result.output
    assert "warning: make" not in result.output
    assert len(calls["run"]) == runs


def test_problem_looks_programs_up_on_path_without_starting_them(tmp_path, monkeypatch):
    check = _stub(tmp_path / "bin", "check")
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))

    assert gate_command_problem("check --all") is None
    assert gate_command_problem("absent") == "absent was not found on PATH"
    _assert_never_started(check)


@pytest.mark.parametrize("path", ["rel:/nowhere", "/nowhere:", ""])
def test_problem_is_unknown_when_path_looks_into_the_worktree(monkeypatch, path):
    monkeypatch.setenv("PATH", path)
    assert gate_command_problem("absent") is None


def test_problem_reads_the_command_line(monkeypatch):
    monkeypatch.setenv("PATH", "/nowhere")
    assert gate_command_problem("./made-by-the-agent.sh") is None
    assert "cannot be parsed" in gate_command_problem("sh 'open")
    assert gate_command_problem("  ") == "it is empty"
    assert "\x1b" not in gate_command_problem("bad\x1b[31m")


def test_problem_names_syncmills_own_python_without_pytest(tmp_path, monkeypatch):
    own, other = tmp_path / "own", tmp_path / "other"
    own_python = _stub(own / "bin", "python")
    _stub(other / "bin", "python")
    # Found on the import path but never imported: its body would raise.
    (tmp_path / "mods" / "pytest").mkdir(parents=True)
    (tmp_path / "mods" / "pytest" / "__init__.py").write_text("raise SystemExit(3)\n")
    monkeypatch.setattr(sys, "prefix", str(own))
    monkeypatch.setattr(sys, "base_prefix", "/base")
    monkeypatch.setenv("PATH", str(own / "bin"))
    command = "python -m pytest -q"

    with monkeypatch.context() as patch:
        patch.delitem(sys.modules, "pytest")
        patch.setattr(sys, "path", [str(tmp_path / "empty")])
        assert "has no pytest" in gate_command_problem(command)
        assert gate_command_problem("python -m unittest") is None
        # Settled by the first directory, whatever a later relative entry holds.
        patch.setenv("PATH", f"{own / 'bin'}:.")
        assert "has no pytest" in gate_command_problem(command)
        patch.setenv("PATH", f".:{own / 'bin'}")
        assert gate_command_problem(command) is None
        patch.setenv("PATH", str(own / "bin"))
        patch.setattr(sys, "path", [str(tmp_path / "mods")])
        assert gate_command_problem(command) is None
        patch.setattr(sys, "path", [str(tmp_path / "empty")])
        patch.setenv("PATH", str(other / "bin"))
        assert gate_command_problem(command) is None
        patch.setenv("PATH", str(own / "bin"))
        patch.setattr(sys, "base_prefix", str(own))  # not a virtual environment
        assert gate_command_problem(command) is None

    def no_spec(name):
        raise ValueError("pytest.__spec__ is None")

    monkeypatch.setattr(start_module.importlib.util, "find_spec", no_spec)
    assert gate_command_problem(command) is None
    _assert_never_started(own_python)


@pytest.mark.parametrize(
    "lock, uv", [("file", True), (None, False), ("dir", False), ("link", False), ("case", False)]
)
def test_the_typed_example_follows_a_real_uv_lock(tmp_path, lock, uv):
    (tmp_path / "pyproject.toml").write_text("pytest\n")
    if lock == "file":
        (tmp_path / "uv.lock").write_text("version = 1\n")
    elif lock == "dir":
        (tmp_path / "uv.lock").mkdir()
    elif lock == "link":
        (tmp_path / "real").write_text("version = 1\n")
        (tmp_path / "uv.lock").symlink_to(tmp_path / "real")
    elif lock == "case":
        (tmp_path / "UV.LOCK").write_text("version = 1\n")

    assert example_gate_command(tmp_path) == (
        "uv run --locked python -m pytest -q" if uv else "python -m pytest -q"
    )
    # never a numbered suggestion
    assert [s.command for s in discover_gate_commands(tmp_path)] == ["python -m pytest -q"]
