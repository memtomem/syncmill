"""supervisor.py — RouteStrategy, Supervisor.run lifecycle, graceful memory
degradation, the unbound-result fix, and git change detection."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from syncmill.artifacts import printable_name

from memtomem.constants import SHARED_NAMESPACE

import syncmill.report as R
import syncmill.supervisor as S
from syncmill.config import (
    CouncilConfig,
    DecomposeConfig,
    MemoryConfig,
    SyncmillConfig,
)
from syncmill.memory import SyncmillMemory
from syncmill.models import (
    FailureKind,
    Task,
    TaskResult,
    TaskStatus,
    ToolCallRecord,
    ToolOutcome,
    ToolTelemetry,
)
from syncmill.strategies import (
    CompeteStrategy,
    CouncilStrategy,
    DecomposeStrategy,
    PipelineStrategy,
    RouteStrategy,
    _aggregate_failure,
    _git_diff_excerpt,
    _make_strategy,
    _select_winner,
    available_strategies,
)
from syncmill.supervisor import Supervisor
from syncmill.worktree import CapturedChanges, PatchCaptureError, capture_changes

from syncmill.board import BoardError, Decision, WorkItem, WorkState

from conftest import (
    FakeAgent,
    FakeBoard,
    FakeBreaker,
    FakeGate,
    FakeMatcher,
    FakeMemory,
    FakeMonitor,
    FakeRegistry,
    FakeBackend,
    FakeTracer,
    FakeWorktreePool,
    make_memory,
)


# ── RouteStrategy ────────────────────────────────────────────────────────


def _run_route(
    agents, memory, *, config=None, task=None, pool=None, gate=None, breaker=None,
    monitor=None, tracer=None
):
    return RouteStrategy().execute(
        task=task or Task(prompt="do it"),
        agents=agents,
        memory=memory,
        pool=pool or FakeWorktreePool(),
        config=config or SyncmillConfig(),
        gate=gate,
        breaker=breaker,
        monitor=monitor,
        tracer=tracer,
    )


def test_route_enriches_prompt_with_context():
    agent = FakeAgent("claude")
    _run_route([agent], FakeMemory(context="prior knowledge"))
    sent = agent.calls[0]["prompt"]
    assert sent == "Context from previous work:\nprior knowledge\n\n---\n\nTask: do it"


def test_route_no_context_passes_raw_prompt():
    agent = FakeAgent("claude")
    _run_route([agent], FakeMemory(context=""))
    assert agent.calls[0]["prompt"] == "do it"


def test_route_falls_back_to_second_agent():
    a = FakeAgent("claude", status=TaskStatus.FAILED, error="nope")
    b = FakeAgent("codex", status=TaskStatus.COMPLETED, output="win")
    r = _run_route([a, b], FakeMemory())
    assert r.status is TaskStatus.COMPLETED
    assert r.agent_id == "codex"
    assert len(a.calls) == 1 and len(b.calls) == 1


def test_route_short_circuits_on_first_success():
    a = FakeAgent("claude", status=TaskStatus.COMPLETED)
    b = FakeAgent("codex")
    _run_route([a, b], FakeMemory())
    assert b.calls == []


def test_route_all_fail_aggregates():
    a = FakeAgent("claude", status=TaskStatus.FAILED, error="auth")
    b = FakeAgent("codex", status=TaskStatus.FAILED, error=None, exit_code=3)
    r = _run_route([a, b], FakeMemory())
    assert r.status is TaskStatus.FAILED
    assert r.agent_id == "none"
    assert r.error.startswith("All agents failed:")
    assert "[claude] auth" in r.error
    assert "[codex] exit_code=3" in r.error


def test_route_passes_per_agent_timeout():
    cfg = SyncmillConfig()
    cfg.claude.timeout_seconds = 7
    agent = FakeAgent("claude")
    _run_route([agent], FakeMemory(), config=cfg)
    assert agent.calls[0]["timeout"] == 7


def test_aggregate_failure_sums_durations():
    errs = [
        TaskResult(Task(prompt="").id, "claude", TaskStatus.FAILED, "", 1, 2.0, error="a"),
        TaskResult(Task(prompt="").id, "codex", TaskStatus.FAILED, "", 1, 3.0, error="b"),
    ]
    r = _aggregate_failure(Task(prompt=""), errs)
    assert r.duration_seconds == 5.0


def _failed(agent_id, kind):
    return TaskResult(Task(prompt="").id, agent_id, TaskStatus.FAILED, "", 1, 1.0,
                      error="x", failure_kind=kind)


@pytest.mark.parametrize(
    ("kinds", "expected"),
    [
        ([FailureKind.PROVIDER_AUTH, FailureKind.PROVIDER_AUTH], FailureKind.PROVIDER_AUTH),
        ([FailureKind.PROVIDER_AUTH], FailureKind.PROVIDER_AUTH),
        # One refusal beside an ordinary failure is an ordinary failure.
        ([FailureKind.PROVIDER_RATE_LIMIT, None], None),
        ([FailureKind.PROVIDER_AUTH, FailureKind.TIMEOUT], None),
        ([], None),
    ],
)
def test_aggregate_failure_keeps_a_kind_every_attempt_shares(kinds, expected):
    errs = [_failed(f"agent{i}", kind) for i, kind in enumerate(kinds)]
    assert _aggregate_failure(Task(prompt=""), errs).failure_kind is expected


def test_route_failure_carries_the_shared_provider_kind():
    agents = [
        FakeAgent(name, status=TaskStatus.FAILED, error="rejected", exit_code=1,
                  failure_kind=FailureKind.PROVIDER_AUTH)
        for name in ("claude", "codex")
    ]
    r = _run_route(agents, FakeMemory())
    assert r.status is TaskStatus.FAILED
    assert r.failure_kind is FailureKind.PROVIDER_AUTH


def test_compete_failure_carries_the_shared_provider_kind():
    agents = [
        FakeAgent(name, status=TaskStatus.FAILED, error="429", exit_code=1,
                  failure_kind=FailureKind.PROVIDER_RATE_LIMIT)
        for name in ("claude", "codex")
    ]
    r = _run_compete(agents, FakeMemory())
    assert r.failure_kind is FailureKind.PROVIDER_RATE_LIMIT


def test_pipeline_failure_carries_the_failed_stage_kind():
    agents = [
        FakeAgent("claude"),
        FakeAgent("codex", status=TaskStatus.FAILED, error="down", exit_code=1,
                  failure_kind=FailureKind.PROVIDER_UNAVAILABLE),
    ]
    r = _run_pipeline(agents, FakeMemory())
    assert r.status is TaskStatus.FAILED
    assert r.failure_kind is FailureKind.PROVIDER_UNAVAILABLE


def test_run_record_keeps_the_failure_kind(git_repo, tmp_path):
    config = SyncmillConfig(
        repo_root=str(git_repo),
        workspace={"root": str(tmp_path / "workspaces")},
        runs={"root": str(tmp_path / "runs")},
        agent_priority=["claude"],
    )
    agent = FakeAgent("claude", status=TaskStatus.FAILED, error="Invalid API key",
                      exit_code=1, failure_kind=FailureKind.PROVIDER_AUTH)
    sup = _supervisor(FakeRegistry([agent]), FakeMemory(), config=config)
    r = sup.run(Task(prompt="go"))
    assert r.failure_kind is FailureKind.PROVIDER_AUTH
    (manifest_path,) = (tmp_path / "runs").glob("*/runs/*/manifest.json")
    manifest = json.loads(manifest_path.read_text())
    assert manifest["state"] == "failed"
    assert manifest["failure_kind"] == "provider_auth"
    result_json = json.loads((manifest_path.parent / "result.json").read_text())
    assert result_json["failure_kind"] == "provider_auth"


def test_run_record_failure_kind_is_null_on_success(git_repo, tmp_path):
    config = SyncmillConfig(
        repo_root=str(git_repo),
        workspace={"root": str(tmp_path / "workspaces")},
        runs={"root": str(tmp_path / "runs")},
        agent_priority=["claude"],
    )
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), config=config)
    sup.run(Task(prompt="go"))
    (manifest_path,) = (tmp_path / "runs").glob("*/runs/*/manifest.json")
    assert json.loads(manifest_path.read_text())["failure_kind"] is None


def test_route_survives_dead_memory():
    # real SyncmillMemory wrapping a fully-failing store must degrade, not raise
    mem = make_memory(FakeBackend(raise_on={"search", "ensure_ready"}))
    agent = FakeAgent("claude", status=TaskStatus.COMPLETED)
    r = _run_route([agent], mem)
    assert r.status is TaskStatus.COMPLETED
    assert agent.calls[0]["prompt"] == "do it"  # no context injected
    assert mem.degraded is True


def test_route_acquires_isolated_worktree_per_agent():
    # each fallback attempt gets its OWN worktree — no shared workspace
    a = FakeAgent("claude", status=TaskStatus.FAILED, error="x")
    b = FakeAgent("codex", status=TaskStatus.COMPLETED)
    pool = FakeWorktreePool()
    _run_route([a, b], FakeMemory(), pool=pool)
    assert pool.acquired == ["claude", "codex"]
    assert a.calls[0]["workdir"] != b.calls[0]["workdir"]  # distinct worktrees


def test_route_short_circuit_acquires_only_run_agents():
    # an agent that never runs (first wins) never gets a worktree
    a = FakeAgent("claude", status=TaskStatus.COMPLETED)
    b = FakeAgent("codex")
    pool = FakeWorktreePool()
    _run_route([a, b], FakeMemory(), pool=pool)
    assert pool.acquired == ["claude"]


def test_route_winner_files_changed_from_its_own_worktree(monkeypatch):
    # the winner's files_changed reflect ITS worktree only — a failed agent's
    # partial edits in a different worktree never leak in.
    a = FakeAgent("claude", status=TaskStatus.FAILED, error="x")
    b = FakeAgent("codex", status=TaskStatus.COMPLETED)
    pool = FakeWorktreePool(is_git=True)
    monkeypatch.setattr(
        "syncmill.strategies.base.capture_changes",
        lambda p, base=None, *, git_dir=None, lfs_root=None: CapturedChanges(tuple(sorted({"codex_only.py"} if "codex" in str(p) else {"claude_partial.py"})), ""),
    )
    r = _run_route([a, b], FakeMemory(), pool=pool)
    assert r.files_changed == ["codex_only.py"]


# ── RouteStrategy + quality gate (#10) ───────────────────────────────────


def test_route_accepts_gate_passing_result():
    a = FakeAgent("claude", status=TaskStatus.COMPLETED, output="win")
    r = _run_route([a], FakeMemory(), gate=FakeGate(passes=True))
    assert r.status is TaskStatus.COMPLETED
    assert r.agent_id == "claude"
    assert r.gate is not None and r.gate.passed is True  # verdict attached


def test_route_falls_back_when_first_agent_fails_gate():
    # acceptance criterion: an agent whose diff fails the gate is NOT accepted;
    # Route falls back to the next agent — even though the first agent COMPLETED.
    a = FakeAgent("claude", status=TaskStatus.COMPLETED, output="claude-work")
    b = FakeAgent("codex", status=TaskStatus.COMPLETED, output="codex-work")
    gate = FakeGate(by_agent={"claude": False, "codex": True})
    r = _run_route([a, b], FakeMemory(), gate=gate)
    assert r.status is TaskStatus.COMPLETED
    assert r.agent_id == "codex"  # claude completed but failed the gate
    assert r.output == "codex-work"
    assert gate.evaluated == ["claude", "codex"]  # both diffs were gated, in order
    assert len(a.calls) == 1 and len(b.calls) == 1


def test_route_all_fail_gate_aggregates_with_gate_errors():
    a = FakeAgent("claude", status=TaskStatus.COMPLETED, output="a")
    b = FakeAgent("codex", status=TaskStatus.COMPLETED, output="b")
    r = _run_route([a, b], FakeMemory(), gate=FakeGate(passes=False))
    assert r.status is TaskStatus.FAILED
    assert r.agent_id == "none"
    assert r.error.startswith("All agents failed:")
    # the gate failure (not a bogus exit_code) is what each line reports
    assert "[claude] quality gate failed" in r.error
    assert "[codex] quality gate failed" in r.error


def test_route_does_not_gate_a_failed_agent():
    # an agent that fails outright is never gated — nothing trustworthy to check.
    a = FakeAgent("claude", status=TaskStatus.FAILED, error="crashed")
    b = FakeAgent("codex", status=TaskStatus.COMPLETED, output="ok")
    gate = FakeGate(passes=True)
    r = _run_route([a, b], FakeMemory(), gate=gate)
    assert r.agent_id == "codex"
    assert gate.evaluated == ["codex"]  # claude's failure skipped the gate


def test_route_aggregates_mixed_agent_failure_and_gate_failure():
    # claude fails outright (not gated); codex completes but fails the gate. The
    # aggregate names each distinct reason — an outright failure and a gate failure.
    a = FakeAgent("claude", status=TaskStatus.FAILED, error="crashed")
    b = FakeAgent("codex", status=TaskStatus.COMPLETED, output="b")
    gate = FakeGate(by_agent={"codex": False})
    r = _run_route([a, b], FakeMemory(), gate=gate)
    assert r.status is TaskStatus.FAILED
    assert "[claude] crashed" in r.error
    assert "[codex] quality gate failed" in r.error
    assert gate.evaluated == ["codex"]  # only the completer was gated


def test_route_gate_failure_skips_files_changed(monkeypatch):
    # a rejected result must not carry a files_changed diff (it wasn't accepted)
    a = FakeAgent("claude", status=TaskStatus.COMPLETED)
    pool = FakeWorktreePool(is_git=True)
    monkeypatch.setattr("syncmill.strategies.base.capture_changes", lambda p, base=None, *, git_dir=None, lfs_root=None: CapturedChanges(tuple(sorted({"should_not_appear.py"})), ""))
    r = _run_route([a], FakeMemory(), gate=FakeGate(passes=False), pool=pool)
    assert r.status is TaskStatus.FAILED
    assert r.files_changed == []


# ── PipelineStrategy ─────────────────────────────────────────────────────


def _run_pipeline(agents, memory, *, config=None, task=None, pool=None, gate=None, breaker=None, monitor=None, tracer=None):
    return PipelineStrategy().execute(
        task=task or Task(prompt="do it"),
        agents=agents,
        memory=memory,
        pool=pool or FakeWorktreePool(),
        config=config or SyncmillConfig(),
        gate=gate,
        breaker=breaker,
        monitor=monitor,
        tracer=tracer,
    )


def test_pipeline_runs_all_stages_in_order():
    a = FakeAgent("claude", output="s1")
    b = FakeAgent("codex", output="s2")
    r = _run_pipeline([a, b], FakeMemory())
    assert len(a.calls) == 1 and len(b.calls) == 1  # every stage runs
    assert r.status is TaskStatus.COMPLETED
    assert r.agent_id == "codex"  # the chain's product is the last stage
    assert r.output == "s2"


def test_pipeline_handoff_via_shared_memory():
    # stage 1's output must reach stage 2 *through shared memory*, never threaded.
    mem = FakeMemory(echo_shared=True)
    a = FakeAgent("claude", output="STAGE1-OUTPUT")
    b = FakeAgent("codex", output="STAGE2-OUTPUT")
    r = _run_pipeline([a, b], mem)
    # stage 1 saw nothing yet → raw prompt
    assert a.calls[0]["prompt"] == "do it"
    # stage 2's prompt was enriched with stage 1's shared output
    assert b.calls[0]["prompt"].startswith("Context from previous work:")
    assert "STAGE1-OUTPUT" in b.calls[0]["prompt"]
    assert r.output == "STAGE2-OUTPUT"
    # only stage 1 was shared by the strategy (it feeds stage 2); the final
    # stage is left for the Supervisor to share — no duplicate.
    assert [res.agent_id for _, res in mem.shared] == ["claude"]
    assert mem.share_kinds == ["pipeline-stage"]
    assert mem.tag_filters == [None, "pipeline-stage"]


def test_pipeline_enriches_from_real_shared_memory():
    # real SyncmillMemory + FakeBackend: proves the actual search_context →
    # _enrich_prompt plumbing, not just the FakeMemory shortcut.
    chunk = {"id": "c1", "score": 0.9, "content": "prior pipeline output",
             "source": "codex", "tags": ["pipeline-stage"]}
    human = {"id": "human", "score": 1.0, "content": "general human note", "source": "human"}
    mem = make_memory(FakeBackend(search_results={SHARED_NAMESPACE: [human, chunk]}))
    a, b = FakeAgent("claude"), FakeAgent("codex")
    _run_pipeline([a, b], mem)
    for agent in (a, b):
        assert agent.calls[0]["prompt"].startswith("Context from previous work:")
        assert "prior pipeline output" in agent.calls[0]["prompt"]
    assert "general human note" in a.calls[0]["prompt"]
    assert "general human note" not in b.calls[0]["prompt"]


def test_enrichment_scrubs_a_nul_from_recalled_context():
    # Recalled context is a previous agent's output, spliced verbatim into an
    # argv element. A NUL in it used to make the launch raise ValueError, which
    # escaped the strategy and froze the whole run as recovery_required without
    # any agent running — even though the offending bytes came from memory, not
    # from the user.
    from syncmill.strategies.base import _enrich_prompt

    enriched = _enrich_prompt("do it", "prior\x00output")
    assert "\x00" not in enriched
    assert "prioroutput" in enriched
    assert enriched.endswith("Task: do it")


def _enriched_context(enriched: str) -> str:
    """The recalled block out of a composed prompt (its own byte budget)."""
    return enriched.split("Context from previous work:\n", 1)[1].split("\n\n---", 1)[0]


@pytest.mark.parametrize(
    "context",
    [
        pytest.param("x" * 20_000, id="ascii"),
        # a multibyte codepoint straddling the byte cut: a replacement character
        # is WIDER than the byte it replaces, so a careless cut lands over budget
        pytest.param("a" * 3_999 + "한", id="split-codepoint"),
        pytest.param("한" * 9_000, id="all-multibyte"),
    ],
)
def test_enrichment_bounds_a_huge_recalled_context(context):
    # An unbounded recall would push the composed prompt past the platform argv
    # limit and turn every launch into E2BIG. The cap is a real ceiling, not an
    # approximation.
    from syncmill.strategies.base import _MEMORY_CONTEXT_MAX_BYTES, _enrich_prompt

    enriched = _enrich_prompt("do it", context)
    body = _enriched_context(enriched)
    assert len(body.encode("utf-8")) <= _MEMORY_CONTEXT_MAX_BYTES
    body.encode("utf-8")  # valid UTF-8: no half codepoint survived the cut
    assert enriched.endswith("Task: do it")


@pytest.mark.parametrize("bad", ["\ud800", "a\udcffb", "\udfff" * 3_000])
def test_enrichment_never_raises_on_an_unencodable_recall(bad):
    # Enrichment is best-effort. surrogateescape only round-trips \udc80-\udcff,
    # so an arbitrary lone surrogate raised UnicodeEncodeError inside the very
    # path that is supposed to degrade — failing the run before any agent ran.
    from syncmill.strategies.base import _enrich_prompt

    enriched = _enrich_prompt("do it", bad)
    enriched.encode("utf-8")  # must be launchable
    assert enriched.endswith("Task: do it")


def test_enrichment_leaves_the_task_prompt_verbatim():
    # Only the recalled block is scrubbed: the user's own prompt was validated
    # at the CLI boundary and must reach the agent unchanged — including when a
    # context is actually composed around it.
    from syncmill.strategies.base import _enrich_prompt

    prompt = "keep\tthis\nexactly \u001b and this"
    assert _enrich_prompt(prompt, "") == prompt
    enriched = _enrich_prompt(prompt, "recalled\x00text")
    assert enriched.endswith(f"Task: {prompt}")
    assert "\x00" not in _enriched_context(enriched)


# ── intra-run handoff (#125) ─────────────────────────────────────────────


def test_merge_handoff_keeps_every_label_and_respects_the_budget():
    from syncmill.strategies.base import HandoffItem, _merge_handoff

    items = [HandoffItem(f"item {i}", text="x" * 50_000) for i in range(1, 9)]
    for budget in (600, 4_000, 32_000):
        block = _merge_handoff(items, budget)
        assert len(block.encode("utf-8")) <= budget
        for i in range(1, 9):
            assert f"[{i}/8] item {i}" in block  # coverage never shrinks
        assert "middle omitted" in block  # only depth does


def test_merge_handoff_gives_short_items_their_full_text():
    # Water-filling: what a short body leaves unused goes to the long ones,
    # instead of every body being cut to the same length.
    from syncmill.strategies.base import HandoffItem, _merge_handoff

    long = "head " + "y" * 20_000 + " the summary"
    block = _merge_handoff(
        [HandoffItem("short", text="all of me"), HandoffItem("long", text=long),
         HandoffItem("gap", note="did not complete: timeout")],
        2_000,
    )
    assert "[1/3] short\nall of me" in block
    assert "[3/3] gap\n(did not complete: timeout)" in block
    long_part = block.split("[2/3] long\n", 1)[1].split("\n\n[3/3]", 1)[0]
    assert long_part.startswith("head ") and long_part.endswith(" the summary")
    assert len(long_part.encode("utf-8")) > 1_000  # most of the leftover budget


def test_merge_handoff_scrubs_and_cuts_on_codepoints():
    from syncmill.strategies.base import HandoffItem, _merge_handoff

    block = _merge_handoff(
        [HandoffItem("a\x00b", text="\ud800" + "한" * 3_000 + "\x1b[2J")], 700
    )
    block.encode("utf-8")  # valid UTF-8: no lone surrogate, no split codepoint
    assert "\x00" not in block and "\x1b" not in block
    assert len(block.encode("utf-8")) <= 700
    assert _merge_handoff([], 1_000) == ""
    assert _merge_handoff([HandoffItem("a", text="b")], 0) == ""


def test_handoff_item_from_results():
    from syncmill.strategies.base import _handoff_item

    ok = TaskResult(task_id=uuid.uuid4(), agent_id="claude", status=TaskStatus.COMPLETED,
                    output="  did it \n", exit_code=0, duration_seconds=1.0,
                    files_changed=["a.py", "b.py"])
    item = _handoff_item("Stage 1", ok)
    assert item.text == "did it\n\nFiles changed: a.py, b.py" and item.note == ""
    bad = TaskResult(task_id=uuid.uuid4(), agent_id="codex", status=TaskStatus.FAILED,
                     output="partial", exit_code=3, duration_seconds=1.0)
    assert _handoff_item("Stage 2", bad).note == "did not complete: exit_code=3"
    assert _handoff_item("Stage 2", bad).text == ""


def test_enrich_prompt_places_handoff_between_context_and_task():
    from syncmill.strategies.base import HandoffItem, _enrich_prompt

    without = _enrich_prompt("do it", "recalled")
    assert _enrich_prompt("do it", "recalled", ()) == without  # byte-identical
    out = _enrich_prompt("do it", "recalled", [HandoffItem("Stage 1", text="s1")])
    assert out.index("Context from previous work:\nrecalled") < out.index(
        "[1/1] Stage 1\ns1"
    ) < out.index("Task: do it")
    assert out.endswith("\n\n---\n\nTask: do it")
    assert _enrich_prompt("do it", "", [HandoffItem("S", text="t")]).startswith(
        "Results from earlier phases"
    )


def test_enrich_prompt_shrinks_the_handoff_for_a_long_task_prompt():
    # The composed prompt is one argv element: a long task prompt takes budget
    # from the handoff rather than pushing the launch into E2BIG.
    from syncmill.strategies.base import (
        _HANDOFF_MAX_BYTES, _PROMPT_MAX_BYTES, HandoffItem, _enrich_prompt,
    )

    items = [HandoffItem(f"s{i}", text="z" * 40_000) for i in range(4)]
    roomy = _enrich_prompt("short", "ctx", items)
    assert _HANDOFF_MAX_BYTES < len(roomy.encode("utf-8")) < _HANDOFF_MAX_BYTES + 200
    task = "t" * 90_000
    tight = _enrich_prompt(task, "c" * 3_800, items)
    assert len(tight.encode("utf-8")) <= _PROMPT_MAX_BYTES
    assert tight.endswith(f"Task: {task}")  # the user's prompt is never cut
    assert all(f"s{i}" in tight for i in range(4))


def test_pipeline_fails_fast_on_first_stage_failure():
    a = FakeAgent("claude", status=TaskStatus.FAILED, error="boom",
                  output="partial work", exit_code=7)
    b = FakeAgent("codex", output="never")
    r = _run_pipeline([a, b], FakeMemory())
    assert r.status is TaskStatus.FAILED
    assert b.calls == []  # chain stopped — stage 2 never ran
    assert r.agent_id == "claude"
    assert r.error == "Pipeline failed at stage 1/2 (claude): boom"
    # the broken stage's output + exit_code propagate to the failure result
    assert r.output == "partial work"
    assert r.exit_code == 7


def test_pipeline_fail_fast_after_partial_progress():
    a = FakeAgent("claude", output="ok")
    b = FakeAgent("codex", status=TaskStatus.FAILED, exit_code=2, output="oops")
    mem = FakeMemory()
    r = _run_pipeline([a, b], mem)
    assert r.status is TaskStatus.FAILED
    assert r.error == "Pipeline failed at stage 2/2 (codex): exit_code=2"
    assert r.output == "oops" and r.exit_code == 2  # failed stage's fields kept
    # stage 1 completed and was shared (it had a successor to feed)
    assert [res.agent_id for _, res in mem.shared] == ["claude"]


def test_pipeline_middle_stage_failure_in_three_stage():
    # the case that proves fail-fast AND the `if stage != last` share boundary AND
    # the failure-path duration sum, all at once.
    a = FakeAgent("claude", output="s1", duration=1.5)
    b = FakeAgent("codex", status=TaskStatus.FAILED, error="mid",
                  output="s2partial", exit_code=4, duration=2.25)
    c = FakeAgent("kimi-code", output="s3", duration=0.3)  # never reached
    mem = FakeMemory()
    r = _run_pipeline([a, b, c], mem)
    assert r.status is TaskStatus.FAILED
    assert c.calls == []  # stage 3 never ran
    assert r.error == "Pipeline failed at stage 2/3 (codex): mid"
    assert r.output == "s2partial" and r.exit_code == 4
    assert r.duration_seconds == 3.75  # 1.5 + 2.25 attempted; c's 0.3 excluded
    # stage 1 shared (it had a successor to feed); the failed stage 2 was NOT
    assert [res.agent_id for _, res in mem.shared] == ["claude"]


def test_pipeline_single_stage_is_not_shared_by_strategy():
    # a 1-stage pipeline has no successor → the strategy shares nothing;
    # the Supervisor shares the final result.
    mem = FakeMemory()
    a = FakeAgent("claude", output="solo")
    r = _run_pipeline([a], mem)
    assert r.status is TaskStatus.COMPLETED and r.output == "solo"
    assert mem.shared == []


def test_pipeline_reports_total_duration():
    # distinct per-stage durations prove a real sum (+ rounding), not a formula
    # that happens to match uniform values.
    a = FakeAgent("claude", duration=1.5)
    b = FakeAgent("codex", duration=2.25)
    c = FakeAgent("kimi-code", duration=0.3)
    r = _run_pipeline([a, b, c], FakeMemory())
    assert r.duration_seconds == 4.05


def test_pipeline_passes_per_agent_timeout():
    cfg = SyncmillConfig()
    cfg.claude.timeout_seconds = 11
    cfg.codex.timeout_seconds = 22
    a, b = FakeAgent("claude"), FakeAgent("codex")
    _run_pipeline([a, b], FakeMemory(), config=cfg)
    assert a.calls[0]["timeout"] == 11
    assert b.calls[0]["timeout"] == 22


def test_pipeline_survives_dead_memory():
    # a fully-failing memtomem must not abort the chain — stages lose recalled
    # context, but the stage handoff is held in memory, not searched (#125)
    mem = make_memory(
        FakeBackend(raise_on={"ensure_ready", "search", "add", "log_event"})
    )
    a = FakeAgent("claude", output="s1")
    b = FakeAgent("codex", output="s2")
    r = _run_pipeline([a, b], mem)
    assert r.status is TaskStatus.COMPLETED and r.output == "s2"
    assert a.calls[0]["prompt"] == "do it"  # no context injected
    stage2 = b.calls[0]["prompt"]
    assert "Context from previous work" not in stage2  # recall is gone...
    assert "[1/1] Stage 1 of 2 (claude)\ns1" in stage2  # ...the handoff is not
    assert stage2.endswith("Task: do it")
    assert mem.degraded is True


def test_pipeline_hands_every_earlier_stage_to_the_next(monkeypatch):
    # #125: stage N sees ALL earlier stages, in order — not whatever a top-k
    # search over `shared` happens to return (FakeMemory recalls nothing here).
    agents = [FakeAgent(aid, output=f"{aid}-out") for aid in ("claude", "codex", "kimi-code")]
    r = _run_pipeline(agents, FakeMemory())
    assert r.status is TaskStatus.COMPLETED
    assert agents[0].calls[0]["prompt"] == "do it"
    stage3 = agents[2].calls[0]["prompt"]
    first = stage3.index("[1/2] Stage 1 of 3 (claude)\nclaude-out")
    second = stage3.index("[2/2] Stage 2 of 3 (codex)\ncodex-out")
    assert first < second < stage3.index("Task: do it")


def test_pipeline_no_agents_is_defensive_failure():
    # the Supervisor guards this, but the strategy must not raise standalone
    r = _run_pipeline([], FakeMemory())
    assert r.status is TaskStatus.FAILED
    assert r.agent_id == "none"
    assert r.error == "No agents available"


def test_pipeline_shares_single_worktree_across_stages():
    # unlike Route, a pipeline acquires ONE worktree (keyed off stage 1) that
    # every stage edits, so the file handoff works.
    a = FakeAgent("claude", output="s1")
    b = FakeAgent("codex", output="s2")
    pool = FakeWorktreePool()
    _run_pipeline([a, b], FakeMemory(), pool=pool)
    assert pool.acquired == ["claude"]  # one shared worktree, not one per stage
    assert a.calls[0]["workdir"] == b.calls[0]["workdir"]  # same tree for both


def test_pipeline_sets_files_changed_on_final(monkeypatch):
    pool = FakeWorktreePool(is_git=True)
    monkeypatch.setattr("syncmill.strategies.base.capture_changes", lambda p, base=None, *, git_dir=None, lfs_root=None: CapturedChanges(tuple(sorted({"built.py"})), ""))
    a = FakeAgent("claude", output="s1")
    b = FakeAgent("codex", output="s2")
    r = _run_pipeline([a, b], FakeMemory(), pool=pool)
    assert r.files_changed == ["built.py"]


# ── PipelineStrategy + quality gate (#10) ────────────────────────────────


def test_pipeline_gates_only_the_final_stage():
    # the gate runs once, against the final cumulative tree — not per stage
    # (intermediate stages may leave the tree broken mid-chain).
    a = FakeAgent("claude", output="s1")
    b = FakeAgent("codex", output="s2")
    gate = FakeGate(passes=True)
    r = _run_pipeline([a, b], FakeMemory(), gate=gate)
    assert r.status is TaskStatus.COMPLETED and r.agent_id == "codex"
    # gated exactly once — on the single shared worktree (acquired for stage 0),
    # not once per stage.
    assert len(gate.evaluated) == 1
    assert r.gate is not None and r.gate.passed is True


def test_pipeline_final_gate_failure_fails_the_chain(monkeypatch):
    pool = FakeWorktreePool(is_git=True)
    monkeypatch.setattr("syncmill.strategies.base.capture_changes", lambda p, base=None, *, git_dir=None, lfs_root=None: CapturedChanges(tuple(sorted({"built.py"})), ""))
    a = FakeAgent("claude", output="s1")
    b = FakeAgent("codex", output="s2")
    r = _run_pipeline([a, b], FakeMemory(), gate=FakeGate(passes=False), pool=pool)
    assert r.status is TaskStatus.FAILED
    assert r.agent_id == "codex"  # the final stage, now downgraded
    assert "quality gate failed" in r.error
    assert r.files_changed == []  # rejected → no diff collected


def test_pipeline_no_gate_collects_files(monkeypatch):
    # explicit gate=None (disabled): the final result is untouched and its diff
    # is collected, exactly as before gates existed.
    pool = FakeWorktreePool(is_git=True)
    monkeypatch.setattr("syncmill.strategies.base.capture_changes", lambda p, base=None, *, git_dir=None, lfs_root=None: CapturedChanges(tuple(sorted({"built.py"})), ""))
    a = FakeAgent("claude", output="s1")
    b = FakeAgent("codex", output="s2")
    r = _run_pipeline([a, b], FakeMemory(), gate=None, pool=pool)
    assert r.status is TaskStatus.COMPLETED
    assert r.gate is None
    assert r.files_changed == ["built.py"]


# ── CompeteStrategy ──────────────────────────────────────────────────────


def _run_compete(agents, memory, *, config=None, task=None, pool=None, gate=None, breaker=None,
                 monitor=None, tracer=None):
    return CompeteStrategy().execute(
        task=task or Task(prompt="do it"),
        agents=agents,
        memory=memory,
        pool=pool or FakeWorktreePool(),
        config=config or SyncmillConfig(),
        gate=gate,
        breaker=breaker,
        monitor=monitor,
        tracer=tracer,
    )


def test_compete_runs_all_agents_in_isolated_worktrees():
    # every agent runs (no Route-style short-circuit) and each gets its OWN
    # worktree — unlike Pipeline's single shared tree.
    a = FakeAgent("claude", status=TaskStatus.COMPLETED, output="A")
    b = FakeAgent("codex", status=TaskStatus.COMPLETED, output="B")
    pool = FakeWorktreePool()
    _run_compete([a, b], FakeMemory(), pool=pool)
    assert len(a.calls) == 1 and len(b.calls) == 1  # both ran
    assert pool.acquired == ["claude", "codex"]  # one worktree per agent
    assert a.calls[0]["workdir"] != b.calls[0]["workdir"]  # distinct trees


def test_compete_winner_is_first_completed_in_priority_order():
    # a higher-priority agent that FAILS yields to a lower-priority one that
    # completed — but both actually ran (Route would have short-circuited).
    a = FakeAgent("claude", status=TaskStatus.FAILED, error="nope")
    b = FakeAgent("codex", status=TaskStatus.COMPLETED, output="win")
    r = _run_compete([a, b], FakeMemory())
    assert r.status is TaskStatus.COMPLETED
    assert r.agent_id == "codex"
    assert len(a.calls) == 1 and len(b.calls) == 1


def test_compete_winner_is_priority_not_duration():
    # DETERMINISM: the higher-priority agent wins even when it is the SLOWER one —
    # selection must never prefer a shorter duration (nondeterministic wall-clock).
    a = FakeAgent("claude", status=TaskStatus.COMPLETED, output="slow", duration=9.0)
    b = FakeAgent("codex", status=TaskStatus.COMPLETED, output="fast", duration=0.01)
    r = _run_compete([a, b], FakeMemory())
    assert r.agent_id == "claude"  # priority wins, not the faster codex
    assert r.output == "slow"


def test_compete_runs_agents_concurrently():
    # The headline property: compete actually OVERLAPS agents (max_active == N),
    # not just runs them all. A serialization regression in the fan-out must fail
    # here — a plain sequential loop would never reach max_active > 1. Uses a
    # probe agent (the strategy drives the async path, so execute() must NOT run).
    state = {"active": 0, "max_active": 0}

    class _ProbeAgent:
        def __init__(self, agent_id):
            self._agent_id = agent_id
            self.calls: list[dict] = []

        @property
        def agent_id(self) -> str:
            return self._agent_id

        def execute(self, prompt, workdir, timeout):  # pragma: no cover
            raise AssertionError("compete must run agents via aexecute, not execute")

        async def aexecute(self, prompt, workdir, timeout):
            self.calls.append({"prompt": prompt, "workdir": workdir, "timeout": timeout})
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
            await asyncio.sleep(0.02)  # yield so the others enter too
            state["active"] -= 1
            return TaskResult(
                uuid.uuid4(), self._agent_id, TaskStatus.COMPLETED, "ok", 0, 0.02
            )

    agents = [_ProbeAgent("claude"), _ProbeAgent("codex"), _ProbeAgent("kimi-code")]
    r = _run_compete(agents, FakeMemory())
    assert state["max_active"] == 3  # all three were inside aexecute at once
    assert r.agent_id == "claude"  # first completed in priority order


def test_compete_winner_pairing_survives_out_of_order_completion(monkeypatch):
    # the priority winner finishes AFTER a faster loser (adelay), yet the strategy
    # still picks it AND pairs its OWN worktree's diff — positional alignment must
    # survive completion-order reordering at the strategy seam, not just in gather.
    a = FakeAgent("claude", status=TaskStatus.COMPLETED, output="slow-winner", adelay=0.03)
    b = FakeAgent("codex", status=TaskStatus.COMPLETED, output="fast-loser", adelay=0.0)
    pool = FakeWorktreePool(is_git=True)
    monkeypatch.setattr(
        "syncmill.strategies.base.capture_changes",
        lambda p, base=None, *, git_dir=None, lfs_root=None: CapturedChanges(tuple(sorted({"claude_file.py"} if "claude" in str(p) else {"codex_file.py"})), ""),
    )
    r = _run_compete([a, b], FakeMemory(), pool=pool)
    assert r.agent_id == "claude"  # priority winner, despite finishing last
    assert r.output == "slow-winner"
    assert r.files_changed == ["claude_file.py"]  # the winner's OWN worktree


def test_compete_all_fail_duration_is_max_not_sum():
    # agents ran concurrently, so the all-failed wall-clock is the SLOWEST one,
    # not the sum (which would overstate it, unlike sequential Route).
    a = FakeAgent("claude", status=TaskStatus.FAILED, error="a", duration=2.0)
    b = FakeAgent("codex", status=TaskStatus.FAILED, error="b", duration=5.0)
    r = _run_compete([a, b], FakeMemory())
    assert r.status is TaskStatus.FAILED
    assert r.duration_seconds == 5.0  # max(2.0, 5.0), not 7.0


def test_compete_all_fail_aggregates():
    a = FakeAgent("claude", status=TaskStatus.FAILED, error="auth")
    b = FakeAgent("codex", status=TaskStatus.FAILED, error=None, exit_code=3)
    r = _run_compete([a, b], FakeMemory())
    assert r.status is TaskStatus.FAILED
    assert r.agent_id == "none"
    assert r.error.startswith("All agents failed:")
    assert "[claude] auth" in r.error
    assert "[codex] exit_code=3" in r.error


def test_compete_winner_files_changed_from_its_own_worktree(monkeypatch):
    # the winner's files_changed reflect ITS worktree only — a loser's diff in a
    # different worktree never leaks in.
    a = FakeAgent("claude", status=TaskStatus.FAILED, error="x")
    b = FakeAgent("codex", status=TaskStatus.COMPLETED)
    pool = FakeWorktreePool(is_git=True)
    monkeypatch.setattr(
        "syncmill.strategies.base.capture_changes",
        lambda p, base=None, *, git_dir=None, lfs_root=None: CapturedChanges(tuple(sorted({"codex_only.py"} if "codex" in str(p) else {"claude_partial.py"})), ""),
    )
    r = _run_compete([a, b], FakeMemory(), pool=pool)
    assert r.files_changed == ["codex_only.py"]


def test_compete_non_git_degrades_cleanly():
    # tempdir fallback: no diffing → first-completed-by-priority still wins,
    # files_changed empty.
    a = FakeAgent("claude", status=TaskStatus.COMPLETED, output="A")
    b = FakeAgent("codex", status=TaskStatus.COMPLETED, output="B")
    r = _run_compete([a, b], FakeMemory(), pool=FakeWorktreePool(is_git=False))
    assert r.agent_id == "claude"
    assert r.files_changed == []


def test_compete_enriches_prompt_with_context():
    a = FakeAgent("claude")
    _run_compete([a], FakeMemory(context="prior knowledge"))
    sent = a.calls[0]["prompt"]
    assert sent == "Context from previous work:\nprior knowledge\n\n---\n\nTask: do it"


def test_compete_passes_per_agent_timeout():
    # the timeout_for closure routes each agent's configured timeout correctly
    cfg = SyncmillConfig()
    cfg.claude.timeout_seconds = 11
    cfg.codex.timeout_seconds = 22
    a, b = FakeAgent("claude"), FakeAgent("codex")
    _run_compete([a, b], FakeMemory(), config=cfg)
    assert a.calls[0]["timeout"] == 11
    assert b.calls[0]["timeout"] == 22


def test_compete_survives_dead_memory():
    # a fully-failing memtomem must degrade, not abort the head-to-head
    mem = make_memory(FakeBackend(raise_on={"search", "ensure_ready"}))
    a = FakeAgent("claude", status=TaskStatus.COMPLETED)
    r = _run_compete([a], mem)
    assert r.status is TaskStatus.COMPLETED
    assert a.calls[0]["prompt"] == "do it"  # no context injected
    assert mem.degraded is True


def test_compete_no_agents_is_defensive_failure():
    # the Supervisor guards this, but the strategy must not raise standalone
    r = _run_compete([], FakeMemory())
    assert r.status is TaskStatus.FAILED
    assert r.agent_id == "none"
    assert r.error == "No agents available"


def test_select_winner_picks_first_completed_and_pairs_worktree():
    from conftest import FakeWorktree

    wts = [FakeWorktree(Path("/tmp/a")), FakeWorktree(Path("/tmp/b"))]
    results = [
        TaskResult(Task(prompt="").id, "claude", TaskStatus.FAILED, "", 1, 0.0),
        TaskResult(Task(prompt="").id, "codex", TaskStatus.COMPLETED, "ok", 0, 0.0),
    ]
    winner = _select_winner(wts, results)
    assert winner is not None
    res, wt = winner
    assert res.agent_id == "codex"  # first COMPLETED in order
    assert wt is wts[1]  # paired with ITS worktree, not the loser's


def test_select_winner_none_when_all_failed():
    from conftest import FakeWorktree

    wts = [FakeWorktree(Path("/tmp/a"))]
    results = [TaskResult(Task(prompt="").id, "claude", TaskStatus.FAILED, "", 1, 0.0)]
    assert _select_winner(wts, results) is None


# ── CompeteStrategy + quality gate (#10) ─────────────────────────────────


def test_compete_prefers_gate_passer_over_higher_priority_failer():
    # acceptance criterion: Compete ranks candidates using gate results. The
    # higher-priority claude COMPLETED but fails the gate, so the gate-passing
    # codex wins — selection downranks the failer.
    a = FakeAgent("claude", status=TaskStatus.COMPLETED, output="claude-work")
    b = FakeAgent("codex", status=TaskStatus.COMPLETED, output="codex-work")
    gate = FakeGate(by_agent={"claude": False, "codex": True})
    r = _run_compete([a, b], FakeMemory(), gate=gate)
    assert r.status is TaskStatus.COMPLETED
    assert r.agent_id == "codex"
    assert r.output == "codex-work"
    assert r.gate is not None and r.gate.passed is True
    # claude was gated (and failed) before codex was gated (and won)
    assert gate.evaluated == ["claude", "codex"]


def test_compete_gating_walks_priority_and_stops_at_first_passer():
    # 3 completers, [fails, passes, would-pass]: gating walks priority order, stops
    # at the first passer (codex), and never touches the lower-priority kimi.
    a = FakeAgent("claude", status=TaskStatus.COMPLETED, output="claude")
    b = FakeAgent("codex", status=TaskStatus.COMPLETED, output="codex-win")
    c = FakeAgent("kimi-code", status=TaskStatus.COMPLETED, output="kimi")
    gate = FakeGate(by_agent={"claude": False, "codex": True})  # kimi defaults pass
    r = _run_compete([a, b, c], FakeMemory(), gate=gate)
    assert r.agent_id == "codex"
    assert gate.evaluated == ["claude", "codex"]  # kimi never gated (lazy)


def test_compete_priority_breaks_tie_among_gate_passers():
    # when several completers pass the gate, the highest-priority one still wins —
    # priority is the deterministic tie-break, and gating is lazy (stops at the
    # first passer, so the lower-priority codex is never gated).
    a = FakeAgent("claude", status=TaskStatus.COMPLETED, output="claude-win")
    b = FakeAgent("codex", status=TaskStatus.COMPLETED, output="codex")
    gate = FakeGate(passes=True)
    r = _run_compete([a, b], FakeMemory(), gate=gate)
    assert r.agent_id == "claude"
    assert gate.evaluated == ["claude"]  # lazy: stopped at the first passer


def test_compete_all_fail_gate_aggregates_with_gate_errors():
    # every completer fails the gate → no winner → aggregate failure naming the
    # gate failures (not bogus exit codes), like Route's all-fail-gate case.
    a = FakeAgent("claude", status=TaskStatus.COMPLETED, output="a")
    b = FakeAgent("codex", status=TaskStatus.COMPLETED, output="b")
    r = _run_compete([a, b], FakeMemory(), gate=FakeGate(passes=False))
    assert r.status is TaskStatus.FAILED
    assert r.agent_id == "none"
    assert "[claude] quality gate failed" in r.error
    assert "[codex] quality gate failed" in r.error


def test_compete_gate_failer_does_not_block_a_real_failure_report():
    # a genuinely failed agent (not gated) and a gate-failer both appear in the
    # aggregate, each with its own reason.
    a = FakeAgent("claude", status=TaskStatus.FAILED, error="crashed")
    b = FakeAgent("codex", status=TaskStatus.COMPLETED, output="b")
    gate = FakeGate(by_agent={"codex": False})
    r = _run_compete([a, b], FakeMemory(), gate=gate)
    assert r.status is TaskStatus.FAILED
    assert "[claude] crashed" in r.error
    assert "[codex] quality gate failed" in r.error
    assert gate.evaluated == ["codex"]  # claude's outright failure skipped the gate


@pytest.fixture
def stub_gate_capture(monkeypatch):
    """``_gate_accepts`` captures before gating, and these worktrees are not repos."""
    monkeypatch.setattr(
        "syncmill.strategies.base.capture_changes",
        lambda path, base=None, *, git_dir=None, lfs_root=None: CapturedChanges((), ""),
    )


@pytest.mark.usefixtures("stub_gate_capture")
def test_select_winner_with_gate_picks_first_passer(monkeypatch):
    from conftest import FakeWorktree

    wts = [FakeWorktree(Path("/tmp/a")), FakeWorktree(Path("/tmp/b"))]
    wts[0].agent_id, wts[1].agent_id = "claude", "codex"
    results = [
        TaskResult(Task(prompt="").id, "claude", TaskStatus.COMPLETED, "a", 0, 0.0),
        TaskResult(Task(prompt="").id, "codex", TaskStatus.COMPLETED, "b", 0, 0.0),
    ]
    gate = FakeGate(by_agent={"claude": False, "codex": True})
    winner = _select_winner(wts, results, gate)
    assert winner is not None
    res, wt = winner
    assert res.agent_id == "codex" and wt is wts[1]
    # the rejected claude was downgraded in place so the caller can report it
    assert results[0].status is TaskStatus.FAILED
    assert "quality gate failed" in results[0].error


@pytest.mark.usefixtures("stub_gate_capture")
def test_select_winner_with_gate_none_when_no_passer():
    from conftest import FakeWorktree

    wts = [FakeWorktree(Path("/tmp/a"))]
    wts[0].agent_id = "claude"
    results = [TaskResult(Task(prompt="").id, "claude", TaskStatus.COMPLETED, "a", 0, 0.0)]
    assert _select_winner(wts, results, FakeGate(passes=False)) is None
    assert results[0].status is TaskStatus.FAILED  # downgraded


@pytest.mark.usefixtures("stub_gate_capture")
def test_select_winner_priority_does_not_fall_through_gate_failure():
    from conftest import FakeWorktree

    wts = [FakeWorktree(Path("/tmp/a")), FakeWorktree(Path("/tmp/b"))]
    wts[0].agent_id, wts[1].agent_id = "claude", "codex"
    results = [
        TaskResult(Task(prompt="").id, "claude", TaskStatus.COMPLETED, "a", 0, 0.0),
        TaskResult(Task(prompt="").id, "codex", TaskStatus.COMPLETED, "b", 0, 0.0),
    ]
    gate = FakeGate(by_agent={"claude": False, "codex": True})
    assert _select_winner(wts, results, gate, mode="priority") is None
    assert gate.evaluated == ["claude"]


@pytest.mark.usefixtures("stub_gate_capture")
def test_select_winner_judge_honors_structured_verdict():
    from conftest import FakeWorktree

    wts = [FakeWorktree(Path("/tmp/a")), FakeWorktree(Path("/tmp/b"))]
    wts[0].agent_id, wts[1].agent_id = "claude", "codex"
    results = [
        TaskResult(Task(prompt="").id, "claude", TaskStatus.COMPLETED, "a", 0, 0.0),
        TaskResult(Task(prompt="").id, "codex", TaskStatus.COMPLETED, "b", 0, 0.0),
    ]
    judge = FakeAgent("claude", output="analysis\nWINNER: codex")
    pool = FakeWorktreePool()
    config = SyncmillConfig()
    config.selection.mode = "judge"
    config.selection.judge_agent = "claude"
    winner = _select_winner(
        wts,
        results,
        FakeGate(passes=True),
        mode="judge",
        agents=[judge],
        pool=pool,
        config=config,
    )
    assert winner is not None
    result, worktree = winner
    assert result.agent_id == "codex"
    assert worktree is wts[1]
    assert pool.acquired == ["claude-judge"]


def _judge_inputs():
    from conftest import FakeWorktree

    wts = [FakeWorktree(Path("/tmp/a")), FakeWorktree(Path("/tmp/b"))]
    wts[0].agent_id, wts[1].agent_id = "claude", "codex"
    results = [
        TaskResult(Task(prompt="").id, "claude", TaskStatus.COMPLETED, "a", 0, 0.0),
        TaskResult(Task(prompt="").id, "codex", TaskStatus.COMPLETED, "b", 0, 0.0),
    ]
    config = SyncmillConfig()
    config.selection.mode = "judge"
    config.selection.judge_agent = "claude"
    return wts, results, config


@pytest.mark.usefixtures("stub_gate_capture")
def test_select_winner_judge_worktree_failure_falls_back_to_verified_priority():
    # Judging is a preference between candidates that already PASSED the gate, so
    # a failure to run it must never discard a good winner and fail the run.
    wts, results, config = _judge_inputs()

    class _BrokenPool(FakeWorktreePool):
        def acquire(self, agent_id):
            raise S.WorkspaceError("no space left on device")

    winner = _select_winner(
        wts, results, FakeGate(passes=True), mode="judge",
        agents=[FakeAgent("claude")], pool=_BrokenPool(), config=config,
    )
    assert winner is not None and winner[0].agent_id == "claude"


@pytest.mark.usefixtures("stub_gate_capture")
def test_select_winner_judge_execute_failure_falls_back_to_verified_priority():
    wts, results, config = _judge_inputs()

    class _BoomAgent(FakeAgent):
        def execute(self, prompt, workdir, timeout):
            raise OSError("judge process died")

    winner = _select_winner(
        wts, results, FakeGate(passes=True), mode="judge",
        agents=[_BoomAgent("claude")], pool=FakeWorktreePool(), config=config,
    )
    assert winner is not None and winner[0].agent_id == "claude"


@pytest.mark.usefixtures("stub_gate_capture")
def test_select_winner_judge_records_a_span():
    # The judge is a whole agent invocation — without a span the trace
    # under-reports the run's agent calls by exactly the +1 the RunPlan promises.
    from conftest import FakeTracer

    wts, results, config = _judge_inputs()
    tracer = FakeTracer()
    judge = FakeAgent("claude", output="analysis\nWINNER: codex")
    winner = _select_winner(
        wts, results, FakeGate(passes=True), mode="judge",
        agents=[judge], pool=FakeWorktreePool(), config=config, tracer=tracer,
    )
    assert winner is not None and winner[0].agent_id == "codex"
    spans = [s for s in tracer.spans if s.node_id == "judge:claude"]
    assert len(spans) == 1
    assert spans[0].node_parent == "run"
    assert spans[0].attrs["phase"] == "judge"
    assert spans[0].status == "completed"
    # Causality never rides timestamps: the judged candidates feed the judge
    # via links (the caller's node naming).
    assert spans[0].links == ("attempt:claude", "attempt:codex")


@pytest.mark.usefixtures("stub_gate_capture")
def test_select_winner_judge_defers_the_span_through_trace_out():
    # With trace_out the judge span is handed back, NOT recorded: it links the
    # candidate spans, which the CALLER records after _select_winner returns —
    # a streaming sink (PhoenixSpanSink) drops spans with unseen link targets,
    # so emitting here would lose the judge and the select span with it.
    from conftest import FakeTracer

    wts, results, config = _judge_inputs()
    tracer = FakeTracer()
    trace_out: dict = {}
    judge = FakeAgent("claude", output="analysis\nWINNER: codex")
    winner = _select_winner(
        wts, results, FakeGate(passes=True), mode="judge",
        agents=[judge], pool=FakeWorktreePool(), config=config, tracer=tracer,
        trace_out=trace_out,
    )
    assert winner is not None and winner[0].agent_id == "codex"
    assert [s for s in tracer.spans if s.node_id == "judge:claude"] == []
    span, verdict = trace_out["judge_span"]
    assert span.node_id == trace_out["judge_node"] == "judge:claude"
    assert span.links == ("attempt:claude", "attempt:codex")
    assert verdict.status is TaskStatus.COMPLETED


@pytest.mark.usefixtures("stub_gate_capture")
def test_select_winner_judge_runs_outside_any_provider_session_scope():
    # The judge's worktree is a throwaway path: a provider session keyed on it
    # would mint a fresh conversation per run — and on a continuation the
    # seeded PARENT conversation would have this ranking prompt appended to
    # the user's history. The judge must execute with the session map unset.
    import syncmill.agents as A

    wts, results, config = _judge_inputs()
    seen: list = []

    class _ProbeJudge(FakeAgent):
        def execute(self, prompt, workdir, timeout):
            seen.append(A._PROVIDER_SESSIONS.get())
            return super().execute(prompt, workdir, timeout)

    judge = _ProbeJudge("claude", output="WINNER: claude")
    with A.provider_session_scope(seed={"claude": "parent-conversation"}):
        winner = _select_winner(
            wts, results, FakeGate(passes=True), mode="judge",
            agents=[judge], pool=FakeWorktreePool(), config=config,
        )
    assert winner is not None
    assert seen == [None]


def test_run_plan_bound_covers_the_judge_call():
    # The bound is a promise the artifact records, so it must cover every call the
    # run can make — judge selection spends one more than the phases alone.
    from syncmill.planning import build_run_plan

    config = SyncmillConfig(default_strategy="compete")
    verified = build_run_plan(config, ["claude", "codex"]).maximum_agent_calls
    config.selection.mode = "judge"
    assert build_run_plan(config, ["claude", "codex"]).maximum_agent_calls == (
        verified + 1
    )
    # Route/pipeline never reach the select seam, so judge mode changes nothing.
    seq = SyncmillConfig(default_strategy="route")
    seq_calls = build_run_plan(seq, ["claude", "codex"]).maximum_agent_calls
    seq.selection.mode = "judge"
    assert build_run_plan(seq, ["claude", "codex"]).maximum_agent_calls == seq_calls


def test_build_run_plan_rejects_an_unknown_strategy():
    # The bare else silently attributed an unknown strategy to decompose's
    # topology — a wrong promise recorded into the plan artifact. Mirror
    # _make_strategy's hard fail instead.
    from syncmill.planning import build_run_plan

    config = SyncmillConfig()
    config.default_strategy = "bogus"  # post-construction, the CLI-mutation path
    with pytest.raises(ValueError, match="unknown strategy"):
        build_run_plan(config, ["claude"])


def test_build_run_plan_selection_is_na_without_a_select_phase():
    # route/pipeline never reach _select_winner; printing `selection: judge`
    # for them promised a selection that never runs.
    from syncmill.planning import build_run_plan

    seq = SyncmillConfig(default_strategy="pipeline")
    seq.selection.mode = "judge"
    assert build_run_plan(seq, ["claude"]).selection == "n/a"
    comp = SyncmillConfig(default_strategy="compete")
    comp.selection.mode = "judge"
    assert build_run_plan(comp, ["claude"]).selection == "judge"


# ── CouncilStrategy ──────────────────────────────────────────────────────

# Stable substrings from supervisor.py's council prompt templates, used to tell
# which phase a recorded agent call belongs to.
_PROPOSE_MARK = "Draft and implement your"
_CRITIQUE_MARK = "Critique those ideas"
_SYNTH_MARK = "Synthesize them into a single best FINAL"


def _phase_of(prompt: str) -> str:
    """Classify a council prompt into its phase by template marker. Each phase is
    anchored to its OWN marker (propose included) and an unrecognized prompt raises
    — so a drifted template fails loudly here instead of being silently bucketed as
    'propose'."""
    if _SYNTH_MARK in prompt:
        return "synthesize"
    if _CRITIQUE_MARK in prompt:
        return "critique"
    if _PROPOSE_MARK in prompt:
        return "propose"
    raise AssertionError(f"prompt matches no known council phase marker: {prompt!r}")


def _council_phases(agent) -> list[str]:
    """The phase sequence an agent was driven through, from its recorded prompts."""
    return [_phase_of(c["prompt"]) for c in agent.calls]


class _PhaseAgent:
    """An AgentRunner whose status is scripted PER PHASE (propose / critique /
    synthesize), detected from the council prompt markers — so a test can make an
    agent propose+critique fine but fail only at synthesis. Records calls like
    FakeAgent. Council drives the async path, so execute() must never be reached."""

    def __init__(
        self,
        agent_id: str,
        *,
        propose: TaskStatus = TaskStatus.COMPLETED,
        critique: TaskStatus = TaskStatus.COMPLETED,
        synthesize: TaskStatus = TaskStatus.COMPLETED,
        output: str = "ok",
        error: str | None = None,
        duration: float = 0.01,
    ):
        self._agent_id = agent_id
        self._status = {"propose": propose, "critique": critique, "synthesize": synthesize}
        self._output = output
        self._error = error
        self._duration = duration
        self.calls: list[dict] = []

    @property
    def agent_id(self) -> str:
        return self._agent_id

    @staticmethod
    def _phase(prompt: str) -> str:
        return _phase_of(prompt)

    def execute(self, prompt, workdir, timeout):  # pragma: no cover - async path only
        raise AssertionError("council must run agents via aexecute, not execute")

    async def aexecute(self, prompt, workdir, timeout):
        self.calls.append({"prompt": prompt, "workdir": workdir, "timeout": timeout})
        status = self._status[self._phase(prompt)]
        ok = status is TaskStatus.COMPLETED
        return TaskResult(
            task_id=uuid.uuid4(),
            agent_id=self._agent_id,
            status=status,
            output=self._output,
            exit_code=0 if ok else 1,
            duration_seconds=self._duration,
            error=None if ok else self._error,
        )


def _run_council(agents, memory, *, config=None, task=None, pool=None, gate=None, breaker=None, monitor=None, tracer=None):
    return CouncilStrategy().execute(
        task=task or Task(prompt="do it"),
        agents=agents,
        memory=memory,
        pool=pool or FakeWorktreePool(),
        config=config or SyncmillConfig(),
        gate=gate,
        breaker=breaker,
        monitor=monitor,
        tracer=tracer,
    )


def test_council_runs_propose_critique_synthesize():
    # rounds=1 → every member runs propose + 1 critique + synthesize (3 phases),
    # each REUSING its own worktree across all three.
    a = FakeAgent("claude", output="A")
    b = FakeAgent("codex", output="B")
    pool = FakeWorktreePool()
    r = _run_council([a, b], FakeMemory(), pool=pool)
    assert r.status is TaskStatus.COMPLETED
    assert r.agent_id == "claude"  # priority winner among the synthesizers
    assert _council_phases(a) == ["propose", "critique", "synthesize"]
    assert _council_phases(b) == ["propose", "critique", "synthesize"]
    assert pool.acquired == ["claude", "codex"]  # one worktree per agent, up front
    # each agent reused its single worktree across all phases; trees stay distinct
    assert len({c["workdir"] for c in a.calls}) == 1
    assert a.calls[0]["workdir"] != b.calls[0]["workdir"]


def test_council_result_reflects_more_than_one_agent():
    # ACCEPTANCE (a): the synthesized result reflects >1 agent's input — the winning
    # synthesizer's prompt carried the council's shared proposals (echo_shared
    # replays everything share_result wrote).
    a = FakeAgent("claude", output="claude-proposal")
    b = FakeAgent("codex", output="codex-proposal")
    r = _run_council([a, b], FakeMemory(echo_shared=True))
    assert r.agent_id == "claude"
    synth_prompt = a.calls[-1]["prompt"]  # claude's synthesize-phase prompt
    assert _SYNTH_MARK in synth_prompt
    assert "claude-proposal" in synth_prompt and "codex-proposal" in synth_prompt


def test_council_multi_round_runs_extra_critique_rounds():
    # ACCEPTANCE (b): rounds knob drives a genuine multi-round council.
    cfg = SyncmillConfig(council=CouncilConfig(rounds=2))
    a = FakeAgent("claude")
    b = FakeAgent("codex")
    mem = FakeMemory()
    _run_council([a, b], mem, config=cfg)
    assert _council_phases(a) == ["propose", "critique", "critique", "synthesize"]
    assert _council_phases(b) == ["propose", "critique", "critique", "synthesize"]
    # Propose phase reads general context (None); round 1 critique filters for proposals only;
    # subsequent rounds and synthesis include prior critiques
    assert mem.tag_filters == [
        None,
        "council-proposal",
        "council-proposal,council-critique",
        "council-proposal,council-critique",
    ]


def test_council_critique_round_sees_proposals():
    # each critique round reads the council's proposals back from `shared` — the
    # deliberation channel — so a member's refinement prompt carries its peers'
    # proposals (not just the synthesizer's, which a later test covers).
    a = FakeAgent("claude", output="claude-proposal")
    b = FakeAgent("codex", output="codex-proposal")
    _run_council([a, b], FakeMemory(echo_shared=True))
    critique_prompt = a.calls[1]["prompt"]  # claude's first critique-phase prompt
    assert _CRITIQUE_MARK in critique_prompt
    assert "claude-proposal" in critique_prompt and "codex-proposal" in critique_prompt


def test_council_critique_failure_tolerated():
    # documented contract: a member whose CRITIQUE fails is tolerated — the failed
    # critique is not shared, the member is NOT dropped, and it still synthesizes
    # (and can even win). Synthesis re-runs everyone, so a failed critique round is
    # a soft hiccup, not a chain-breaker.
    a = _PhaseAgent("claude", critique=TaskStatus.FAILED, error="crit-down", output="claude-fin")
    b = _PhaseAgent("codex", output="codex-fin")
    mem = FakeMemory()
    r = _run_council([a, b], mem)
    assert r.status is TaskStatus.COMPLETED and r.agent_id == "claude"  # synthesized + won
    # both members ran all 3 phases — claude was not dropped after its failed critique
    assert _council_phases(a) == ["propose", "critique", "synthesize"]
    assert _council_phases(b) == ["propose", "critique", "synthesize"]
    # claude's failed critique was NOT shared (only its proposal); codex shared both
    shared_agents = [res.agent_id for _, res in mem.shared]
    assert shared_agents.count("claude") == 1  # proposal only — failed critique skipped
    assert shared_agents.count("codex") == 2  # proposal + critique
    # each deliberation artifact is kind-tagged for unified-search retrieval
    assert sorted(mem.share_kinds) == [
        "council-critique",
        "council-proposal",
        "council-proposal",
    ]


def test_council_winner_is_priority_not_duration():
    # determinism: the higher-priority synthesizer wins even when it is the slower
    # one — selection never reads duration (same rule as Compete's _select_winner).
    a = FakeAgent("claude", output="slow", duration=9.0)
    b = FakeAgent("codex", output="fast", duration=0.01)
    r = _run_council([a, b], FakeMemory())
    assert r.agent_id == "claude"
    assert r.output == "slow"


def test_council_runs_each_phase_concurrently():
    # headline property: a council phase OVERLAPS its members (max_active == N), and
    # it drives the async path (execute must never run).
    state = {"active": 0, "max_active": 0}

    class _ProbeAgent:
        def __init__(self, agent_id):
            self._agent_id = agent_id
            self.calls: list[str] = []

        @property
        def agent_id(self):
            return self._agent_id

        def execute(self, prompt, workdir, timeout):  # pragma: no cover
            raise AssertionError("council must run agents via aexecute, not execute")

        async def aexecute(self, prompt, workdir, timeout):
            self.calls.append(prompt)
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
            await asyncio.sleep(0.02)
            state["active"] -= 1
            return TaskResult(
                uuid.uuid4(), self._agent_id, TaskStatus.COMPLETED, "ok", 0, 0.02
            )

    agents = [_ProbeAgent("claude"), _ProbeAgent("codex"), _ProbeAgent("kimi-code")]
    r = _run_council(agents, FakeMemory())
    assert state["max_active"] == 3  # a phase's members were all inside aexecute at once
    assert r.agent_id == "claude"


def test_council_proposer_failure_excluded_from_deliberation():
    # an agent that fails to PROPOSE is not a council member — it never critiques or
    # synthesizes, and its (absent) proposal is never shared.
    a = FakeAgent("claude", status=TaskStatus.FAILED, error="cant propose")
    b = FakeAgent("codex", output="B")
    mem = FakeMemory()
    r = _run_council([a, b], mem)
    assert r.status is TaskStatus.COMPLETED and r.agent_id == "codex"
    assert _council_phases(a) == ["propose"]  # dropped after a failed propose
    assert _council_phases(b) == ["propose", "critique", "synthesize"]
    assert "claude" not in [res.agent_id for _, res in mem.shared]


def test_council_all_propose_fail_aggregates():
    # nobody proposes → no members → aggregate failure; agents ran concurrently so
    # the wall-clock is the slowest, not the sum (like Compete).
    a = FakeAgent("claude", status=TaskStatus.FAILED, error="a-down", duration=2.0)
    b = FakeAgent("codex", status=TaskStatus.FAILED, error="b-down", duration=5.0)
    r = _run_council([a, b], FakeMemory())
    assert r.status is TaskStatus.FAILED and r.agent_id == "none"
    assert r.error.startswith("All agents failed:")
    assert "[claude] a-down" in r.error and "[codex] b-down" in r.error
    assert r.duration_seconds == 5.0  # max(2,5), not 7
    assert _council_phases(a) == ["propose"] and _council_phases(b) == ["propose"]


def test_council_synthesis_all_fail_aggregates():
    # members propose + critique fine but every synthesis fails → no winner →
    # aggregate failure naming the synthesis errors.
    a = _PhaseAgent("claude", synthesize=TaskStatus.FAILED, error="synth-down")
    b = _PhaseAgent("codex", synthesize=TaskStatus.FAILED, error="synth-down")
    r = _run_council([a, b], FakeMemory())
    assert r.status is TaskStatus.FAILED and r.agent_id == "none"
    assert "[claude] synth-down" in r.error and "[codex] synth-down" in r.error
    assert _council_phases(a) == ["propose", "critique", "synthesize"]


def test_council_duration_is_sum_of_phase_maxes():
    # whole-council wall-clock = slowest propose + slowest critique + slowest synth.
    a = FakeAgent("claude", output="A", duration=1.0)
    b = FakeAgent("codex", output="B", duration=2.0)
    r = _run_council([a, b], FakeMemory())  # rounds=1
    assert r.duration_seconds == 6.0  # 2.0 + 2.0 + 2.0


def test_council_duration_accumulates_every_critique_round():
    # rounds=2 → the per-round `elapsed += max(...)` runs once PER critique round,
    # so the wall-clock counts BOTH rounds (propose + 2 critiques + synth). Guards a
    # regression that hoisted the accumulation out of the loop (invisible at rounds=1).
    cfg = SyncmillConfig(council=CouncilConfig(rounds=2))
    a = FakeAgent("claude", output="A", duration=1.0)
    b = FakeAgent("codex", output="B", duration=2.0)
    r = _run_council([a, b], FakeMemory(), config=cfg)
    assert r.duration_seconds == 8.0  # 2.0 * (propose + critique + critique + synth)


def test_council_winner_files_changed_from_its_own_worktree(monkeypatch):
    a = FakeAgent("claude", output="A")
    b = FakeAgent("codex", output="B")
    pool = FakeWorktreePool(is_git=True)
    monkeypatch.setattr(
        "syncmill.strategies.base.capture_changes",
        lambda p, base=None, *, git_dir=None, lfs_root=None: CapturedChanges(tuple(sorted({"claude_file.py"} if "claude" in str(p) else {"codex_file.py"})), ""),
    )
    r = _run_council([a, b], FakeMemory(), pool=pool)
    assert r.agent_id == "claude"
    assert r.files_changed == ["claude_file.py"]  # the winner's OWN worktree


def test_council_non_git_degrades_cleanly():
    a = FakeAgent("claude", output="A")
    r = _run_council([a], FakeMemory(), pool=FakeWorktreePool(is_git=False))
    assert r.status is TaskStatus.COMPLETED
    assert r.files_changed == []


def test_council_passes_per_agent_timeout():
    cfg = SyncmillConfig()
    cfg.claude.timeout_seconds = 11
    cfg.codex.timeout_seconds = 22
    a, b = FakeAgent("claude"), FakeAgent("codex")
    _run_council([a, b], FakeMemory(), config=cfg)
    assert all(c["timeout"] == 11 for c in a.calls)
    assert all(c["timeout"] == 22 for c in b.calls)


def test_council_survives_dead_memory():
    # a fully-failing memtomem must degrade, not abort the council
    mem = make_memory(FakeBackend(raise_on={"search", "ensure_ready", "add"}))
    a = FakeAgent("claude", output="A")
    r = _run_council([a], mem)
    assert r.status is TaskStatus.COMPLETED and r.agent_id == "claude"
    assert mem.degraded is True
    assert len(a.calls) == 3  # all phases still ran (propose + critique + synthesize)
    # NO recalled context at any phase; later phases still get the total handoff
    assert a.calls[0]["prompt"].startswith("You are one member")  # propose
    synth = a.calls[-1]["prompt"]
    assert "Context from previous work" not in synth
    assert synth.startswith("Results from earlier phases")
    assert "Proposal from claude" in synth and "Critique round 1 from claude" in synth
    assert _SYNTH_MARK in synth


class _CountingPhaseAgent(_PhaseAgent):
    """A _PhaseAgent whose output names its agent, phase and call number, so a
    test can tell which earlier result reached which later prompt."""

    async def aexecute(self, prompt, workdir, timeout):
        result = await super().aexecute(prompt, workdir, timeout)
        result.output = f"{self.agent_id}:{_phase_of(prompt)}:{len(self.calls)}"
        return result


def test_council_hands_every_proposal_and_latest_critiques_forward():
    # #125: each critique round sees every proposal plus the PREVIOUS round's
    # critiques; synthesis sees every proposal plus the final round's.
    cfg = SyncmillConfig()
    cfg.council.rounds = 2
    a = _CountingPhaseAgent("claude")
    b = _CountingPhaseAgent("codex", critique=TaskStatus.FAILED, error="timeout")
    r = _run_council([a, b], FakeMemory(), config=cfg)
    assert r.status is TaskStatus.COMPLETED
    round1, round2, synth = (c["prompt"] for c in a.calls[1:])
    for prompt in (round1, round2, synth):
        assert "Proposal from claude\nclaude:propose:1" in prompt
        assert "Proposal from codex\ncodex:propose:1" in prompt
    assert "Critique round" not in round1
    assert "Critique round 1 from claude\nclaude:critique:2" in round2
    # a failed critique is a visible gap, not a silent absence
    assert "Critique round 1 from codex\n(did not complete: timeout)" in round2
    assert "Critique round 1" not in synth  # only the latest round carries on
    assert "Critique round 2 from claude\nclaude:critique:3" in synth
    assert round2.index("Proposal from codex") < round2.index("Critique round 1 from claude")


def test_council_no_agents_is_defensive_failure():
    r = _run_council([], FakeMemory())
    assert r.status is TaskStatus.FAILED and r.agent_id == "none"
    assert r.error == "No agents available"


# ── CouncilStrategy + quality gate (#10) ─────────────────────────────────


def test_council_gate_selects_passing_synthesizer():
    # the gate ranks the synthesized candidates via _select_winner: the
    # higher-priority claude completes but fails the gate, so codex wins.
    a = FakeAgent("claude", output="claude-final")
    b = FakeAgent("codex", output="codex-final")
    gate = FakeGate(by_agent={"claude": False, "codex": True})
    r = _run_council([a, b], FakeMemory(), gate=gate)
    assert r.status is TaskStatus.COMPLETED and r.agent_id == "codex"
    assert r.gate is not None and r.gate.passed is True
    assert gate.evaluated == ["claude", "codex"]  # gated only at synthesis, in order


def test_council_all_fail_gate_aggregates():
    a = FakeAgent("claude", output="a")
    b = FakeAgent("codex", output="b")
    r = _run_council([a, b], FakeMemory(), gate=FakeGate(passes=False))
    assert r.status is TaskStatus.FAILED and r.agent_id == "none"
    assert "[claude] quality gate failed" in r.error
    assert "[codex] quality gate failed" in r.error


# ── CouncilStrategy + circuit breaker (#8) ───────────────────────────────


def test_council_breaker_records_once_at_propose():
    # THE council breaker rule: each agent is recorded EXACTLY ONCE (its propose
    # outcome) even though members run 2+rounds times — preserving the
    # one-record-per-run semantics the cross-run threshold relies on.
    a = FakeAgent("claude")
    b = FakeAgent("codex")
    breaker = FakeBreaker()
    _run_council([a, b], FakeMemory(), breaker=breaker)
    assert breaker.recorded == [
        ("claude", TaskStatus.COMPLETED),
        ("codex", TaskStatus.COMPLETED),
    ]
    # sanity: they really ran 3 phases each, yet were recorded once
    assert len(a.calls) == 3 and len(b.calls) == 3


def test_council_breaker_records_once_even_with_multiple_rounds():
    # The recording-once rule must hold as `rounds` scales: with rounds=2 each
    # member runs 4 phases (propose + 2 critiques + synth), yet the breaker is still
    # recorded EXACTLY once per agent (its propose outcome). Guards a rounds-scaling
    # recording regression — e.g. a stray record inside the critique loop — that a
    # rounds=1 run cannot distinguish.
    cfg = SyncmillConfig(council=CouncilConfig(rounds=2))
    a = FakeAgent("claude")
    b = FakeAgent("codex")
    breaker = FakeBreaker()
    _run_council([a, b], FakeMemory(), config=cfg, breaker=breaker)
    assert breaker.recorded == [
        ("claude", TaskStatus.COMPLETED),
        ("codex", TaskStatus.COMPLETED),
    ]
    # sanity: they really ran 4 phases each, yet were recorded once
    assert len(a.calls) == 4 and len(b.calls) == 4


def test_council_skips_open_agent_and_deliberates_with_rest():
    a = FakeAgent("claude")
    b = FakeAgent("codex")
    breaker = FakeBreaker(open_agents={"claude"})
    pool = FakeWorktreePool()
    r = _run_council([a, b], FakeMemory(), pool=pool, breaker=breaker)
    assert r.agent_id == "codex"
    assert a.calls == []  # claude's circuit OPEN → never ran
    assert pool.acquired == ["codex"]  # only the runnable agent got a worktree
    assert breaker.recorded == [("codex", TaskStatus.COMPLETED)]


def test_council_all_open_returns_breaker_failure():
    a = FakeAgent("claude")
    b = FakeAgent("codex")
    breaker = FakeBreaker(open_agents={"claude", "codex"})
    r = _run_council([a, b], FakeMemory(), breaker=breaker)
    assert r.status is TaskStatus.FAILED
    assert "circuit-open" in r.error
    assert breaker.recorded == []  # nothing ran
    assert a.calls == [] and b.calls == []


def test_council_propose_failure_recorded_as_failed():
    a = FakeAgent("claude", status=TaskStatus.FAILED, error="x")
    b = FakeAgent("codex")
    breaker = FakeBreaker()
    _run_council([a, b], FakeMemory(), breaker=breaker)
    assert breaker.recorded == [
        ("claude", TaskStatus.FAILED),  # raw propose outcome
        ("codex", TaskStatus.COMPLETED),
    ]


def test_council_gate_failure_does_not_trip_breaker():
    # a working agent whose SYNTHESIS is gate-rejected is still recorded COMPLETED
    # (raw propose status, pre-gate) — a quality verdict never trips the breaker.
    a = FakeAgent("claude", output="work")
    breaker = FakeBreaker()
    r = _run_council([a], FakeMemory(), gate=FakeGate(passes=False), breaker=breaker)
    assert r.status is TaskStatus.FAILED  # gate rejected → no winner
    assert breaker.recorded == [("claude", TaskStatus.COMPLETED)]  # but it RAN


# ── DecomposeStrategy ────────────────────────────────────────────────────

# Stable substrings from decompose.py's prompt templates, used to tell which phase
# a recorded agent call belongs to.
_PLAN_MARK = "You are the planner"
_SUBTASK_MARK = "implementing subtask"
_DSYNTH_MARK = "Integrate that work into a single"


def _decompose_phase_of(prompt: str) -> str:
    """Classify a decompose prompt into its phase by template marker; an
    unrecognized prompt raises, so a drifted template fails loudly here."""
    if _DSYNTH_MARK in prompt:
        return "synthesize"
    if _SUBTASK_MARK in prompt:
        return "subtask"
    if _PLAN_MARK in prompt:
        return "plan"
    raise AssertionError(f"prompt matches no known decompose phase marker: {prompt!r}")


def _decompose_phases(agent) -> list[str]:
    """The phase sequence an agent was driven through, from its recorded prompts."""
    return [_decompose_phase_of(c["prompt"]) for c in agent.calls]


class _DecomposeAgent:
    """AgentRunner whose status is scripted PER PHASE (plan / subtask / synthesize),
    detected from the decompose prompt markers.

    The planner runs via the SYNC ``execute`` path (a single sequential step);
    subtasks + synthesis run via the async ``aexecute`` fan-outs — so this honors
    both paths (unlike council's _PhaseAgent, which forbids sync ``execute``).
    ``plan_output`` is what the plan phase returns (the JSON the planner emits);
    ``output`` is what subtask/synth phases return. Records every call so a test can
    assert the phase sequence + which agent got which subtask."""

    def __init__(
        self,
        agent_id: str,
        *,
        plan: TaskStatus = TaskStatus.COMPLETED,
        subtask: TaskStatus = TaskStatus.COMPLETED,
        synthesize: TaskStatus = TaskStatus.COMPLETED,
        plan_output: str = '["alpha", "beta"]',
        output: str = "ok",
        error: str | None = None,
        duration: float = 0.01,
    ):
        self._agent_id = agent_id
        self._status = {"plan": plan, "subtask": subtask, "synthesize": synthesize}
        self._plan_output = plan_output
        self._output = output
        self._error = error
        self._duration = duration
        self.calls: list[dict] = []

    @property
    def agent_id(self) -> str:
        return self._agent_id

    def _result(self, prompt: str) -> TaskResult:
        phase = _decompose_phase_of(prompt)
        status = self._status[phase]
        ok = status is TaskStatus.COMPLETED
        out = self._plan_output if phase == "plan" else self._output
        return TaskResult(
            task_id=uuid.uuid4(),
            agent_id=self._agent_id,
            status=status,
            output=out,
            exit_code=0 if ok else 1,
            duration_seconds=self._duration,
            error=None if ok else self._error,
        )

    def execute(self, prompt, workdir, timeout):
        self.calls.append({"prompt": prompt, "workdir": workdir, "timeout": timeout})
        return self._result(prompt)

    async def aexecute(self, prompt, workdir, timeout):
        self.calls.append({"prompt": prompt, "workdir": workdir, "timeout": timeout})
        return self._result(prompt)


def test_decompose_never_narrows_the_window_below_the_default():
    # Widening naively was a half-fix: passing the published count RAW made a
    # run where few subtasks completed ask for FEWER rows than the old fixed
    # default, so a degraded or mostly-failed breakdown could lose its one real
    # result to the plan row. The window is the count OR the default, whichever
    # is larger.
    from syncmill.memory import _CONTEXT_TOP_K
    from syncmill.strategies.decompose import _synthesis_window

    assert _synthesis_window(1) == _CONTEXT_TOP_K
    assert _synthesis_window(_CONTEXT_TOP_K - 1) == _CONTEXT_TOP_K
    assert _synthesis_window(8) == 8
    assert _synthesis_window(0) == _CONTEXT_TOP_K  # degraded plan, nothing shared


def test_decompose_synthesis_actually_receives_the_subtask_content():
    # Asserting the requested window proves forwarding, not retrieval. With a
    # memory that echoes what was shared, the synthesis prompt must literally
    # carry each completed subtask's output.
    mem = FakeMemory(echo_shared=True)
    planner = FakeAgent("claude", output='["alpha","beta"]')
    worker = FakeAgent("codex")
    _run_decompose([planner, worker], mem, config=SyncmillConfig(
        decompose={"max_subtasks": 8}
    ))
    synth_prompts = [c["prompt"] for c in worker.calls if "integrat" in c["prompt"].lower()]
    assert synth_prompts, "no synthesis prompt was built"
    assert "Context from previous work:" in synth_prompts[-1]


def test_decompose_asks_for_every_subtask_it_published():
    # The default context window (5) is smaller than decompose.max_subtasks (8),
    # so a default run published more subtask results than the synthesis search
    # could return — the integrating agent could not see three of its own
    # pieces, and had no way to know they were missing.
    mem = FakeMemory()
    agents = [FakeAgent("claude"), FakeAgent("codex")]
    config = SyncmillConfig(decompose={"max_subtasks": 8})
    plan = '["s1","s2","s3","s4","s5","s6","s7","s8"]'
    agents[0] = FakeAgent("claude", output=plan)
    _run_decompose(agents, mem, config=config)

    published = sum(1 for k in mem.share_kinds if k == "decompose-subtask")
    assert published == 8
    assert mem.context_windows[-1] >= published
    # Planner reads general context (None); subtasks read plan and subtasks; synthesis reads subtasks
    assert mem.tag_filters == [
        None,
        "decompose-plan,decompose-subtask",
        "decompose-subtask",
    ]


def _run_decompose(agents, memory, *, config=None, task=None, pool=None, gate=None, breaker=None, monitor=None, tracer=None):
    return DecomposeStrategy().execute(
        task=task or Task(prompt="do it"),
        agents=agents,
        memory=memory,
        pool=pool or FakeWorktreePool(),
        config=config or SyncmillConfig(),
        gate=gate,
        breaker=breaker,
        monitor=monitor,
        tracer=tracer,
    )


def test_decompose_runs_plan_subtasks_synthesize():
    # the headline flow: plan → run subtasks across agents → synthesize → converge.
    a = _DecomposeAgent("claude", plan_output='["sa", "sb"]', output="A")
    b = _DecomposeAgent("codex", output="B")
    pool = FakeWorktreePool()
    mem = FakeMemory()
    r = _run_decompose([a, b], mem, pool=pool)
    assert r.status is TaskStatus.COMPLETED
    assert r.agent_id == "claude"  # priority winner among the synthesizers
    # claude planned, did subtask 1, then synthesized; codex did subtask 2 + synth
    assert _decompose_phases(a) == ["plan", "subtask", "synthesize"]
    assert _decompose_phases(b) == ["subtask", "synthesize"]
    # one worktree per step: plan(claude), sub0(claude), sub1(codex), synth(claude,codex)
    assert pool.acquired == ["claude", "claude", "codex", "claude", "codex"]
    # the work plan is published first, kind-tagged, then each completed subtask
    assert mem.share_kinds == [
        "decompose-plan",
        "decompose-subtask",
        "decompose-subtask",
    ]


def test_decompose_distributes_subtasks_round_robin_across_agents():
    # ACCEPTANCE: a compound task is split into subtasks, each executed — and they
    # are distributed ACROSS agents (round-robin over the runnable agents).
    a = _DecomposeAgent("claude", plan_output='["one", "two", "three"]', output="A")
    b = _DecomposeAgent("codex", output="B")
    _run_decompose([a, b], FakeMemory())
    # 3 subtasks, 2 agents → claude gets subtasks 1 & 3, codex gets subtask 2
    assert _decompose_phases(a) == ["plan", "subtask", "subtask", "synthesize"]
    assert _decompose_phases(b) == ["subtask", "synthesize"]
    a_subtasks = [c["prompt"] for c in a.calls if _decompose_phase_of(c["prompt"]) == "subtask"]
    b_subtasks = [c["prompt"] for c in b.calls if _decompose_phase_of(c["prompt"]) == "subtask"]
    assert "subtask 1 of 3" in a_subtasks[0] and "one" in a_subtasks[0]
    assert "subtask 3 of 3" in a_subtasks[1] and "three" in a_subtasks[1]
    assert "subtask 2 of 3" in b_subtasks[0] and "two" in b_subtasks[0]


def test_decompose_result_reflects_more_than_one_agents_subtask():
    # ACCEPTANCE: the subtask results are combined into one outcome — the winning
    # synthesizer's prompt carries every completed subtask's summary (echo_shared
    # replays whatever was share_result'd, i.e. the subtask outputs).
    a = _DecomposeAgent("claude", plan_output='["sa", "sb"]', output="claude-piece")
    b = _DecomposeAgent("codex", output="codex-piece")
    r = _run_decompose([a, b], FakeMemory(echo_shared=True))
    assert r.agent_id == "claude"
    synth_prompt = a.calls[-1]["prompt"]  # claude's synthesize-phase prompt
    assert _DSYNTH_MARK in synth_prompt
    assert "claude-piece" in synth_prompt and "codex-piece" in synth_prompt


def test_decompose_unparseable_plan_degrades_to_whole_task():
    # a planner that returns non-JSON degrades to a single whole-task subtask, so a
    # flaky planner never aborts the run (best-effort, like memory).
    a = _DecomposeAgent("claude", plan_output="sorry, I can't produce JSON", output="A")
    b = _DecomposeAgent("codex", output="B")
    mem = FakeMemory()
    r = _run_decompose([a, b], mem, task=Task(prompt="build the thing"))
    assert r.status is TaskStatus.COMPLETED and r.agent_id == "claude"
    # exactly one (whole-task) subtask ran, on the planner; codex only synthesized
    assert _decompose_phases(a) == ["plan", "subtask", "synthesize"]
    assert _decompose_phases(b) == ["synthesize"]
    subtask_prompt = a.calls[1]["prompt"]
    assert "subtask 1 of 1" in subtask_prompt and "build the thing" in subtask_prompt
    # the degraded whole-task fallback is NOT a real plan — never published
    assert "decompose-plan" not in mem.share_kinds


def test_decompose_object_wrapped_array_degrades_not_silently_wrong():
    # the planner was told "no wrapping object"; a wrapping object must DEGRADE to
    # the whole-task subtask, NOT have its inner array greedily extracted (which
    # would be a silently-wrong breakdown).
    a = _DecomposeAgent("claude", plan_output='{"subtasks": ["x", "y"]}', output="A")
    r = _run_decompose([a], FakeMemory(), task=Task(prompt="the whole thing"))
    assert r.status is TaskStatus.COMPLETED
    assert _decompose_phases(a) == ["plan", "subtask", "synthesize"]  # one whole-task
    assert "subtask 1 of 1" in a.calls[1]["prompt"]  # not "x"/"y" → not the inner array
    assert "the whole thing" in a.calls[1]["prompt"]


def test_decompose_mixed_type_array_degrades_not_salvaged():
    # STRICT contract: a malformed array mixing non-strings/blanks with strings is
    # NOT salvaged down to its string subset (that would silently run a wrong/
    # partial plan) — it degrades to the single whole-task subtask.
    for plan_output in (
        '[{"task": "parser"}, "tests"]',  # object + string
        '["parser", 123, "tests"]',  # string + number + string
        '["parser", "", "tests"]',  # string + blank + string
    ):
        a = _DecomposeAgent("claude", plan_output=plan_output, output="A")
        r = _run_decompose([a], FakeMemory(), task=Task(prompt="the whole thing"))
        assert r.status is TaskStatus.COMPLETED
        # one whole-task subtask, not the salvaged "parser"/"tests" subset
        assert _decompose_phases(a) == ["plan", "subtask", "synthesize"]
        assert "subtask 1 of 1" in a.calls[1]["prompt"]
        assert "the whole thing" in a.calls[1]["prompt"]


def test_decompose_refusal_with_example_array_degrades():
    # a refusal whose PROSE happens to contain an example array must NOT have that
    # example lifted out as the plan — it degrades to the whole-task subtask.
    a = _DecomposeAgent(
        "claude", plan_output='I cannot break this down. Format would be ["x", "y"].',
    )
    r = _run_decompose([a], FakeMemory(), task=Task(prompt="the whole thing"))
    assert r.status is TaskStatus.COMPLETED
    assert _decompose_phases(a) == ["plan", "subtask", "synthesize"]
    assert "subtask 1 of 1" in a.calls[1]["prompt"]


def test_decompose_fenced_json_array_is_parsed():
    # a ```json … ``` fence around the array is tolerated (LLMs love fences).
    a = _DecomposeAgent("claude", plan_output='```json\n["sa", "sb"]\n```', output="A")
    b = _DecomposeAgent("codex", output="B")
    _run_decompose([a, b], FakeMemory())
    # two real subtasks parsed out of the fenced array
    assert _decompose_phases(a) == ["plan", "subtask", "synthesize"]
    assert _decompose_phases(b) == ["subtask", "synthesize"]


def test_decompose_caps_subtasks_at_max_subtasks(caplog):
    # the planner over-produces; _parse_subtasks truncates to max_subtasks, keeps
    # the FIRST max_subtasks in order, and LOGS what it dropped (no silent cap).
    cfg = SyncmillConfig(decompose=DecomposeConfig(max_subtasks=2))
    a = _DecomposeAgent("claude", plan_output='["aa", "bb", "cc", "dd", "ee"]')
    mem = FakeMemory()
    with caplog.at_level(logging.INFO, logger="syncmill.strategies.decompose"):
        r = _run_decompose([a], mem, config=cfg)
    assert r.status is TaskStatus.COMPLETED
    # only 2 subtasks ran (single agent → both routed to it): plan + 2 sub + synth
    assert _decompose_phases(a) == ["plan", "subtask", "subtask", "synthesize"]
    # exactly two subtasks ran, and they are the FIRST two in order — each subtask
    # prompt ends with "...implement now: <item>", so the suffix is the kept item
    # (a tail-slice regression would end with "dd"/"ee" instead).
    subs = [c["prompt"] for c in a.calls if _decompose_phase_of(c["prompt"]) == "subtask"]
    assert [s.rstrip().rsplit("now: ", 1)[1] for s in subs] == ["aa", "bb"]
    assert "capping 5 planned subtasks to max_subtasks=2 (dropping 3)" in caplog.text
    # the SHARED plan is the PARSED/capped one (what actually runs) — never the
    # raw planner response advertising the dropped subtasks
    plan_shared = mem.shared[mem.share_kinds.index("decompose-plan")][1]
    assert json.loads(plan_shared.output) == ["aa", "bb"]


def test_decompose_subtask_failure_tolerated():
    # a failed subtask is tolerated (not shared, not fatal): synthesis still runs
    # over the survivors and produces a winner.
    a = _DecomposeAgent("claude", plan_output='["sa", "sb"]', output="A")
    b = _DecomposeAgent("codex", subtask=TaskStatus.FAILED, error="sub-down", output="B")
    mem = FakeMemory()
    r = _run_decompose([a, b], mem)
    assert r.status is TaskStatus.COMPLETED and r.agent_id == "claude"
    assert _decompose_phases(b) == ["subtask", "synthesize"]  # codex still synthesized
    # the plan itself is shared, then only the COMPLETED subtask (claude's)
    assert mem.share_kinds == ["decompose-plan", "decompose-subtask"]
    assert [res.agent_id for _, res in mem.shared] == ["claude", "claude"]


def test_decompose_all_subtasks_fail_aggregates():
    # nothing decomposed completed → nothing to integrate → aggregate failure, and
    # synthesis never runs. Concurrent, so wall-clock is the slowest subtask.
    a = _DecomposeAgent(
        "claude", plan_output='["sa", "sb"]', subtask=TaskStatus.FAILED,
        error="a-sub-down", duration=2.0,
    )
    b = _DecomposeAgent("codex", subtask=TaskStatus.FAILED, error="b-sub-down", duration=5.0)
    r = _run_decompose([a, b], FakeMemory())
    assert r.status is TaskStatus.FAILED and r.agent_id == "none"
    assert "[claude] a-sub-down" in r.error and "[codex] b-sub-down" in r.error
    assert _decompose_phases(a) == ["plan", "subtask"]  # no synthesize
    assert _decompose_phases(b) == ["subtask"]
    assert r.duration_seconds == 7.0  # plan(2.0) + max(2.0, 5.0) subtask


def test_decompose_winner_is_priority_not_duration():
    # determinism: the higher-priority synthesizer wins even when it is the slower
    # one — selection never reads duration (same _select_winner rule as Compete).
    a = _DecomposeAgent("claude", plan_output='["sa", "sb"]', output="slow", duration=9.0)
    b = _DecomposeAgent("codex", output="fast", duration=0.01)
    r = _run_decompose([a, b], FakeMemory())
    assert r.agent_id == "claude" and r.output == "slow"


def test_decompose_duration_is_plan_plus_subtask_plus_synth_maxes():
    # whole-decompose wall-clock = planner + slowest subtask + slowest synthesizer.
    a = _DecomposeAgent("claude", plan_output='["sa", "sb"]', duration=1.0)
    b = _DecomposeAgent("codex", duration=2.0)
    r = _run_decompose([a, b], FakeMemory())
    assert r.duration_seconds == 5.0  # plan 1.0 + max(1.0,2.0) + max(1.0,2.0)


def test_decompose_runs_each_concurrent_phase_concurrently():
    # both the subtask AND synthesis fan-outs OVERLAP their agents — pinned PER
    # PHASE so a regression that serialized only synthesis (which uses a different
    # primitive, aexecute_isolated, than the subtask aexecute_each) still fails.
    # The planner runs sync (alone), so it's not in the concurrency buckets.
    active = {"subtask": 0, "synthesize": 0}
    peak = {"subtask": 0, "synthesize": 0}

    class _ProbeAgent:
        def __init__(self, agent_id):
            self._agent_id = agent_id

        @property
        def agent_id(self):
            return self._agent_id

        def execute(self, prompt, workdir, timeout):
            # the planner step — sync, runs alone, returns a 3-subtask plan
            return TaskResult(
                uuid.uuid4(), self._agent_id, TaskStatus.COMPLETED,
                '["a", "b", "c"]', 0, 0.0,
            )

        async def aexecute(self, prompt, workdir, timeout):
            phase = _decompose_phase_of(prompt)
            active[phase] += 1
            peak[phase] = max(peak[phase], active[phase])
            await asyncio.sleep(0.02)
            active[phase] -= 1
            return TaskResult(
                uuid.uuid4(), self._agent_id, TaskStatus.COMPLETED, "ok", 0, 0.02
            )

    agents = [_ProbeAgent("claude"), _ProbeAgent("codex"), _ProbeAgent("kimi-code")]
    r = _run_decompose(agents, FakeMemory())
    assert peak["subtask"] == 3  # 3 subtasks overlapped (aexecute_each fan-out)
    assert peak["synthesize"] == 3  # 3 synthesizers overlapped (aexecute_isolated)
    assert r.agent_id == "claude"


def test_decompose_winner_files_changed_from_its_own_worktree(monkeypatch):
    a = _DecomposeAgent("claude", plan_output='["sa", "sb"]', output="A")
    b = _DecomposeAgent("codex", output="B")
    pool = FakeWorktreePool(is_git=True)
    monkeypatch.setattr(
        "syncmill.strategies.base.capture_changes",
        lambda p, base=None, *, git_dir=None, lfs_root=None: CapturedChanges(tuple(sorted({"claude_file.py"} if "claude" in str(p) else {"codex_file.py"})), ""),
    )
    r = _run_decompose([a, b], FakeMemory(), pool=pool)
    assert r.agent_id == "claude"
    assert r.files_changed == ["claude_file.py"]  # the winner's OWN (synth) worktree


def test_decompose_real_worktrees_no_collision_and_files_changed(git_repo):
    # REAL WorktreePool over a git repo (not FakeWorktreePool): decompose acquires
    # the SAME agent several times (planner + subtask + synth). The per-acquire slot
    # must keep each a distinct REAL git worktree — the collision bug silently
    # degraded the 2nd+ acquire to an empty tempdir, so the winner synthesized in an
    # empty non-git dir and files_changed came back []. Each agent writes a real
    # file so the winner's diff is observable end-to-end against real git.
    from syncmill.worktree import WorktreePool

    class _WritingAgent:
        def __init__(self, agent_id, plan_output):
            self._agent_id = agent_id
            self._plan_output = plan_output

        @property
        def agent_id(self):
            return self._agent_id

        def _run(self, prompt, workdir):
            phase = _decompose_phase_of(prompt)
            if phase == "plan":
                return TaskResult(
                    uuid.uuid4(), self._agent_id, TaskStatus.COMPLETED,
                    self._plan_output, 0, 0.01,
                )
            # subtask/synth: write a real file so the worktree has a git diff
            (Path(workdir) / f"{self._agent_id}_{phase}.py").write_text("x = 1\n")
            return TaskResult(
                uuid.uuid4(), self._agent_id, TaskStatus.COMPLETED,
                f"{self._agent_id} did {phase}", 0, 0.01,
            )

        def execute(self, prompt, workdir, timeout):
            return self._run(prompt, workdir)

        async def aexecute(self, prompt, workdir, timeout):
            return self._run(prompt, workdir)

    a = _WritingAgent("claude", '["sa", "sb"]')
    b = _WritingAgent("codex", '["sa"]')
    pool = WorktreePool(git_repo, "abcdef1234")
    try:
        r = DecomposeStrategy().execute(
            task=Task(prompt="go"),
            agents=[a, b],
            memory=FakeMemory(),
            pool=pool,
            config=SyncmillConfig(),
        )
        wts = pool.worktrees  # snapshot before cleanup clears the tracking
        # every acquired worktree is a REAL git worktree (no tempdir fallback) and
        # they are all distinct (the collision would have produced fewer + tempdirs)
        assert all(w.is_git for w in wts)
        assert len({str(w.path) for w in wts}) == len(wts)
    finally:
        pool.cleanup_all()
    assert r.status is TaskStatus.COMPLETED and r.agent_id == "claude"
    # the winner synthesized in its own real git worktree → real diff, not []
    assert r.files_changed == ["claude_synthesize.py"]


def test_decompose_non_git_degrades_cleanly():
    a = _DecomposeAgent("claude", plan_output='["sa"]', output="A")
    r = _run_decompose([a], FakeMemory(), pool=FakeWorktreePool(is_git=False))
    assert r.status is TaskStatus.COMPLETED
    assert r.files_changed == []


def test_decompose_passes_per_agent_timeout():
    cfg = SyncmillConfig()
    cfg.claude.timeout_seconds = 11
    cfg.codex.timeout_seconds = 22
    a = _DecomposeAgent("claude", plan_output='["sa", "sb"]')
    b = _DecomposeAgent("codex")
    _run_decompose([a, b], FakeMemory(), config=cfg)
    assert all(c["timeout"] == 11 for c in a.calls)
    assert all(c["timeout"] == 22 for c in b.calls)


def test_decompose_survives_dead_memory():
    # a fully-failing memtomem must degrade, not abort decompose
    mem = make_memory(FakeBackend(raise_on={"search", "ensure_ready", "add"}))
    a = _DecomposeAgent("claude", plan_output='["only one"]', output="A")
    r = _run_decompose([a], mem)
    assert r.status is TaskStatus.COMPLETED and r.agent_id == "claude"
    assert mem.degraded is True
    assert _decompose_phases(a) == ["plan", "subtask", "synthesize"]
    # NO recalled context at any phase; synthesis still gets every subtask
    assert a.calls[0]["prompt"].startswith("You are the planner")
    synth = a.calls[-1]["prompt"]
    assert "Context from previous work" not in synth
    assert "[1/1] Subtask 1 of 1 (claude): only one\nA" in synth
    assert "Independent coding agents" in synth


def test_decompose_synthesis_gets_every_subtask_in_plan_order():
    # #125: eight subtasks (the default max) all reach every synthesizer, in
    # plan order — the old search window could surface at most five — and a
    # failed subtask shows up as a gap.
    plan = json.dumps([f"piece {i}" for i in range(1, 9)])
    a = _DecomposeAgent("claude", plan_output=plan, output="claude-did-it")
    b = _DecomposeAgent("codex", subtask=TaskStatus.FAILED, error="exit_code=2")
    r = _run_decompose([a, b], FakeMemory())
    assert r.status is TaskStatus.COMPLETED
    for synth in (a.calls[-1]["prompt"], b.calls[-1]["prompt"]):
        positions = []
        for i in range(1, 9):
            agent = "claude" if i % 2 else "codex"
            body = "claude-did-it" if agent == "claude" else "(did not complete: exit_code=2)"
            label = f"[{i}/8] Subtask {i} of 8 ({agent}): piece {i}\n{body}"
            assert label in synth
            positions.append(synth.index(label))
        assert positions == sorted(positions)


def test_decompose_no_agents_is_defensive_failure():
    r = _run_decompose([], FakeMemory())
    assert r.status is TaskStatus.FAILED and r.agent_id == "none"
    assert r.error == "No agents available"


# ── DecomposeStrategy + quality gate (#10) ───────────────────────────────


def test_decompose_gate_selects_passing_synthesizer():
    # the gate ranks the synthesized candidates via _select_winner, ONLY at
    # synthesis: higher-priority claude completes but fails the gate → codex wins.
    a = _DecomposeAgent("claude", plan_output='["sa", "sb"]', output="claude-final")
    b = _DecomposeAgent("codex", output="codex-final")
    gate = FakeGate(by_agent={"claude": False, "codex": True})
    r = _run_decompose([a, b], FakeMemory(), gate=gate)
    assert r.status is TaskStatus.COMPLETED and r.agent_id == "codex"
    assert r.gate is not None and r.gate.passed is True
    # gated only at synthesis (not subtasks), in priority order
    assert gate.evaluated == ["claude", "codex"]


def test_decompose_all_fail_gate_aggregates():
    a = _DecomposeAgent("claude", plan_output='["sa", "sb"]', output="a")
    b = _DecomposeAgent("codex", output="b")
    r = _run_decompose([a, b], FakeMemory(), gate=FakeGate(passes=False))
    assert r.status is TaskStatus.FAILED and r.agent_id == "none"
    assert "[claude] quality gate failed" in r.error
    assert "[codex] quality gate failed" in r.error


# ── DecomposeStrategy + circuit breaker (#8) ─────────────────────────────


def test_decompose_breaker_records_once_per_agent_at_first_execution():
    # THE decompose breaker rule: each agent is recorded EXACTLY ONCE at its first
    # execution — claude at its plan step, codex at its subtask — even though they
    # run several phases, preserving one-record-per-agent-per-run.
    a = _DecomposeAgent("claude", plan_output='["sa", "sb"]')
    b = _DecomposeAgent("codex")
    breaker = FakeBreaker()
    _run_decompose([a, b], FakeMemory(), breaker=breaker)
    assert breaker.recorded == [
        ("claude", TaskStatus.COMPLETED),
        ("codex", TaskStatus.COMPLETED),
    ]
    # sanity: claude ran 3 phases, codex 2, yet each recorded once
    assert len(a.calls) == 3 and len(b.calls) == 2


def test_decompose_planner_failure_recorded_as_failed():
    # the planner's RAW outcome is recorded as claude's first execution; even though
    # claude later completes the (degraded) subtask + synth, the dedup keeps the
    # FAILED plan status. codex's first execution is its synthesis.
    a = _DecomposeAgent("claude", plan=TaskStatus.FAILED, error="cant-plan")
    b = _DecomposeAgent("codex")
    breaker = FakeBreaker()
    r = _run_decompose([a, b], FakeMemory(), breaker=breaker)
    assert r.status is TaskStatus.COMPLETED  # degraded to whole-task, still synthesized
    assert breaker.recorded == [
        ("claude", TaskStatus.FAILED),
        ("codex", TaskStatus.COMPLETED),
    ]


def test_decompose_skips_open_agent_and_runs_with_rest():
    a = _DecomposeAgent("claude")
    b = _DecomposeAgent("codex", plan_output='["sb"]', output="B")
    breaker = FakeBreaker(open_agents={"claude"})
    pool = FakeWorktreePool()
    r = _run_decompose([a, b], FakeMemory(), pool=pool, breaker=breaker)
    assert r.agent_id == "codex"  # only runnable agent → planner + sole synthesizer
    assert a.calls == []  # claude's circuit OPEN → never ran
    assert breaker.recorded == [("codex", TaskStatus.COMPLETED)]


def test_decompose_all_open_returns_breaker_failure():
    a = _DecomposeAgent("claude")
    b = _DecomposeAgent("codex")
    breaker = FakeBreaker(open_agents={"claude", "codex"})
    r = _run_decompose([a, b], FakeMemory(), breaker=breaker)
    assert r.status is TaskStatus.FAILED
    assert "circuit-open" in r.error
    assert breaker.recorded == []
    assert a.calls == [] and b.calls == []


def test_decompose_gate_failure_does_not_trip_breaker():
    # a working agent whose SYNTHESIS is gate-rejected is still recorded COMPLETED
    # (raw plan status, pre-gate) — a quality verdict never trips the breaker.
    a = _DecomposeAgent("claude", plan_output='["sa"]', output="work")
    breaker = FakeBreaker()
    r = _run_decompose([a], FakeMemory(), gate=FakeGate(passes=False), breaker=breaker)
    assert r.status is TaskStatus.FAILED  # gate rejected → no winner
    assert breaker.recorded == [("claude", TaskStatus.COMPLETED)]  # but it RAN


# ── Strategy selection ───────────────────────────────────────────────────


def test_available_strategies_sorted():
    assert available_strategies() == [
        "compete",
        "council",
        "decompose",
        "pipeline",
        "route",
    ]


def test_make_strategy_selects_each():
    assert isinstance(_make_strategy("route"), RouteStrategy)
    assert isinstance(_make_strategy("pipeline"), PipelineStrategy)
    assert isinstance(_make_strategy("compete"), CompeteStrategy)
    assert isinstance(_make_strategy("council"), CouncilStrategy)
    assert isinstance(_make_strategy("decompose"), DecomposeStrategy)


def test_make_strategy_unknown_raises():
    with pytest.raises(ValueError, match="Unknown strategy: 'nope'"):
        _make_strategy("nope")


@pytest.fixture
def stub_supervisor_deps(monkeypatch):
    """Stub the heavy deps so a real ``Supervisor()`` constructs without touching
    the real memtomem DB or agent binaries — exercises ``__init__`` wiring."""
    monkeypatch.setattr(S, "SyncmillMemory", lambda cfg: FakeMemory())
    monkeypatch.setattr(S, "AgentRegistry", lambda cfg: FakeRegistry([]))


def test_supervisor_selects_strategy_from_config(stub_supervisor_deps):
    assert isinstance(Supervisor(SyncmillConfig())._strategy, RouteStrategy)
    assert isinstance(
        Supervisor(SyncmillConfig(default_strategy="pipeline"))._strategy,
        PipelineStrategy,
    )


def test_supervisor_selects_strategy_from_env(stub_supervisor_deps, monkeypatch):
    monkeypatch.setenv("SYNCMILL_DEFAULT_STRATEGY", "pipeline")
    assert isinstance(Supervisor(SyncmillConfig())._strategy, PipelineStrategy)


def test_supervisor_rejects_unknown_strategy(stub_supervisor_deps):
    # the env/config path bypasses click.Choice, so the hard-fail lives here
    with pytest.raises(ValueError, match="Unknown strategy"):
        Supervisor(SyncmillConfig(default_strategy="bogus"))


# ── Supervisor.run ───────────────────────────────────────────────────────


def _supervisor(registry, memory, strategy=None, config=None, breaker=None, matcher=None, board=None):
    sup = Supervisor.__new__(Supervisor)
    sup._config = config or SyncmillConfig()
    sup._registry = registry
    sup._memory = memory
    sup._breaker = breaker
    sup._matcher = matcher
    sup._board = board  # lazy in __init__; tests set it directly for run_item
    sup._strategy = strategy or RouteStrategy()
    sup.last_report_path = None  # set in __init__; run() resets it per run
    return sup


@pytest.fixture
def patched_worktree(monkeypatch):
    """Swap in a FakeWorktreePool for the one Supervisor.run builds.

    Real flow: ``WorktreePool(repo_root, task_id)`` → the strategy acquires per
    its topology → ``cleanup_all()`` in finally. The fake lets tests assert
    acquisition order + cleanup without real git; ``capture_changes`` is
    stubbed so the strategy's per-worktree diff is deterministic.
    """
    pool = FakeWorktreePool(is_git=True)
    created = {}

    def make_pool(repo_root, task_id):
        created["repo_root"] = repo_root
        created["task_id"] = task_id
        return pool

    monkeypatch.setattr(S, "WorktreePool", make_pool)
    monkeypatch.setattr("syncmill.strategies.base.capture_changes", lambda p, base=None, *, git_dir=None, lfs_root=None: CapturedChanges(tuple(sorted({"changed.py"})), ""))
    return {"pool": pool, "created": created}


def test_run_happy_path(patched_worktree):
    mem = FakeMemory()
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), mem)
    task = Task(prompt="go")
    r = sup.run(task)
    assert r.status is TaskStatus.COMPLETED
    assert "register:claude" in mem.events
    assert any(e.startswith("start:") for e in mem.events)
    assert any(e.startswith("end:") for e in mem.events)
    assert len(mem.shared) == 1
    assert patched_worktree["pool"].cleaned
    assert patched_worktree["pool"].acquired == ["claude"]
    assert patched_worktree["created"]["task_id"] == str(task.id)


def test_run_prunes_artifacts_after_save(git_repo, tmp_path, monkeypatch):
    # Auto keep_last retention (#118): a successful save is followed by a
    # best-effort prune under config.runs.keep_last.
    config = SyncmillConfig(
        repo_root=str(git_repo),
        workspace={"root": str(tmp_path / "workspaces")},
        runs={"root": str(tmp_path / "runs"), "keep_last": 7},
        agent_priority=["codex"],
    )
    sup = _supervisor(FakeRegistry([FakeAgent("codex")]), FakeMemory(), config=config)
    pruned: list[tuple] = []
    monkeypatch.setattr(
        S.ArtifactStore,
        "prune",
        lambda self, keep, **kw: pruned.append((keep, kw.get("protect"))),
    )
    result = sup.run(Task(prompt="go"))
    assert result.status is TaskStatus.COMPLETED
    # The just-saved run is passed as `protect` — created_at ranks by run START,
    # so a long run finishing late would otherwise prune its own artifact.
    assert pruned == [(7, result.run_id)]
    assert result.run_id is not None


def test_run_prune_never_waits_on_the_apply_lock(git_repo, tmp_path, monkeypatch):
    # The retention sweep took the store lock BLOCKING, on the tail of a
    # finished run that still holds every worktree and the memory session —
    # while `_apply_locked` holds that same lock across a full verification (a
    # clone plus every gate command, 300s per command by default). A concurrent
    # `apply --verify` therefore stalled every finishing run. Housekeeping never
    # waits: a busy lock is skipped and repeated by the next run.
    config = SyncmillConfig(
        repo_root=str(git_repo),
        workspace={"root": str(tmp_path / "workspaces")},
        runs={"root": str(tmp_path / "runs")},
        agent_priority=["codex"],
    )
    sup = _supervisor(FakeRegistry([FakeAgent("codex")]), FakeMemory(), config=config)
    seen: list[bool] = []

    def record(self, keep, **kw):
        seen.append(kw.get("blocking", True))
        raise S.ApplyLockBusy("another process is applying")

    monkeypatch.setattr(S.ArtifactStore, "prune", record)
    result = sup.run(Task(prompt="go"))
    assert seen == [False], "retention must not block on the apply lock"
    # A busy lock is not a failure: the run is already persisted.
    assert result.status is TaskStatus.COMPLETED
    assert result.artifact_path is not None
    assert sup.recovery_workspace is None


def test_run_prune_failure_never_fails_a_persisted_run(
    git_repo, tmp_path, monkeypatch
):
    # Retention is best-effort: a raising prune must not mark the (already
    # persisted) run failed or retain a recovery workspace.
    config = SyncmillConfig(
        repo_root=str(git_repo),
        workspace={"root": str(tmp_path / "workspaces")},
        runs={"root": str(tmp_path / "runs")},
        agent_priority=["codex"],
    )
    sup = _supervisor(FakeRegistry([FakeAgent("codex")]), FakeMemory(), config=config)

    def boom(self, keep, **kw):
        raise OSError("prune exploded")

    monkeypatch.setattr(S.ArtifactStore, "prune", boom)
    result = sup.run(Task(prompt="go"))
    assert result.status is TaskStatus.COMPLETED
    assert result.artifact_path is not None
    assert sup.recovery_workspace is None


def test_run_marks_artifact_recovery_required_when_final_save_fails(
    git_repo, tmp_path, monkeypatch
):
    config = SyncmillConfig(
        repo_root=str(git_repo),
        workspace={"root": str(tmp_path / "workspaces")},
        runs={"root": str(tmp_path / "runs")},
        agent_priority=["codex"],
    )
    sup = _supervisor(
        FakeRegistry([FakeAgent("codex")]),
        FakeMemory(),
        config=config,
    )

    def fail_save(self, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(S.ArtifactStore, "save", fail_save)
    result = sup.run(Task(prompt="go"))
    assert result.status is TaskStatus.FAILED
    assert "failed to persist mandatory run artifact" in result.error
    manifests = list((tmp_path / "runs").glob("*/runs/*/manifest.json"))
    assert len(manifests) == 1
    manifest = json.loads(manifests[0].read_text())
    assert manifest["state"] == "recovery_required"
    assert "disk full" in manifest["recovery_reason"]
    assert sup.recovery_workspace is not None
    assert sup.recovery_workspace.exists()


def _crash_config(git_repo, tmp_path):
    return SyncmillConfig(
        repo_root=str(git_repo),
        workspace={"root": str(tmp_path / "workspaces")},
        runs={"root": str(tmp_path / "runs")},
        agent_priority=["codex"],
    )


class _BoomStrategy:
    def execute(self, **kw):
        raise RuntimeError("kaboom")


def test_crash_retains_workspace_even_when_recovery_mark_fails(
    git_repo, tmp_path, monkeypatch
):
    # retain() runs FIRST on the crash path: recovery_required() takes the
    # cross-process apply lock and can raise — the workspace must already be
    # exempt from the finally's cleanup_all() by then, or a crashed run's
    # worktrees are deleted out from under recovery.
    sup = _supervisor(
        FakeRegistry([FakeAgent("codex")]),
        FakeMemory(),
        strategy=_BoomStrategy(),
        config=_crash_config(git_repo, tmp_path),
    )

    def fail_mark(self, run_id, reason, **kwargs):
        raise OSError("lock file unwritable")

    monkeypatch.setattr(S.ArtifactStore, "recovery_required", fail_mark)
    with pytest.raises(RuntimeError, match="kaboom"):
        sup.run(Task(prompt="go"))
    assert sup.recovery_workspace is not None
    assert sup.recovery_workspace.exists()


def test_crash_marks_recovery_nonblocking_and_degrades_on_busy(
    git_repo, tmp_path, monkeypatch
):
    # The crash path must never wait on a live apply-lock holder (a Ctrl-C
    # handler hanging behind another process's long verify): it passes
    # blocking=False and degrades a busy lock to a warning, workspace retained.
    sup = _supervisor(
        FakeRegistry([FakeAgent("codex")]),
        FakeMemory(),
        strategy=_BoomStrategy(),
        config=_crash_config(git_repo, tmp_path),
    )
    seen = {}

    def busy_mark(self, run_id, reason, **kwargs):
        seen["blocking"] = kwargs.get("blocking")
        raise S.ApplyLockBusy("held elsewhere")

    monkeypatch.setattr(S.ArtifactStore, "recovery_required", busy_mark)
    with pytest.raises(RuntimeError, match="kaboom"):  # never ApplyLockBusy
        sup.run(Task(prompt="go"))
    assert seen["blocking"] is False
    assert sup.recovery_workspace is not None
    assert sup.recovery_workspace.exists()


def test_a_busy_lock_warning_does_not_call_an_unmarked_workspace_safe(
    git_repo, tmp_path, monkeypatch, caplog
):
    sup = _supervisor(
        FakeRegistry([FakeAgent("codex")]),
        FakeMemory(),
        strategy=_BoomStrategy(),
        config=_crash_config(git_repo, tmp_path),
    )

    def busy_mark(self, run_id, reason, **kwargs):
        raise S.ApplyLockBusy("held elsewhere")

    real = Path.write_text

    def full_disk(self, *args, **kwargs):
        if self.name == ".syncmill-recovery":
            raise OSError(28, "No space left on device")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(S.ArtifactStore, "recovery_required", busy_mark)
    monkeypatch.setattr(Path, "write_text", full_disk)
    with caplog.at_level("WARNING"), pytest.raises(RuntimeError, match="kaboom"):
        sup.run(Task(prompt="go"))
    (busy,) = [m for m in caplog.messages if m.startswith("apply lock busy")]
    assert busy.endswith("Copy what you need now: a later run may delete it.")


def test_run_resolves_run_id_via_single_resolver(patched_worktree, monkeypatch):
    # Direct run: no run_id kwarg → the resolver is entered with None (and mints
    # fresh). Lookup-site patch on syncmill.supervisor, where run() resolves.
    calls = []

    def recorder(explicit=None):
        calls.append(explicit)
        return "rid-resolved"

    monkeypatch.setattr(S, "resolve_run_id", recorder)
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory())
    r = sup.run(Task(prompt="go"))
    assert r.status is TaskStatus.COMPLETED
    assert calls == [None]


def test_run_explicit_run_id_reaches_resolver(patched_worktree, monkeypatch):
    # An explicit run(run_id=) rides through the resolver unchanged (explicit wins).
    calls = []

    def recorder(explicit=None):
        calls.append(explicit)
        return explicit or "rid-fresh"

    monkeypatch.setattr(S, "resolve_run_id", recorder)
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory())
    sup.run(Task(prompt="go"), run_id="rid-explicit")
    assert calls == ["rid-explicit"]


def test_run_collects_files_changed_when_git_and_completed(patched_worktree):
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory())
    r = sup.run(Task(prompt="go"))
    assert r.files_changed == ["changed.py"]


def test_run_with_pipeline_strategy_shares_final_and_collects_files(patched_worktree):
    mem = FakeMemory(echo_shared=True)
    sup = _supervisor(
        FakeRegistry([FakeAgent("claude", output="s1"), FakeAgent("codex", output="s2")]),
        mem,
        strategy=PipelineStrategy(),
    )
    r = sup.run(Task(prompt="go"))
    assert r.status is TaskStatus.COMPLETED
    assert r.agent_id == "codex"  # last stage is the chain's product
    assert r.files_changed == ["changed.py"]  # cumulative worktree diff
    # strategy shared stage 1; Supervisor shared the final stage → both, no dup
    assert [res.agent_id for _, res in mem.shared] == ["claude", "codex"]
    # every stage registered; the shared worktree is keyed off the first stage
    assert "register:claude" in mem.events and "register:codex" in mem.events
    assert patched_worktree["pool"].acquired == ["claude"]  # one shared worktree


def test_run_with_pipeline_strategy_failure_skips_files_and_final_share(patched_worktree):
    mem = FakeMemory()
    sup = _supervisor(
        FakeRegistry([FakeAgent("claude", output="s1"),
                      FakeAgent("codex", status=TaskStatus.FAILED, error="x")]),
        mem,
        strategy=PipelineStrategy(),
    )
    r = sup.run(Task(prompt="go"))
    assert r.status is TaskStatus.FAILED
    assert r.files_changed == []  # Supervisor only diffs on COMPLETED
    # only the strategy's stage-1 share; the Supervisor does NOT share the failed final
    assert [res.agent_id for _, res in mem.shared] == ["claude"]
    assert any(e.startswith("end:") for e in mem.events)  # session still ended
    assert patched_worktree["pool"].cleaned  # worktrees still cleaned up


def test_run_with_compete_strategy_shares_winner_and_cleans_all_worktrees(patched_worktree):
    # acceptance criteria end-to-end: 2 agents run head-to-head, the winner is
    # shared once by the Supervisor, files are collected, and ALL worktrees
    # (winner + loser) are created and cleaned up.
    mem = FakeMemory()
    sup = _supervisor(
        FakeRegistry([FakeAgent("claude", status=TaskStatus.FAILED, error="x"),
                      FakeAgent("codex", output="win")]),
        mem,
        strategy=CompeteStrategy(),
    )
    r = sup.run(Task(prompt="go"))
    assert r.status is TaskStatus.COMPLETED
    assert r.agent_id == "codex"  # higher-priority claude failed, codex wins
    assert r.files_changed == ["changed.py"]
    # the Supervisor shares the winner exactly once (compete itself shares nothing)
    assert [res.agent_id for _, res in mem.shared] == ["codex"]
    # both agents got a worktree (concurrent isolation) and all were cleaned up
    assert patched_worktree["pool"].acquired == ["claude", "codex"]
    assert patched_worktree["pool"].cleaned
    assert "register:claude" in mem.events and "register:codex" in mem.events


def test_run_with_council_strategy_shares_winner_and_cleans_all(patched_worktree):
    # end-to-end: a council deliberates, the Supervisor shares the winner once at
    # the end (on top of the proposals/critiques the strategy shares mid-run), and
    # every member's worktree is created and cleaned up.
    mem = FakeMemory()
    sup = _supervisor(
        FakeRegistry([FakeAgent("claude", output="cwin"), FakeAgent("codex", output="x")]),
        mem,
        strategy=CouncilStrategy(),
    )
    r = sup.run(Task(prompt="go"))
    assert r.status is TaskStatus.COMPLETED
    assert r.agent_id == "claude"  # priority synthesizer wins
    assert r.files_changed == ["changed.py"]
    # the strategy publishes proposals + critiques mid-run, then the Supervisor
    # shares the winner LAST — so both members appear and the final share is the winner
    assert {res.agent_id for _, res in mem.shared} >= {"claude", "codex"}
    assert len(mem.shared) >= 3  # ≥2 proposals + the Supervisor's final winner share
    assert mem.shared[-1][1].agent_id == "claude"
    assert patched_worktree["pool"].acquired == ["claude", "codex"]  # one tree per agent
    assert patched_worktree["pool"].cleaned
    assert "register:claude" in mem.events and "register:codex" in mem.events


def test_run_with_decompose_strategy_shares_winner_and_cleans_all(patched_worktree):
    # end-to-end: decompose splits the task (planner emits 2 subtasks), runs them
    # across both agents, synthesizes, and the Supervisor shares the winner once at
    # the end (on top of the subtask summaries the strategy shares mid-run); every
    # worktree (planner + subtasks + synthesizers) is created and cleaned up.
    mem = FakeMemory()
    sup = _supervisor(
        FakeRegistry([
            _DecomposeAgent("claude", plan_output='["sa", "sb"]', output="cwin"),
            _DecomposeAgent("codex", output="x"),
        ]),
        mem,
        strategy=DecomposeStrategy(),
    )
    r = sup.run(Task(prompt="go"))
    assert r.status is TaskStatus.COMPLETED
    assert r.agent_id == "claude"  # priority synthesizer wins
    assert r.files_changed == ["changed.py"]
    # the strategy shares both completed subtasks mid-run, then the Supervisor shares
    # the winner LAST — so both agents appear and the final share is the winner
    assert {res.agent_id for _, res in mem.shared} >= {"claude", "codex"}
    assert len(mem.shared) >= 3  # 2 subtask summaries + the Supervisor's final share
    assert mem.shared[-1][1].agent_id == "claude"
    # plan(claude), sub0(claude), sub1(codex), synth(claude, codex) — all cleaned up
    assert patched_worktree["pool"].acquired == ["claude", "claude", "codex", "claude", "codex"]
    assert patched_worktree["pool"].cleaned
    assert "register:claude" in mem.events and "register:codex" in mem.events


def test_run_decompose_matched_agent_plans_and_leads(patched_worktree):
    # capability matching re-orders ONCE at the Supervisor, so the promoted agent
    # becomes decompose's planner (runnable[0]) AND the synthesis winner-priority —
    # the "free consequence" of re-ordering at the source, no Strategy change.
    claude = _DecomposeAgent("claude", plan_output='["sa"]', output="c")
    codex = _DecomposeAgent("codex", plan_output='["sa"]', output="x")
    sup = _supervisor(
        FakeRegistry([claude, codex]),
        FakeMemory(),
        strategy=DecomposeStrategy(),
        matcher=FakeMatcher(promote=["codex"]),
    )
    r = sup.run(Task(prompt="go"))
    assert r.agent_id == "codex"  # promoted → planned and won synthesis
    assert _decompose_phases(codex)[0] == "plan"  # the promoted agent planned
    assert "plan" not in _decompose_phases(claude)  # claude did not plan


def test_run_no_files_changed_when_not_git(monkeypatch):
    pool = FakeWorktreePool(is_git=False)  # tempdir fallback → no diffing
    monkeypatch.setattr(S, "WorktreePool", lambda repo_root, task_id: pool)
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory())
    r = sup.run(Task(prompt="go"))
    assert r.files_changed == []
    assert pool.cleaned


def test_run_failed_skips_share_but_cleans_up(patched_worktree):
    mem = FakeMemory()
    sup = _supervisor(
        FakeRegistry([FakeAgent("claude", status=TaskStatus.FAILED, error="x")]), mem
    )
    r = sup.run(Task(prompt="go"))
    assert r.status is TaskStatus.FAILED
    assert mem.shared == []
    assert any(e.startswith("end:") for e in mem.events)
    assert patched_worktree["pool"].cleaned


def test_run_passes_gate_to_strategy_and_shares_gated_winner(patched_worktree, monkeypatch):
    # the Supervisor builds the gate from config and injects it; a gate-passing
    # winner is shared with its verdict attached.
    gate = FakeGate(passes=True)
    monkeypatch.setattr(S, "build_gate", lambda cfg: gate)
    mem = FakeMemory()
    sup = _supervisor(FakeRegistry([FakeAgent("claude", output="done")]), mem)
    r = sup.run(Task(prompt="go"))
    assert r.status is TaskStatus.COMPLETED
    assert r.gate is not None and r.gate.passed is True
    assert gate.evaluated == ["claude"]  # gate ran against the agent's worktree
    assert [res.agent_id for _, res in mem.shared] == ["claude"]  # winner shared


def test_run_gate_rejected_result_is_not_shared_but_cleans_up(patched_worktree, monkeypatch):
    # a result that fails the gate must not reach shared memory — it's a failure —
    # but the session still ends and worktrees are still torn down.
    monkeypatch.setattr(S, "build_gate", lambda cfg: FakeGate(passes=False))
    mem = FakeMemory()
    sup = _supervisor(FakeRegistry([FakeAgent("claude", output="done")]), mem)
    r = sup.run(Task(prompt="go"))
    assert r.status is TaskStatus.FAILED
    assert mem.shared == []
    assert any(e.startswith("end:") for e in mem.events)
    assert patched_worktree["pool"].cleaned


def test_run_unconfigured_gate_is_off(patched_worktree):
    # default config has no gate commands → build_gate returns None → ungated,
    # behavior unchanged (the disabled default).
    mem = FakeMemory()
    sup = _supervisor(FakeRegistry([FakeAgent("claude", output="done")]), mem)
    r = sup.run(Task(prompt="go"))
    assert r.status is TaskStatus.COMPLETED
    assert r.gate is None  # no gate ran
    assert [res.agent_id for _, res in mem.shared] == ["claude"]


def test_run_unknown_forced_agent(patched_worktree):
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory())
    r = sup.run(Task(prompt="go"), agent_id="ghost")
    assert r.status is TaskStatus.FAILED
    assert r.agent_id == "ghost"
    assert "not found" in r.error
    assert patched_worktree["created"] == {}  # no worktree created


def test_run_no_agents_available(patched_worktree):
    sup = _supervisor(FakeRegistry([]), FakeMemory())
    r = sup.run(Task(prompt="go"))
    assert r.status is TaskStatus.FAILED
    assert r.error == "No agents available"


def test_run_exclude_drops_agent_from_fallback(patched_worktree):
    mem = FakeMemory()
    sup = _supervisor(
        FakeRegistry([FakeAgent("claude", output="from-claude"),
                      FakeAgent("kimi-code", output="from-kimi")]),
        mem,
    )
    r = sup.run(Task(prompt="go"), exclude={"claude"})
    assert r.status is TaskStatus.COMPLETED
    assert r.agent_id == "kimi-code"  # claude (first priority) was excluded
    assert r.output == "from-kimi"
    assert patched_worktree["pool"].acquired == ["kimi-code"]  # only the survivor got a worktree
    # excluded agents are never registered in memory either
    assert "register:claude" not in mem.events
    assert "register:kimi-code" in mem.events


def test_run_all_agents_excluded(patched_worktree):
    # two excluded agents → exercises the sorted() multi-element error rendering
    sup = _supervisor(FakeRegistry([FakeAgent("kimi-code"), FakeAgent("claude")]), FakeMemory())
    r = sup.run(Task(prompt="go"), exclude={"kimi-code", "claude"})
    assert r.status is TaskStatus.FAILED
    assert r.error == "No agents available (excluded: claude, kimi-code)"  # sorted
    assert patched_worktree["created"] == {}  # no worktree created


def test_run_forced_agent_also_excluded_errors(patched_worktree):
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory())
    r = sup.run(Task(prompt="go"), agent_id="claude", exclude={"claude"})
    assert r.status is TaskStatus.FAILED
    assert "both forced" in r.error
    assert patched_worktree["created"] == {}  # rejected before any workspace


def test_run_forced_agent_with_unrelated_exclude(patched_worktree):
    # forcing kimi-code while excluding a *different* agent (claude) is valid, not a conflict
    mem = FakeMemory()
    sup = _supervisor(
        FakeRegistry([FakeAgent("claude"), FakeAgent("kimi-code", output="g"),
                      FakeAgent("codex")]),
        mem,
    )
    r = sup.run(Task(prompt="go"), agent_id="kimi-code", exclude={"claude"})
    assert r.status is TaskStatus.COMPLETED
    assert r.agent_id == "kimi-code"  # the guard only fires when the forced agent IS excluded
    assert "register:kimi-code" in mem.events and "register:claude" not in mem.events


def test_run_survives_dead_memory(patched_worktree):
    # the whole point: a broken memtomem must not crash the task
    mem = make_memory(
        FakeBackend(raise_on={"ensure_ready", "start_session", "search", "add",
                            "log_event", "end_session"})
    )
    sup = _supervisor(FakeRegistry([FakeAgent("claude", output="done")]), mem)
    r = sup.run(Task(prompt="go"))
    assert r.status is TaskStatus.COMPLETED
    assert r.output == "done"
    assert mem.degraded is True


def test_run_survives_memtomem_construction_failure(monkeypatch, patched_worktree):
    # memtomem broken at construction time must still let the task run
    monkeypatch.setattr(
        "memtomem.integrations.langgraph.MemtomemStore",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no memtomem")),
    )
    mem = SyncmillMemory(MemoryConfig())
    assert mem._backend is None and mem.degraded is True
    sup = _supervisor(FakeRegistry([FakeAgent("claude", output="done")]), mem)
    r = sup.run(Task(prompt="go"))
    assert r.status is TaskStatus.COMPLETED
    assert r.output == "done"


def test_run_strategy_exception_does_not_mask_with_unbound_result(patched_worktree):
    class Boom:
        def execute(self, **kw):
            raise ValueError("strategy blew up")

    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), strategy=Boom())
    with pytest.raises(ValueError, match="strategy blew up"):
        sup.run(Task(prompt="go"))
    # finally still cleaned the worktrees, and did NOT raise UnboundLocalError
    assert patched_worktree["pool"].cleaned


def test_close_closes_memory():
    mem = FakeMemory()
    sup = _supervisor(FakeRegistry([]), mem)
    sup.close()
    assert "close" in mem.events


# ── capture_changes (real git — the production diff/patch seam) ──────────
#
# These replace the equivalent `_git_changed_files` / `_git_diff_patch` tests:
# those helpers had no production caller and staged the LIVE index, which is
# exactly what `capture_changes` (a private GIT_INDEX_FILE) exists to avoid.


def test_capture_detects_modified_and_untracked(git_repo):
    (git_repo / "README.md").write_text("# changed\n")
    (git_repo / "new.txt").write_text("hi\n")
    changed = set(capture_changes(git_repo, git_dir=None).files)
    assert "README.md" in changed
    assert "new.txt" in changed


def test_capture_clean_repo_empty(git_repo):
    captured = capture_changes(git_repo, git_dir=None)
    assert captured.files == ()
    # "" = the agent changed nothing (a failure raises PatchCaptureError).
    assert captured.patch == ""


def test_capture_respects_gitignore(git_repo):
    (git_repo / ".gitignore").write_text("ignored.log\n")
    (git_repo / "ignored.log").write_text("secret\n")
    assert "ignored.log" not in set(capture_changes(git_repo, git_dir=None).files)


def test_capture_non_git_dir_raises(tmp_path):
    with pytest.raises(PatchCaptureError):
        capture_changes(tmp_path, git_dir=None)


def test_capture_patch_applies_to_fresh_clone(git_repo, tmp_path):
    # the collected patch is a real, applyable artifact: a modified file AND an
    # untracked new file both round-trip through `git apply` onto a fresh clone
    # of the same HEAD — the exact recovery flow --emit-patch promises.
    (git_repo / "README.md").write_text("# changed\n")
    (git_repo / "new.txt").write_text("hi\n")
    patch = capture_changes(git_repo, git_dir=None).patch
    assert patch and "new.txt" in patch and "README.md" in patch

    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", str(git_repo), str(clone)],
        check=True, capture_output=True,
    )
    patch_file = tmp_path / "win.patch"
    patch_file.write_text(patch, encoding="utf-8", errors="surrogateescape")
    subprocess.run(
        ["git", "apply", str(patch_file)],
        check=True, capture_output=True, cwd=str(clone),
    )
    assert (clone / "README.md").read_text() == "# changed\n"
    assert (clone / "new.txt").read_text() == "hi\n"


def test_capture_preserves_the_live_index(git_repo):
    # The reason the old helpers are gone: they ran `git add -A` in the
    # worktree, so collecting a diff mutated the agent's own index.
    (git_repo / "new.txt").write_text("hi\n")
    before = subprocess.run(
        ["git", "diff", "--cached", "--name-only"], cwd=str(git_repo),
        capture_output=True, text=True, check=True,
    ).stdout
    capture_changes(git_repo, git_dir=None)
    after = subprocess.run(
        ["git", "diff", "--cached", "--name-only"], cwd=str(git_repo),
        capture_output=True, text=True, check=True,
    ).stdout
    assert before == after == ""


# ── _git_diff_excerpt (real git — the truncation-aware judge diff, #116) ──


def test_git_diff_excerpt_small_diff_complete(git_repo):
    (git_repo / "README.md").write_text("# changed\n")
    (git_repo / "new.txt").write_text("hi\n")
    excerpt = _git_diff_excerpt(git_repo)
    assert excerpt is not None
    # --stat summary and the textual diff body are both present, untracked
    # files included (the tree is staged into a private index first).
    assert "new.txt" in excerpt and "README.md" in excerpt
    assert "# changed" in excerpt
    from syncmill.strategies.base import _EXCERPT_TRUNCATION_MARKER

    assert _EXCERPT_TRUNCATION_MARKER not in excerpt


def test_git_diff_excerpt_is_bounded_with_marker(git_repo):
    from syncmill.strategies.base import _EXCERPT_TRUNCATION_MARKER

    (git_repo / "big.txt").write_text("x" * 200_000 + "\n")
    excerpt = _git_diff_excerpt(git_repo, max_bytes=2000)
    assert excerpt is not None
    assert _EXCERPT_TRUNCATION_MARKER in excerpt
    # Head window + --stat + marker, never the whole 200KB diff.
    assert len(excerpt.encode()) < 2000 + 2 * len(_EXCERPT_TRUNCATION_MARKER) + 64


def test_git_diff_excerpt_bounds_the_stat_too(git_repo):
    # --stat is one line per changed file, so it is unbounded in the CHANGED-FILE
    # count even when every file is tiny — capturing it whole would reintroduce
    # the peak-memory problem the excerpt exists to remove.
    from syncmill.strategies.base import _EXCERPT_TRUNCATION_MARKER

    for i in range(400):
        (git_repo / f"file-{i:04d}.txt").write_text("x\n")
    excerpt = _git_diff_excerpt(git_repo, max_bytes=1500)
    assert excerpt is not None
    assert _EXCERPT_TRUNCATION_MARKER in excerpt
    assert len(excerpt.encode()) < 1500 + 2 * len(_EXCERPT_TRUNCATION_MARKER) + 64


def test_git_diff_excerpt_clean_repo_empty_but_not_none(git_repo):
    excerpt = _git_diff_excerpt(git_repo)
    assert excerpt is not None  # "" -shaped: nothing changed, collection worked
    assert excerpt.strip() == ""


def test_git_diff_excerpt_non_git_dir_none(tmp_path):
    assert _git_diff_excerpt(tmp_path) is None


def test_select_winner_judge_prompt_patch_is_bounded(git_repo):
    # A judge run over real worktrees must never inline a full patch: each
    # candidate's PATCH section is the bounded excerpt, so a multi-hundred-KB
    # diff can't blow the judge prompt (or peak memory) any more.
    from conftest import FakeWorktree
    from syncmill.strategies.base import _EXCERPT_TRUNCATION_MARKER

    (git_repo / "huge.txt").write_text("y" * 300_000 + "\n")
    wts = [FakeWorktree(git_repo), FakeWorktree(git_repo)]
    wts[0].agent_id, wts[1].agent_id = "claude", "codex"
    results = [
        TaskResult(Task(prompt="").id, "claude", TaskStatus.COMPLETED, "a", 0, 0.0),
        TaskResult(Task(prompt="").id, "codex", TaskStatus.COMPLETED, "b", 0, 0.0),
    ]
    judge = FakeAgent("claude", output="WINNER: codex")
    config = SyncmillConfig()
    config.selection.mode = "judge"
    config.selection.judge_agent = "claude"
    winner = _select_winner(
        wts, results, FakeGate(passes=True), mode="judge",
        agents=[judge], pool=FakeWorktreePool(), config=config,
    )
    assert winner is not None and winner[0].agent_id == "codex"
    prompt = judge.calls[0]["prompt"]
    assert _EXCERPT_TRUNCATION_MARKER in prompt
    # Two candidates at ≤12KB of diff each plus report/instructions — nowhere
    # near the ~300KB a full-patch prompt would have carried per candidate.
    assert len(prompt.encode()) < 60_000


def test_collect_files_changed_lists_untracked_before_staging(git_repo):
    # ordering guard: staging the tree would empty the untracked listing if it
    # ran FIRST, which is why capture_changes uses a private index — the winner
    # must carry BOTH the untracked file in files_changed AND it in the patch.
    from syncmill.strategies.base import _collect_files_changed
    from syncmill.worktree import Worktree

    (git_repo / "new.txt").write_text("hi\n")
    result = TaskResult(
        Task(prompt="p").id, "claude", TaskStatus.COMPLETED, "", 0, 0.1
    )
    wt = Worktree(path=git_repo, branch=None, agent_id="claude", is_git=True)
    _collect_files_changed(result, wt)
    assert "new.txt" in result.files_changed  # untracked listed BEFORE add -A
    assert result.patch is not None and "new.txt" in result.patch


def test_route_winner_carries_patch(monkeypatch):
    # the strategy layer attaches the winner's patch via the single
    # _collect_files_changed seam (lookup-site: syncmill.strategies.base)
    monkeypatch.setattr(
        "syncmill.strategies.base.capture_changes", lambda p, base=None, *, git_dir=None, lfs_root=None: CapturedChanges(tuple(sorted({"a.py"})), "")
    )
    monkeypatch.setattr(
        "syncmill.strategies.base.capture_changes",
        lambda p, base=None, *, git_dir=None, lfs_root=None: CapturedChanges(("a.py",), "FAKE PATCH")
    )
    agent = FakeAgent("claude", status=TaskStatus.COMPLETED)
    r = _run_route([agent], FakeMemory(), pool=FakeWorktreePool(is_git=True))
    assert r.patch == "FAKE PATCH"


def test_route_non_git_worktree_patch_none(monkeypatch):
    # tempdir fallback (is_git=False) → no diff collection at all
    agent = FakeAgent("claude", status=TaskStatus.COMPLETED)
    r = _run_route([agent], FakeMemory(), pool=FakeWorktreePool(is_git=False))
    assert r.patch is None and r.files_changed == []


# ── Quality gate, real stack (real WorktreePool + real CommandGate) ───────


class _WritingAgent:
    """An agent that actually writes a file into its worktree, so a real gate
    command can inspect a real diff — proves the gate runs in the agent's cwd,
    which the FakeGate/FakeWorktreePool tests can't."""

    def __init__(self, agent_id: str, content: str):
        self._agent_id = agent_id
        self._content = content
        self.calls: list[dict] = []

    @property
    def agent_id(self) -> str:
        return self._agent_id

    def execute(self, prompt, workdir, timeout):
        self.calls.append({"prompt": prompt, "workdir": workdir, "timeout": timeout})
        (Path(workdir) / "result.txt").write_text(self._content)
        return TaskResult(
            uuid.uuid4(), self._agent_id, TaskStatus.COMPLETED, "wrote result.txt", 0, 0.01
        )

    async def aexecute(self, prompt, workdir, timeout):
        # so the same agent drives Compete's async fan-out as well as Route/Pipeline
        return self.execute(prompt, workdir, timeout)


def test_route_real_gate_falls_back_then_accepts(git_repo):
    # End-to-end: a real grep gate over a real worktree. The first agent writes a
    # file the gate rejects (Route falls back); the second writes one it accepts.
    from syncmill.gates import build_gate
    from syncmill.config import GateConfig
    from syncmill.worktree import WorktreePool

    gate = build_gate(GateConfig(commands=["grep -q GOOD result.txt"]))
    pool = WorktreePool(git_repo, "gatetask")
    a = _WritingAgent("claude", "this is BAD\n")
    b = _WritingAgent("codex", "this is GOOD\n")
    try:
        r = RouteStrategy().execute(
            task=Task(prompt="do it"),
            agents=[a, b],
            memory=FakeMemory(),
            pool=pool,
            config=SyncmillConfig(),
            gate=gate,
        )
        assert r.status is TaskStatus.COMPLETED
        assert r.agent_id == "codex"  # claude's diff failed the real gate
        assert r.gate is not None and r.gate.passed is True
        assert r.files_changed == ["result.txt"]  # accepted winner's real diff
    finally:
        pool.cleanup_all()


def test_route_real_gate_all_fail_aggregates(git_repo):
    from syncmill.gates import build_gate
    from syncmill.config import GateConfig
    from syncmill.worktree import WorktreePool

    gate = build_gate(GateConfig(commands=["grep -q GOOD result.txt"]))
    pool = WorktreePool(git_repo, "gatetask2")
    a = _WritingAgent("claude", "BAD\n")
    try:
        r = RouteStrategy().execute(
            task=Task(prompt="do it"),
            agents=[a],
            memory=FakeMemory(),
            pool=pool,
            config=SyncmillConfig(),
            gate=gate,
        )
        assert r.status is TaskStatus.FAILED
        assert "[claude] quality gate failed" in r.error
    finally:
        pool.cleanup_all()


def test_compete_real_gate_missing_binary_aggregates(git_repo):
    # real CommandGate whose command doesn't exist: the agent COMPLETES but the
    # gate's "command not found" failure must flow into the Compete aggregate.
    from syncmill.gates import build_gate
    from syncmill.config import GateConfig
    from syncmill.worktree import WorktreePool

    gate = build_gate(GateConfig(commands=["definitely-not-a-real-binary-xyz"]))
    pool = WorktreePool(git_repo, "competegate")
    a = _WritingAgent("claude", "anything\n")
    try:
        r = CompeteStrategy().execute(
            task=Task(prompt="do it"),
            agents=[a],
            memory=FakeMemory(),
            pool=pool,
            config=SyncmillConfig(),
            gate=gate,
        )
        assert r.status is TaskStatus.FAILED
        assert "[claude] quality gate failed" in r.error
        # the real failing command is named (not a bogus exit_code=0)
        assert "definitely-not-a-real-binary-xyz" in r.error
    finally:
        pool.cleanup_all()


def test_pipeline_real_gate_sees_final_cumulative_tree(git_repo):
    # two stages share one worktree; stage 1 writes GOOD, stage 2 overwrites with
    # BAD. The gate runs once on the FINAL tree (BAD) → fails — proving it gates
    # the cumulative result, not an intermediate stage.
    from syncmill.gates import build_gate
    from syncmill.config import GateConfig
    from syncmill.worktree import WorktreePool

    gate = build_gate(GateConfig(commands=["grep -q GOOD result.txt"]))
    pool = WorktreePool(git_repo, "pipegate")
    a = _WritingAgent("claude", "intermediate GOOD\n")
    b = _WritingAgent("codex", "final BAD\n")
    try:
        r = PipelineStrategy().execute(
            task=Task(prompt="do it"),
            agents=[a, b],
            memory=FakeMemory(),
            pool=pool,
            config=SyncmillConfig(),
            gate=gate,
        )
        assert r.status is TaskStatus.FAILED  # final BAD fails the gate
        assert "quality gate failed" in r.error
    finally:
        pool.cleanup_all()


def test_pipeline_real_gate_passes_on_good_final(git_repo):
    from syncmill.gates import build_gate
    from syncmill.config import GateConfig
    from syncmill.worktree import WorktreePool

    gate = build_gate(GateConfig(commands=["grep -q GOOD result.txt"]))
    pool = WorktreePool(git_repo, "pipegate2")
    a = _WritingAgent("claude", "intermediate BAD\n")
    b = _WritingAgent("codex", "final GOOD\n")
    try:
        r = PipelineStrategy().execute(
            task=Task(prompt="do it"),
            agents=[a, b],
            memory=FakeMemory(),
            pool=pool,
            config=SyncmillConfig(),
            gate=gate,
        )
        assert r.status is TaskStatus.COMPLETED
        assert r.agent_id == "codex"
        assert r.gate is not None and r.gate.passed is True
        assert r.files_changed == ["result.txt"]
    finally:
        pool.cleanup_all()


def test_council_real_gate_selects_passing_synthesizer(git_repo):
    # End-to-end with REAL git worktrees + a REAL grep gate: every member writes
    # result.txt in its OWN worktree across all phases (concurrent fan-out + reuse),
    # and the gate runs on the synthesizers' real diffs — claude's BAD synthesis is
    # rejected, so the gate-passing codex wins with its real file diff.
    from syncmill.gates import build_gate
    from syncmill.config import GateConfig
    from syncmill.worktree import WorktreePool

    gate = build_gate(GateConfig(commands=["grep -q GOOD result.txt"]))
    pool = WorktreePool(git_repo, "counciltask")
    a = _WritingAgent("claude", "this is BAD\n")
    b = _WritingAgent("codex", "this is GOOD\n")
    try:
        r = CouncilStrategy().execute(
            task=Task(prompt="do it"),
            agents=[a, b],
            memory=FakeMemory(),
            pool=pool,
            config=SyncmillConfig(),
            gate=gate,
        )
        assert r.status is TaskStatus.COMPLETED
        assert r.agent_id == "codex"  # claude's synthesized diff failed the real gate
        assert r.gate is not None and r.gate.passed is True
        assert r.files_changed == ["result.txt"]  # the winner's OWN real worktree diff
        # each member ran all 3 phases against its own worktree (concurrent + reused)
        assert len(a.calls) == 3 and len(b.calls) == 3
        assert len({c["workdir"] for c in b.calls}) == 1
    finally:
        pool.cleanup_all()


# ── RouteStrategy + circuit breaker (#8) ─────────────────────────────────


def test_route_skips_open_agent_and_falls_back():
    a = FakeAgent("claude", status=TaskStatus.COMPLETED)
    b = FakeAgent("codex", status=TaskStatus.COMPLETED, output="win")
    breaker = FakeBreaker(open_agents={"claude"})  # claude's circuit is OPEN
    r = _run_route([a, b], FakeMemory(), breaker=breaker)
    assert r.status is TaskStatus.COMPLETED
    assert r.agent_id == "codex"
    assert a.calls == []  # skipped reactively — never run, no liveness probe
    assert len(b.calls) == 1


def test_route_records_each_run_agents_raw_outcome():
    a = FakeAgent("claude", status=TaskStatus.FAILED, error="x")
    b = FakeAgent("codex", status=TaskStatus.COMPLETED)
    breaker = FakeBreaker()
    _run_route([a, b], FakeMemory(), breaker=breaker)
    # both ran (claude failed → fell back to codex); both outcomes recorded
    assert breaker.recorded == [
        ("claude", TaskStatus.FAILED),
        ("codex", TaskStatus.COMPLETED),
    ]


def test_route_does_not_record_skipped_open_agent():
    a = FakeAgent("claude", status=TaskStatus.COMPLETED)
    b = FakeAgent("codex", status=TaskStatus.COMPLETED)
    breaker = FakeBreaker(open_agents={"claude"})
    _run_route([a, b], FakeMemory(), breaker=breaker)
    # claude was skipped (not run), so nothing to record for it
    assert breaker.recorded == [("codex", TaskStatus.COMPLETED)]


def test_route_all_open_returns_breaker_failure():
    a = FakeAgent("claude", status=TaskStatus.COMPLETED)
    b = FakeAgent("codex", status=TaskStatus.COMPLETED)
    breaker = FakeBreaker(open_agents={"claude", "codex"})
    r = _run_route([a, b], FakeMemory(), breaker=breaker)
    assert r.status is TaskStatus.FAILED
    assert r.agent_id == "none"
    assert "circuit-open" in r.error
    assert "claude" in r.error and "codex" in r.error
    assert a.calls == [] and b.calls == []  # nobody ran


def test_route_gate_failure_does_not_trip_breaker():
    # the design decision: the breaker records RAW execution status (pre-gate),
    # so a gate rejection (a quality verdict on a working agent) is NOT a failure
    a = FakeAgent("claude", status=TaskStatus.COMPLETED)
    breaker = FakeBreaker()
    r = _run_route([a], FakeMemory(), gate=FakeGate(passes=False), breaker=breaker)
    assert r.status is TaskStatus.FAILED  # gate rejected the diff
    assert breaker.recorded == [("claude", TaskStatus.COMPLETED)]  # but it RAN


def test_route_breaker_none_records_nothing_and_runs_all():
    # belt-and-suspenders: with no breaker, behavior is exactly as before
    a = FakeAgent("claude", status=TaskStatus.FAILED, error="x")
    b = FakeAgent("codex", status=TaskStatus.COMPLETED)
    r = _run_route([a, b], FakeMemory(), breaker=None)
    assert r.agent_id == "codex"
    assert len(a.calls) == 1 and len(b.calls) == 1


def test_route_retries_open_agent_after_cooldown(tmp_path):
    # The headline criterion end-to-end through the strategy with a REAL breaker:
    # OPEN → skipped during cooldown → retried (half-open) once it elapses →
    # success closes the circuit. (FakeBreaker can't model time; a real breaker
    # with an injected clock can.)
    from syncmill.breaker import CircuitBreaker

    t = [1000.0]
    breaker = CircuitBreaker(1, 100, str(tmp_path / "b.json"), now=lambda: t[0])
    breaker.record("claude", TaskStatus.FAILED)  # OPEN at t=1000

    # still cooling down → the only agent is skipped, so the run reports all-open
    a_cooling = FakeAgent("claude", status=TaskStatus.COMPLETED)
    t[0] = 1099.0
    r_skip = _run_route([a_cooling], FakeMemory(), breaker=breaker)
    assert r_skip.status is TaskStatus.FAILED and "circuit-open" in r_skip.error
    assert a_cooling.calls == []  # never run

    # cooldown elapsed → half-open: the agent runs again and succeeds → closes
    a_retry = FakeAgent("claude", status=TaskStatus.COMPLETED, output="recovered")
    t[0] = 1100.0
    r_retry = _run_route([a_retry], FakeMemory(), breaker=breaker)
    assert r_retry.status is TaskStatus.COMPLETED
    assert len(a_retry.calls) == 1  # retried after the cooldown window
    assert breaker.allows("claude") is True  # the success reset/closed it


# ── PipelineStrategy + circuit breaker (#8) ──────────────────────────────


def test_pipeline_skips_open_stage_and_chains_the_rest():
    a = FakeAgent("claude", status=TaskStatus.COMPLETED, output="s1")
    b = FakeAgent("codex", status=TaskStatus.COMPLETED, output="s2")
    pool = FakeWorktreePool()
    breaker = FakeBreaker(open_agents={"claude"})
    r = _run_pipeline([a, b], FakeMemory(), pool=pool, breaker=breaker)
    assert r.status is TaskStatus.COMPLETED
    assert r.agent_id == "codex"  # claude's stage skipped; codex is the chain
    assert a.calls == []
    assert pool.acquired == ["codex"]  # shared worktree keyed off first RUNNABLE
    assert breaker.recorded == [("codex", TaskStatus.COMPLETED)]


def test_pipeline_records_each_stage_raw_outcome():
    a = FakeAgent("claude", status=TaskStatus.COMPLETED, output="s1")
    b = FakeAgent("codex", status=TaskStatus.COMPLETED, output="s2")
    breaker = FakeBreaker()
    _run_pipeline([a, b], FakeMemory(), breaker=breaker)
    assert breaker.recorded == [
        ("claude", TaskStatus.COMPLETED),
        ("codex", TaskStatus.COMPLETED),
    ]


def test_pipeline_records_broken_stage_then_stops():
    a = FakeAgent("claude", status=TaskStatus.FAILED, error="boom")
    b = FakeAgent("codex", status=TaskStatus.COMPLETED)
    breaker = FakeBreaker()
    r = _run_pipeline([a, b], FakeMemory(), breaker=breaker)
    assert r.status is TaskStatus.FAILED
    assert b.calls == []  # fail-fast: stage 2 never ran
    assert breaker.recorded == [("claude", TaskStatus.FAILED)]  # only the run stage


def test_pipeline_all_open_returns_breaker_failure():
    a = FakeAgent("claude", status=TaskStatus.COMPLETED)
    b = FakeAgent("codex", status=TaskStatus.COMPLETED)
    breaker = FakeBreaker(open_agents={"claude", "codex"})
    r = _run_pipeline([a, b], FakeMemory(), breaker=breaker)
    assert r.status is TaskStatus.FAILED
    assert "circuit-open" in r.error
    assert a.calls == [] and b.calls == []


def test_pipeline_gate_failure_does_not_trip_breaker():
    # the final-stage gate runs on a distinct code path from Route's; prove the
    # same invariant there — a gate rejection records the RAW (COMPLETED) status
    a = FakeAgent("claude", status=TaskStatus.COMPLETED, output="s1")
    b = FakeAgent("codex", status=TaskStatus.COMPLETED, output="s2")
    breaker = FakeBreaker()
    r = _run_pipeline([a, b], FakeMemory(), gate=FakeGate(passes=False), breaker=breaker)
    assert r.status is TaskStatus.FAILED  # final gate failed the chain
    assert breaker.recorded == [
        ("claude", TaskStatus.COMPLETED),
        ("codex", TaskStatus.COMPLETED),
    ]


# ── CompeteStrategy + circuit breaker (#8) ───────────────────────────────


def test_compete_fans_out_only_allowed_agents():
    a = FakeAgent("claude", status=TaskStatus.COMPLETED)
    b = FakeAgent("codex", status=TaskStatus.COMPLETED, output="win")
    pool = FakeWorktreePool()
    breaker = FakeBreaker(open_agents={"claude"})
    r = _run_compete([a, b], FakeMemory(), pool=pool, breaker=breaker)
    assert r.agent_id == "codex"
    assert a.calls == []  # open agent never entered the fan-out
    assert pool.acquired == ["codex"]  # no worktree wasted on the open agent


def test_compete_records_all_competitors_winner_and_loser():
    a = FakeAgent("claude", status=TaskStatus.COMPLETED, output="win")
    b = FakeAgent("codex", status=TaskStatus.FAILED, error="crash")
    breaker = FakeBreaker()
    r = _run_compete([a, b], FakeMemory(), breaker=breaker)
    assert r.agent_id == "claude"  # higher-priority completer wins
    # BOTH outcomes recorded (winner + loser), so a repeatedly-crashing loser
    # accumulates failures across runs even when a peer keeps winning
    assert sorted(breaker.recorded) == [
        ("claude", TaskStatus.COMPLETED),
        ("codex", TaskStatus.FAILED),
    ]


def test_compete_all_open_returns_breaker_failure():
    a = FakeAgent("claude", status=TaskStatus.COMPLETED)
    b = FakeAgent("codex", status=TaskStatus.COMPLETED)
    pool = FakeWorktreePool()
    breaker = FakeBreaker(open_agents={"claude", "codex"})
    r = _run_compete([a, b], FakeMemory(), pool=pool, breaker=breaker)
    assert r.status is TaskStatus.FAILED
    assert "circuit-open" in r.error
    assert a.calls == [] and b.calls == []
    assert pool.acquired == []  # no worktrees acquired at all


def test_compete_gate_failure_does_not_trip_breaker():
    # the gate runs inside _select_winner (distinct path); recording happens
    # BEFORE it, so two gate-rejected completers are still recorded as COMPLETED
    a = FakeAgent("claude", status=TaskStatus.COMPLETED)
    b = FakeAgent("codex", status=TaskStatus.COMPLETED)
    breaker = FakeBreaker()
    r = _run_compete([a, b], FakeMemory(), gate=FakeGate(passes=False), breaker=breaker)
    assert r.status is TaskStatus.FAILED  # all gate-rejected → no winner
    assert sorted(breaker.recorded) == [
        ("claude", TaskStatus.COMPLETED),
        ("codex", TaskStatus.COMPLETED),
    ]


# ── Supervisor + real CircuitBreaker, end-to-end across runs ──────────────


def test_run_breaker_opens_across_runs_and_skips_agent(patched_worktree, tmp_path):
    # The headline acceptance criterion: an agent that fails N times IN A ROW is
    # skipped for the cooldown window. N only accumulates across separate runs
    # (each is a fresh process loading the persisted state file), so we rebuild
    # the breaker from config before each run to mimic that.
    from syncmill.breaker import build_breaker
    from syncmill.config import BreakerConfig

    cfg = SyncmillConfig()
    cfg.breaker = BreakerConfig(
        enabled=True,
        failure_threshold=2,
        cooldown_seconds=10_000,  # large: stays OPEN for the test
        state_path=str(tmp_path / "breaker.json"),
    )

    def run_failing():
        agent = FakeAgent("claude", status=TaskStatus.FAILED, error="x")
        sup = _supervisor(
            FakeRegistry([agent]), FakeMemory(),
            config=cfg, breaker=build_breaker(cfg.breaker),
        )
        return agent, sup.run(Task(prompt="go"))

    a1, r1 = run_failing()  # failure 1/2
    assert r1.status is TaskStatus.FAILED and len(a1.calls) == 1
    a2, r2 = run_failing()  # failure 2/2 → circuit opens, persisted
    assert r2.status is TaskStatus.FAILED and len(a2.calls) == 1

    a3, r3 = run_failing()  # now OPEN → skipped before running
    assert r3.status is TaskStatus.FAILED
    assert "circuit-open" in r3.error
    assert a3.calls == []  # the persisted OPEN state skipped it


def test_run_breaker_success_resets_across_runs(patched_worktree, tmp_path):
    from syncmill.breaker import build_breaker
    from syncmill.config import BreakerConfig

    cfg = SyncmillConfig()
    cfg.breaker = BreakerConfig(
        enabled=True, failure_threshold=2, cooldown_seconds=10_000,
        state_path=str(tmp_path / "breaker.json"),
    )

    def run_one(status):
        agent = FakeAgent("claude", status=status, error=None if status is TaskStatus.COMPLETED else "x")
        sup = _supervisor(
            FakeRegistry([agent]), FakeMemory(),
            config=cfg, breaker=build_breaker(cfg.breaker),
        )
        return agent, sup.run(Task(prompt="go"))

    run_one(TaskStatus.FAILED)  # 1/2
    run_one(TaskStatus.COMPLETED)  # success resets the consecutive count
    a3, r3 = run_one(TaskStatus.FAILED)  # 1/2 again, not open
    assert r3.status is TaskStatus.FAILED
    assert len(a3.calls) == 1  # still allowed to run — the reset stuck


# ── Capability matching (#9) — _matched_order + Supervisor.run integration ─


def test_matched_order_none_passthrough():
    # no matcher → identity (a fresh list in the same order)
    agents = [FakeAgent("claude"), FakeAgent("codex")]
    out = S._matched_order(agents, Task(prompt="go"), None)
    assert [a.agent_id for a in out] == ["claude", "codex"]
    assert out is not agents  # a copy, not the same object


def test_matched_order_delegates_to_matcher():
    agents = [FakeAgent("claude"), FakeAgent("codex")]
    matcher = FakeMatcher(promote=["codex"])
    out = S._matched_order(agents, Task(prompt="go"), matcher)
    assert [a.agent_id for a in out] == ["codex", "claude"]
    assert matcher.calls == [["claude", "codex"]]  # saw the candidate list


def test_run_reorders_agents_before_strategy(patched_worktree):
    # the integration point: Supervisor.run re-orders the candidate list with the
    # matcher BEFORE the strategy runs, so Route tries the promoted agent first.
    mem = FakeMemory()
    sup = _supervisor(
        FakeRegistry([FakeAgent("claude", output="A"), FakeAgent("codex", output="B")]),
        mem,
        matcher=FakeMatcher(promote=["codex"]),
    )
    r = sup.run(Task(prompt="go", tags=["python"]))
    assert r.status is TaskStatus.COMPLETED
    assert r.agent_id == "codex"  # promoted ahead of higher-priority claude
    assert r.output == "B"
    assert patched_worktree["pool"].acquired == ["codex"]  # Route stopped at the winner


def test_run_no_matcher_leaves_priority_order(patched_worktree):
    # matcher=None (default) → raw registry order reaches the strategy.
    sup = _supervisor(
        FakeRegistry([FakeAgent("claude", output="A"), FakeAgent("codex", output="B")]),
        FakeMemory(),
    )
    r = sup.run(Task(prompt="go", tags=["python"]))
    assert r.agent_id == "claude"  # priority order, hint ignored without a matcher
    assert patched_worktree["pool"].acquired == ["claude"]


def test_run_forced_agent_skips_matching(patched_worktree):
    # forcing one agent has no ordering to influence — the matcher is never called.
    matcher = FakeMatcher(promote=["kimi-code"])
    sup = _supervisor(
        FakeRegistry([FakeAgent("claude"), FakeAgent("codex", output="forced"),
                      FakeAgent("kimi-code")]),
        FakeMemory(),
        matcher=matcher,
    )
    r = sup.run(Task(prompt="go", tags=["python"]), agent_id="codex")
    assert r.status is TaskStatus.COMPLETED
    assert r.agent_id == "codex"
    assert matcher.calls == []  # forced path never reaches _matched_order


def test_run_matcher_composes_with_breaker(patched_worktree):
    # MATCH → BREAKER-FILTER: the matcher promotes codex to the front, but codex's
    # circuit is OPEN, so _breaker_runnable drops it and the next-in-order agent
    # runs. Proves preference is computed first, then availability prunes it.
    a_claude = FakeAgent("claude", output="claude-out")
    a_codex = FakeAgent("codex", output="codex-out")
    breaker = FakeBreaker(open_agents={"codex"})
    sup = _supervisor(
        FakeRegistry([a_claude, a_codex]),
        FakeMemory(),
        breaker=breaker,
        matcher=FakeMatcher(promote=["codex"]),
    )
    r = sup.run(Task(prompt="go", tags=["python"]))
    assert r.status is TaskStatus.COMPLETED
    assert r.agent_id == "claude"  # promoted codex was OPEN → fell through to claude
    assert a_codex.calls == []  # never ran (circuit open)
    # the breaker only recorded the agent that actually ran (the matched-but-open
    # one is skipped, never recorded)
    assert breaker.recorded == [("claude", TaskStatus.COMPLETED)]


def test_supervisor_builds_matcher_from_config(stub_supervisor_deps):
    from syncmill.config import CapabilityConfig
    from syncmill.matcher import DeclarativeMatcher

    # default config → no declared capabilities → None (disabled, like the gate)
    assert Supervisor(SyncmillConfig())._matcher is None
    # declared capabilities → a real matcher built once in __init__
    cfg = SyncmillConfig(capabilities=CapabilityConfig(agents={"codex": ["python"]}))
    assert isinstance(Supervisor(cfg)._matcher, DeclarativeMatcher)


# ── tmux monitor (#16): the strategy + Supervisor wiring ──────────────────


def _completed(agent_id="claude"):
    return TaskResult(
        task_id=uuid.uuid4(),
        agent_id=agent_id,
        status=TaskStatus.COMPLETED,
        output="ok",
        exit_code=0,
        duration_seconds=0.5,
    )


def test_compete_drives_monitor():
    mon = FakeMonitor()
    a, b = FakeAgent("claude"), FakeAgent("codex")
    _run_compete([a, b], FakeMemory(), pool=FakeWorktreePool(), monitor=mon)
    # the EXACT sequence: announce the phase, open streaming over both competitors
    # (the fan-out runs between enter and exit), close it, then report each raw
    # status — so the streamed fan-out is provably wrapped by the seam.
    assert mon.events == [
        ("phase", "compete"),
        ("stream-enter", ["claude", "codex"]),
        ("stream-exit", ["claude", "codex"]),
        ("status", "claude", TaskStatus.COMPLETED),
        ("status", "codex", TaskStatus.COMPLETED),
    ]
    assert mon.max_stream_depth == 1 and mon.stream_depth == 0


def test_compete_reports_raw_status_including_failer():
    mon = FakeMonitor()
    a = FakeAgent("claude", status=TaskStatus.FAILED, error="boom")
    b = FakeAgent("codex")
    _run_compete([a, b], FakeMemory(), pool=FakeWorktreePool(), monitor=mon)
    # raw per-agent outcome, in runnable order — the loser is reported too
    assert mon.statuses == [
        ("claude", TaskStatus.FAILED),
        ("codex", TaskStatus.COMPLETED),
    ]


def test_council_drives_monitor_each_phase():
    mon = FakeMonitor()
    a = FakeAgent("claude", output="A")
    b = FakeAgent("codex", output="B")
    _run_council([a, b], FakeMemory(), pool=FakeWorktreePool(), monitor=mon)
    # propose → 1 critique round → synthesize, each a streamed phase
    assert mon.phases == ["propose", "critique 1/1", "synthesize"]
    # 2 members × 3 phases = 6 status reports; streaming opened once per phase, each
    # over BOTH members (asserting the id payload, not just the count).
    assert len(mon.statuses) == 6
    assert [e[1] for e in mon.events if e[0] == "stream-enter"] == [
        ["claude", "codex"],
        ["claude", "codex"],
        ["claude", "codex"],
    ]
    assert mon.stream_depth == 0


def test_decompose_plan_is_status_only_no_pane():
    mon = FakeMonitor()
    a = _DecomposeAgent("claude", plan_output='["sa", "sb"]', output="A")
    b = _DecomposeAgent("codex", output="B")
    _run_decompose([a, b], FakeMemory(), pool=FakeWorktreePool(), monitor=mon)
    assert mon.phases == ["plan", "subtasks", "synthesize"]
    # the sync planner phase is status-only (no streaming seam on execute) — so
    # streaming opened only for subtasks + synthesize, NOT for plan. Two subtasks
    # round-robin across [claude, codex]; synthesis runs all runnable.
    assert [e[1] for e in mon.events if e[0] == "stream-enter"] == [
        # subtasks: keyed per SUBTASK, not per agent — the round-robin can run one
        # agent several times at once, and a shared key would interleave their
        # output into one log and one pane.
        ["claude-sub1", "codex-sub2"],
        ["claude", "codex"],  # synthesize (all runnable, one call each)
    ]
    # the planner's outcome is still reported (status-only, no pane)
    assert ("status", "claude", TaskStatus.COMPLETED) in mon.events


def test_decompose_repeated_agent_gets_one_stream_key_per_subtask():
    # Four subtasks over two agents: each agent runs twice CONCURRENTLY, so every
    # subtask needs its own sink key or their bytes merge into one log.
    mon = FakeMonitor()
    a = _DecomposeAgent("claude", plan_output='["s1","s2","s3","s4"]', output="A")
    b = _DecomposeAgent("codex", output="B")
    _run_decompose([a, b], FakeMemory(), pool=FakeWorktreePool(), monitor=mon)
    subtask_keys = [e[1] for e in mon.events if e[0] == "stream-enter"][0]
    assert subtask_keys == ["claude-sub1", "codex-sub2", "claude-sub3", "codex-sub4"]
    assert len(set(subtask_keys)) == 4


def test_route_ignores_monitor():
    mon = FakeMonitor()
    _run_route([FakeAgent("claude")], FakeMemory(), monitor=mon)
    assert mon.events == []  # sequential: nothing concurrent to watch


def test_pipeline_ignores_monitor():
    mon = FakeMonitor()
    _run_pipeline(
        [FakeAgent("claude", output="s1"), FakeAgent("codex", output="s2")],
        FakeMemory(),
        monitor=mon,
    )
    assert mon.events == []


def test_supervisor_builds_no_monitor_by_default(patched_worktree):
    # inner_dir() is None in a normal run (env stripped) → strategy gets monitor=None.
    seen = {}

    class _Rec:
        def execute(self, *, task, agents, memory, pool, config, gate=None,
                    breaker=None, monitor=None, tracer=None):
            seen["monitor"] = monitor
            return _completed()

    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), strategy=_Rec())
    sup.run(Task(prompt="go"))
    assert seen["monitor"] is None


