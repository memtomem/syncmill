"""SyncmillConfig env overrides + agent_config()."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from syncmill.config import (
    AgentConfig,
    BoardConfig,
    MonitorConfig,
    SyncmillConfig,
    TraceConfig,
    TuiConfig,
    apply_team,
    resolve_goal_team,
)


def test_defaults():
    c = SyncmillConfig()
    assert c.agent_priority == ["claude", "codex", "kimi-code"]
    assert c.default_strategy == "route"
    assert c.repo_root == "."
    assert c.memory.backend == "memtomem"
    assert c.memory.db_path == "~/.memtomem/memtomem.db"
    assert c.memory.memory_dir is None
    assert c.memory.mem0.data_dir == "~/.syncmill/mem0"
    assert c.memory.mem0.telemetry is False
    assert c.memory.mem0.config == {}
    assert c.memory.langgraph.db_path == "~/.syncmill/langgraph.db"
    assert c.claude.enabled is True
    assert c.claude.timeout_seconds == 2700
    assert c.claude.max_turns is None
    assert c.tui.state_dir == "~/.syncmill/tui"
    assert c.tui.keep_jobs == 20
    assert c.tui.log_max_bytes == 10 * 1024 * 1024


def test_nested_configs_ignore_unprefixed_environment(monkeypatch):
    monkeypatch.setenv("ENABLED", "true")
    monkeypatch.setenv("DB_PATH", "/tmp/ambient-board.db")
    monkeypatch.setenv("STATE_DIR", "/tmp/ambient-tui")
    monkeypatch.setenv("KEEP_JOBS", "1")
    monkeypatch.setenv("TIMEOUT_SECONDS", "1")

    config = SyncmillConfig()
    assert config.board == BoardConfig()
    assert config.tui == TuiConfig()
    assert config.monitor == MonitorConfig()
    assert AgentConfig().timeout_seconds == 2700


def test_prefixed_nested_environment_still_wins(monkeypatch):
    monkeypatch.setenv("STATE_DIR", "/tmp/ambient-tui")
    monkeypatch.setenv("KEEP_JOBS", "1")
    monkeypatch.setenv("SYNCMILL_TUI__KEEP_JOBS", "7")
    config = SyncmillConfig(tui={"state_dir": "/explicit/tui"})
    assert config.tui.state_dir == "/explicit/tui"
    assert config.tui.keep_jobs == 7


def test_gate_defaults_disabled():
    # no commands by default → gating off, so default behavior is unchanged
    c = SyncmillConfig()
    assert c.gate.commands == []
    assert c.gate.timeout_seconds == 300


def test_gate_env_override(monkeypatch):
    monkeypatch.setenv("SYNCMILL_GATE__COMMANDS", '["pytest -q", "ruff check ."]')
    monkeypatch.setenv("SYNCMILL_GATE__TIMEOUT_SECONDS", "120")
    c = SyncmillConfig()
    assert c.gate.commands == ["pytest -q", "ruff check ."]
    assert c.gate.timeout_seconds == 120


def test_gate_env_allowlist_is_unset_by_default_and_distinct_from_empty(monkeypatch):
    assert SyncmillConfig().gate.env_allowlist is None
    monkeypatch.setenv("SYNCMILL_GATE__ENV_ALLOWLIST", "[]")
    assert SyncmillConfig().gate.env_allowlist == []
    monkeypatch.setenv("SYNCMILL_GATE__ENV_ALLOWLIST", '["UV_INDEX_URL"]')
    assert SyncmillConfig().gate.env_allowlist == ["UV_INDEX_URL"]


@pytest.mark.parametrize(
    ("names", "message"),
    [(["AWS_*"], "must be exact environment names"),
     (["A-B"], "must be exact environment names"),
     (["TOKEN", "TOKEN"], "must be unique")],
)
def test_gate_env_allowlist_takes_exact_unique_names(names, message):
    with pytest.raises(ValidationError, match=f"env_allowlist entries {message}"):
        SyncmillConfig(gate={"env_allowlist": names})


def test_breaker_defaults_disabled():
    # disabled by default → behavior unchanged out of the box
    c = SyncmillConfig()
    assert c.breaker.enabled is False
    assert c.breaker.failure_threshold == 3
    assert c.breaker.cooldown_seconds == 300
    assert c.breaker.state_path == "~/.syncmill/breaker.json"


def test_breaker_env_override(monkeypatch):
    monkeypatch.setenv("SYNCMILL_BREAKER__ENABLED", "true")
    monkeypatch.setenv("SYNCMILL_BREAKER__FAILURE_THRESHOLD", "5")
    monkeypatch.setenv("SYNCMILL_BREAKER__COOLDOWN_SECONDS", "60")
    monkeypatch.setenv("SYNCMILL_BREAKER__STATE_PATH", "/tmp/x.json")
    c = SyncmillConfig()
    assert c.breaker.enabled is True
    assert c.breaker.failure_threshold == 5
    assert c.breaker.cooldown_seconds == 60
    assert c.breaker.state_path == "/tmp/x.json"


def test_breaker_rejects_nonpositive_threshold(monkeypatch):
    monkeypatch.setenv("SYNCMILL_BREAKER__FAILURE_THRESHOLD", "0")
    with pytest.raises(ValidationError):
        SyncmillConfig()


def test_breaker_rejects_negative_cooldown(monkeypatch):
    monkeypatch.setenv("SYNCMILL_BREAKER__COOLDOWN_SECONDS", "-1")
    with pytest.raises(ValidationError):
        SyncmillConfig()


def test_council_defaults():
    c = SyncmillConfig()
    assert c.council.rounds == 1


def test_council_env_override(monkeypatch):
    monkeypatch.setenv("SYNCMILL_COUNCIL__ROUNDS", "3")
    c = SyncmillConfig()
    assert c.council.rounds == 3


def test_council_rejects_nonpositive_rounds(monkeypatch):
    monkeypatch.setenv("SYNCMILL_COUNCIL__ROUNDS", "0")
    with pytest.raises(ValidationError):
        SyncmillConfig()


def test_decompose_defaults():
    c = SyncmillConfig()
    assert c.decompose.max_subtasks == 8


def test_decompose_env_override(monkeypatch):
    monkeypatch.setenv("SYNCMILL_DECOMPOSE__MAX_SUBTASKS", "6")
    c = SyncmillConfig()
    assert c.decompose.max_subtasks == 6


def test_decompose_rejects_nonpositive_max_subtasks(monkeypatch):
    monkeypatch.setenv("SYNCMILL_DECOMPOSE__MAX_SUBTASKS", "0")
    with pytest.raises(ValidationError):
        SyncmillConfig()


def test_capabilities_defaults_disabled():
    # empty map by default → matcher disabled, ordering unchanged out of the box
    c = SyncmillConfig()
    assert c.capabilities.agents == {}


def test_capabilities_env_override(monkeypatch):
    # JSON object string, decoded like SYNCMILL_GATE__COMMANDS; a hyphenated agent
    # id is a verbatim key (no underscore mapping).
    monkeypatch.setenv(
        "SYNCMILL_CAPABILITIES__AGENTS",
        '{"codex": ["python", "refactor"], "kimi-code": ["rust"]}',
    )
    c = SyncmillConfig()
    assert c.capabilities.agents == {
        "codex": ["python", "refactor"],
        "kimi-code": ["rust"],
    }


def test_env_override_scalar(monkeypatch):
    monkeypatch.setenv("SYNCMILL_REPO_ROOT", "/srv/work")
    monkeypatch.setenv("SYNCMILL_DEFAULT_STRATEGY", "route")
    c = SyncmillConfig()
    assert c.repo_root == "/srv/work"


def test_env_override_priority_list(monkeypatch):
    monkeypatch.setenv("SYNCMILL_AGENT_PRIORITY", '["codex","claude"]')
    c = SyncmillConfig()
    assert c.agent_priority == ["codex", "claude"]


def test_env_override_nested_delimiter(monkeypatch):
    monkeypatch.setenv("SYNCMILL_CLAUDE__ENABLED", "false")
    monkeypatch.setenv("SYNCMILL_CLAUDE__TIMEOUT_SECONDS", "42")
    c = SyncmillConfig()
    assert c.claude.enabled is False
    assert c.claude.timeout_seconds == 42


def test_memory_backend_env_and_invalid_value(monkeypatch):
    monkeypatch.setenv("SYNCMILL_MEMORY__BACKEND", "memtomem")
    monkeypatch.setenv("SYNCMILL_MEMORY__DB_PATH", "/tmp/isolated.db")
    monkeypatch.setenv("SYNCMILL_MEMORY__MEMORY_DIR", "/tmp/isolated-memories")
    memory = SyncmillConfig().memory
    assert memory.backend == "memtomem"
    assert memory.db_path == "/tmp/isolated.db"
    assert memory.memory_dir == "/tmp/isolated-memories"

    monkeypatch.setenv("SYNCMILL_MEMORY__BACKEND", "typo")
    with pytest.raises(ValidationError):
        SyncmillConfig()


def test_mem0_backend_env_nested_config(monkeypatch):
    monkeypatch.setenv("SYNCMILL_MEMORY__BACKEND", "mem0")
    monkeypatch.setenv("SYNCMILL_MEMORY__MEM0__DATA_DIR", "/tmp/mem0")
    monkeypatch.setenv("SYNCMILL_MEMORY__MEM0__TELEMETRY", "true")
    monkeypatch.setenv(
        "SYNCMILL_MEMORY__MEM0__CONFIG",
        '{"embedder":{"provider":"fastembed","config":{"model":"x","embedding_dims":8}}}',
    )
    memory = SyncmillConfig().memory
    assert memory.backend == "mem0"
    assert memory.mem0.data_dir == "/tmp/mem0"
    assert memory.mem0.telemetry is True
    assert memory.mem0.config["embedder"]["config"]["embedding_dims"] == 8


def test_langgraph_backend_env_nested_config(monkeypatch):
    monkeypatch.setenv("SYNCMILL_MEMORY__BACKEND", "langgraph")
    monkeypatch.setenv("SYNCMILL_MEMORY__LANGGRAPH__DB_PATH", "/tmp/langgraph.db")
    memory = SyncmillConfig().memory
    assert memory.backend == "langgraph"
    assert memory.langgraph.db_path == "/tmp/langgraph.db"


def test_agent_config_returns_subconfig():
    c = SyncmillConfig()
    assert c.agent_config("claude") is c.claude
    assert c.agent_config("codex") is c.codex


def test_agent_config_hyphenated_id_maps_to_underscore_field():
    # `kimi-code` isn't a valid Python identifier; its config field is `kimi_code`.
    c = SyncmillConfig()
    assert c.agent_config("kimi-code") is c.kimi_code


def test_env_override_hyphenated_agent_nested(monkeypatch):
    # the env var uses the underscore field name: SYNCMILL_KIMI_CODE__...
    monkeypatch.setenv("SYNCMILL_KIMI_CODE__TIMEOUT_SECONDS", "123")
    monkeypatch.setenv("SYNCMILL_KIMI_CODE__ENABLED", "false")
    c = SyncmillConfig()
    assert c.kimi_code.timeout_seconds == 123
    assert c.kimi_code.enabled is False


def test_agent_config_unknown_returns_default():
    c = SyncmillConfig()
    cfg = c.agent_config("nope")
    assert isinstance(cfg, AgentConfig)
    assert cfg.enabled is True


# ── [claude] permission_mode ─────────────────────────────────────────────


def test_claude_permission_mode_is_unset_by_default_and_takes_the_one_value(monkeypatch):
    assert SyncmillConfig().claude.permission_mode is None
    assert AgentConfig().permission_mode is None
    set_by_kwarg = SyncmillConfig(claude={"permission_mode": "acceptEdits"})
    assert set_by_kwarg.claude.permission_mode == "acceptEdits"

    monkeypatch.setenv("SYNCMILL_CLAUDE__PERMISSION_MODE", "acceptEdits")
    assert SyncmillConfig().claude.permission_mode == "acceptEdits"


@pytest.mark.parametrize(
    "value", ["acceptedits", "bypassPermissions", "auto", "plan", "manual", "", "  "]
)
def test_any_other_permission_mode_is_refused_at_load(value):
    # A typo must fail here: at the CLI it would fail every claude attempt and,
    # under route, fall back to the next agent without a word.
    with pytest.raises(ValidationError):
        SyncmillConfig(claude={"permission_mode": value})


def test_an_empty_environment_value_is_refused_not_read_as_unset(monkeypatch):
    monkeypatch.setenv("SYNCMILL_CLAUDE__PERMISSION_MODE", "")
    with pytest.raises(ValidationError):
        SyncmillConfig()


@pytest.mark.parametrize("table", ["codex", "kimi_code"])
def test_permission_mode_on_another_agents_table_is_refused(table):
    with pytest.raises(ValidationError, match=r"only \[claude\] takes one"):
        SyncmillConfig(**{table: {"permission_mode": "acceptEdits"}})


def test_permission_mode_is_read_from_the_file(tmp_path, monkeypatch):
    _use_toml(tmp_path, monkeypatch, '[claude]\npermission_mode = "acceptEdits"\n')
    assert SyncmillConfig().claude.permission_mode == "acceptEdits"


def test_the_environment_outranks_the_file_even_with_an_explicit_null(
    tmp_path, monkeypatch
):
    # The ordinary source order (env > toml), stated here because `start` must
    # not offer to save a key the file already holds: see test_start.py.
    _use_toml(tmp_path, monkeypatch, '[claude]\npermission_mode = "acceptEdits"\n')
    monkeypatch.setenv("SYNCMILL_CLAUDE", '{"permission_mode": null}')
    assert SyncmillConfig().claude.permission_mode is None


# ── syncmill.toml (#11) ────────────────────────────────────────────────────


def _use_toml(tmp_path, monkeypatch, body: str):
    """Write a syncmill.toml and point the config's toml source straight at it
    (absolute path), overriding the autouse ``isolate_toml_discovery`` default.

    This exercises ``TomlConfigSettingsSource`` with no cwd dependence — the real
    cwd-relative *discovery* of the shipped ``toml_file="syncmill.toml"`` is
    covered separately by ``test_toml_discovered_relative_to_cwd``."""
    p = tmp_path / "syncmill.toml"
    p.write_text(body)
    monkeypatch.setitem(SyncmillConfig.model_config, "toml_file", str(p))
    return p


def test_toml_absent_uses_defaults():
    # no file present (autouse isolate_toml_discovery points at an absent path):
    # must not crash and yields plain defaults
    c = SyncmillConfig()
    assert c.default_strategy == "route"
    assert c.repo_root == "."
    assert c.agent_priority == ["claude", "codex", "kimi-code"]


def test_memory_backend_toml(tmp_path, monkeypatch):
    _use_toml(tmp_path, monkeypatch, '[memory]\nbackend = "memtomem"\n')
    assert SyncmillConfig().memory.backend == "memtomem"


def test_mem0_backend_toml_and_env_override(tmp_path, monkeypatch):
    _use_toml(
        tmp_path,
        monkeypatch,
        """