def test_supervisor_injects_monitor_and_finishes_in_inner_mode(patched_worktree, monkeypatch):
    fake_mon = FakeMonitor()
    seen = {}
    monkeypatch.setattr(S, "inner_dir", lambda: "/run-dir")

    def fake_build(cfg, *, monitor_dir):
        seen["dir"] = monitor_dir
        return fake_mon

    monkeypatch.setattr(S, "build_monitor", fake_build)
    result = _completed()

    class _Rec:
        def execute(self, *, task, agents, memory, pool, config, gate=None,
                    breaker=None, monitor=None, tracer=None):
            seen["monitor"] = monitor
            return result

    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), strategy=_Rec())
    sup.run(Task(prompt="go"))
    assert seen["dir"] == "/run-dir"  # built from inner_dir()
    assert seen["monitor"] is fake_mon  # injected into the strategy
    assert fake_mon.finished == [result]  # finish() called with the winner


def test_supervisor_finishes_monitor_with_failure_when_strategy_crashes(
    patched_worktree, monkeypatch
):
    # A crashed INNER run (strategy raises) must still finalize the monitor with a
    # FAILED result.json, so the OUTER reads a real failure — not "detached, exit 0".
    fake_mon = FakeMonitor()
    monkeypatch.setattr(S, "inner_dir", lambda: "/run-dir")
    monkeypatch.setattr(S, "build_monitor", lambda cfg, *, monitor_dir: fake_mon)

    class _Boom:
        def execute(self, **kw):
            raise RuntimeError("kaboom")

    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), strategy=_Boom())
    with pytest.raises(RuntimeError):
        sup.run(Task(prompt="go"))
    assert len(fake_mon.finished) == 1
    assert fake_mon.finished[0].status is TaskStatus.FAILED


def test_concurrent_strategies_derived_from_registry():
    from syncmill.strategies import (
        CONCURRENT_STRATEGIES,
        SEQUENTIAL_STRATEGIES,
        _STRATEGIES,
    )

    # derived = every registered strategy minus the sequential ones, so a newly
    # registered concurrent strategy is monitorable automatically (no silent drift)
    assert CONCURRENT_STRATEGIES == set(_STRATEGIES) - SEQUENTIAL_STRATEGIES
    assert CONCURRENT_STRATEGIES == {"compete", "council", "decompose"}
    assert SEQUENTIAL_STRATEGIES.isdisjoint(CONCURRENT_STRATEGIES)


def test_supervisor_monitor_finish_failure_does_not_strand_cleanup(
    patched_worktree, monkeypatch
):
    # The monitor is observability: a finish() failure (e.g. result.json write
    # error) must NEVER skip the memory-session close or worktree cleanup.
    class _RaisingMonitor(FakeMonitor):
        def finish(self, result):
            raise OSError("disk full")

    mon = _RaisingMonitor()
    monkeypatch.setattr(S, "inner_dir", lambda: "/run-dir")
    monkeypatch.setattr(S, "build_monitor", lambda cfg, *, monitor_dir: mon)
    mem = FakeMemory()
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), mem)
    r = sup.run(Task(prompt="go"))
    assert r.status is TaskStatus.COMPLETED  # the run result is unaffected
    assert patched_worktree["pool"].cleaned  # cleanup ran despite finish() raising
    assert any(e.startswith("end:") for e in mem.events)  # session still ended