[memory]
backend = "mem0"

[memory.mem0]
data_dir = "/toml/mem0"
telemetry = false

[memory.mem0.config.vector_store]
provider = "qdrant"
""",
    )
    monkeypatch.setenv("SYNCMILL_MEMORY__MEM0__DATA_DIR", "/env/mem0")
    memory = SyncmillConfig().memory
    assert memory.backend == "mem0"
    assert memory.mem0.data_dir == "/env/mem0"
    assert memory.mem0.config["vector_store"]["provider"] == "qdrant"


def test_langgraph_backend_toml_and_env_override(tmp_path, monkeypatch):
    _use_toml(
        tmp_path,
        monkeypatch,
        '[memory]\nbackend = "langgraph"\n\n[memory.langgraph]\n'
        'db_path = "/toml/langgraph.db"\n',
    )
    monkeypatch.setenv(
        "SYNCMILL_MEMORY__LANGGRAPH__DB_PATH", "/env/langgraph.db"
    )
    memory = SyncmillConfig().memory
    assert memory.backend == "langgraph"
    assert memory.langgraph.db_path == "/env/langgraph.db"


def test_toml_discovered_relative_to_cwd(tmp_path, monkeypatch):
    # the shipped default is cwd-relative discovery of "syncmill.toml"; prove that
    # real path works (the other tests point toml_file at an absolute file).
    monkeypatch.setitem(SyncmillConfig.model_config, "toml_file", "syncmill.toml")
    (tmp_path / "syncmill.toml").write_text('default_strategy = "compete"\n')
    monkeypatch.chdir(tmp_path)
    assert SyncmillConfig().default_strategy == "compete"


def test_toml_loaded(tmp_path, monkeypatch):
    _use_toml(
        tmp_path,
        monkeypatch,
        """