# ── Supervisor.run_item (board run lifecycle, Phase 1) ─────────────────────


def _item(item_id="item-1", task="build the parser", goal="g", **kw):
    return WorkItem(id=item_id, goal=goal, task=task, **kw)


def test_run_item_claims_enriches_records_and_shares(patched_worktree):
    board = FakeBoard(item=_item())
    mem = FakeMemory()
    sup = _supervisor(FakeRegistry([FakeAgent("claude", output="ok")]), mem, board=board)
    r = sup.run_item(item_id="item-1")
    assert r is not None and r.status is TaskStatus.COMPLETED
    assert board.recovered == 1  # stale claims swept before claiming
    assert board.claimed and board.claimed[0][0] == "item-1"  # claimed by id
    assert len(board.applied) == 1  # the run outcome recorded once
    applied_id, parsed, result, actor, run_id = board.applied[0]
    assert applied_id == "item-1" and actor == "claude"
    assert run_id == board.claimed[0][1]  # lease-fenced with the claim's run_id
    # the agent saw the DETERMINISTIC item prompt (task + update convention)
    prompt = sup._registry.get("claude").calls[0]["prompt"]
    assert "Task: build the parser" in prompt
    assert "syncmill-board" in prompt


def test_run_item_passes_lease_run_id_into_run(patched_worktree, monkeypatch):
    # No double issuance: the run_id that stamped the board lease (and named the
    # `board-run:{run_id}` scope) is the SAME id run() resolves — run_item passes
    # it through run(run_id=), so lease/scope/envelope share one identity.
    resolved = []

    def recorder(explicit=None):
        resolved.append(explicit)
        return explicit or "rid-should-not-mint"

    monkeypatch.setattr(S, "resolve_run_id", recorder)
    board = FakeBoard(item=_item())
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), board=board)
    sup.run_item(item_id="item-1")
    assert resolved == [board.claimed[0][1]]  # board lease id == run kwarg id


def test_run_item_board_scoped_memory_keeps_enriched_prompt_off_global_shared(
    patched_worktree,
):
    # THE leak guard: a board run's strategy-internal share + session prompt-log go
    # to the per-run SCOPED memory, never the parent's global `shared`; only the
    # sanitized board-result summary reaches global shared.
    board = FakeBoard(item=_item(task="secret enriched task"))
    mem = FakeMemory()
    sup = _supervisor(FakeRegistry([FakeAgent("claude", output="agent did it")]), mem, board=board)
    sup.run_item(item_id="item-1")
    # global (parent) shared got NOTHING from the run itself
    assert mem.shared == []
    # the run used a board-scoped child for register/session/share
    assert len(mem.scoped_children) == 1
    child = mem.scoped_children[0]
    assert child._scope == f"board-run:{board.claimed[0][1]}"
    assert any(e.startswith("register:") for e in child.events)
    assert len(child.shared) == 1  # the COMPLETED run shared to the per-run scope
    # exactly ONE sanitized summary reached global shared, built from task + output
    assert len(mem.board_results) == 1
    iid, task_text, stripped = mem.board_results[0]
    assert iid == "item-1" and task_text == "secret enriched task"
    assert stripped == "agent did it"  # the sanitized output, not the enriched prompt
    assert "syncmill-board" not in stripped  # update convention never leaks out


def test_run_item_no_id_uses_next_runnable(patched_worktree):
    board = FakeBoard(next_item=_item(item_id="auto"))
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), board=board)
    r = sup.run_item()
    assert r is not None and r.status is TaskStatus.COMPLETED
    assert board.dispatched and not board.claimed  # next_runnable, not claim
    assert board.dispatched[0][1] is None  # a bare call scopes to no goal
    assert board.applied[0][0] == "auto"


def test_run_item_goal_threads_to_next_runnable(patched_worktree):
    # the board run --goal filter (Phase 4): goal reaches the atomic claim
    board = FakeBoard(next_item=_item(item_id="auto"))
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), board=board)
    r = sup.run_item(goal="auth")
    assert r is not None
    assert board.dispatched == [(board.applied[0][4], "auth")]


def test_run_item_claim_by_id_ignores_goal(patched_worktree):
    # the CLI makes --id/--goal mutually exclusive; the id path never consults
    # next_runnable, so a stray goal can't change which item is claimed
    board = FakeBoard(item=_item(item_id="item-1"))
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), board=board)
    r = sup.run_item(item_id="item-1", goal="auth")
    assert r is not None
    assert board.claimed and not board.dispatched  # claim, never next_runnable


def test_run_item_nothing_to_claim_returns_none(patched_worktree):
    board = FakeBoard()  # claim/next_runnable both yield None
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), board=board)
    assert sup.run_item(item_id="ghost") is None
    assert sup.run_item() is None
    assert board.applied == []  # never ran anything
    assert patched_worktree["pool"].acquired == []  # no worktree acquired


def _retain_config(seconds):
    cfg = SyncmillConfig()
    cfg.board.transitions_retain_seconds = seconds
    return cfg


def test_run_item_auto_compaction_is_off_by_default(patched_worktree):
    # #122: default 0 = disabled — the audit is only trimmed by `board compact`.
    assert SyncmillConfig().board.transitions_retain_seconds == 0
    board = FakeBoard(item=_item())
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), board=board)
    assert sup.run_item(item_id="item-1") is not None
    assert sup.run_item() is None  # empty claim: the other housekeeping point
    assert board.compacted == []


def test_run_item_auto_compacts_after_outcome_and_on_empty_claim(patched_worktree):
    board = FakeBoard(item=_item())
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(),
                      config=_retain_config(86_400), board=board)
    r = sup.run_item(item_id="item-1")
    assert r is not None and r.status is TaskStatus.COMPLETED
    assert len(board.applied) == 1  # the outcome landed before the trim
    assert board.compacted == [86_400]
    assert sup.run_item() is None
    assert board.compacted == [86_400, 86_400]


def test_run_item_auto_compaction_failure_degrades(patched_worktree, caplog):
    board = FakeBoard(item=_item(), compact_raises=BoardError("database is locked"))
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(),
                      config=_retain_config(60), board=board)
    with caplog.at_level(logging.WARNING, logger="syncmill.supervisor"):
        r = sup.run_item(item_id="item-1")
        assert sup.run_item() is None  # an empty claim degrades the same way
    assert r is not None and r.status is TaskStatus.COMPLETED
    assert board.compacted == [60, 60]
    assert board.transitioned == []  # never mistaken for a crash
    assert "automatic transitions compaction failed" in caplog.text


def test_run_item_auto_compaction_skipped_on_crash(patched_worktree):
    # Like the scratch GC, never on the crash path: a Ctrl-C must not wait on it.
    board = FakeBoard(item=_item(), apply_raises=RuntimeError("boom"))
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(),
                      config=_retain_config(60), board=board)
    with pytest.raises(RuntimeError):
        sup.run_item(item_id="item-1")
    assert board.compacted == []


def test_auto_compaction_trims_a_real_board_and_keeps_stats(tmp_path):
    from syncmill.board import Board

    now = [1000.0]
    board = Board(str(tmp_path / "board.db"), now=lambda: now[0],
                  lease_timeout_seconds=100)
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(),
                      config=_retain_config(3600), board=board)
    try:
        it = board.add("flaky")
        board.claim(it.id, "RUN-A")
        now[0] += 101
        board.recover_stale_running()
        board.claim(it.id, "RUN-B")
        before = board.stats()
        sup._compact_board_transitions(board)
        assert len(board.transitions(it.id)) == 4  # all inside the window
        now[0] += 3600 + 1
        recent = board.add("fresh")
        sup._compact_board_transitions(board)
        assert board.transitions(it.id) == []  # aged out...
        assert len(board.transitions(recent.id)) == 1  # ...recent history kept
        after = board.stats()
        assert after.redispatched == before.redispatched == [it.id]
        assert after.reclaimed_stale == before.reclaimed_stale == 1
    finally:
        board.close()


def test_run_item_strips_board_block_from_global_share(patched_worktree):
    out = "did the work\n```syncmill-board\n{\"state\": \"done\"}\n```\nbye"
    board = FakeBoard(item=_item())
    mem = FakeMemory()
    sup = _supervisor(FakeRegistry([FakeAgent("claude", output=out)]), mem, board=board)
    sup.run_item(item_id="item-1")
    # apply_update saw the PARSED block; the global share saw the STRIPPED output
    parsed = board.applied[0][1]
    assert parsed == {"state": "done"}
    _, _, stripped = mem.board_results[0]
    assert stripped == "did the work\nbye"


def test_run_item_injects_active_decisions_into_prompt(patched_worktree):
    # D1: run_item fetches the item-goal's active decisions and injects them
    # DETERMINISTICALLY into the prompt (the agent must respect, not re-litigate them).
    board = FakeBoard(item=_item(goal="epic"))
    board.decisions = [
        Decision(id="d1", text="target python 3.12", scope="epic"),
        Decision(id="d2", text="never force-push", scope=""),
    ]
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), board=board)
    sup.run_item(item_id="item-1")
    prompt = sup._registry.get("claude").calls[0]["prompt"]
    assert "target python 3.12" in prompt and "never force-push" in prompt
    assert "do not re-litigate" in prompt.lower()


def test_run_item_decision_read_failure_degrades_not_blocks(patched_worktree):
    # A decisions read failure is advisory enrichment: it degrades to no decisions and
    # the item STILL runs — it must never block the item or mask the run.
    class _DecisionsBoom(FakeBoard):
        def active_decisions(self, goal=None, *, project_id=None):
            raise BoardError("decisions table corrupt")

    board = _DecisionsBoom(item=_item(goal="epic"))
    sup = _supervisor(FakeRegistry([FakeAgent("claude", output="ok")]), FakeMemory(),
                      board=board)
    r = sup.run_item(item_id="item-1")
    assert r is not None and r.status is TaskStatus.COMPLETED  # ran without decisions
    assert board.transitioned == []  # NOT crash-blocked
    prompt = sup._registry.get("claude").calls[0]["prompt"]
    assert "re-litigate" not in prompt.lower()  # no decisions section