agent_priority = ["codex", "claude"]
default_strategy = "compete"
repo_root = "/srv/project"

[claude]
enabled = false
timeout_seconds = 600

[gate]
commands = ["pytest -q", "ruff check ."]

[breaker]
enabled = true
failure_threshold = 5
cooldown_seconds = 60

[council]
rounds = 2

[capabilities.agents]
codex = ["python", "refactor"]
kimi-code = ["rust"]
""",
    )
    c = SyncmillConfig()
    assert c.agent_priority == ["codex", "claude"]
    assert c.default_strategy == "compete"
    assert c.repo_root == "/srv/project"
    assert c.claude.enabled is False
    assert c.claude.timeout_seconds == 600
    assert c.gate.commands == ["pytest -q", "ruff check ."]
    assert c.council.rounds == 2
    # breaker is the only sub-config with field validators — confirm it loads
    assert c.breaker.enabled is True
    assert c.breaker.failure_threshold == 5
    assert c.breaker.cooldown_seconds == 60
    # capabilities are keyed by the REAL agent id — hyphen kept verbatim
    assert c.capabilities.agents == {
        "codex": ["python", "refactor"],
        "kimi-code": ["rust"],
    }


def test_toml_breaker_invalid_rejected(tmp_path, monkeypatch):
    # a constrained field (failure_threshold ge=1) is validated through the toml
    # source too, not just the env layer
    _use_toml(tmp_path, monkeypatch, "[breaker]\nfailure_threshold = 0\n")
    with pytest.raises(ValidationError):
        SyncmillConfig()


def test_env_overrides_toml(tmp_path, monkeypatch):
    # the documented invariant: env > file. And nested tables deep-merge across
    # sources, so overriding ONE nested field via env leaves the rest from the
    # file intact (claude.enabled survives while timeout comes from env).
    _use_toml(
        tmp_path,
        monkeypatch,
        """