def test_run_item_lost_lease_does_not_share_to_global(patched_worktree):
    # CODEX FIX: a slow run whose item was reclaimed + re-dispatched while it ran
    # has its apply_update DROPPED by the lease fence (applied=False). run_item must
    # gate the global-`shared` cross-link on that signal — otherwise the superseded
    # run still publishes its discarded output to global shared under
    # `board-result:{item_id}`, polluting the cross-link beside the new owner's
    # summary (breaking the "single sanitized summary" contract).
    board = FakeBoard(item=_item(), apply_applied=False)  # lease lost → write dropped
    mem = FakeMemory()
    sup = _supervisor(FakeRegistry([FakeAgent("claude", output="stale work")]), mem, board=board)
    r = sup.run_item(item_id="item-1")
    assert r is not None and r.status is TaskStatus.COMPLETED  # the run still returns
    assert len(board.applied) == 1                             # it DID attempt the write
    assert mem.board_results == []                             # but NOTHING reached global shared


def test_run_item_applied_lease_shares_to_global(patched_worktree):
    # the complement: when apply_update reports applied=True (the normal, lease-held
    # path), the single sanitized summary DOES reach global shared.
    board = FakeBoard(item=_item(), apply_applied=True)
    mem = FakeMemory()
    sup = _supervisor(FakeRegistry([FakeAgent("claude", output="good work")]), mem, board=board)
    sup.run_item(item_id="item-1")
    assert len(mem.board_results) == 1  # the live owner's summary reached global shared


def test_run_item_crash_blocks_and_reraises(patched_worktree):
    board = FakeBoard(item=_item(), apply_raises=RuntimeError("kaboom"))
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), board=board)
    with pytest.raises(RuntimeError, match="kaboom"):
        sup.run_item(item_id="item-1")
    # the crashed item is moved OUT of running → blocked, not stranded
    assert board.transitioned and board.transitioned[0][1] == WorkState.BLOCKED.value
    # the crash-block is LEASE-FENCED: the run's run_id is threaded into transition
    # (matching the claim/apply_update run_id) so a reclaimed item isn't clobbered
    crash_run_id = board.transitioned[0][3]
    assert crash_run_id is not None and crash_run_id == board.claimed[0][1]
    assert crash_run_id == board.applied[0][4]
    assert patched_worktree["pool"].cleaned  # the run's worktrees still torn down


def test_run_item_disabled_board_raises():
    # board disabled (default) → _require_board raises BoardError (clear message)
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), board=None)
    with pytest.raises(BoardError, match="disabled"):
        sup.run_item(item_id="x")


def test_plain_run_never_builds_the_board(patched_worktree, tmp_path):
    # the lazy-build guarantee: a plain run() must NOT touch the board, so even an
    # enabled-but-corrupt board can't break it. _board stays None after a run.
    cfg = SyncmillConfig()
    cfg.board.enabled = True
    cfg.board.db_path = str(tmp_path / "would-be-corrupt.db")
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), config=cfg, board=None)
    r = sup.run(Task(prompt="go"))
    assert r.status is TaskStatus.COMPLETED
    assert sup._board is None  # never built — run() never calls _require_board


def test_close_closes_lazy_board():
    board = FakeBoard(item=_item())
    mem = FakeMemory()
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), mem, board=board)
    sup.close()
    assert board.closed is True
    assert "close" in mem.events


def test_close_without_board_is_safe():
    mem = FakeMemory()
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), mem, board=None)
    sup.close()  # no board built → no-op, doesn't raise
    assert "close" in mem.events


def test_run_item_crash_block_failure_does_not_mask_original(patched_worktree):
    # _block_on_crash is best-effort: if the crash-blocking transition ITSELF fails,
    # the ORIGINAL orchestration exception must still propagate (not the board error).
    board = FakeBoard(
        item=_item(),
        apply_raises=RuntimeError("original-kaboom"),
        transition_raises=RuntimeError("board-also-down"),
    )
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), board=board)
    with pytest.raises(RuntimeError, match="original-kaboom"):
        sup.run_item(item_id="item-1")
    assert board.transitioned  # the crash-block transition was attempted
    assert patched_worktree["pool"].cleaned  # worktrees still torn down despite both failing


def test_plain_run_unaffected_by_a_genuinely_corrupt_board(patched_worktree, tmp_path):
    # the lazy-build guarantee, exercised with REAL corrupt bytes on disk: a plain
    # run never opens the (enabled, corrupt) board, so it completes and _board stays None.
    db = tmp_path / "corrupt.db"
    db.write_text("this is not a sqlite database " * 50)
    cfg = SyncmillConfig()
    cfg.board.enabled = True
    cfg.board.db_path = str(db)
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), config=cfg, board=None)
    r = sup.run(Task(prompt="go"))
    assert r.status is TaskStatus.COMPLETED
    assert sup._board is None  # the corrupt board was never opened


# ── run_item board-owned scratch namespace GC (memory-backend P2) ───────────


def test_run_item_gc_deletes_and_acknowledges_per_run_success(patched_worktree):
    board = FakeBoard(item=_item(), scratch_candidates=["dead1", "dead2"])
    mem = FakeMemory()
    mem.delete_fail_ids = {"dead2"}
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), mem, board=board)
    r = sup.run_item(item_id="item-1")
    assert r is not None and r.status is TaskStatus.COMPLETED
    assert mem.purged == [["dead1", "dead2"]]
    assert board.marked_purged == [{"dead1"}]
    assert board.last_scratch_limit == 100


def test_run_item_gc_runs_after_the_outcome_never_before_the_claim(patched_worktree):
    # P0-5: the scratch sweep is housekeeping — a contended purge used to stall
    # every dispatch by up to its full budget when it ran between the stale
    # recovery and the claim. It now runs AFTER the item's outcome is recorded
    # (and, separately, on the drained path — see the drained test below).
    order: list[str] = []

    class _Mem(FakeMemory):
        async def delete_board_runs(self, run_ids):
            order.append("delete")
            return await super().delete_board_runs(run_ids)

        def scoped(self, run_id):
            order.append("scope")
            return super().scoped(run_id)

    class _Board(FakeBoard):
        def recover_stale_running(self, lease_timeout=None):
            order.append("recover")
            return super().recover_stale_running(lease_timeout)

        def collectible_board_run_ids(self, *, limit=100):
            order.append("candidates")
            return super().collectible_board_run_ids(limit=limit)

        def mark_board_run_namespaces_purged(self, run_ids):
            order.append("mark")
            return super().mark_board_run_namespaces_purged(run_ids)

        def claim(self, item_id, run_id):
            order.append("claim")
            return super().claim(item_id, run_id)

        def reactivate_board_run_namespace(self, run_id):
            order.append("reactivate")
            return super().reactivate_board_run_namespace(run_id)

    sup = _supervisor(
        FakeRegistry([FakeAgent("claude")]),
        _Mem(),
        board=_Board(item=_item(), scratch_candidates=["dead1"]),
    )
    sup.run_item(item_id="item-1")
    assert order == [
        "recover", "scope", "claim", "candidates", "delete", "mark", "reactivate"
    ]


def test_run_item_drained_claim_still_sweeps(patched_worktree):
    # A drained `--loop` iteration (nothing runnable) still performs the scratch
    # sweep — nothing is waiting behind it there.
    board = FakeBoard(item=None, scratch_candidates=["dead1"])
    mem = FakeMemory()
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), mem, board=board)
    assert sup.run_item() is None
    assert mem.purged == [["dead1"]]


def test_run_item_gc_excludes_the_current_runs_namespace(patched_worktree):
    # The post-run sweep must not purge the just-finished run's own scratch
    # namespace: the finally re-arms its ledger row right after, so purging it
    # here would only mint a no-op re-purge next sweep.
    purged_ids: list[list[str]] = []

    class _Mem(FakeMemory):
        async def delete_board_runs(self, run_ids):
            purged_ids.append(list(run_ids))
            return await super().delete_board_runs(run_ids)

    class _Board(FakeBoard):
        def claim(self, item_id, run_id):
            self.claimed_run_id = run_id
            # The finished run's own ledger row shows up collectible (it left
            # `running` normally) — the sweep must skip exactly that id.
            self._scratch_candidates = ["dead1", run_id]
            return super().claim(item_id, run_id)

    board = _Board(item=_item())
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), _Mem(), board=board)
    r = sup.run_item(item_id="item-1")
    assert r is not None
    assert purged_ids == [["dead1"]]


def test_run_item_gc_records_purge_failures_for_backoff(patched_worktree):
    # A candidate the backend could NOT purge is scheduled for backoff retry
    # (P0-6) so it can't head-of-line-block every future sweep.
    class _Mem(FakeMemory):
        async def delete_board_runs(self, run_ids):
            await super().delete_board_runs(run_ids)
            return [rid for rid in run_ids if rid != "poison"]

    class _Board(FakeBoard):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.failure_records: list[list[str]] = []

        def record_board_run_purge_failures(self, run_ids):
            self.failure_records.append(list(run_ids))
            return []

    board = _Board(item=_item(), scratch_candidates=["poison", "dead1"])
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), _Mem(), board=board)
    sup.run_item(item_id="item-1")
    assert board.failure_records == [["poison"]]


def test_run_item_gc_empty_candidates_skips_memory(patched_worktree):
    board = FakeBoard(item=_item())
    mem = FakeMemory()
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), mem, board=board)
    sup.run_item(item_id="item-1")
    assert board.scratch_reads == 1
    assert mem.purged == []
    assert board.marked_purged == []


def test_run_item_gc_board_error_never_blocks_dispatch(patched_worktree):
    board = FakeBoard(
        item=_item(), scratch_raises=BoardError("scratch ledger boom")
    )
    mem = FakeMemory()
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), mem, board=board)
    r = sup.run_item(item_id="item-1")
    assert r is not None and r.status is TaskStatus.COMPLETED
    assert mem.purged == []


def test_run_item_gc_unavailable_memory_retains_candidates(patched_worktree):
    board = FakeBoard(item=_item(), scratch_candidates=["dead1"])
    mem = FakeMemory()
    mem.delete_unavailable = True
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), mem, board=board)
    r = sup.run_item(item_id="item-1")
    assert r is not None and r.status is TaskStatus.COMPLETED
    assert mem.purged == [["dead1"]]
    assert board.marked_purged == []


def test_run_item_gc_ack_failure_retries_without_blocking(patched_worktree):
    board = FakeBoard(
        item=_item(),
        scratch_candidates=["dead1"],
        mark_raises=BoardError("mark boom"),
    )
    mem = FakeMemory()
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), mem, board=board)
    r = sup.run_item(item_id="item-1")
    assert r is not None and r.status is TaskStatus.COMPLETED
    assert mem.purged == [["dead1"]]
    assert board.marked_purged == []


def test_run_item_nothing_to_claim_still_sweeps(patched_worktree):
    board = FakeBoard(scratch_candidates=["dead1"])
    mem = FakeMemory()
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), mem, board=board)
    assert sup.run_item() is None
    assert mem.purged == [["dead1"]]
    assert board.marked_purged == [{"dead1"}]
    assert board.reactivated == []


def test_run_item_invalid_scope_fails_before_claim(patched_worktree):
    class _Memory(FakeMemory):
        def scoped(self, run_id):
            raise ValueError("invalid board-run memory namespace")

    board = FakeBoard(item=_item())
    agent = FakeAgent("claude")
    sup = _supervisor(FakeRegistry([agent]), _Memory(), board=board)
    with pytest.raises(BoardError, match="invalid board-run memory namespace"):
        sup.run_item(item_id="item-1")
    assert board.claimed == []
    assert agent.calls == []


def test_run_item_reactivates_ledger_on_normal_and_crash_exit(patched_worktree):
    normal = FakeBoard(item=_item())
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), board=normal)
    sup.run_item(item_id="item-1")
    assert normal.reactivated == [normal.claimed[0][1]]

    crashed = FakeBoard(item=_item(), apply_raises=RuntimeError("boom"))
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), board=crashed)
    with pytest.raises(RuntimeError, match="boom"):
        sup.run_item(item_id="item-1")
    assert crashed.reactivated == [crashed.claimed[0][1]]


# ── Run-report envelope (S3) ────────────────────────────────────────────────


def _report_supervisor(tmp_path, *, registry=None, memory=None, strategy=None,
                       breaker=None, board=None, **config_kw):
    config = SyncmillConfig(
        integration={"report": {"enabled": True, "runs_dir": str(tmp_path / "runs")}},
        **config_kw,
    )
    return _supervisor(
        registry or FakeRegistry([FakeAgent("claude")]),
        memory or FakeMemory(),
        strategy=strategy,
        config=config,
        breaker=breaker,
        board=board,
    ), tmp_path / "runs"


def _read_envelope(runs_dir, run_id):
    import json

    return json.loads((runs_dir / run_id / "envelope.json").read_text())


def _validate_envelope(doc):
    from test_contracts import CONTRACTS, _scan, _validator

    _validator(CONTRACTS / "run-envelope.schema.json").validate(doc)
    assert _scan(doc) == []


def test_run_disabled_report_touches_no_filesystem(patched_worktree, isolated_home):
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory())
    r = sup.run(Task(prompt="go"))
    assert r.status is TaskStatus.COMPLETED
    assert sup.last_report_path is None
    assert not (isolated_home / ".syncmill").exists()  # zero-fs invariant


def test_run_writes_envelope_direct_golden(patched_worktree, tmp_path, monkeypatch):
    run_ids = []
    real = S.resolve_run_id
    monkeypatch.setattr(S, "resolve_run_id", lambda e=None: run_ids.append(real(e)) or run_ids[-1])
    sup, runs_dir = _report_supervisor(tmp_path)
    task = Task(prompt="go")
    r = sup.run(task)
    assert r.status is TaskStatus.COMPLETED
    doc = _read_envelope(runs_dir, run_ids[0])
    _validate_envelope(doc)
    assert doc["run_id"] == run_ids[0]
    assert doc["strategy"] == "route"
    assert doc["team"] is None
    assert doc["task_id"] == str(task.id)
    assert doc["agents"] == ["claude"]
    assert doc["board"] is None
    assert doc["degraded"] == []
    assert doc["result"]["status"] == "completed"
    assert doc["result"]["agent_id"] == "claude"
    assert (runs_dir / run_ids[0] / "result.json").exists()
    assert sup.last_report_path == runs_dir / run_ids[0] / "envelope.json"


def test_run_envelope_team_from_applied_team(patched_worktree, tmp_path):
    sup, runs_dir = _report_supervisor(tmp_path)
    sup._config.applied_team = "python-team"  # what apply_team stamps pre-Supervisor
    sup.run(Task(prompt="go"), run_id="rid-team")
    assert _read_envelope(runs_dir, "rid-team")["team"] == "python-team"


def test_run_envelope_agents_reflect_matched_lineup(patched_worktree, tmp_path):
    # The envelope's agents list is the post-matcher candidate order, not raw priority.
    sup, runs_dir = _report_supervisor(
        tmp_path,
        registry=FakeRegistry([FakeAgent("claude"), FakeAgent("codex")]),
    )
    sup._matcher = FakeMatcher(promote=["codex"])
    sup.run(Task(prompt="go", tags=["python"]), run_id="rid-match")
    assert _read_envelope(runs_dir, "rid-match")["agents"] == ["codex", "claude"]


def test_run_inner_seam_writes_under_outer_minted_id(patched_worktree, tmp_path, monkeypatch):
    # The monitored INNER (env var + sentinel + SYNCMILL_RUN_ID) writes its envelope
    # under the OUTER-minted id — the 3-path unification's monitor leg.
    import syncmill.monitor as M

    inner = tmp_path / "inner"
    inner.mkdir()
    (inner / M.SENTINEL_NAME).write_text("")
    monkeypatch.setenv(M.INNER_ENV, str(inner))
    monkeypatch.setenv(M.RUN_ID_ENV, "outer-minted")
    monkeypatch.setattr(S, "build_monitor", lambda cfg, *, monitor_dir: None)
    sup, runs_dir = _report_supervisor(tmp_path)
    sup.run(Task(prompt="go"))
    doc = _read_envelope(runs_dir, "outer-minted")
    _validate_envelope(doc)
    assert doc["run_id"] == "outer-minted"


def test_run_crash_finalizes_failed_envelope(patched_worktree, tmp_path):
    class _Boom:
        def execute(self, **kw):
            raise RuntimeError("kaboom")

    sup, runs_dir = _report_supervisor(tmp_path, strategy=_Boom())
    with pytest.raises(RuntimeError):
        sup.run(Task(prompt="go"), run_id="rid-crash")
    doc = _read_envelope(runs_dir, "rid-crash")
    _validate_envelope(doc)
    assert doc["result"]["status"] == "failed"
    assert doc["result"]["agent_id"] == "none"  # the _crash_result stand-in
    assert doc["finished_at"] >= doc["created_at"]
    # The finally still records where the (failed) envelope landed — truthful,
    # and harmless: the CLI never reaches its print when the run re-raises.
    assert sup.last_report_path == runs_dir / "rid-crash" / "envelope.json"


def test_run_crash_still_closes_the_memory_session(patched_worktree):
    # The session close was gated on `result is not None`, so the one path that
    # ended badly left it open — while the reporter, monitor and tracer beside
    # it all got a synthesized crash result. In a long-lived process
    # (`board run --loop`, the TUI) that accumulates one per crashed run.
    class _Boom:
        def execute(self, **kw):
            raise RuntimeError("kaboom")

    mem = FakeMemory()
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), mem, strategy=_Boom())
    with pytest.raises(RuntimeError, match="kaboom"):
        sup.run(Task(prompt="go"))
    assert any(e.startswith("end:") for e in mem.events)
    assert patched_worktree["pool"].cleaned


def test_run_reporter_failure_never_strands_cleanup(patched_worktree, tmp_path, monkeypatch):
    # Reporting is observability: a raising start() AND finish() must not affect
    # the result, the memory-session close, or worktree cleanup (monitor mirror).
    class _RaisingReporter:
        def start(self, **kw):
            raise OSError("disk full")

        def finish(self, result, *, degraded, trace=None, preflight=None):
            raise OSError("disk full")

    monkeypatch.setattr(S, "build_reporter", lambda cfg: _RaisingReporter())
    mem = FakeMemory()
    sup, _ = _report_supervisor(tmp_path, memory=mem)
    r = sup.run(Task(prompt="go"))
    assert r.status is TaskStatus.COMPLETED
    assert patched_worktree["pool"].cleaned
    assert any(e.startswith("end:") for e in mem.events)


def test_run_envelope_degraded_sources(patched_worktree, tmp_path):
    mem = FakeMemory()
    mem.degraded = True
    sup, runs_dir = _report_supervisor(
        tmp_path, memory=mem, breaker=FakeBreaker(degraded=True)
    )
    sup.run(Task(prompt="go"), run_id="rid-deg")
    assert _read_envelope(runs_dir, "rid-deg")["degraded"] == ["memory", "breaker"]


def test_run_reporter_finishes_before_monitor(patched_worktree, tmp_path, monkeypatch):
    # The envelope must be final BEFORE monitor.finish unblocks the OUTER (whose
    # report-path print is existence-gated on the finished envelope).
    order = []

    class _Reporter:
        degraded = False

        def start(self, **kw):
            pass

        def finish(self, result, *, degraded, trace=None, preflight=None):
            order.append("reporter")
            return None

    class _Monitor(FakeMonitor):
        def finish(self, result):
            order.append("monitor")

    monkeypatch.setattr(S, "inner_dir", lambda: "/run-dir")
    monkeypatch.setattr(S, "build_monitor", lambda cfg, *, monitor_dir: _Monitor())
    monkeypatch.setattr(S, "build_reporter", lambda cfg: _Reporter())
    sup, _ = _report_supervisor(tmp_path)
    sup.run(Task(prompt="go"))
    assert order == ["reporter", "monitor"]


def test_run_item_stamps_envelope_board_block(patched_worktree, tmp_path):
    board = FakeBoard(item=_item(goal="backend"))
    sup, runs_dir = _report_supervisor(tmp_path, board=board)
    r = sup.run_item(item_id="item-1")
    assert r is not None
    run_id = board.claimed[0][1]
    doc = _read_envelope(runs_dir, run_id)
    _validate_envelope(doc)
    assert doc["board"] == {"item_id": "item-1", "goal": "backend"}
    assert doc["run_id"] == run_id  # lease id == envelope id (no double issuance)


def test_run_item_goalless_item_normalizes_goal_to_null(patched_worktree, tmp_path):
    board = FakeBoard(item=_item(goal=""))
    sup, runs_dir = _report_supervisor(tmp_path, board=board)
    sup.run_item(item_id="item-1")
    doc = _read_envelope(runs_dir, board.claimed[0][1])
    _validate_envelope(doc)
    assert doc["board"] == {"item_id": "item-1", "goal": None}


def test_run_item_crash_leaves_board_block_null(patched_worktree, tmp_path):
    # A crash in apply_update happens BEFORE the board patch: the envelope (already
    # finalized by run()'s own finally) stays board:null — minimal per the design.
    board = FakeBoard(item=_item(), apply_raises=RuntimeError("kaboom"))
    sup, runs_dir = _report_supervisor(tmp_path, board=board)
    with pytest.raises(RuntimeError):
        sup.run_item(item_id="item-1")
    doc = _read_envelope(runs_dir, board.claimed[0][1])
    _validate_envelope(doc)
    assert doc["board"] is None
    assert doc["result"]["status"] == "completed"  # the run itself succeeded


def test_run_item_disabled_report_never_patches(patched_worktree, monkeypatch):
    # Disabled path: run_item must not even stat the runs dir.
    calls = []
    monkeypatch.setattr(S, "patch_envelope_board", lambda *a, **kw: calls.append(a))
    board = FakeBoard(item=_item())
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), board=board)
    sup.run_item(item_id="item-1")
    assert calls == []


# ── Tracer (S3′) — route/compete span recording + Supervisor wiring ─────────


_TRACE_ALLOWED_KEYS = {
    "openinference.span.kind",
    "graph.node.id",
    "graph.node.parent_id",
} | {
    f"syncmill.{k}"
    for k in (
        "schema_version", "run_id", "strategy", "phase", "agent_id", "attempt",
        "round", "status", "exit_code", "gate.passed", "worktree_slot", "winner",
        "files_changed_count",
        "tool.key", "tool.sequence", "telemetry.source", "telemetry.complete",
    )
}


def _otlp_spans(doc):
    return doc["resourceSpans"][0]["scopeSpans"][0]["spans"]


def _span_attrs(span):
    return {a["key"]: a["value"] for a in span["attributes"]}


def _mini_validate_otlp(doc):
    """Pure-python mirror of what tracegraph's OTLPSpanAdapter raises on —
    ingestability without importing tracegraph (the cross-repo contract rule)."""
    spans = _otlp_spans(doc)
    span_ids = [s["spanId"] for s in spans]
    assert len(set(span_ids)) == len(span_ids), "duplicate spanId"
    trace_ids = {s["traceId"] for s in spans}
    assert len(trace_ids) == 1
    node_ids = set()
    for span in spans:
        attrs = _span_attrs(span)
        assert "openinference.span.kind" in attrs
        node_ids.add(attrs["graph.node.id"]["stringValue"])
    for span in spans:
        attrs = _span_attrs(span)
        parent = attrs.get("graph.node.parent_id")
        if parent is not None:
            assert parent["stringValue"] in node_ids, "unresolvable logical parent"
        if "parentSpanId" in span:
            assert span["parentSpanId"] in set(span_ids), "dangling parentSpanId"
        for link in span.get("links", []):
            assert link["traceId"] in trace_ids and link["spanId"] in set(span_ids)


def _attrs_val(span_record, key):
    return span_record.attrs.get(key)


def test_route_traces_single_success():
    tr = FakeTracer()
    _run_route([FakeAgent("claude")], FakeMemory(), tracer=tr)
    assert tr.node_ids == ["attempt:claude:0"]
    span = tr.spans[0]
    assert span.name == "attempt:claude" and span.kind == "AGENT"
    assert span.node_parent == "run"
    assert span.status == "completed" and span.error is None
    assert _attrs_val(span, "winner") is True
    assert _attrs_val(span, "files_changed_count") == 0  # non-git fake worktree
    assert _attrs_val(span, "exit_code") == 0
    assert _attrs_val(span, "attempt") == 0
    assert "worktree_slot" not in span.attrs  # sequential: no meaningful slot


def test_route_traces_fallback_parent_chain():
    tr = FakeTracer()
    a = FakeAgent("codex", status=TaskStatus.FAILED, error="boom", exit_code=1)
    b = FakeAgent("claude")
    _run_route([a, b], FakeMemory(), tracer=tr)
    assert tr.node_ids == ["attempt:codex:0", "attempt:claude:1"]
    failed, winner = tr.spans
    assert failed.node_parent == "run"
    assert failed.status == "failed" and failed.error == "exit_code=1"
    assert "winner" not in failed.attrs
    # the fallback attempt is CAUSED BY the prior failure
    assert winner.node_parent == "attempt:codex:0"
    assert _attrs_val(winner, "winner") is True and _attrs_val(winner, "attempt") == 1


def test_route_traces_timeout_status():
    tr = FakeTracer()
    a = FakeAgent("codex", status=TaskStatus.FAILED,
                  error="Timed out after 5s", exit_code=-1)
    b = FakeAgent("claude")
    _run_route([a, b], FakeMemory(), tracer=tr)
    timed = tr.by_node("attempt:codex:0")
    assert timed.status == "timeout" and timed.error == "timeout"
    assert "exit_code" not in timed.attrs  # -1 sentinel is not a real exit code


def test_route_traces_gate_reject_keeps_raw_attempt_status():
    tr = FakeTracer()
    gate = FakeGate(by_agent={"codex": False, "claude": True})
    a, b = FakeAgent("codex"), FakeAgent("claude")
    _run_route([a, b], FakeMemory(), gate=gate, tracer=tr)
    assert tr.node_ids == [
        "attempt:codex:0", "gate:codex:0", "attempt:claude:1", "gate:claude:1",
    ]
    rejected = tr.by_node("attempt:codex:0")
    # the attempt span reports RAW execution (completed) — the verdict is the gate's
    assert rejected.status == "completed" and "winner" not in rejected.attrs
    gspan = tr.by_node("gate:codex:0")
    assert gspan.kind == "CHAIN" and gspan.node_parent == "attempt:codex:0"
    assert gspan.status == "failed"
    assert gspan.error == "gate: 0/1 checks passed; failed: fake-check"
    assert _attrs_val(gspan, "gate.passed") is False
    # the next attempt is caused by the gate-rejected one
    assert tr.by_node("attempt:claude:1").node_parent == "attempt:codex:0"
    passed = tr.by_node("gate:claude:1")
    assert passed.status == "completed" and _attrs_val(passed, "gate.passed") is True


def test_route_traces_body_free_qualified_tool_children():
    telemetry = ToolTelemetry(
        source="codex",
        complete=True,
        calls=(
            ToolCallRecord(1, "gate_e::always_ok", ToolOutcome.SUCCEEDED),
            ToolCallRecord(2, "gate_e::always_fail", ToolOutcome.FAILED),
        ),
    )
    tr = FakeTracer()
    _run_route([FakeAgent("codex", tool_telemetry=telemetry)], FakeMemory(), tracer=tr)
    assert tr.node_ids == [
        "attempt:codex:0", "attempt:codex:0:tool:1", "attempt:codex:0:tool:2"
    ]
    succeeded, failed = tr.spans[1:]
    assert succeeded.kind == failed.kind == "TOOL"
    assert succeeded.node_parent == failed.node_parent == "attempt:codex:0"
    assert succeeded.status == "completed" and succeeded.error is None
    assert failed.status == "failed" and failed.error == "tool_failed"


def test_compete_traces_fanout_select_and_links():
    tr = FakeTracer()
    a, b, c = FakeAgent("claude"), FakeAgent("codex"), FakeAgent("kimi-code")
    r = _run_compete([a, b, c], FakeMemory(), tracer=tr)
    assert r.agent_id == "claude"
    assert tr.node_ids == [
        "attempt:claude", "attempt:codex", "attempt:kimi-code", "select",
    ]
    # every attempt fans out from the common run parent — order is never causal
    for node in ("attempt:claude", "attempt:codex", "attempt:kimi-code"):
        assert tr.by_node(node).node_parent == "run"
    assert [_attrs_val(tr.by_node(n), "worktree_slot")
            for n in ("attempt:claude", "attempt:codex", "attempt:kimi-code")] == [0, 1, 2]
    assert _attrs_val(tr.by_node("attempt:claude"), "winner") is True
    assert "winner" not in tr.by_node("attempt:codex").attrs
    select = tr.by_node("select")
    assert select.kind == "CHAIN"
    assert select.node_parent == "attempt:claude"  # promoted single cause
    assert select.links == ("attempt:codex", "attempt:kimi-code")  # examined pool


def test_compete_judge_mode_links_judge_into_selection_causality():
    # The trace contract never infers causality from timestamps: the judged
    # candidates must feed the judge span (links), and the select span must
    # link the judge node — the verdict the selection actually depended on.
    tr = FakeTracer()
    config = SyncmillConfig()
    config.selection.mode = "judge"
    config.selection.judge_agent = "claude"
    a = FakeAgent("claude", output="analysis\nWINNER: codex")
    b = FakeAgent("codex", output="B")
    r = _run_compete([a, b], FakeMemory(), config=config, tracer=tr)
    assert r.agent_id == "codex"
    judge = tr.by_node("judge:claude")
    assert judge.links == ("attempt:claude", "attempt:codex")
    select = tr.by_node("select")
    assert select.node_parent == "attempt:codex"
    assert "judge:claude" in select.links
    # Streaming-sink ordering: every link target is recorded BEFORE the span
    # that links it — attempts before judge, judge before select.
    order = tr.node_ids
    assert order.index("judge:claude") > order.index("attempt:codex")
    assert order.index("judge:claude") < order.index("select")


def test_compete_traces_timeout_sibling_excluded_from_links():
    tr = FakeTracer()
    a = FakeAgent("claude")
    b = FakeAgent("codex", status=TaskStatus.FAILED,
                  error="Timed out after 9s", exit_code=-1)
    _run_compete([a, b], FakeMemory(), tracer=tr)
    timed = tr.by_node("attempt:codex")
    assert timed.status == "timeout" and timed.error == "timeout"
    assert tr.by_node("select").links == ()  # only raw-COMPLETED candidates link


def test_compete_traces_gate_reject_links_raw_completed():
    tr = FakeTracer()
    gate = FakeGate(by_agent={"claude": False})
    a, b, c = FakeAgent("claude"), FakeAgent("codex"), FakeAgent("kimi-code")
    r = _run_compete([a, b, c], FakeMemory(), gate=gate, tracer=tr)
    assert r.agent_id == "codex"
    # gate spans exist ONLY for the lazily-gated prefix (claude fail, codex pass)
    assert "gate:claude" in tr.node_ids and "gate:codex" in tr.node_ids
    assert "gate:kimi-code" not in tr.node_ids
    assert tr.by_node("gate:claude").node_parent == "attempt:claude"
    # the gate-rejected attempt keeps its RAW completed status…
    assert tr.by_node("attempt:claude").status == "completed"
    select = tr.by_node("select")
    assert select.node_parent == "attempt:codex"
    # …and stays a linked candidate (it raw-completed), alongside the ungated one
    assert select.links == ("attempt:claude", "attempt:kimi-code")


class _StartRecording:
    """Wraps an agent so its async runs record a start through the seam
    ``CLIAgent.aexecute`` uses, and remembers which start each of its phases
    got; the planner's sync ``execute`` passes through and records nothing."""

    def __init__(self, inner, phase_of):
        self._inner = inner
        self._phase_of = phase_of
        self.starts: dict[str, float] = {}

    @property
    def agent_id(self):
        return self._inner.agent_id

    def execute(self, prompt, workdir, timeout):
        return self._inner.execute(prompt, workdir, timeout)

    async def aexecute(self, prompt, workdir, timeout):
        import syncmill.agents as agents_module

        agents_module.record_invocation_start()
        phase = self._phase_of(prompt)
        assert phase not in self.starts  # one run per phase keeps the key exact
        self.starts[phase] = agents_module._INVOCATION_START.get()[0]
        return await self._inner.aexecute(prompt, workdir, timeout)


def _start_clock(monkeypatch) -> None:
    """Hand each recorded start a distinct instant far below the wall clock the
    phases read, so a span still anchored at its phase's end cannot pass."""
    ticks = iter(range(1000, 100000, 100))
    monkeypatch.setattr("syncmill.agents.time", lambda: float(next(ticks)))


_SPAN_DURATIONS = {"claude": 1.0, "codex": 60.0}


def _assert_spans_start_where_recorded(tracer, agents, phases):
    # Exact per (agent, phase): a membership check would pass with two
    # results' starts swapped.
    by_id = {agent.agent_id: agent for agent in agents}
    spans = [s for s in tracer.spans if s.kind == "AGENT" and s.attrs["phase"] in phases]
    assert {(s.attrs["agent_id"], s.attrs["phase"]) for s in spans} == {
        (aid, phase) for aid in by_id for phase in phases
    }
    for span in spans:
        agent_id = span.attrs["agent_id"]
        assert span.start == by_id[agent_id].starts[span.attrs["phase"]], span.node_id
        assert span.end - span.start == pytest.approx(_SPAN_DURATIONS[agent_id])


def test_compete_attempt_spans_start_where_each_execution_started(monkeypatch):
    # A one-second attempt beside a sixty-second one used to be drawn at the
    # sixty-second sibling's end (#160).
    _start_clock(monkeypatch)
    tr = FakeTracer()
    agents = [
        _StartRecording(FakeAgent(aid, duration=d), lambda p: "attempt")
        for aid, d in _SPAN_DURATIONS.items()
    ]
    _run_compete(agents, FakeMemory(), tracer=tr)
    _assert_spans_start_where_recorded(tr, agents, {"attempt"})


def test_council_spans_start_where_each_execution_started(monkeypatch):
    _start_clock(monkeypatch)
    tr = FakeTracer()
    agents = [
        _StartRecording(_PhaseAgent(aid, duration=d), _phase_of)
        for aid, d in _SPAN_DURATIONS.items()
    ]
    _run_council(agents, FakeMemory(), tracer=tr)  # default rounds=1
    _assert_spans_start_where_recorded(tr, agents, {"propose", "critique", "synthesize"})


def test_decompose_spans_start_where_each_execution_started(monkeypatch):
    _start_clock(monkeypatch)
    tr = FakeTracer()
    agents = [
        _StartRecording(_DecomposeAgent(aid, duration=d), _decompose_phase_of)
        for aid, d in _SPAN_DURATIONS.items()
    ]
    # Two subtasks over two agents: one each, so (agent, phase) stays unique.
    _run_decompose(agents, FakeMemory(), tracer=tr)
    _assert_spans_start_where_recorded(tr, agents, {"subtask", "synthesize"})
    # The planner runs once through sync `execute`, which records nothing, so it
    # keeps the end-minus-duration placement.
    assert tr.by_node("plan").start > 1e6


def test_attempt_spans_without_a_recorded_start_keep_the_phase_anchor():
    # A runner that bypasses `CLIAgent.aexecute` records no start, so the span is
    # still placed at the phase's end minus its own duration.
    tr = FakeTracer()
    agents = [FakeAgent(aid, duration=d) for aid, d in _SPAN_DURATIONS.items()]
    _run_compete(agents, FakeMemory(), tracer=tr)
    claude, codex = tr.by_node("attempt:claude"), tr.by_node("attempt:codex")
    assert claude.end == codex.end
    assert claude.end - claude.start == pytest.approx(1.0)


def test_compete_traces_all_fail_select_parents_run():
    tr = FakeTracer()
    a = FakeAgent("claude", status=TaskStatus.FAILED, error="x", exit_code=2)
    b = FakeAgent("codex", status=TaskStatus.FAILED, error="y", exit_code=3)
    r = _run_compete([a, b], FakeMemory(), tracer=tr)
    assert r.status is TaskStatus.FAILED and r.agent_id == "none"
    select = tr.by_node("select")
    assert select.node_parent == "run" and select.links == ()


def test_pipeline_traces_stage_chain():
    tr = FakeTracer()
    a = FakeAgent("claude", duration=2.0)
    b = FakeAgent("codex", duration=3.0)
    r = _run_pipeline([a, b], FakeMemory(), gate=FakeGate(passes=True), tracer=tr)
    assert r.status is TaskStatus.COMPLETED
    assert tr.node_ids == ["stage:0:claude", "stage:1:codex", "gate:codex:1"]
    first, final, gspan = tr.spans
    assert first.name == "stage:claude" and first.kind == "AGENT"
    assert first.node_parent == "run"
    assert _attrs_val(first, "phase") == "stage" and _attrs_val(first, "attempt") == 0
    assert "worktree_slot" not in first.attrs  # sequential: no meaningful slot
    assert "winner" not in first.attrs
    # the next stage is CAUSED BY the previous one — the chain is the causality
    assert final.node_parent == "stage:0:claude"
    assert _attrs_val(final, "attempt") == 1
    assert _attrs_val(final, "winner") is True
    assert _attrs_val(final, "files_changed_count") == 0  # non-git fake worktree
    # the final span carries the stage's OWN duration, snapshotted BEFORE the
    # result's duration is mutated to the pipeline sum (5.0)
    assert round(final.end - final.start, 2) == 3.0
    assert r.duration_seconds == 5.0
    assert gspan.kind == "CHAIN" and gspan.node_parent == "stage:1:codex"
    assert gspan.status == "completed" and _attrs_val(gspan, "gate.passed") is True


def test_pipeline_traces_fail_fast_mid_chain():
    tr = FakeTracer()
    a = FakeAgent("claude")
    b = FakeAgent("codex", status=TaskStatus.FAILED, error="boom", exit_code=1)
    c = FakeAgent("kimi-code")
    r = _run_pipeline([a, b, c], FakeMemory(), tracer=tr)
    assert r.status is TaskStatus.FAILED
    # the broken stage leaves its span; later stages never ran → no spans
    assert tr.node_ids == ["stage:0:claude", "stage:1:codex"]
    failed = tr.by_node("stage:1:codex")
    assert failed.node_parent == "stage:0:claude"
    assert failed.status == "failed" and failed.error == "exit_code=1"
    assert all("winner" not in s.attrs for s in tr.spans)


def test_pipeline_traces_gate_reject_keeps_raw_final_status():
    tr = FakeTracer()
    a, b = FakeAgent("claude"), FakeAgent("codex")
    r = _run_pipeline([a, b], FakeMemory(), gate=FakeGate(passes=False), tracer=tr)
    assert r.status is TaskStatus.FAILED  # the pipeline result is downgraded…
    final = tr.by_node("stage:1:codex")
    # …but the stage span reports RAW execution (completed) — the verdict is the gate's
    assert final.status == "completed" and "winner" not in final.attrs
    assert "files_changed_count" not in final.attrs
    gspan = tr.by_node("gate:codex:1")
    assert gspan.status == "failed"
    assert gspan.error == "gate: 0/1 checks passed; failed: fake-check"
    assert _attrs_val(gspan, "gate.passed") is False


def test_pipeline_traces_timeout_status():
    tr = FakeTracer()
    a = FakeAgent("claude", status=TaskStatus.FAILED,
                  error="Timed out after 5s", exit_code=-1)
    _run_pipeline([a, FakeAgent("codex")], FakeMemory(), tracer=tr)
    timed = tr.by_node("stage:0:claude")
    assert timed.status == "timeout" and timed.error == "timeout"
    assert "exit_code" not in timed.attrs  # -1 sentinel is not a real exit code


def test_council_traces_propose_critique_synthesize_chain():
    tr = FakeTracer()
    a, b = FakeAgent("claude"), FakeAgent("codex")
    r = _run_council([a, b], FakeMemory(), tracer=tr)
    assert r.agent_id == "claude"
    assert tr.node_ids == [
        "propose:claude", "propose:codex",
        "critique:claude:0", "critique:codex:0",
        "synthesize:claude", "synthesize:codex",
        "select",
    ]
    # propose fans out from run — the one phase acquiring fresh worktrees
    for node, slot in (("propose:claude", 0), ("propose:codex", 1)):
        span = tr.by_node(node)
        assert span.node_parent == "run" and span.kind == "AGENT"
        assert _attrs_val(span, "phase") == "propose"
        assert _attrs_val(span, "worktree_slot") == slot
        assert span.links == ()
    # each critique parents on the member's OWN propose (worktree continuity)
    # and links the previous phase's PUBLISHED nodes
    for aid in ("claude", "codex"):
        crit = tr.by_node(f"critique:{aid}:0")
        assert crit.node_parent == f"propose:{aid}"
        assert _attrs_val(crit, "phase") == "critique"
        assert _attrs_val(crit, "round") == 0
        assert crit.links == ("propose:claude", "propose:codex")
        assert "worktree_slot" not in crit.attrs  # reused worktree — no fresh slot
        synth = tr.by_node(f"synthesize:{aid}")
        assert synth.node_parent == f"critique:{aid}:0"
        assert synth.links == ("critique:claude:0", "critique:codex:0")
        assert "round" not in synth.attrs
    assert _attrs_val(tr.by_node("synthesize:claude"), "winner") is True
    assert _attrs_val(tr.by_node("synthesize:claude"), "files_changed_count") == 0
    assert "winner" not in tr.by_node("synthesize:codex").attrs
    select = tr.by_node("select")
    assert select.kind == "CHAIN"
    assert select.node_parent == "synthesize:claude"  # promoted single cause
    assert select.links == ("synthesize:codex",)


def test_council_traces_multi_round_previous_round_links():
    tr = FakeTracer()
    cfg = SyncmillConfig(council=CouncilConfig(rounds=2))
    _run_council([FakeAgent("claude"), FakeAgent("codex")], FakeMemory(),
                 config=cfg, tracer=tr)
    second = tr.by_node("critique:claude:1")
    assert second.node_parent == "critique:claude:0"
    assert _attrs_val(second, "round") == 1
    assert second.links == ("critique:claude:0", "critique:codex:0")
    synth = tr.by_node("synthesize:claude")
    assert synth.node_parent == "critique:claude:1"
    assert synth.links == ("critique:claude:1", "critique:codex:1")


def test_council_traces_failed_proposer_excluded():
    tr = FakeTracer()
    a = _PhaseAgent("claude", propose=TaskStatus.FAILED, error="boom")
    b = _PhaseAgent("codex")
    r = _run_council([a, b], FakeMemory(), tracer=tr)
    assert r.agent_id == "codex"
    failed = tr.by_node("propose:claude")
    assert failed.status == "failed" and failed.node_parent == "run"
    # the failed proposer never became a member — no later spans for it
    assert "critique:claude:0" not in tr.node_ids
    assert "synthesize:claude" not in tr.node_ids
    # peers link only the PUBLISHED (completed) proposal
    assert tr.by_node("critique:codex:0").links == ("propose:codex",)
    assert tr.by_node("select").node_parent == "synthesize:codex"


def test_council_traces_failed_critique_parent_continuity():
    tr = FakeTracer()
    a = _PhaseAgent("claude", critique=TaskStatus.FAILED, error="stumble")
    b = _PhaseAgent("codex")
    r = _run_council([a, b], FakeMemory(), tracer=tr)
    assert r.status is TaskStatus.COMPLETED
    failed = tr.by_node("critique:claude:0")
    assert failed.status == "failed"
    # worktree continuity: the member's synthesize still parents on its OWN
    # failed critique (the execution ran in that worktree)…
    assert tr.by_node("synthesize:claude").node_parent == "critique:claude:0"
    # …but the failed critique is never a link target (published only)
    assert tr.by_node("synthesize:claude").links == ("critique:codex:0",)
    assert tr.by_node("synthesize:codex").links == ("critique:codex:0",)


def test_council_traces_gate_reject_and_select_links():
    tr = FakeTracer()
    gate = FakeGate(by_agent={"claude": False})
    r = _run_council([FakeAgent("claude"), FakeAgent("codex")], FakeMemory(),
                     gate=gate, tracer=tr)
    assert r.agent_id == "codex"
    # gate spans exist ONLY for the lazily-gated prefix, parented on synthesis
    assert tr.by_node("gate:claude").node_parent == "synthesize:claude"
    assert tr.by_node("gate:claude").status == "failed"
    assert tr.by_node("gate:codex").status == "completed"
    # the gate-rejected synthesis keeps its RAW completed status…
    assert tr.by_node("synthesize:claude").status == "completed"
    select = tr.by_node("select")
    assert select.node_parent == "synthesize:codex"
    # …and stays a linked candidate (it raw-completed)
    assert select.links == ("synthesize:claude",)


def test_council_traces_no_members_records_propose_only():
    tr = FakeTracer()
    a = _PhaseAgent("claude", propose=TaskStatus.FAILED, error="x")
    b = _PhaseAgent("codex", propose=TaskStatus.FAILED, error="y")
    r = _run_council([a, b], FakeMemory(), tracer=tr)
    assert r.status is TaskStatus.FAILED
    # selection never ran → no select span (unlike ran-but-nobody-won)
    assert tr.node_ids == ["propose:claude", "propose:codex"]


def test_council_traces_synth_all_fail_select_parents_run():
    tr = FakeTracer()
    a = _PhaseAgent("claude", synthesize=TaskStatus.FAILED, error="x")
    b = _PhaseAgent("codex", synthesize=TaskStatus.FAILED, error="y")
    r = _run_council([a, b], FakeMemory(), tracer=tr)
    assert r.status is TaskStatus.FAILED
    select = tr.by_node("select")
    assert select.node_parent == "run" and select.links == ()


def test_decompose_traces_plan_subtasks_synthesize():
    tr = FakeTracer()
    a = _DecomposeAgent("claude", plan_output='["sa", "sb"]')
    b = _DecomposeAgent("codex")
    r = _run_decompose([a, b], FakeMemory(), tracer=tr)
    assert r.agent_id == "claude"
    assert tr.node_ids == [
        "plan", "subtask:0", "subtask:1",
        "synthesize:claude", "synthesize:codex", "select",
    ]
    plan = tr.by_node("plan")
    assert plan.name == "plan:claude" and plan.node_parent == "run"
    assert _attrs_val(plan, "phase") == "plan"
    assert "worktree_slot" not in plan.attrs  # sequential planner step
    # subtasks fan out from the plan; the NAME carries the index (round-robin
    # repeats agent ids, so the label alone must stay unique)
    for i, aid in ((0, "claude"), (1, "codex")):
        sub = tr.by_node(f"subtask:{i}")
        assert sub.name == f"subtask:{i}:{aid}"
        assert sub.node_parent == "plan"
        assert _attrs_val(sub, "attempt") == i
        assert _attrs_val(sub, "worktree_slot") == i
    # synthesis fans IN over the plan, linking the published subtask results
    for slot, aid in enumerate(("claude", "codex")):
        synth = tr.by_node(f"synthesize:{aid}")
        assert synth.node_parent == "plan"
        assert synth.links == ("subtask:0", "subtask:1")
        assert _attrs_val(synth, "worktree_slot") == slot  # fresh fan-out trees
    assert _attrs_val(tr.by_node("synthesize:claude"), "winner") is True
    assert _attrs_val(tr.by_node("synthesize:claude"), "files_changed_count") == 0
    assert "winner" not in tr.by_node("synthesize:codex").attrs
    select = tr.by_node("select")
    assert select.node_parent == "synthesize:claude"
    assert select.links == ("synthesize:codex",)


def test_decompose_traces_degraded_plan_still_parents_on_plan():
    tr = FakeTracer()
    a = _DecomposeAgent("claude", plan=TaskStatus.FAILED, error="no plan")
    b = _DecomposeAgent("codex")
    r = _run_decompose([a, b], FakeMemory(), tracer=tr)
    assert r.status is TaskStatus.COMPLETED
    plan = tr.by_node("plan")
    assert plan.status == "failed" and plan.error == "exit_code=1"
    # the degraded whole-task subtask still parents on the (failed) plan hub
    assert tr.by_node("subtask:0").node_parent == "plan"
    assert tr.by_node("subtask:0").name == "subtask:0:claude"
    assert tr.by_node("synthesize:codex").links == ("subtask:0",)


def test_decompose_traces_failed_subtask_excluded_from_synth_links():
    tr = FakeTracer()
    a = _DecomposeAgent("claude", plan_output='["sa", "sb"]')
    b = _DecomposeAgent("codex", subtask=TaskStatus.FAILED, error="broke")
    r = _run_decompose([a, b], FakeMemory(), tracer=tr)
    assert r.status is TaskStatus.COMPLETED
    failed = tr.by_node("subtask:1")  # codex's round-robin slot
    assert failed.status == "failed"
    # only the PUBLISHED (completed) subtask is a link target
    assert tr.by_node("synthesize:claude").links == ("subtask:0",)
    assert tr.by_node("synthesize:codex").links == ("subtask:0",)


def test_decompose_traces_no_completed_subtasks_no_select():
    tr = FakeTracer()
    a = _DecomposeAgent("claude", plan_output='["sa", "sb"]',
                        subtask=TaskStatus.FAILED, error="x")
    b = _DecomposeAgent("codex", subtask=TaskStatus.FAILED, error="y")
    r = _run_decompose([a, b], FakeMemory(), tracer=tr)
    assert r.status is TaskStatus.FAILED
    # selection never ran → plan + subtask spans only, no synthesize/select
    assert tr.node_ids == ["plan", "subtask:0", "subtask:1"]


def test_decompose_traces_gate_reject_links_raw_completed():
    tr = FakeTracer()
    gate = FakeGate(by_agent={"claude": False})
    a = _DecomposeAgent("claude", plan_output='["sa"]')
    b = _DecomposeAgent("codex")
    r = _run_decompose([a, b], FakeMemory(), gate=gate, tracer=tr)
    assert r.agent_id == "codex"
    # gate spans only for the lazily-gated prefix, parented on synthesis
    assert tr.by_node("gate:claude").node_parent == "synthesize:claude"
    assert tr.by_node("gate:claude").status == "failed"
    assert tr.by_node("gate:codex").status == "completed"
    # the gate-rejected synthesis keeps its RAW completed status and stays linked
    assert tr.by_node("synthesize:claude").status == "completed"
    select = tr.by_node("select")
    assert select.node_parent == "synthesize:codex"
    assert select.links == ("synthesize:claude",)


def test_run_trace_disabled_writes_no_trace_file(patched_worktree, tmp_path):
    sup, runs_dir = _report_supervisor(tmp_path)
    sup.run(Task(prompt="go"), run_id="rid-notrace")
    doc = _read_envelope(runs_dir, "rid-notrace")
    _validate_envelope(doc)
    assert doc["trace"] == {"status": "disabled"}
    assert not (runs_dir / "rid-notrace" / "trace.otlp.json").exists()


def test_stream_trace_failure_uses_separate_phoenix_degraded_source():
    degraded = []
    S._append_trace_degradation(
        degraded,
        {
            "status": "ok",
            "stream": {"backend": "phoenix", "status": "error"},
        },
    )
    assert degraded == ["phoenix"]


def test_unavailable_stream_is_not_runtime_degradation():
    degraded = []
    S._append_trace_degradation(
        degraded,
        {
            "status": "ok",
            "stream": {"backend": "phoenix", "status": "unavailable"},
        },
    )
    assert degraded == []


def _traced_supervisor(tmp_path, **kw):
    config = SyncmillConfig(
        integration={
            "report": {"enabled": True, "runs_dir": str(tmp_path / "runs")},
            "trace": {"enabled": True},
        },
    )
    return _supervisor(
        kw.pop("registry", None) or FakeRegistry([FakeAgent("claude")]),
        kw.pop("memory", None) or FakeMemory(),
        config=config,
        **kw,
    ), tmp_path / "runs"


def test_run_traced_end_to_end(patched_worktree, tmp_path):
    import hashlib
    import json as _json

    sup, runs_dir = _traced_supervisor(tmp_path)
    r = sup.run(Task(prompt="TOP-SECRET-PROMPT-MARKER do it"), run_id="rid-traced")
    assert r.status is TaskStatus.COMPLETED

    trace_path = runs_dir / "rid-traced" / "trace.otlp.json"
    assert trace_path.exists()
    doc = _json.loads(trace_path.read_text())
    _mini_validate_otlp(doc)
    spans = _otlp_spans(doc)
    assert [s["name"] for s in spans] == ["attempt:claude", "syncmill.run"]
    run_root = spans[1]
    root_attrs = _span_attrs(run_root)
    assert root_attrs["syncmill.strategy"] == {"stringValue": "route"}
    assert root_attrs["graph.node.id"] == {"stringValue": "run"}
    assert "parentSpanId" not in run_root
    assert spans[0]["parentSpanId"] == run_root["spanId"]

    # redaction: only contract keys, and no prompt/output bodies anywhere
    serialized = trace_path.read_text()
    assert "TOP-SECRET-PROMPT-MARKER" not in serialized
    for span in spans:
        assert set(_span_attrs(span)) <= _TRACE_ALLOWED_KEYS

    envelope = _read_envelope(runs_dir, "rid-traced")
    _validate_envelope(envelope)
    trace_block = envelope["trace"]
    assert trace_block["status"] == "ok"
    assert trace_block["protocol"] == "otlp-json-file"
    assert trace_block["trace_id"] == spans[0]["traceId"]
    assert trace_block["artifact"] == "trace.otlp.json"
    digest = hashlib.sha256(trace_path.read_bytes()).hexdigest()
    assert trace_block["digest"] == f"sha256:{digest}"
    assert envelope["degraded"] == []


def test_run_traced_decompose_end_to_end_flushes_ingestable_otlp(
    patched_worktree, tmp_path
):
    # The real FileTracer must accept a full multi-phase decompose document —
    # 3 subtasks round-robined over 2 agents is the node-uniqueness risk case
    # (claude runs plan + 2 subtasks + synthesis; agent ids repeat everywhere).
    import json as _json

    sup, runs_dir = _traced_supervisor(
        tmp_path,
        strategy=DecomposeStrategy(),
        registry=FakeRegistry([
            _DecomposeAgent("claude", plan_output='["a", "b", "c"]'),
            _DecomposeAgent("codex"),
        ]),
    )
    r = sup.run(Task(prompt="go"), run_id="rid-tdecomp")
    assert r.status is TaskStatus.COMPLETED

    trace_path = runs_dir / "rid-tdecomp" / "trace.otlp.json"
    doc = _json.loads(trace_path.read_text())
    _mini_validate_otlp(doc)
    spans = _otlp_spans(doc)
    node_ids = [
        _span_attrs(s)["graph.node.id"]["stringValue"] for s in spans
    ]
    assert len(set(node_ids)) == len(node_ids)  # unique under agent repeats
    assert node_ids == [
        "plan", "subtask:0", "subtask:1", "subtask:2",
        "synthesize:claude", "synthesize:codex", "select", "run",
    ]
    for span in spans:
        assert set(_span_attrs(span)) <= _TRACE_ALLOWED_KEYS
    envelope = _read_envelope(runs_dir, "rid-tdecomp")
    _validate_envelope(envelope)
    assert envelope["trace"]["status"] == "ok"  # nothing degraded at flush


def test_run_traced_crash_still_flushes_failed_run_span(patched_worktree, tmp_path):
    import json as _json

    class _Boom:
        def execute(self, **kw):
            raise RuntimeError("kaboom")

    sup, runs_dir = _traced_supervisor(tmp_path, strategy=_Boom())
    with pytest.raises(RuntimeError):
        sup.run(Task(prompt="go"), run_id="rid-tcrash")
    doc = _json.loads((runs_dir / "rid-tcrash" / "trace.otlp.json").read_text())
    spans = _otlp_spans(doc)
    assert [s["name"] for s in spans] == ["syncmill.run"]
    assert spans[0]["status"] == {"code": "STATUS_CODE_ERROR", "message": "failed"}
    envelope = _read_envelope(runs_dir, "rid-tcrash")
    _validate_envelope(envelope)
    assert envelope["trace"]["status"] == "ok"


def test_run_trace_flush_failure_degrades_never_strands_cleanup(
    patched_worktree, tmp_path, monkeypatch
):
    failing = FakeTracer(flush_raises=True)
    monkeypatch.setattr(
        S,
        "build_tracer",
        lambda cfg, *, run_id, fallback_dir, run_start=None: failing,
    )
    sup, runs_dir = _report_supervisor(tmp_path)
    r = sup.run(Task(prompt="go"), run_id="rid-tfail")
    assert r.status is TaskStatus.COMPLETED  # the run itself is unaffected
    assert failing.flushed == 1
    assert patched_worktree["pool"].cleaned  # cleanup still ran
    envelope = _read_envelope(runs_dir, "rid-tfail")
    _validate_envelope(envelope)
    assert envelope["trace"] == {"status": "error"}
    assert "trace" in envelope["degraded"]


def test_run_tracer_injected_into_strategy(patched_worktree, tmp_path, monkeypatch):
    tr = FakeTracer()
    monkeypatch.setattr(
        S,
        "build_tracer",
        lambda cfg, *, run_id, fallback_dir, run_start=None: tr,
    )
    seen = {}

    class _Rec:
        def execute(self, *, task, agents, memory, pool, config, gate=None,
                    breaker=None, monitor=None, tracer=None):
            seen["tracer"] = tracer
            return _completed()

    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), strategy=_Rec())
    sup.run(Task(prompt="go"))
    assert seen["tracer"] is tr
    assert [s.name for s in tr.spans] == ["syncmill.run"]  # root span in finally
    assert tr.flushed == 1


def test_run_session_close_failure_never_strands_cleanup(patched_worktree):
    # A raising end_task_session (memtomem hiccup) must not skip pool.cleanup_all
    # — cleanup is the last, unconditional finalizer step (codex R1 catch).
    mem = FakeMemory(fail_on={"end_task_session"})
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), mem)
    r = sup.run(Task(prompt="go"))
    assert r.status is TaskStatus.COMPLETED
    assert patched_worktree["pool"].cleaned


# ── Advisory preflight (S5) — Supervisor wiring ─────────────────────────────


def _preflight_supervisor(tmp_path, **cfg_overrides):
    """A report+toolgraph-enabled Supervisor; the test patches
    ``syncmill.preflight._sync_run`` to script the toolgraph binary.
    Returns (supervisor, runs_dir)."""
    tg = {"enabled": True, "agent_map": {"claude": "claude"}}
    tg.update(cfg_overrides)
    config = SyncmillConfig(
        integration={
            "report": {"enabled": True, "runs_dir": str(tmp_path / "runs")},
            "toolgraph": tg,
        },
    )
    return _supervisor(
        FakeRegistry([FakeAgent("claude")]), FakeMemory(), config=config
    ), tmp_path / "runs"


def _fake_preflight_run(golden_name, *, returncode=0, exc=None):
    def fake(argv, *a, **k):
        if exc is not None:
            raise exc
        out_path = Path(argv[argv.index("--out") + 1])
        payload = (Path(__file__).resolve().parent / "fixtures" / "toolgraph"
                   / f"{golden_name}.json").read_bytes()
        out_path.write_bytes(payload)
        return subprocess.CompletedProcess(argv, returncode, stdout="", stderr="x")
    return fake


def test_run_records_preflight_ok_block(patched_worktree, tmp_path, monkeypatch):
    monkeypatch.setattr(
        "syncmill.preflight._sync_run", _fake_preflight_run("preflight-allow")
    )
    sup, runs_dir = _preflight_supervisor(tmp_path)
    sup.run(Task(prompt="go"), run_id="rid-pf")
    doc = _read_envelope(runs_dir, "rid-pf")
    _validate_envelope(doc)
    assert doc["preflight"]["status"] == "ok"
    assert doc["preflight"]["graph_generation"] == 42
    assert (runs_dir / "rid-pf" / "preflight.json").exists()
    assert sup.preflight_warnings == []


def test_run_records_preflight_warn_surfaces_warnings(patched_worktree, tmp_path, monkeypatch):
    monkeypatch.setattr(
        "syncmill.preflight._sync_run", _fake_preflight_run("preflight-warn")
    )
    sup, runs_dir = _preflight_supervisor(tmp_path)
    sup.run(Task(prompt="go"), run_id="rid-pfw")
    doc = _read_envelope(runs_dir, "rid-pfw")
    _validate_envelope(doc)
    assert doc["preflight"]["status"] == "ok"
    assert doc["preflight"]["warning_count"] == 3
    assert any("rejected" in w for w in sup.preflight_warnings)


@pytest.mark.parametrize("exc,status", [
    (FileNotFoundError(), "error"),
    (subprocess.TimeoutExpired("toolgraph", 5), "timeout"),
])
def test_run_preflight_failure_continues_and_cleans_up(
    patched_worktree, tmp_path, monkeypatch, exc, status
):
    monkeypatch.setattr(
        "syncmill.preflight._sync_run",
        _fake_preflight_run("preflight-allow", exc=exc),
    )
    sup, runs_dir = _preflight_supervisor(tmp_path)
    r = sup.run(Task(prompt="go"), run_id="rid-pfe")
    assert r.status is TaskStatus.COMPLETED  # advisory — run unaffected
    assert patched_worktree["pool"].cleaned  # cleanup ran
    doc = _read_envelope(runs_dir, "rid-pfe")
    _validate_envelope(doc)
    assert doc["preflight"]["status"] == status


def test_strict_preflight_blocks_before_agent_or_worktree_and_finalizes_report(
    patched_worktree, tmp_path, monkeypatch
):
    import json as _json

    def fake(argv, *a, **k):
        agent = argv[2]
        run_id = argv[argv.index("--run-id") + 1]
        candidate = "alpha::read"
        doc = {
            "schema_version": 1,
            "kind": "toolgraph.preflight",
            "run_id": run_id,
            "created_at": "2026-07-12T00:00:00+00:00",
            "graph_generation": 42,
            "agent": agent,
            "agent_found": True,
            "profile": "review",
            "mode": "advisory",
            "eligible": [],
            "rejected": [{
                "candidate": candidate,
                "tool_key": candidate,
                "reason": "DENY_VIOLATION",
                "paths": ["(read)-GOVERNED_BY->(deny:DENY)"],
            }],
            "features": [],
            "decision": "advisory_warn",
        }
        Path(argv[argv.index("--out") + 1]).write_text(_json.dumps(doc))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr("syncmill.preflight._sync_run", fake)
    sup, runs_dir = _preflight_supervisor(
        tmp_path,
        mode="strict",
        candidate_tools=["alpha::read"],
    )
    agent = sup.registry.get("claude")
    result = sup.run(Task(prompt="must not execute"), run_id="rid-strict-block")
    assert result.status is TaskStatus.FAILED
    assert result.agent_id == "preflight"
    assert agent.calls == []
    assert patched_worktree["created"] == {}
    assert sup.last_preflight_blocked is True
    envelope = _read_envelope(runs_dir, "rid-strict-block")
    _validate_envelope(envelope)
    assert envelope["preflight"]["mode"] == "strict"
    assert envelope["preflight"]["enforcement_decision"] == "block"
    assert envelope["result"]["status"] == "failed"


def test_control_plan_strict_finding_blocks_before_agent_or_worktree(
    patched_worktree, tmp_path, monkeypatch
):
    import hashlib as _hashlib
    import json as _json

    def fake(argv, *args, **kwargs):
        raw_plan = Path(argv[2]).read_bytes()
        plan = _json.loads(raw_plan)
        doc = {
            "schema_version": 1,
            "kind": "toolgraph.control-preflight",
            "run_id": plan["run_id"],
            "created_at": "2026-08-12T00:00:00+00:00",
            "mode": "advisory",
            "profile": "review",
            "plan_digest": f"sha256:{_hashlib.sha256(raw_plan).hexdigest()}",
            "graph_state": {"instance_id": "graph-1", "generation": 7},
            "decision": "advisory_warn",
            "evaluations": [
                {
                    "principal": principal["id"],
                    "agent_found": True,
                    "eligible": principal["candidate_tools"],
                    "rejected": [],
                }
                for principal in plan["principals"]
            ],
            "findings": [{"code": "CALL_BOUND_TOO_LOW"}],
        }
        Path(argv[argv.index("--out") + 1]).write_text(_json.dumps(doc))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr("syncmill.preflight._sync_run", fake)
    sup, runs_dir = _preflight_supervisor(
        tmp_path,
        mode="strict",
        control_plan_enabled=True,
        candidate_tools=["alpha::read"],
    )
    agent = sup.registry.get("claude")
    result = sup.run(Task(prompt="must not execute"), run_id="rid-control-block")
    assert result.status is TaskStatus.FAILED
    assert result.agent_id == "preflight"
    assert agent.calls == []
    assert patched_worktree["created"] == {}
    run_dir = runs_dir / "rid-control-block"
    assert (run_dir / "control-plan.json").exists()
    assert (run_dir / "control-preflight.json").exists()
    envelope = _read_envelope(runs_dir, "rid-control-block")
    _validate_envelope(envelope)
    assert envelope["preflight"]["enforcement_decision"] == "block"
    assert envelope["preflight"]["graph_state"] == {
        "instance_id": "graph-1",
        "generation": 7,
    }


def test_run_malformed_v1_keeps_envelope_valid(patched_worktree, tmp_path, monkeypatch):
    # A right-major but malformed artifact (no graph_generation) must degrade to
    # an "error" block, keeping the envelope schema-valid (codex R1).
    import json as _json

    def fake(argv, *a, **k):
        doc = _json.loads(
            (Path(__file__).resolve().parent / "fixtures" / "toolgraph"
             / "preflight-allow.json").read_text()
        )
        doc.pop("graph_generation")
        Path(argv[argv.index("--out") + 1]).write_text(_json.dumps(doc))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr("syncmill.preflight._sync_run", fake)
    sup, runs_dir = _preflight_supervisor(tmp_path)
    sup.run(Task(prompt="go"), run_id="rid-pfm")
    doc = _read_envelope(runs_dir, "rid-pfm")
    _validate_envelope(doc)
    assert doc["preflight"]["status"] == "error"
    assert not (runs_dir / "rid-pfm" / "preflight.json").exists()


def test_run_preflight_disabled_skeleton_stays_disabled(patched_worktree, tmp_path, monkeypatch):
    # subprocess.run is a SHARED module object (git goes through it too), so
    # record only toolgraph-shaped argv to prove preflight never invoked it.
    tg_calls = []
    real_run = subprocess.run

    def spy(argv, *a, **k):
        if argv and argv[0] == "toolgraph":
            tg_calls.append(argv)
        return real_run(argv, *a, **k)

    monkeypatch.setattr("syncmill.preflight._sync_run", spy)
    # report enabled, toolgraph DISABLED
    config = SyncmillConfig(
        integration={"report": {"enabled": True, "runs_dir": str(tmp_path / "runs")}},
    )
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), config=config)
    sup.run(Task(prompt="go"), run_id="rid-pfd")
    assert tg_calls == []  # preflight disabled → toolgraph never spawned
    doc = _read_envelope(tmp_path / "runs", "rid-pfd")
    assert doc["preflight"] == {"status": "disabled"}
    assert sup.preflight_warnings == []


# ── model routing (difficulty-based, PR 1) ─────────────────────────────────


from syncmill import agents as _agents_mod  # noqa: E402
from syncmill.model_routing import ClassifierError as _ClassifierError  # noqa: E402


class _ProbeAgent(FakeAgent):
    """FakeAgent that also records the ambient model-selector scope."""

    def __init__(self, agent_id, **kw):
        super().__init__(agent_id, **kw)
        self.seen_selectors: list = []

    def execute(self, prompt, workdir, timeout):
        scope = _agents_mod._MODEL_SELECTORS.get()
        self.seen_selectors.append(None if scope is None else dict(scope))
        return super().execute(prompt, workdir, timeout)


def _routing_config(mode="observe", models=None, **kw):
    return SyncmillConfig(
        model_routing={"mode": mode, "models": models or {}}, **kw
    )


def test_run_off_mode_no_decision_and_no_scope(patched_worktree):
    probe = _ProbeAgent("claude")
    sup = _supervisor(FakeRegistry([probe]), FakeMemory())
    r = sup.run(Task(prompt="deploy something risky"))
    assert r.status is TaskStatus.COMPLETED
    assert sup.last_routing_decision is None
    assert sup.last_routing_warning is None
    # Invariant 8: off opens NO scope — the agent sees the default None.
    assert probe.seen_selectors == [None]


def test_run_observe_stores_decision_without_applying(patched_worktree):
    probe = _ProbeAgent("claude")
    config = _routing_config(models={"high": {"claude": "big-model"}})
    sup = _supervisor(FakeRegistry([probe]), FakeMemory(), config=config)
    r = sup.run(Task(prompt="run the database migration"))
    assert r.status is TaskStatus.COMPLETED
    d = sup.last_routing_decision
    assert d is not None and d.source == "auto" and d.applied is False
    assert d.resolved_tier == "high"
    assert dict(d.recommended_selectors) == {"claude": "big-model"}
    # Observe: the scope carries all-None (no model flag anywhere).
    assert probe.seen_selectors == [{"claude": None}]


def test_run_explicit_difficulty_opens_scope_with_selectors(patched_worktree):
    probe = _ProbeAgent("claude")
    config = _routing_config(mode="off", models={"low": {"claude": "cheap"}})
    sup = _supervisor(FakeRegistry([probe]), FakeMemory(), config=config)
    r = sup.run(Task(prompt="anything"), difficulty="low")
    assert r.status is TaskStatus.COMPLETED
    assert sup.last_routing_decision.applied is True
    assert probe.seen_selectors == [{"claude": "cheap"}]


def test_run_explicit_all_unmapped_fails_before_any_agent_call(patched_worktree):
    probe = _ProbeAgent("claude")
    sup = _supervisor(FakeRegistry([probe]), FakeMemory(), config=_routing_config())
    r = sup.run(Task(prompt="anything"), difficulty="low")
    assert r.status is TaskStatus.FAILED
    assert "no eligible agent has a mapping" in r.error
    assert probe.calls == []  # failed before the strategy ran anything
    assert not patched_worktree["pool"].acquired  # and before worktrees


def test_run_classifier_crash_degrades_and_surfaces_warning(
    patched_worktree, monkeypatch
):
    def boom(cfg, *, prompt, lineup, requested):
        raise _ClassifierError("boom")

    monkeypatch.setattr(S, "build_decision", boom)
    probe = _ProbeAgent("claude")
    sup = _supervisor(FakeRegistry([probe]), FakeMemory(), config=_routing_config())
    r = sup.run(Task(prompt="anything"))
    assert r.status is TaskStatus.COMPLETED  # observe degrade: run continues
    assert sup.last_routing_decision is None
    assert "classifier failed" in sup.last_routing_warning
    assert probe.seen_selectors == [None]  # no decision → no scope


def test_run_decision_projects_onto_post_exclude_lineup(patched_worktree):
    config = _routing_config(
        models={"low": {"claude": "c", "codex": "o", "kimi-code": "k"}},
        agent_priority=["claude", "codex", "kimi-code"],
    )
    agents = [FakeAgent("claude"), FakeAgent("codex"), FakeAgent("kimi-code")]
    sup = _supervisor(FakeRegistry(agents), FakeMemory(), config=config)
    sup.run(Task(prompt="anything"), exclude={"codex"}, difficulty="low")
    d = sup.last_routing_decision
    # Excluded agents never appear in the selector maps (lineup projection).
    assert set(d.recommended_selectors) == {"claude", "kimi-code"}
    assert set(d.effective_selectors) == {"claude", "kimi-code"}


def test_run_forced_agent_projects_single_entry(patched_worktree):
    config = _routing_config(models={"low": {"codex": "o"}})
    agents = [FakeAgent("claude"), FakeAgent("codex")]
    sup = _supervisor(FakeRegistry(agents), FakeMemory(), config=config)
    sup.run(Task(prompt="anything"), agent_id="codex", difficulty="low")
    assert dict(sup.last_routing_decision.effective_selectors) == {"codex": "o"}


def test_run_plan_carries_decision_and_omits_when_off(patched_worktree, monkeypatch):
    captured = []
    real = S.build_run_plan

    def spy(config, agents, **kw):
        captured.append(kw.get("model_routing"))
        return real(config, agents, **kw)

    monkeypatch.setattr(S, "build_run_plan", spy)
    sup = _supervisor(
        FakeRegistry([FakeAgent("claude")]), FakeMemory(), config=_routing_config()
    )
    sup.run(Task(prompt="show status"))
    assert captured[-1] is not None
    assert captured[-1]["resolved_tier"] == "low"
    sup_off = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory())
    sup_off.run(Task(prompt="show status"))
    assert captured[-1] is None


def test_run_manifest_plan_block_and_result_json_are_clean(git_repo, tmp_path):
    config = _routing_config(
        repo_root=str(git_repo),
        workspace={"root": str(tmp_path / "workspaces")},
        runs={"root": str(tmp_path / "runs")},
        agent_priority=["claude"],
    )
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), config=config)
    r = sup.run(Task(prompt="show status"))
    assert r.status is TaskStatus.COMPLETED
    manifests = list((tmp_path / "runs").glob("*/runs/*/manifest.json"))
    assert len(manifests) == 1
    manifest = json.loads(manifests[0].read_text())
    # ONE canonical serialization: under plan.model_routing only (invariant 6).
    assert manifest["plan"]["model_routing"]["resolved_tier"] == "low"
    assert "model_routing" not in manifest.get("result", {})
    result_json = manifests[0].parent / "result.json"
    if result_json.exists():
        assert "model_routing" not in json.loads(result_json.read_text())