default_strategy = "compete"

[claude]
enabled = false
timeout_seconds = 600
""",
    )
    monkeypatch.setenv("SYNCMILL_DEFAULT_STRATEGY", "route")
    monkeypatch.setenv("SYNCMILL_CLAUDE__TIMEOUT_SECONDS", "42")
    c = SyncmillConfig()
    assert c.default_strategy == "route"  # env wins over file
    assert c.claude.timeout_seconds == 42  # env wins over file
    assert c.claude.enabled is False  # untouched file value deep-merges through


def test_env_capabilities_deep_merge_with_toml(tmp_path, monkeypatch):
    # the capability MAP also deep-merges across sources: a partial env override
    # adds/overrides keys rather than replacing the whole toml map. Pin this so a
    # future pydantic-settings change to merge-vs-replace can't silently reroute
    # capability matching.
    _use_toml(
        tmp_path,
        monkeypatch,
        """
[capabilities.agents]
codex = ["python"]
kimi-code = ["rust"]
""",
    )
    monkeypatch.setenv(
        "SYNCMILL_CAPABILITIES__AGENTS", '{"codex": ["go"], "claude": ["docs"]}'
    )
    c = SyncmillConfig()
    assert c.capabilities.agents == {
        "codex": ["go"],  # env overrides this key
        "kimi-code": ["rust"],  # file-only key survives the merge
        "claude": ["docs"],  # env-only key added
    }


def test_init_kwarg_overrides_toml(tmp_path, monkeypatch):
    # explicit constructor kwargs (programmatic use / tests) sit above both env
    # and the file. The CLI does NOT use this path — it mutates the built config
    # post-construction (see test_cli.py) — but the precedence still holds.
    _use_toml(tmp_path, monkeypatch, 'default_strategy = "compete"\n')
    c = SyncmillConfig(default_strategy="pipeline")
    assert c.default_strategy == "pipeline"


def test_toml_unknown_toplevel_key_rejected(tmp_path, monkeypatch):
    # a typo'd top-level key fails loudly rather than being silently ignored
    _use_toml(tmp_path, monkeypatch, 'defualt_strategy = "compete"\n')
    with pytest.raises(ValidationError):
        SyncmillConfig()


def test_toml_kimi_code_table_uses_underscore_field(tmp_path, monkeypatch):
    # per-agent table is keyed by the FIELD name (underscore), mirroring the
    # SYNCMILL_KIMI_CODE__ env prefix — not the hyphenated agent id.
    _use_toml(
        tmp_path,
        monkeypatch,
        """
[kimi_code]
timeout_seconds = 123
enabled = false
""",
    )
    c = SyncmillConfig()
    assert c.kimi_code.timeout_seconds == 123
    assert c.kimi_code.enabled is False


# ── teams (Phase 4) ────────────────────────────────────────────────────────


def test_teams_defaults_empty():
    # no teams by default → nothing selectable, behavior unchanged out of the box
    c = SyncmillConfig()
    assert c.teams == {}


def test_teams_toml_loaded(tmp_path, monkeypatch):
    # [teams.<name>] table name is the VERBATIM team name (hyphens kept, like
    # [capabilities.agents] keys); capabilities inside are keyed by the real
    # agent id too.
    _use_toml(
        tmp_path,
        monkeypatch,
        """
[teams.python-team]
agents = ["codex", "claude"]
strategy = "compete"
goals = ["backend", "api"]