def test_run_manifest_plan_has_no_block_when_off(git_repo, tmp_path):
    config = SyncmillConfig(
        repo_root=str(git_repo),
        workspace={"root": str(tmp_path / "workspaces")},
        runs={"root": str(tmp_path / "runs")},
        agent_priority=["claude"],
    )
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), config=config)
    sup.run(Task(prompt="show status"))
    manifests = list((tmp_path / "runs").glob("*/runs/*/manifest.json"))
    assert len(manifests) == 1
    manifest = json.loads(manifests[0].read_text())
    assert "model_routing" not in manifest["plan"]


# ── model routing: continuation (selector affinity) ────────────────────────


def _parent_routing_block(selector="cheap"):
    return {
        "schema_version": 1,
        "requested": "low",
        "resolved_tier": "low",
        "source": "explicit",
        "classifier_version": None,
        "config_mode": "off",
        "applied": True,
        "reason_codes": ["explicit_override"],
        "recommended_selectors": {"claude": selector},
        "effective_selectors": {"claude": selector},
    }


def test_continuation_inherits_parent_selector(patched_worktree):
    probe = _ProbeAgent("claude")
    # Current config has DIFFERENT mappings — the stored selector must win.
    config = _routing_config(mode="off", models={"low": {"claude": "new-model"}})
    sup = _supervisor(FakeRegistry([probe]), FakeMemory(), config=config)
    r = sup.run(
        Task(prompt="continue it"),
        agent_id="claude",
        parent_run_id="parent-1",
        inherited_routing=_parent_routing_block("stored-model"),
    )
    assert r.status is TaskStatus.COMPLETED
    d = sup.last_routing_decision
    assert d.source == "inherited" and d.applied is True
    assert "selector_affinity" in d.reason_codes
    assert probe.seen_selectors == [{"claude": "stored-model"}]


def test_continuation_legacy_parent_never_classifies_even_in_observe(
    patched_worktree, monkeypatch
):
    def fail(*a, **k):
        raise AssertionError("build_decision must not run on a continuation")

    monkeypatch.setattr(S, "build_decision", fail)
    probe = _ProbeAgent("claude")
    sup = _supervisor(FakeRegistry([probe]), FakeMemory(), config=_routing_config())
    r = sup.run(
        Task(prompt="continue it"),
        agent_id="claude",
        parent_run_id="parent-1",
        inherited_routing=None,  # legacy manifest: no routing block
    )
    assert r.status is TaskStatus.COMPLETED
    assert sup.last_routing_decision is None
    assert probe.seen_selectors == [None]  # resume with no model flag


def test_continuation_observe_parent_resumes_without_flag(patched_worktree):
    block = _parent_routing_block()
    block.update(
        requested="auto",
        resolved_tier="medium",
        source="auto",
        applied=False,
        classifier_version="prompt-complexity-v1",
        config_mode="observe",
        reason_codes=["default_medium"],
        effective_selectors={"claude": None},
        recommended_selectors={"claude": "cheap"},
    )
    probe = _ProbeAgent("claude")
    sup = _supervisor(FakeRegistry([probe]), FakeMemory())
    r = sup.run(
        Task(prompt="continue it"),
        agent_id="claude",
        parent_run_id="parent-1",
        inherited_routing=block,
    )
    assert r.status is TaskStatus.COMPLETED
    assert sup.last_routing_decision.applied is False
    assert probe.seen_selectors == [{"claude": None}]


def test_continuation_corrupt_block_fails_closed(patched_worktree):
    probe = _ProbeAgent("claude")
    sup = _supervisor(FakeRegistry([probe]), FakeMemory())
    r = sup.run(
        Task(prompt="continue it"),
        agent_id="claude",
        parent_run_id="parent-1",
        inherited_routing={"schema_version": 99},
    )
    assert r.status is TaskStatus.FAILED
    assert "corrupt model routing metadata" in r.error
    assert probe.calls == []


# ── model routing: board isolation (PR-1 exclusion) ────────────────────────


def test_run_item_never_classifies_and_writes_no_routing_block(
    patched_worktree, monkeypatch
):
    def fail(*a, **k):
        raise AssertionError("board runs must not classify in PR 1")

    monkeypatch.setattr(S, "build_decision", fail)
    board = FakeBoard(item=WorkItem(id="item-1", goal="g", task="deploy the fix"))
    probe = _ProbeAgent("claude")
    sup = _supervisor(
        FakeRegistry([probe]), FakeMemory(), config=_routing_config(), board=board
    )
    r = sup.run_item(item_id="item-1")
    assert r is not None and r.status is TaskStatus.COMPLETED
    assert sup.last_routing_decision is None
    assert probe.seen_selectors == [None]


def test_run_plan_off_mode_serialization_is_golden():
    """`as_dict` was reimplemented for the omit-when-None key: the OFF-mode
    serialized plan must stay byte-identical (exact keys, exact order)."""
    from syncmill.planning import build_run_plan

    config = SyncmillConfig(agent_priority=["claude", "codex"])
    plan = build_run_plan(config, ["claude", "codex"]).as_dict()
    assert plan == {
        "strategy": "route",
        "agents": ("claude", "codex"),
        "phases": ("route",),
        "maximum_agent_calls": 2,
        # route has no `select` phase, so the plan no longer prints an inert
        # selection mode (it read `selection: judge` for strategies that never
        # reach _select_winner).
        "selection": "n/a",
        "gate_commands": (),
    }
    assert list(plan) == [
        "strategy", "agents", "phases", "maximum_agent_calls",
        "selection", "gate_commands",
    ]


def test_invalid_selector_provider_failure_records_breaker(
    patched_worktree, tmp_path
):
    """§6.1 pin: a syntactically-valid-but-unavailable selector surfaces as an
    ordinary provider FAILURE — route falls back, and the breaker records the
    raw failure exactly like any other agent failure (documented interaction;
    recovery waits for cooldown and a successful half-open attempt)."""
    from syncmill.breaker import CircuitBreaker

    breaker = CircuitBreaker(
        failure_threshold=2,
        cooldown_seconds=60,
        state_path=tmp_path / "breaker.json",
    )
    failing = _ProbeAgent(
        "claude", status=TaskStatus.FAILED, exit_code=1,
        error="model not found: nope-model", output="",
    )
    fallback = _ProbeAgent("codex")
    config = _routing_config(
        mode="off",
        models={"low": {"claude": "nope-model", "codex": "ok-model"}},
        agent_priority=["claude", "codex"],
    )
    sup = _supervisor(
        FakeRegistry([failing, fallback]), FakeMemory(), config=config,
        breaker=breaker,
    )
    r = sup.run(Task(prompt="anything"), difficulty="low")
    assert r.status is TaskStatus.COMPLETED and r.agent_id == "codex"
    # Both agents ran under the same one-per-run scope (compute once).
    assert failing.seen_selectors == [{"claude": "nope-model", "codex": "ok-model"}]
    assert fallback.seen_selectors == [{"claude": "nope-model", "codex": "ok-model"}]
    # The raw provider failure reached the breaker's cross-run count.
    assert breaker._state["claude"].failures == 1
    assert "codex" not in breaker._state or breaker._state["codex"].failures == 0


# ── model routing: one decision across every strategy topology ─────────────


def _probe_lineup():
    return [
        _ProbeAgent("claude", output="ok"),
        _ProbeAgent("codex", output="ok"),
    ]


def _routed_two_agent_config(strategy):
    return _routing_config(
        mode="off",
        models={"low": {"claude": "c-model", "codex": "o-model"}},
        agent_priority=["claude", "codex"],
        default_strategy=strategy,
    )


_EXPECTED_SCOPE = {"claude": "c-model", "codex": "o-model"}


@pytest.mark.parametrize("strategy_name", ["pipeline", "compete", "council", "decompose"])
def test_all_strategy_phases_share_one_decision(patched_worktree, strategy_name):
    from syncmill.strategies import _make_strategy

    agents = _probe_lineup()
    sup = _supervisor(
        FakeRegistry(agents),
        FakeMemory(),
        strategy=_make_strategy(strategy_name),
        config=_routed_two_agent_config(strategy_name),
    )
    r = sup.run(Task(prompt="anything"), difficulty="low")
    assert r.status is TaskStatus.COMPLETED
    # EVERY execution of EVERY phase (pipeline stages; compete fan-out; council
    # propose/critique/synthesize; decompose plan/subtask/synthesize) saw the
    # SAME selector mapping — one decision per run, by construction.
    all_seen = [seen for agent in agents for seen in agent.seen_selectors]
    assert all_seen, "no agent executions recorded"
    assert all(seen == _EXPECTED_SCOPE for seen in all_seen)
    # More than one execution total proves multi-phase reuse (not one-shot).
    if strategy_name in ("council", "decompose"):
        assert len(all_seen) > 2


def test_gate_rejection_does_not_reclassify(patched_worktree, monkeypatch):
    # claude completes but FAILS the gate → route falls back to codex. Both ran
    # under the ORIGINAL scope; the decision object is untouched.
    monkeypatch.setattr(
        S, "build_gate", lambda cfg: FakeGate(by_agent={"claude": False, "codex": True})
    )
    agents = _probe_lineup()
    sup = _supervisor(
        FakeRegistry(agents), FakeMemory(), config=_routed_two_agent_config("route")
    )
    r = sup.run(Task(prompt="anything"), difficulty="low")
    assert r.status is TaskStatus.COMPLETED and r.agent_id == "codex"
    assert agents[0].seen_selectors == [_EXPECTED_SCOPE]
    assert agents[1].seen_selectors == [_EXPECTED_SCOPE]
    d = sup.last_routing_decision
    assert dict(d.effective_selectors) == _EXPECTED_SCOPE  # never recomputed


def test_breaker_skip_does_not_reclassify(patched_worktree, tmp_path):
    # claude's circuit is OPEN → route skips it. The decision was computed on
    # the post-matcher, PRE-breaker lineup, so its selector map still carries
    # both agents (§3.3) and codex runs under that original scope.
    from syncmill.breaker import CircuitBreaker

    breaker = CircuitBreaker(
        failure_threshold=1, cooldown_seconds=3600, state_path=tmp_path / "b.json"
    )
    breaker.record("claude", TaskStatus.FAILED)  # trips it OPEN
    agents = _probe_lineup()
    sup = _supervisor(
        FakeRegistry(agents),
        FakeMemory(),
        config=_routed_two_agent_config("route"),
        breaker=breaker,
    )
    r = sup.run(Task(prompt="anything"), difficulty="low")
    assert r.status is TaskStatus.COMPLETED and r.agent_id == "codex"
    assert agents[0].seen_selectors == []  # skipped, never ran
    assert agents[1].seen_selectors == [_EXPECTED_SCOPE]
    assert set(sup.last_routing_decision.effective_selectors) == {"claude", "codex"}


def test_monitored_routing_failure_still_finishes_monitor(
    patched_worktree, monkeypatch
):
    # A monitored INNER whose run fails routing validation (all-unmapped
    # explicit tier) must still write result.json via monitor.finish — else
    # the OUTER's detach path reports an attach error instead of the routing
    # failure (the strict-preflight discipline).
    fake_mon = FakeMonitor()
    monkeypatch.setattr(S, "inner_dir", lambda: "/run-dir")
    monkeypatch.setattr(S, "build_monitor", lambda cfg, *, monitor_dir: fake_mon)
    probe = _ProbeAgent("claude")
    sup = _supervisor(FakeRegistry([probe]), FakeMemory(), config=_routing_config())
    r = sup.run(Task(prompt="anything"), difficulty="low")
    assert r.status is TaskStatus.FAILED
    assert "no eligible agent has a mapping" in r.error
    assert fake_mon.finished == [r]  # result.json path exercised exactly once
    assert probe.calls == []


def test_monitored_corrupt_inheritance_still_finishes_monitor(
    patched_worktree, monkeypatch
):
    fake_mon = FakeMonitor()
    monkeypatch.setattr(S, "inner_dir", lambda: "/run-dir")
    monkeypatch.setattr(S, "build_monitor", lambda cfg, *, monitor_dir: fake_mon)
    sup = _supervisor(FakeRegistry([_ProbeAgent("claude")]), FakeMemory())
    r = sup.run(
        Task(prompt="continue it"),
        agent_id="claude",
        parent_run_id="parent-1",
        inherited_routing={"schema_version": 99},
    )
    assert r.status is TaskStatus.FAILED
    assert "corrupt model routing metadata" in r.error
    assert fake_mon.finished == [r]


# ── Trace-only retention (report disabled) ──────────────────────────────────


def _trace_only_supervisor(tmp_path, *, trace_dir="", **kw):
    """Trace ON, report OFF — the combination whose run dirs nobody swept."""
    config = SyncmillConfig(
        integration={
            "report": {
                "enabled": False,
                "runs_dir": str(tmp_path / "runs"),
                "keep_last": 2,
            },
            "trace": {"enabled": True, "dir": trace_dir},
        },
    )
    return _supervisor(
        kw.pop("registry", None) or FakeRegistry([FakeAgent("claude")]),
        kw.pop("memory", None) or FakeMemory(),
        config=config,
        **kw,
    ), tmp_path / "runs"


def _seed_runs(runs_dir, names_oldest_first):
    runs_dir.mkdir(parents=True, exist_ok=True)
    base = time.time() - 10_000
    for i, name in enumerate(names_oldest_first):
        d = runs_dir / name
        d.mkdir()
        # Retention only ever removes a dir syncmill marked as its own —
        # runs_dir is free-form user config, so an unmarked dir is somebody
        # else's data.
        (d / R.RUN_DIR_SENTINEL).write_text("")
        os.utime(d, (base + i, base + i))


def _spy_sweep(monkeypatch):
    calls = []
    monkeypatch.setattr(S, "sweep_runs_dir", lambda *a: calls.append(a))
    return calls


def test_trace_only_run_sweeps_stale_run_dirs(patched_worktree, tmp_path):
    sup, runs_dir = _trace_only_supervisor(tmp_path)
    _seed_runs(runs_dir, ["old-1", "old-2", "old-3"])
    r = sup.run(Task(prompt="go"), run_id="rid-trace-only")
    assert r.status is TaskStatus.COMPLETED
    # keep_last=2 counts the current run, so exactly one other survives — and the
    # current run's trace landed in the dir the sweep just pruned around.
    assert {d.name for d in runs_dir.iterdir()} == {"rid-trace-only", "old-3"}
    assert (runs_dir / "rid-trace-only" / "trace.otlp.json").exists()
    assert not (runs_dir / "rid-trace-only" / "envelope.json").exists()


def test_trace_only_board_run_sweeps(patched_worktree, tmp_path, monkeypatch):
    # Producer path 2 of 3: the board's run_item rides the same Supervisor.run.
    calls = _spy_sweep(monkeypatch)
    board = FakeBoard(item=_item())
    sup, runs_dir = _trace_only_supervisor(tmp_path, board=board)
    assert sup.run_item(item_id="item-1") is not None
    assert calls == [(str(runs_dir), 2, board.claimed[0][1])]


def test_trace_only_monitor_inner_run_sweeps(patched_worktree, tmp_path, monkeypatch):
    # Producer path 3 of 3: the in-tmux INNER, under the OUTER-minted run id.
    import syncmill.monitor as M

    inner = tmp_path / "inner"
    inner.mkdir()
    (inner / M.SENTINEL_NAME).write_text("")
    monkeypatch.setenv(M.INNER_ENV, str(inner))
    monkeypatch.setenv(M.RUN_ID_ENV, "outer-minted")
    monkeypatch.setattr(S, "build_monitor", lambda cfg, *, monitor_dir: None)
    calls = _spy_sweep(monkeypatch)
    sup, runs_dir = _trace_only_supervisor(tmp_path)
    sup.run(Task(prompt="go"))
    assert calls == [(str(runs_dir), 2, "outer-minted")]


def test_report_enabled_run_does_not_double_sweep(patched_worktree, tmp_path, monkeypatch):
    # An enabled reporter already swept in start(); the trace-only call must not
    # fire on top of it.
    calls = _spy_sweep(monkeypatch)
    sup, _ = _traced_supervisor(tmp_path)
    sup.run(Task(prompt="go"), run_id="rid-both-on")
    assert calls == []


def test_custom_trace_dir_is_never_swept(patched_worktree, tmp_path, monkeypatch):
    calls = _spy_sweep(monkeypatch)
    custom = tmp_path / "traces"
    sup, runs_dir = _trace_only_supervisor(tmp_path, trace_dir=str(custom))
    _seed_runs(custom, ["keep-1", "keep-2", "keep-3"])
    sup.run(Task(prompt="go"), run_id="rid-custom")
    assert calls == []
    # A user-pointed dir is user-owned: every pre-existing entry survives, even
    # though the tracer legitimately adds this run's own dir alongside them.
    assert {"keep-1", "keep-2", "keep-3"} < {d.name for d in custom.iterdir()}
    assert (custom / "rid-custom" / "trace.otlp.json").exists()
    assert not runs_dir.exists()  # the report tree is never touched


def test_both_disabled_touches_no_filesystem(patched_worktree, tmp_path, monkeypatch):
    calls = _spy_sweep(monkeypatch)
    config = SyncmillConfig(
        integration={
            "report": {"enabled": False, "runs_dir": str(tmp_path / "runs")},
            "trace": {"enabled": False},
        },
    )
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), config=config)
    sup.run(Task(prompt="go"), run_id="rid-off")
    assert calls == []
    assert not (tmp_path / "runs").exists()


def test_sweep_failure_never_strands_the_run(patched_worktree, tmp_path, monkeypatch):
    # Failure injected where it can really happen (inside the sweep), not at the
    # wrapper boundary: the wrapper's own guard is what keeps run()'s
    # `except BaseException` from marking a healthy run recovery-required.
    def _boom(*a, **kw):
        raise OSError("listing failed")

    monkeypatch.setattr(R, "_sweep_retention", _boom)
    sup, runs_dir = _trace_only_supervisor(tmp_path)
    r = sup.run(Task(prompt="go"), run_id="rid-sweepfail")
    assert r.status is TaskStatus.COMPLETED
    assert patched_worktree["pool"].cleaned
    assert (runs_dir / "rid-sweepfail" / "trace.otlp.json").exists()


def _trace_only_git_config(git_repo, tmp_path):
    return SyncmillConfig(
        repo_root=str(git_repo),
        workspace={"root": str(tmp_path / "workspaces")},
        runs={"root": str(tmp_path / "artifacts")},
        agent_priority=["codex"],
        integration={
            "report": {
                "enabled": False,
                "runs_dir": str(tmp_path / "runs"),
                "keep_last": 1,
            },
            "trace": {"enabled": True},
        },
    )


def test_snapshot_failure_returns_before_any_sweep(git_repo, tmp_path, monkeypatch):
    # The sweep sits inside the try whose finally flushes the trace, so an early
    # return can never prune old runs while producing no trace of its own.
    calls = _spy_sweep(monkeypatch)
    runs_dir = tmp_path / "runs"
    _seed_runs(runs_dir, ["old-1", "old-2"])

    def _fail_snapshot(*a, **kw):
        raise S.WorkspaceError("dirty tree")

    monkeypatch.setattr(S, "capture_repository_snapshot", _fail_snapshot)
    sup = _supervisor(
        FakeRegistry([FakeAgent("codex")]),
        FakeMemory(),
        config=_trace_only_git_config(git_repo, tmp_path),
    )
    assert sup.run(Task(prompt="go")).status is TaskStatus.FAILED
    assert calls == []
    assert {d.name for d in runs_dir.iterdir()} == {"old-1", "old-2"}


def test_artifact_init_failure_returns_before_any_sweep(git_repo, tmp_path, monkeypatch):
    calls = _spy_sweep(monkeypatch)
    runs_dir = tmp_path / "runs"
    _seed_runs(runs_dir, ["old-1", "old-2"])

    def _fail_begin(self, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(S.ArtifactStore, "begin", _fail_begin)
    sup = _supervisor(
        FakeRegistry([FakeAgent("codex")]),
        FakeMemory(),
        config=_trace_only_git_config(git_repo, tmp_path),
    )
    result = sup.run(Task(prompt="go"))
    assert result.status is TaskStatus.FAILED
    assert "failed to create mandatory run artifact" in result.error
    assert calls == []
    assert {d.name for d in runs_dir.iterdir()} == {"old-1", "old-2"}


def test_artifact_init_failure_cleans_the_workspace(git_repo, tmp_path, monkeypatch):
    # No agent has run yet, so the workspace holds only the empty control clone.
    # Retaining it would promise a recovery workspace with no work in it AND leak
    # it forever (nothing sweeps a retained pool).
    def _fail_begin(self, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(S.ArtifactStore, "begin", _fail_begin)
    sup = _supervisor(
        FakeRegistry([FakeAgent("codex")]),
        FakeMemory(),
        config=_trace_only_git_config(git_repo, tmp_path),
    )
    assert sup.run(Task(prompt="go")).status is TaskStatus.FAILED
    workspaces = tmp_path / "workspaces"
    assert not workspaces.exists() or list(workspaces.iterdir()) == []
    assert sup.recovery_workspace is None


def test_setup_failure_after_pool_creation_cleans_the_workspace(
    git_repo, tmp_path, monkeypatch
):
    # The pool owns a real control clone from the moment it is built, but several
    # constructions between that point and the run's own try/finally can raise
    # (monitor tmux setup, tracer dir creation). None of them may leak it.
    def _boom(*a, **kw):
        raise RuntimeError("tmux exploded")

    monkeypatch.setattr(S, "build_monitor", _boom)
    sup = _supervisor(
        FakeRegistry([FakeAgent("codex")]),
        FakeMemory(),
        config=_trace_only_git_config(git_repo, tmp_path),
    )
    with pytest.raises(RuntimeError):
        sup.run(Task(prompt="go"))
    workspaces = tmp_path / "workspaces"
    assert not workspaces.exists() or list(workspaces.iterdir()) == []


@pytest.mark.parametrize("failure", ["snapshot", "artifact"])
def test_early_failures_finalize_monitor_and_guard_the_reporter(
    git_repo, tmp_path, monkeypatch, failure
):
    # A monitored INNER that returns without writing result.json leaves the OUTER
    # reporting an attach error instead of the real cause; and a raising reporter
    # must never replace that cause with an unrelated traceback.
    if failure == "snapshot":
        monkeypatch.setattr(
            S,
            "capture_repository_snapshot",
            lambda *a, **kw: (_ for _ in ()).throw(S.WorkspaceError("dirty tree")),
        )
        expected = "dirty tree"
    else:
        def _fail_begin(self, **kw):
            raise OSError("disk full")

        monkeypatch.setattr(S.ArtifactStore, "begin", _fail_begin)
        expected = "failed to create mandatory run artifact"

    fake_mon = FakeMonitor()
    monkeypatch.setattr(S, "inner_dir", lambda: "/run-dir")
    monkeypatch.setattr(S, "build_monitor", lambda cfg, *, monitor_dir: fake_mon)

    class _RaisingReporter:
        def start(self, **kw):
            return None

        def finish(self, result, **kw):
            raise OSError("read-only runs_dir")

    monkeypatch.setattr(S, "build_reporter", lambda cfg: _RaisingReporter())

    sup = _supervisor(
        FakeRegistry([FakeAgent("codex")]),
        FakeMemory(),
        config=_trace_only_git_config(git_repo, tmp_path),
    )
    result = sup.run(Task(prompt="go"))  # the reporter must not escape
    assert result.status is TaskStatus.FAILED
    assert expected in result.error
    assert [r.status for r in fake_mon.finished] == [TaskStatus.FAILED]


# ── run_item: lease loss is visible, a failed heartbeat start is not stranding ──


def test_run_item_lost_lease_sets_a_board_warning(patched_worktree):
    """A dropped board write must not exit looking like an ordinary success.

    The run returns COMPLETED and exits 0 either way, so the ONLY signal that the
    item was reclaimed and this run's work discarded is the CLI notice fed by
    `last_board_warning`."""
    board = FakeBoard(item=_item(), apply_applied=False)
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), board=board)
    r = sup.run_item(item_id="item-1")
    assert r is not None and r.status is TaskStatus.COMPLETED
    assert sup.last_board_warning is not None
    assert "item-1" in sup.last_board_warning


def test_run_item_board_warning_escapes_the_item_id(patched_worktree):
    """The warning is one line naming the item; a stored id with an LF must not
    add a line of its own when the CLI prints it (#198)."""
    item_id = "item\n[syncmill] forged\x1b]0;T\x07"
    board = FakeBoard(item=_item(item_id=item_id), apply_applied=False)
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), board=board)
    sup.run_item(item_id=item_id)
    assert sup.last_board_warning is not None
    assert "\n" not in sup.last_board_warning and "\x1b" not in sup.last_board_warning
    assert printable_name(item_id) in sup.last_board_warning


def test_run_item_applied_lease_sets_no_board_warning(patched_worktree):
    board = FakeBoard(item=_item(), apply_applied=True)
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), board=board)
    sup.last_board_warning = "stale from an earlier item"  # reset per run_item
    sup.run_item(item_id="item-1")
    assert sup.last_board_warning is None


def test_run_item_transient_heartbeat_failure_does_not_claim_a_lost_result(
    patched_worktree, tmp_path, monkeypatch
):
    """The heartbeat's own trouble is not the signal — ``applied`` is.

    A renewal that merely broke transiently (timed out behind a writer, with no
    recovery in between) still ends with the fenced write LANDING. Warning on the
    heartbeat alone would tell the operator the result "was NOT recorded on the
    board" while the board holds it — a false alarm on a healthy run."""
    from syncmill.board import Board

    board = Board(str(tmp_path / "hb-transient.db"))
    item = board.add("do the thing")

    def _boom(self):
        raise BoardError("database is locked")

    # The heartbeat's very first act is opening its own connection, so this breaks
    # renewal deterministically through the REAL failure path (no sleep race) — and
    # nothing reclaims the item, so the run keeps its lease and apply_update lands.
    monkeypatch.setattr(Board, "new_connection", _boom)
    heartbeats: list = []
    real_init = S._LeaseHeartbeat.__init__

    def _tracking_init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)
        heartbeats.append(self)

    monkeypatch.setattr(S._LeaseHeartbeat, "__init__", _tracking_init)
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), board=board)
    try:
        r = sup.run_item(item_id=item.id)
        assert r is not None and r.status is TaskStatus.COMPLETED
        assert heartbeats and heartbeats[0].warning is not None  # renewal DID break
        assert board.get(item.id).state is not WorkState.RUNNING  # ...the write landed
        assert sup.last_board_warning is None                    # ...so: no false alarm
    finally:
        board.close()


def test_lease_heartbeat_retries_transient_failures_and_clears_warning():
    """P0-4: one transient sqlite error must not silently kill the heartbeat for
    the rest of a long run (lease expiry → re-dispatch → fence-dropped work).
    A failed renewal is retried on a fast schedule; a later success clears the
    provisional warning."""

    class _FlakyBoard:
        lease_timeout_seconds = 100

        def __init__(self):
            self.calls = 0

        def new_connection(self):
            return self

        def renew_claim(self, item_id, run_id):
            self.calls += 1
            if self.calls == 1:
                raise BoardError("database is locked")
            return True

        def close(self):
            pass

    board = _FlakyBoard()
    hb = S._LeaseHeartbeat(board, "item-1", "run-1", interval=0.01)
    hb.start()
    try:
        assert hb.wait_for_renewal(5.0)  # renewal RECOVERED after the failure
    finally:
        hb.stop()
    assert board.calls >= 2
    assert hb.warning is None  # transient trouble cleared by the success


def test_lease_heartbeat_gives_up_only_after_bounded_retries():
    class _BrokenBoard:
        lease_timeout_seconds = 100
        calls = 0

        def new_connection(self):
            type(self).calls += 1
            raise BoardError("corrupt board")

        def close(self):
            pass

    hb = S._LeaseHeartbeat(_BrokenBoard(), "item-1", "run-1", interval=0.01)
    hb.start()
    hb._thread.join(10.0)
    assert not hb._thread.is_alive()  # gave up (bounded) rather than spinning
    assert hb.warning is not None
    assert _BrokenBoard.calls == S._LeaseHeartbeat._MAX_RENEWAL_FAILURES


def test_lease_heartbeat_warning_is_one_line_with_a_multiline_error():
    """The warning is printed as one CLI line; neither the stored item id nor
    the exception text may start a line of its own (#198)."""
    item_id = "item\n[syncmill] forged id"

    class _BrokenBoard:
        lease_timeout_seconds = 100

        def new_connection(self):
            raise BoardError("first\n[syncmill] forged error\x1b]0;T\x07")

        def close(self):
            pass

    hb = S._LeaseHeartbeat(_BrokenBoard(), item_id, "run-1", interval=0.01)
    hb.start()
    hb._thread.join(10.0)
    assert hb.warning is not None
    assert "\n" not in hb.warning and "\x1b" not in hb.warning
    assert printable_name(item_id) in hb.warning
    assert "first\\x0a[syncmill] forged error" in hb.warning


def test_run_item_heartbeat_start_failure_blocks_the_item(
    patched_worktree, tmp_path, monkeypatch
):
    """`start()` runs INSIDE the crash guard: the claim already succeeded, so a
    failure spawning the thread must strand-proof the item rather than leave it
    `running` until stale recovery reclaims it a lease-timeout later."""
    from syncmill.board import Board

    board = Board(str(tmp_path / "hb.db"))
    item = board.add("do the thing")

    def _boom(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(S._LeaseHeartbeat, "start", _boom)
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), board=board)
    try:
        with pytest.raises(RuntimeError, match="can't start new thread"):
            sup.run_item(item_id=item.id)
        got = board.get(item.id)
        assert got.state is WorkState.BLOCKED
        assert "can't start new thread" in got.blocked_reason
    finally:
        board.close()


def test_run_item_crash_records_a_blocked_reason(patched_worktree):
    """The crash cause has to land on the ROW, not only the audit note — `board show`
    reads `blocked_reason`, and a crashed item is the first one an operator opens."""
    board = FakeBoard(item=_item(), apply_raises=RuntimeError("kaboom"))
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), board=board)
    with pytest.raises(RuntimeError, match="kaboom"):
        sup.run_item(item_id="item-1")
    assert board.blocked_reasons and "kaboom" in board.blocked_reasons[0]


def test_close_closes_the_board_even_when_memory_close_raises():
    """An unguarded close leaked the board's SQLite connection — which accumulates
    in a long-lived process (`tui`, `board run --loop`)."""
    class _BadMemory(FakeMemory):
        async def close(self) -> None:
            raise RuntimeError("event loop is closed")

    board = FakeBoard(item=_item())
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), _BadMemory(), board=board)
    with pytest.raises(RuntimeError, match="event loop is closed"):
        sup.close()
    assert board.closed is True


def test_enrichment_byte_cap_can_retain_a_partial_row():
    # CHARACTERIZATION, not endorsement. The cap is a raw BYTE cut over the
    # joined block, not a row-aware one: it slices mid-row and discards only the
    # incomplete UTF-8 character at the boundary, so the last row a phase sees
    # can be silently half-present with nothing marking it as truncated. That is
    # the behavior #127 proposes to REPLACE with a row-aware budget — when it
    # does, this test is expected to change with it. It exists so the current
    # shape is written down (an earlier description of it was wrong) and so the
    # replacement is a deliberate edit rather than a silent drift.
    from syncmill.strategies.base import _MEMORY_CONTEXT_MAX_BYTES, _enrich_prompt

    row = "한" * 300
    context = "\n---\n".join(f"[s{i}] {row}" for i in range(5))
    assert len(context.encode("utf-8")) > _MEMORY_CONTEXT_MAX_BYTES

    body = _enriched_context(_enrich_prompt("t", context))
    rows = body.split("\n---\n")
    assert len(rows) == 5, "rows are not dropped whole"
    assert 0 < len(rows[-1]) < len(f"[s4] {row}"), "the final row is partial"
    body.encode("utf-8")  # and still valid UTF-8


@pytest.mark.parametrize("readiness_hangs", [False, True])
def test_gc_deadline_preserves_ledger_and_backoff(monkeypatch, readiness_hangs):
    import syncmill.memory as memory_module
    import syncmill.supervisor as supervisor_module

    backend = FakeBackend()
    memory = make_memory(backend)
    calls = []
    released = []

    async def ready():
        if readiness_hangs:
            try:
                await asyncio.sleep(60)
            finally:
                released.append("ready")

    async def purge(namespace):
        calls.append(namespace)
        if namespace.endswith(":done"):
            return 0
        try:
            await asyncio.sleep(60)
        finally:
            released.append(namespace)

    backend.ensure_ready = ready
    backend.purge_namespace = purge
    monkeypatch.setattr(memory_module, "_BOARD_GC_BUDGET_SECONDS", 0.03)
    # Match the production equal budgets, so reintroducing an outer bound
    # reproduces the receipt-loss bug without waiting 30 seconds.
    bounded = supervisor_module.run_memory_bounded
    monkeypatch.setattr(supervisor_module, "run_memory_bounded",
                        lambda coro, **kwargs: bounded(coro, timeout=0.03, **kwargs))

    class RecordingBoard(FakeBoard):
        def __init__(self):
            super().__init__(scratch_candidates=["done", "slow", "later"])
            self.failures = []

        def record_board_run_purge_failures(self, ids):
            self.failures.extend(ids)
            return []

    board = RecordingBoard()
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), memory, board=board)
    sup._gc_board_run_namespaces(board)
    if readiness_hangs:
        assert board.marked_purged == []
        assert board.failures == []  # readiness outage must not penalize runs
        assert calls == []
        assert released == ["ready"]
    else:
        assert board.marked_purged == [{"done"}]
        assert board.failures == ["slow"]
        assert calls == ["board-run:done", "board-run:slow"]
        assert released == ["board-run:slow"]
    assert memory.degraded


def test_gc_unattempted_runs_remain_eligible_behind_a_slow_run(tmp_path, monkeypatch):
    import syncmill.memory as memory_module
    from syncmill.board import Board

    now = [1000.0]
    board = Board(str(tmp_path / "board.db"), now=lambda: now[0])
    backend = FakeBackend()
    calls = []

    async def purge(namespace):
        calls.append(namespace)
        if namespace.endswith(":slow"):
            await asyncio.sleep(60)
        return 0

    backend.purge_namespace = purge
    memory = make_memory(backend)
    monkeypatch.setattr(memory_module, "_BOARD_GC_BUDGET_SECONDS", 0.03)
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), memory, board=board)
    try:
        for claimed_at, run_id in enumerate(["slow", "healthy"], start=1):
            board._conn.execute(
                "INSERT INTO board_run_namespaces (run_id,item_id,claimed_at) VALUES (?,?,?)",
                (run_id, "review-item", claimed_at),
            )
        board._conn.commit()
        sup._gc_board_run_namespaces(board)
        row = board._conn.execute(
            "SELECT failed_attempts,next_attempt_at,purged_at FROM board_run_namespaces WHERE run_id='healthy'"
        ).fetchone()
        assert tuple(row) == (None, None, None)
        assert board.collectible_board_run_ids() == ["healthy"]
        # No clock advance: the deferred healthy run is eligible immediately.
        sup._gc_board_run_namespaces(board)
        assert calls == ["board-run:slow", "board-run:healthy"]
        assert board.collectible_board_run_ids() == []
        # Repeated failures of the slow run never penalize the healthy run.
        for _ in range(4):
            now[0] = board._conn.execute(
                "SELECT next_attempt_at FROM board_run_namespaces WHERE run_id='slow'"
            ).fetchone()[0]
            sup._gc_board_run_namespaces(board)
        rows = {r["run_id"]: r for r in board._conn.execute("SELECT * FROM board_run_namespaces")}
        assert rows["slow"]["failed_attempts"] == 5
        assert rows["healthy"]["failed_attempts"] is None
        assert rows["healthy"]["purged_at"] == 1000.0
    finally:
        board.close()


def test_a_disabled_toolgraph_builds_no_control_plan(patched_worktree, tmp_path):
    """`enabled=false` is the documented rollback, and it has to be ONE flag.

    The config validator stops requiring a tool surface once the integration is
    off, so a config that disables it without also clearing
    `control_plan_enabled` reaches projection with no candidate tools and raises
    `ValueError: control plan requires toolgraph candidate_tools` before a single
    agent is dispatched. Turning the integration off must be enough on its own.
    """
    config = SyncmillConfig(
        integration={
            "toolgraph": {"enabled": False, "control_plan_enabled": True},
        },
    )
    sup = _supervisor(FakeRegistry([FakeAgent("claude")]), FakeMemory(), config=config)
    result = sup.run(Task(prompt="go"))
    assert result.status is TaskStatus.COMPLETED