[teams.python-team.capabilities]
codex = ["python"]
kimi-code = ["rust"]
""",
    )
    c = SyncmillConfig()
    team = c.teams["python-team"]
    assert team.agents == ["codex", "claude"]  # order preserved
    assert team.strategy == "compete"
    assert team.goals == ["backend", "api"]
    assert team.capabilities == {"codex": ["python"], "kimi-code": ["rust"]}


def test_teams_optional_fields_default(tmp_path, monkeypatch):
    _use_toml(tmp_path, monkeypatch, '[teams.t]\nagents = ["claude"]\n')
    team = SyncmillConfig().teams["t"]
    assert team.capabilities == {}
    assert team.strategy is None
    assert team.goals == []


def test_teams_env_override(monkeypatch):
    # dict root field → JSON object env form (like SYNCMILL_CAPABILITIES__AGENTS)
    monkeypatch.setenv(
        "SYNCMILL_TEAMS",
        '{"rust-team": {"agents": ["kimi-code"], "goals": ["porting"]}}',
    )
    c = SyncmillConfig()
    assert c.teams["rust-team"].agents == ["kimi-code"]
    assert c.teams["rust-team"].goals == ["porting"]


def test_teams_env_deep_merge_with_toml(tmp_path, monkeypatch):
    # env teams deep-merge with toml teams: an env-only team is added while the
    # file-only team survives (the capabilities-map merge precedent).
    _use_toml(tmp_path, monkeypatch, '[teams.python-team]\nagents = ["codex"]\n')
    monkeypatch.setenv("SYNCMILL_TEAMS", '{"rust-team": {"agents": ["kimi-code"]}}')
    c = SyncmillConfig()
    assert set(c.teams) == {"python-team", "rust-team"}


def test_teams_unknown_subkey_ignored(tmp_path, monkeypatch):
    # sub-tables stay lenient (extra="ignore"), like every other nested table
    _use_toml(
        tmp_path, monkeypatch, '[teams.t]\nagents = ["claude"]\nnot_a_field = 1\n'
    )
    assert SyncmillConfig().teams["t"].agents == ["claude"]


@pytest.mark.parametrize(
    "teams_json",
    [
        '{"t": {"agents": []}}',  # empty agents
        '{"t": {}}',  # missing agents
        '{"t": {"agents": ["claude", "claude"]}}',  # duplicate agent
        '{"t": {"agents": [""]}}',  # empty agent string
        '{"t": {"agents": ["claude"], "goals": [""]}}',  # empty goal string
        '{"t": {"agents": ["claude"], "goals": ["g", "g"]}}',  # duplicate goal
        '{"": {"agents": ["claude"]}}',  # empty team name
    ],
)
def test_teams_structurally_invalid_rejected(monkeypatch, teams_json):
    monkeypatch.setenv("SYNCMILL_TEAMS", teams_json)
    with pytest.raises(ValidationError):
        SyncmillConfig()


def test_teams_duplicate_goal_across_teams_rejected(monkeypatch):
    # a goal owned by two teams would make --goal team selection depend on dict
    # insertion order — rejected hard, naming both teams and the goal
    monkeypatch.setenv(
        "SYNCMILL_TEAMS",
        '{"a-team": {"agents": ["claude"], "goals": ["auth"]},'
        ' "b-team": {"agents": ["codex"], "goals": ["auth"]}}',
    )
    with pytest.raises(ValidationError) as exc_info:
        SyncmillConfig()
    msg = str(exc_info.value)
    assert "a-team" in msg and "b-team" in msg and "auth" in msg


def test_apply_team_overlays_all_three_fields(monkeypatch):
    monkeypatch.setenv(
        "SYNCMILL_TEAMS",
        '{"t": {"agents": ["kimi-code", "codex"], "strategy": "compete",'
        ' "capabilities": {"kimi-code": ["rust"]}}}',
    )
    c = SyncmillConfig()
    team = apply_team(c, "t")
    assert c.agent_priority == ["kimi-code", "codex"]
    assert c.capabilities.agents == {"kimi-code": ["rust"]}
    assert c.default_strategy == "compete"
    assert team is c.teams["t"]


def test_apply_team_unset_fields_keep_globals(monkeypatch):
    # a profile without strategy/capabilities keeps the resolved global values
    monkeypatch.setenv("SYNCMILL_DEFAULT_STRATEGY", "pipeline")
    monkeypatch.setenv(
        "SYNCMILL_CAPABILITIES__AGENTS", '{"codex": ["python"]}'
    )
    monkeypatch.setenv("SYNCMILL_TEAMS", '{"t": {"agents": ["codex"]}}')
    c = SyncmillConfig()
    apply_team(c, "t")
    assert c.agent_priority == ["codex"]
    assert c.default_strategy == "pipeline"  # kept
    assert c.capabilities.agents == {"codex": ["python"]}  # kept


def test_apply_team_unknown_name_raises_keyerror():
    with pytest.raises(KeyError):
        apply_team(SyncmillConfig(), "nope")


def test_resolve_goal_team(monkeypatch):
    monkeypatch.setenv(
        "SYNCMILL_TEAMS",
        '{"t": {"agents": ["claude"], "goals": ["auth", "billing"]}}',
    )
    c = SyncmillConfig()
    assert resolve_goal_team(c, "auth") == "t"
    assert resolve_goal_team(c, "billing") == "t"
    assert resolve_goal_team(c, "other") is None


def test_resolve_goal_team_no_teams():
    assert resolve_goal_team(SyncmillConfig(), "auth") is None


# ── default_team (P3 TEAM pane) ────────────────────────────────────────────


def test_default_team_defaults_none():
    assert SyncmillConfig().default_team is None


def test_default_team_toml_loaded(tmp_path, monkeypatch):
    _use_toml(
        tmp_path,
        monkeypatch,
        'default_team = "python-team"\n\n[teams.python-team]\nagents = ["codex"]\n',
    )
    assert SyncmillConfig().default_team == "python-team"


def test_default_team_env_beats_toml(tmp_path, monkeypatch):
    _use_toml(tmp_path, monkeypatch, 'default_team = "file-team"\n')
    monkeypatch.setenv("SYNCMILL_DEFAULT_TEAM", "env-team")
    assert SyncmillConfig().default_team == "env-team"


def test_default_team_dangling_does_not_fail_construction():
    # deliberately NOT validated against `teams` at construction — a dangling
    # value must not brick every command including its own fix
    # (`team use --clear`); the apply sites raise the clean error instead.
    c = SyncmillConfig(default_team="no-such-team")
    assert c.default_team == "no-such-team"
    assert c.teams == {}


# ── monitor (#16) ──────────────────────────────────────────────────────────


def test_monitor_defaults_disabled():
    c = SyncmillConfig()
    assert c.monitor.enabled is False
    assert c.monitor.session_prefix == "syncmill"


def test_monitor_env_override(monkeypatch):
    monkeypatch.setenv("SYNCMILL_MONITOR__ENABLED", "true")
    monkeypatch.setenv("SYNCMILL_MONITOR__SESSION_PREFIX", "mill")
    c = SyncmillConfig()
    assert c.monitor.enabled is True
    assert c.monitor.session_prefix == "mill"


# ── [integration.report] (S3 envelope writer) ─────────────────────────────────


def test_runs_keep_last_default_and_override(monkeypatch):
    assert SyncmillConfig().runs.keep_last == 50  # mirrors `runs prune --keep`
    monkeypatch.setenv("SYNCMILL_RUNS__KEEP_LAST", "3")
    assert SyncmillConfig().runs.keep_last == 3


def test_runs_keep_last_rejects_nonpositive(monkeypatch):
    # keep_last drives an automatic DELETE; 0 would prune every terminal run.
    for bad in ("0", "-1"):
        monkeypatch.setenv("SYNCMILL_RUNS__KEEP_LAST", bad)
        with pytest.raises(ValidationError):
            SyncmillConfig()


def test_report_defaults_disabled():
    # disabled by default → no filesystem touch, behavior unchanged out of the box
    c = SyncmillConfig()
    assert c.integration.report.enabled is False
    assert c.integration.report.runs_dir == "~/.syncmill/runs"
    assert c.integration.report.keep_last == 50
    assert c.applied_team is None


def test_report_env_override(monkeypatch):
    monkeypatch.setenv("SYNCMILL_INTEGRATION__REPORT__ENABLED", "true")
    monkeypatch.setenv("SYNCMILL_INTEGRATION__REPORT__RUNS_DIR", "/tmp/runs")
    monkeypatch.setenv("SYNCMILL_INTEGRATION__REPORT__KEEP_LAST", "5")
    c = SyncmillConfig()
    assert c.integration.report.enabled is True
    assert c.integration.report.runs_dir == "/tmp/runs"
    assert c.integration.report.keep_last == 5


def test_report_toml_table(tmp_path, monkeypatch):
    _use_toml(
        tmp_path,
        monkeypatch,
        "[integration.report]\nenabled = true\nkeep_last = 7\n",
    )
    c = SyncmillConfig()
    assert c.integration.report.enabled is True
    assert c.integration.report.keep_last == 7
    assert c.integration.report.runs_dir == "~/.syncmill/runs"  # deep-merge


def test_report_env_beats_toml(tmp_path, monkeypatch):
    _use_toml(tmp_path, monkeypatch, "[integration.report]\nkeep_last = 7\n")
    monkeypatch.setenv("SYNCMILL_INTEGRATION__REPORT__KEEP_LAST", "3")
    assert SyncmillConfig().integration.report.keep_last == 3


def test_report_rejects_nonpositive_keep_last(monkeypatch):
    # keep_last counts the current run, which always survives — 0 is meaningless.
    monkeypatch.setenv("SYNCMILL_INTEGRATION__REPORT__KEEP_LAST", "0")
    with pytest.raises(ValidationError):
        SyncmillConfig()


def test_workspace_stale_seconds_defaults_to_a_week():
    assert SyncmillConfig().workspace.stale_seconds == 7 * 24 * 3600


def test_workspace_stale_seconds_env_override(monkeypatch):
    monkeypatch.setenv("SYNCMILL_WORKSPACE__STALE_SECONDS", "7200")
    c = SyncmillConfig()
    assert c.workspace.stale_seconds == 7200
    assert c.workspace.root == "~/.syncmill/workspaces"  # deep-merge intact


def test_workspace_stale_seconds_toml_and_env_precedence(tmp_path, monkeypatch):
    _use_toml(tmp_path, monkeypatch, "[workspace]\nstale_seconds = 86400\n")
    assert SyncmillConfig().workspace.stale_seconds == 86400
    monkeypatch.setenv("SYNCMILL_WORKSPACE__STALE_SECONDS", "7200")
    assert SyncmillConfig().workspace.stale_seconds == 7200


def test_workspace_stale_seconds_floor(monkeypatch):
    # The backstop OVERRIDES a live pid, so a small window is the one setting
    # that deletes a running run's workspace. An hour is the floor.
    monkeypatch.setenv("SYNCMILL_WORKSPACE__STALE_SECONDS", "60")
    with pytest.raises(ValidationError):
        SyncmillConfig()


def test_apply_team_stamps_applied_team():
    c = SyncmillConfig(
        teams={"python-team": {"agents": ["codex", "claude"]}},
    )
    assert c.applied_team is None
    apply_team(c, "python-team")
    assert c.applied_team == "python-team"


def test_applied_team_env_and_toml_are_scrubbed(tmp_path, monkeypatch):
    # codex review (S3): applied_team is runtime-only — a stray env var or toml
    # key must never forge a team name into the run-envelope's team field.
    monkeypatch.setenv("SYNCMILL_APPLIED_TEAM", "forged")
    assert SyncmillConfig().applied_team is None
    monkeypatch.delenv("SYNCMILL_APPLIED_TEAM")
    _use_toml(tmp_path, monkeypatch, 'applied_team = "forged"\n')
    assert SyncmillConfig().applied_team is None

# ── [integration.trace] (S3′ tracer) ──────────────────────────────────────────


def test_trace_defaults_disabled():
    c = SyncmillConfig()
    assert c.integration.trace.enabled is False
    assert c.integration.trace.exporter == "file"
    assert c.integration.trace.dir == ""
    assert c.integration.trace.include_output is False
    assert c.integration.trace.endpoint == ""
    assert c.integration.trace.project_name == ""
    assert c.integration.trace.batch_delay_seconds == 0.5
    assert c.integration.trace.timeout_seconds == 5
    assert c.integration.trace.tool_calls_enabled is False
    assert c.integration.trace.tool_name_map == {}


def test_trace_env_override(monkeypatch):
    monkeypatch.setenv("SYNCMILL_INTEGRATION__TRACE__ENABLED", "true")
    monkeypatch.setenv("SYNCMILL_INTEGRATION__TRACE__DIR", "/tmp/traces")
    c = SyncmillConfig()
    assert c.integration.trace.enabled is True
    assert c.integration.trace.dir == "/tmp/traces"


def test_trace_toml_table_deep_merges(tmp_path, monkeypatch):
    _use_toml(tmp_path, monkeypatch, "[integration.trace]\nenabled = true\n")
    c = SyncmillConfig()
    assert c.integration.trace.enabled is True
    assert c.integration.trace.exporter == "file"  # deep-merge keeps the default
    assert c.integration.report.enabled is False  # sibling table untouched


def test_trace_stream_env_overrides(monkeypatch):
    monkeypatch.setenv("SYNCMILL_INTEGRATION__TRACE__EXPORTER", "otlp-http")
    monkeypatch.setenv(
        "SYNCMILL_INTEGRATION__TRACE__ENDPOINT",
        "https://app.phoenix.arize.com/s/space/v1/traces",
    )
    monkeypatch.setenv("SYNCMILL_INTEGRATION__TRACE__PROJECT_NAME", "syncmill-ci")
    monkeypatch.setenv("SYNCMILL_INTEGRATION__TRACE__BATCH_DELAY_SECONDS", "0.25")
    trace = SyncmillConfig().integration.trace
    assert trace.exporter == "otlp-http"
    assert trace.endpoint.endswith("/v1/traces")
    assert trace.project_name == "syncmill-ci"
    assert trace.batch_delay_seconds == 0.25


def test_trace_stream_endpoint_is_normalized_once():
    trace = TraceConfig(endpoint="https://phoenix.test/space/")
    assert trace.endpoint == "https://phoenix.test/space/v1/traces"


@pytest.mark.parametrize(
    "endpoint",
    [
        "ftp://phoenix.test/v1/traces",
        "https://user:secret@phoenix.test/v1/traces",
        "https://phoenix.test/v1/traces?token=secret",
        "relative/v1/traces",
    ],
)
def test_trace_rejects_unsafe_stream_endpoint(endpoint):
    with pytest.raises(ValidationError):
        TraceConfig(endpoint=endpoint)

# ── [integration.toolgraph] (S5 preflight) ────────────────────────────────────


def test_toolgraph_defaults_disabled():
    c = SyncmillConfig()
    tg = c.integration.toolgraph
    assert tg.enabled is False
    assert tg.mode == "advisory"
    assert tg.profile == "review"
    assert tg.timeout_seconds == 5
    assert tg.command == ["toolgraph", "preflight"]
    assert tg.control_plan_enabled is False
    assert tg.control_plan_command == ["toolgraph", "control-preflight"]
    assert tg.candidate_tools == []
    assert tg.agent_map == {}


def test_toolgraph_env_override(monkeypatch):
    monkeypatch.setenv("SYNCMILL_INTEGRATION__TOOLGRAPH__ENABLED", "true")
    monkeypatch.setenv("SYNCMILL_INTEGRATION__TOOLGRAPH__PROFILE", "strict")
    monkeypatch.setenv(
        "SYNCMILL_INTEGRATION__TOOLGRAPH__AGENT_MAP",
        '{"codex": "codex", "kimi-code": "kimi"}',
    )
    tg = SyncmillConfig().integration.toolgraph
    assert tg.enabled is True
    assert tg.profile == "strict"
    assert tg.agent_map == {"codex": "codex", "kimi-code": "kimi"}  # verbatim keys


def test_toolgraph_disabled_strict_mode_is_inert_rollback(monkeypatch):
    monkeypatch.setenv("SYNCMILL_INTEGRATION__TOOLGRAPH__MODE", "strict")
    c = SyncmillConfig()
    assert c.integration.toolgraph.enabled is False
    assert c.integration.toolgraph.mode == "strict"


def test_trace_rejects_unqualified_tool_name_map():
    with pytest.raises(ValidationError):
        SyncmillConfig(
            integration={"trace": {"tool_name_map": {"claude": {"raw": "read"}}}}
        )


def test_toolgraph_strict_config_and_policy_defaults():
    c = SyncmillConfig(
        integration={
            "report": {"enabled": True},
            "toolgraph": {
                "enabled": True,
                "mode": "strict",
                "candidate_tools": ["alpha::read"],
                "agent_map": {"codex": "codex"},
            },
        }
    )
    tg = c.integration.toolgraph
    assert tg.mode == "strict"
    assert tg.unknown_policy == "block"
    assert tg.drift_policy == "warn"
    assert tg.unavailable_policy == "block"


@pytest.mark.parametrize(
    "toolgraph,report",
    [
        ({"enabled": True, "mode": "strict", "candidate_tools": [], "agent_map": {"codex": "codex"}}, True),
        ({"enabled": True, "mode": "strict", "candidate_tools": ["read"], "agent_map": {"codex": "codex"}}, True),
        ({"enabled": True, "mode": "strict", "candidate_tools": ["alpha::read"], "agent_map": {}}, True),
        ({"enabled": True, "mode": "strict", "candidate_tools": ["alpha::read"], "agent_map": {"codex": "codex"}}, False),
    ],
)
def test_toolgraph_strict_rejects_hollow_config(toolgraph, report):
    with pytest.raises(ValidationError):
        SyncmillConfig(
            integration={"report": {"enabled": report}, "toolgraph": toolgraph}
        )


@pytest.mark.parametrize(
    "bad_tool",
    [
        "--out", "-x", "-alpha::read", "", "alpha::read extra", "alpha::re\tad",
        "alpha::re\u00a0ad", "alpha::read\n", "read", "a::b::c", "::read", "alpha::",
    ],
)
def test_toolgraph_candidate_tool_shape_is_validated_in_every_mode(bad_tool):
    # ADVISORY mode splices candidate_tools verbatim into the toolgraph argv,
    # so a token shaped like an option ("--out") or carrying whitespace would
    # be re-parsed as an option and redirect toolgraph's own flags — the shape
    # rule is mode-independent, not strict-only.
    with pytest.raises(ValidationError):
        SyncmillConfig(
            integration={
                "toolgraph": {
                    "enabled": True,
                    "mode": "advisory",
                    "candidate_tools": [bad_tool],
                }
            }
        )


@pytest.mark.parametrize("bad_tool", ["alpha::x:y", "x:y::read", "alpha:::read"])
@pytest.mark.parametrize(
    "mode", [{"enabled": False}, {"mode": "advisory"}, {"mode": "strict"}]
)
def test_toolgraph_candidate_tool_refuses_a_colon_inside_a_name(bad_tool, mode):
    # toolgraph refuses the whole request for one such key, which strict mode
    # reads as "unavailable": under unavailable_policy = "warn" the run would
    # start without a verdict on any tool.
    toolgraph = {
        "enabled": True,
        "agent_map": {"codex": "codex"},
        "candidate_tools": ["alpha::read", bad_tool],
        **mode,
    }
    with pytest.raises(ValidationError, match=r"no other colon.*at index 1 "):
        SyncmillConfig(
            integration={"report": {"enabled": True}, "toolgraph": toolgraph}
        )


def test_toolgraph_candidate_tool_error_names_the_position_not_the_value():
    with pytest.raises(ValidationError) as caught:
        SyncmillConfig(
            integration={
                "toolgraph": {
                    "candidate_tools": [
                        "alpha::https://user:planted@host",
                        "alpha::read",
                        "--planted",
                    ]
                }
            }
        )
    [error] = caught.value.errors()
    assert "at index 0, 2 " in error["msg"]
    assert "planted" not in error["msg"]


def test_toolgraph_advisory_accepts_qualified_candidate_tools():
    c = SyncmillConfig(
        integration={
            "toolgraph": {
                "enabled": True,
                "mode": "advisory",
                "candidate_tools": ["alpha::read", "beta::write"],
            }
        }
    )
    assert c.integration.toolgraph.candidate_tools == ["alpha::read", "beta::write"]


def test_toolgraph_control_plan_opt_in_requires_a_complete_surface():
    with pytest.raises(ValidationError):
        SyncmillConfig(
            integration={
                "toolgraph": {"enabled": True, "control_plan_enabled": True}
            }
        )
    configured = SyncmillConfig(
        integration={
            "toolgraph": {
                "enabled": True,
                "control_plan_enabled": True,
                "candidate_tools": ["alpha::read"],
                "agent_map": {"codex": "codex"},
            }
        }
    )
    assert configured.integration.toolgraph.control_plan_enabled is True


def test_toolgraph_rejects_unknown_profile(monkeypatch):
    monkeypatch.setenv("SYNCMILL_INTEGRATION__TOOLGRAPH__PROFILE", "bogus")
    with pytest.raises(ValidationError):
        SyncmillConfig()


# ── [model_routing] (difficulty-based model routing, PR 1) ─────────────────


def test_model_routing_default_off():
    config = SyncmillConfig()
    assert config.model_routing.mode == "off"
    assert config.model_routing.classifier == "prompt-complexity-v1"
    assert config.model_routing.models == {}


def test_model_routing_toml_loading(tmp_path, monkeypatch):
    _use_toml(
        tmp_path,
        monkeypatch,
        '[model_routing]\nmode = "observe"\n\n'
        '[model_routing.models.low]\nclaude = "cheap-claude"\n'
        'kimi-code = "kimi-lite"\n',
    )
    config = SyncmillConfig()
    assert config.model_routing.mode == "observe"
    # Verbatim real-id key (kimi-code, hyphenated) — the [capabilities.agents] rule.
    assert config.model_routing.models == {
        "low": {"claude": "cheap-claude", "kimi-code": "kimi-lite"}
    }


def test_model_routing_env_overrides_toml(tmp_path, monkeypatch):
    _use_toml(tmp_path, monkeypatch, '[model_routing]\nmode = "observe"\n')
    monkeypatch.setenv("SYNCMILL_MODEL_ROUTING__MODE", "off")
    assert SyncmillConfig().model_routing.mode == "off"


def test_model_routing_models_env_json(monkeypatch):
    monkeypatch.setenv(
        "SYNCMILL_MODEL_ROUTING__MODELS",
        '{"low": {"codex": "small"}, "high": {"kimi-code": "big"}}',
    )
    config = SyncmillConfig()
    assert config.model_routing.models == {
        "low": {"codex": "small"},
        "high": {"kimi-code": "big"},
    }


def test_model_routing_env_mode_deep_merges_with_toml_models(tmp_path, monkeypatch):
    _use_toml(
        tmp_path,
        monkeypatch,
        '[model_routing.models.low]\nclaude = "cheap"\n',
    )
    monkeypatch.setenv("SYNCMILL_MODEL_ROUTING__MODE", "observe")
    config = SyncmillConfig()
    assert config.model_routing.mode == "observe"
    assert config.model_routing.models == {"low": {"claude": "cheap"}}


def test_model_routing_enforce_mode_rejected(monkeypatch):
    monkeypatch.setenv("SYNCMILL_MODEL_ROUTING__MODE", "enforce")
    with pytest.raises(ValidationError, match="reserved"):
        SyncmillConfig()


def test_model_routing_unknown_mode_rejected(monkeypatch):
    monkeypatch.setenv("SYNCMILL_MODEL_ROUTING__MODE", "auto")
    with pytest.raises(ValidationError):
        SyncmillConfig()


def test_model_routing_unknown_classifier_rejected(monkeypatch):
    monkeypatch.setenv("SYNCMILL_MODEL_ROUTING__CLASSIFIER", "prompt-complexity-v2")
    with pytest.raises(ValidationError):
        SyncmillConfig()


def test_model_routing_unknown_tier_rejected(monkeypatch):
    monkeypatch.setenv(
        "SYNCMILL_MODEL_ROUTING__MODELS", '{"ultra": {"claude": "x"}}'
    )
    with pytest.raises(ValidationError, match="unknown tier"):
        SyncmillConfig()


def test_model_routing_unknown_provider_rejected(monkeypatch):
    monkeypatch.setenv(
        "SYNCMILL_MODEL_ROUTING__MODELS", '{"low": {"gemini": "x"}}'
    )
    with pytest.raises(ValidationError, match="unknown provider"):
        SyncmillConfig()


def test_model_routing_unknown_field_rejected(tmp_path, monkeypatch):
    # extra="forbid": a typo inside the cost-control table is a config error.
    _use_toml(
        tmp_path, monkeypatch, '[model_routing]\nmodus = "observe"\n'
    )
    with pytest.raises(ValidationError):
        SyncmillConfig()


@pytest.mark.parametrize(
    "selector",
    ["", "has space", "a" * 257, "tab\tsel", "ctrl\x01sel"],
)
def test_model_routing_invalid_selector_rejected(monkeypatch, selector):
    import json as _json

    monkeypatch.setenv(
        "SYNCMILL_MODEL_ROUTING__MODELS",
        _json.dumps({"low": {"claude": selector}}),
    )
    with pytest.raises(ValidationError):
        SyncmillConfig()


def test_model_routing_256_char_selector_accepted(monkeypatch):
    monkeypatch.setenv(
        "SYNCMILL_MODEL_ROUTING__MODELS",
        '{"low": {"claude": "' + "a" * 256 + '"}}',
    )
    config = SyncmillConfig()
    assert config.model_routing.models["low"]["claude"] == "a" * 256


def test_workflow_limits_and_exact_environment_allowlist():
    config = SyncmillConfig(
        claude={"workflow_env_allowlist": ["AWS_PROFILE", "HTTPS_PROXY"]},
        workflow={
            "lease_timeout_seconds": 90,
            "max_prompt_bytes": 8192,
            "max_patch_bytes": 16384,
            "max_changed_files": 12,
        },
    )
    assert config.claude.workflow_env_allowlist == ["AWS_PROFILE", "HTTPS_PROXY"]
    assert config.workflow.lease_timeout_seconds == 90
    with pytest.raises(ValidationError, match="exact environment names"):
        SyncmillConfig(claude={"workflow_env_allowlist": ["AWS_*"]})
    with pytest.raises(ValidationError, match="must be unique"):
        SyncmillConfig(claude={"workflow_env_allowlist": ["TOKEN", "TOKEN"]})


def test_example_configuration_is_loadable():
    import tomllib
    from pathlib import Path

    example = Path(__file__).resolve().parents[1] / "syncmill.toml.example"
    config = SyncmillConfig(**tomllib.loads(example.read_text()))
    assert config.agent_priority
    assert config.workflow.max_agent_calls >= 2


def test_limits_text_names_only_the_limits_an_agent_honors():
    assert AgentConfig().limits_text("claude") == "timeout=2700s, max_turns=no limit"
    assert AgentConfig(max_turns=9).limits_text("claude") == "timeout=2700s, max_turns=9"
    assert AgentConfig(max_turns=9).limits_text("codex") == "timeout=2700s"
