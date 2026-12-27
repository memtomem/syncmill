"""Strategy Protocol + the helpers shared across every strategy.

This is the foundation layer of the ``strategies`` package: the ``Strategy``
Protocol every strategy structurally satisfies, plus the cross-cutting helpers
(prompt enrichment, gate/breaker plumbing, failure builders, winner selection,
per-worktree diff collection) that more than one strategy reuses. The concrete
strategy modules
(``route``/``pipeline``/``compete``/``council``/``decompose``) import from here;
nothing here imports them, so the package stays acyclic. The Supervisor
sits *above* the strategy modules (it imports the registry), so diff collection
lives here — below the strategies — rather than in ``supervisor.py``, which
would create an import cycle.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import os
import re
import select
import subprocess
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

import time

from syncmill.agents import (
    AgentRunner,
    _close_process_streams,
    _kill_process_group,
    provider_session_scope,
    scrub_prompt_text,
)
from syncmill.breaker import CircuitBreaker
from syncmill.config import SyncmillConfig
from syncmill.gates import QualityGate
from syncmill.memory import SyncmillMemory
from syncmill.models import (
    FailureKind,
    GateReport,
    Task,
    TaskResult,
    TaskStatus,
    ToolOutcome,
    denial_summary,
)
from syncmill.monitor import Monitor
from syncmill.start import format_duration
from syncmill.tracer import SpanRecord, Tracer
from syncmill.worktree import (
    PatchCaptureError,
    Worktree,
    WorktreePool,
    _run_git,
    capture_changes,
    git_diff_argv,
    pinned_git_env,
)

logger = logging.getLogger(__name__)


# ── Strategy Protocol ────────────────────────────────────────────────────


@runtime_checkable
class Strategy(Protocol):
    """Orchestration strategy — determines how agents are selected and run.

    A strategy is handed a ``WorktreePool`` rather than a single ``workdir``: it
    owns its worktree *topology* (one isolated worktree per agent for concurrent
    isolation, or a single shared one for a sequential pipeline), acquiring from
    the pool as it runs. The Supervisor owns the pool's *lifetime* and tears
    every acquired worktree down afterward. The strategy also sets
    ``files_changed`` on the result it returns (only it knows which worktree
    produced that result) via ``_collect_files_changed``.

    The optional ``gate`` (#10) is a post-finish quality check the strategy runs
    against an agent's worktree before accepting its result; ``None`` means no
    gate is configured and the strategy accepts a completed result as today.

    The optional ``breaker`` (#8) is a reactive circuit breaker the strategy
    consults to skip agents whose circuit is OPEN (too many recent failures) and
    to record each agent's raw execution outcome; ``None`` means no breaker is
    configured and every agent runs as today.

    The optional ``monitor`` (#16) is a live tmux monitor the CONCURRENT strategies
    drive — announcing each phase, opening the output-streaming seam around each
    fan-out, and reporting per-agent status; the sequential strategies accept it
    and ignore it (there is nothing concurrent to watch). ``None`` means no monitor,
    so behavior is unchanged.

    The optional ``tracer`` (S3′, completed by S6) is a retrospective span
    recorder: a strategy appends completed span records right after each
    attempt/fan-out returns (the same shared-loop boundary as
    ``_breaker_record``), via the ``_trace_*`` helpers and span builders below
    — never from inside a fan-out, and never through the agents (agents stay
    pure). Unlike ``monitor``, the SEQUENTIAL strategies use it too
    (retrospective recording is sync-safe): all five strategies record at
    their own attempt/phase boundaries. ``None`` means no tracing, so behavior
    is unchanged.
    """

    def execute(
        self,
        task: Task,
        agents: list[AgentRunner],
        memory: SyncmillMemory,
        pool: WorktreePool,
        config: SyncmillConfig,
        gate: QualityGate | None = None,
        breaker: CircuitBreaker | None = None,
        monitor: Monitor | None = None,
        tracer: Tracer | None = None,
    ) -> TaskResult: ...


#: Byte cap on the shared-memory context a strategy may prepend, mirroring
#: ``rooms._ROOM_MEMORY_CONTEXT_MAX_BYTES``. Enrichment is best-effort: an
#: unbounded recall (a run that stored a tens-of-MB transcript) would otherwise
#: push the composed prompt past the platform's argv limit and turn every
#: agent launch into an E2BIG ``OSError``.
_MEMORY_CONTEXT_MAX_BYTES = 4_000


#: Byte budget for the intra-run handoff block (#125). Every item keeps its
#: label; only bodies are shortened, so this bounds depth, never coverage.
_HANDOFF_MAX_BYTES = 32 * 1024
#: Ceiling on a composed prompt carrying a handoff: POSIX MAX_ARG_STRLEN is
#: 128 KiB per argv element, and ``rooms._prompt_max_bytes`` leaves the same
#: headroom. A long task prompt shrinks the handoff budget instead of turning
#: every launch into E2BIG.
_PROMPT_MAX_BYTES = 96 * 1024
#: One label line is bounded so a pathological subtask string cannot crowd
#: every body out of the budget.
_HANDOFF_LABEL_MAX_BYTES = 240
_HANDOFF_SEPARATOR = "\n\n---\n\n"
_HANDOFF_ITEM_SEPARATOR = "\n\n"


@dataclass(frozen=True)
class HandoffItem:
    """One earlier-phase result carried forward verbatim (#125).

    ``text`` is empty for a result that did not complete; ``note`` then says
    why, so the next phase can see the gap instead of guessing at it.
    """

    label: str
    text: str = ""
    note: str = ""


def _handoff_item(label: str, result: TaskResult) -> HandoffItem:
    """A :class:`HandoffItem` from a phase result: the full output (plus the
    changed files, when captured) for a COMPLETED result, else a status note."""
    if result.status != TaskStatus.COMPLETED:
        reason = result.error or f"exit_code={result.exit_code}"
        return HandoffItem(label, note=f"did not complete: {reason}")
    text = result.output.strip()
    if result.files_changed:
        text += f"\n\nFiles changed: {', '.join(result.files_changed)}"
    return HandoffItem(label, text=text)


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8", errors="replace"))


def _clean(text: str) -> str:
    """Valid UTF-8 (lone surrogates replaced) with argv/terminal-unsafe
    characters removed — the same scrub recalled context gets."""
    return scrub_prompt_text(
        text.encode("utf-8", errors="replace").decode("utf-8")
    )


def _cut(text: str, max_bytes: int) -> str:
    """Longest UTF-8 prefix of ``text`` within ``max_bytes`` (never splits a
    codepoint)."""
    return text.encode("utf-8")[: max(0, max_bytes)].decode("utf-8", errors="ignore")


def _shorten(text: str, max_bytes: int) -> str:
    """``text`` within ``max_bytes``: unchanged when it fits, else its head and
    tail around an omission marker. The tail is kept because agents put their
    summary last (Codex's joined messages end with it)."""
    size = _utf8_len(text)
    if size <= max_bytes:
        return text
    marker = f"\n[... {size} bytes; middle omitted ...]\n"
    room = max_bytes - _utf8_len(marker)
    if room <= 0:
        return _cut(f"[... {size} bytes omitted ...]", max_bytes)
    head = _cut(text, room - room // 3)
    tail_bytes = room - _utf8_len(head)
    raw = text.encode("utf-8")
    tail = raw[len(raw) - tail_bytes:].decode("utf-8", errors="ignore") if tail_bytes else ""
    return f"{head}{marker}{tail}"


def _merge_handoff(items: Sequence[HandoffItem], max_bytes: int) -> str:
    """Render earlier-phase results as ONE block, every item included.

    The intra-run handoff used to be a relevance-ranked search over ``shared``
    with a five-row window and a 300-character cut, so the next phase could miss
    a piece and not know it (#125). The strategy already holds the exact set at
    the fan-out boundary; this renders it, in the order given.

    Bounding is explicit: label lines are always kept (capped at
    :data:`_HANDOFF_LABEL_MAX_BYTES`), and the body budget is water-filled —
    each body gets an equal share, and what a short body leaves unused is
    redistributed to the longer ones, which are shortened head+tail. Only if the
    labels alone overflow (a pathological item count) is the block hard-cut,
    keeping the total within ``max_bytes`` for the argv limit.
    """
    if not items or max_bytes <= 0:
        return ""
    total = len(items)
    header = (
        f"Results from earlier phases of this run ({total} item"
        f"{'' if total == 1 else 's'}, all included; long ones are shortened):"
    )
    labels = [
        _cut(f"[{i}/{total}] {_clean(item.label)}", _HANDOFF_LABEL_MAX_BYTES)
        for i, item in enumerate(items, start=1)
    ]
    bodies = [
        _clean(item.text).strip() or f"({_clean(item.note) or 'no output'})"
        for item in items
    ]
    # Each item renders as `label\nbody`, items joined by the item separator.
    fixed = (
        _utf8_len(header)
        + _utf8_len(_HANDOFF_ITEM_SEPARATOR) * total
        + sum(_utf8_len(label) + 1 for label in labels)
    )
    remaining = max_bytes - fixed
    shares = [0] * total
    if remaining > 0:
        for count, idx in enumerate(
            sorted(range(total), key=lambda k: _utf8_len(bodies[k]))
        ):
            share = min(_utf8_len(bodies[idx]), remaining // (total - count))
            shares[idx] = share
            remaining -= share
    rendered = [
        f"{label}\n{_shorten(body, share)}".rstrip("\n")
        for label, body, share in zip(labels, bodies, shares)
    ]
    block = header + _HANDOFF_ITEM_SEPARATOR + _HANDOFF_ITEM_SEPARATOR.join(rendered)
    return _cut(block, max_bytes)


def _enrich_prompt(
    prompt: str, context: str, handoff: Sequence[HandoffItem] = ()
) -> str:
    """Prepend shared-memory context to a task prompt, if any.

    Shared by every strategy so the enrichment format stays identical across
    them (RouteStrategy, PipelineStrategy, …).

    The context is recalled agent output — untrusted text that goes straight
    into an argv element — so it is bounded and scrubbed here, at the single
    seam every strategy composes through. search_context coordinates with this
    via its default _CONTEXT_MAX_BYTES (3,800 bytes). The 4,000-byte context-only
    cap remains a backstop for other callers or larger custom budgets; neither
    limit includes the wrapper or the original task prompt.
    A NUL in it would make the launch raise ``ValueError`` and freeze the run as
    ``recovery_required`` without running an agent; ``rooms.py`` already scrubs
    its own equivalent prefix. The TASK prompt is never touched: it is the
    caller's own text and must reach the agent verbatim. Note that this is a
    deliberate choice, not a safety claim — only `--prompt-file` is validated
    at the CLI boundary, so a positional prompt carrying a NUL reaches the
    agent layer, where the launch pre-check turns it into a FAILED result
    rather than an escaped exception.

    ``handoff`` is the intra-run phase handoff (#125): the previous phase's
    results, held by the strategy, rendered by :func:`_merge_handoff` between
    the recalled context and the task. Unlike the recalled context it is total
    — every item appears — and it gets its own budget, sized so the composed
    prompt stays under :data:`_PROMPT_MAX_BYTES`. Empty, the output is
    byte-identical to a call without it.
    """
    if context:
        # Normalize ALWAYS, not only when truncating. `surrogateescape` only
        # round-trips the \udc80-\udcff range, so an arbitrary lone surrogate
        # (\ud800) raised UnicodeEncodeError right here — inside a best-effort
        # enrichment path that is supposed to degrade, never throw. `replace`
        # on the ENCODE side cannot raise for any input.
        raw = context.encode("utf-8", errors="replace")[:_MEMORY_CONTEXT_MAX_BYTES]
        # `ignore` on the way back drops a codepoint the byte cut split, so the
        # result is valid UTF-8 AND genuinely within the budget (a replacement
        # character would push a boundary cut back over it).
        context = scrub_prompt_text(raw.decode("utf-8", errors="ignore")).strip()
    head = f"Context from previous work:\n{context}\n\n---\n\n" if context else ""
    if handoff:
        task_part = f"Task: {prompt}"
        used = _utf8_len(head) + _utf8_len(task_part) + _utf8_len(_HANDOFF_SEPARATOR)
        budget = min(_HANDOFF_MAX_BYTES, _PROMPT_MAX_BYTES - used)
        block = _merge_handoff(handoff, max(0, budget))
        if block:
            return f"{head}{block}{_HANDOFF_SEPARATOR}{task_part}"
    if context:
        return f"{head}Task: {prompt}"
    return prompt


def _note_stopped(
    result: TaskResult, worktree: Worktree, pool: WorktreePool, index: int
) -> None:
    """Mark the worktree of an attempt that a timeout or turn limit cut short.

    ``index`` is the attempt's 1-based position in the run. Read from the attempt's
    own ``failure_kind``: an aggregate failure drops it when the attempts differ.
    """
    if worktree.is_git and result.failure_kind in (
        FailureKind.TIMEOUT, FailureKind.TURN_LIMIT
    ):
        pool.note_stopped(index, result.agent_id, worktree)


def _collect_files_changed(
    result: TaskResult, worktree: Worktree, *, keep_lfs: bool = True
) -> None:
    """Capture the completed winner before its mandatory artifact is persisted.

    A gated result was captured by ``_gate_accepts`` before its gate ran, and
    capturing again here would add whatever the gate wrote. If that capture
    failed, this is where it stops the run: only the winner's capture is mandatory.
    ``keep_lfs=False`` is for a patch that is recorded and never applied.
    """
    if result.gate is not None:
        if result.capture_error is not None:
            raise PatchCaptureError(result.capture_error)
        return
    if worktree.is_git and result.status == TaskStatus.COMPLETED:
        changes = capture_changes(
            worktree.path,
            getattr(worktree, "base_commit", None),
            git_dir=getattr(worktree, "git_dir", None),
            lfs_root=getattr(worktree, "source_root", None) if keep_lfs else None,
        )
        result.files_changed = list(changes.files)
        result.patch = changes.patch


#: Hang bound for the diff/patch helpers below (via worktree._run_git, which
#: also group-kills git's own descendants — a filter/fsmonitor child would
#: otherwise survive the timeout). The reader already degrades on rc!=0, so a
#: timeout's rc-124 lands in that net — the bound exists so a wedged git (stale
#: index.lock, a prompting filter) can't hang the post-fan-out path forever.
_GIT_TIMEOUT_SECONDS = 120.0


_EXCERPT_TRUNCATION_MARKER = "\n[... truncated for the judge prompt ...]"


def _bounded_head(text: str, max_bytes: int) -> str:
    """Byte-bounded head of ``text`` with a truncation marker when cut."""
    data = text.encode("utf-8", errors="replace")
    if len(data) <= max_bytes:
        return text
    return (
        data[:max_bytes].decode("utf-8", errors="replace")
        + _EXCERPT_TRUNCATION_MARKER
    )


def _git_stdout_head(
    cmd: list[str], workdir: Path, max_bytes: int, *, git_dir: Path | None = None
) -> tuple[bytes, bool] | None:
    """Read at most ``max_bytes`` of a git command's stdout, then stop it.

    The judge prompt keeps only a head window, so materializing a multi-MB diff
    just to slice it is pure peak memory — this reads the pipe in chunks and
    group-kills git the moment the window is full (POSIX; elsewhere it degrades
    to a bounded slice of a full ``_run_git`` capture). Returns
    ``(head, truncated)``, or ``None`` on any failure/timeout — best-effort,
    like every diff helper here.
    """
    env = pinned_git_env(workdir, git_dir)
    if os.name != "posix":
        proc = _run_git(
            cmd, capture_output=True, cwd=str(workdir),
            env=env, timeout=_GIT_TIMEOUT_SECONDS,
        )
        if proc.returncode != 0:
            return None
        return proc.stdout[:max_bytes], len(proc.stdout) > max_bytes
    deadline = time.monotonic() + _GIT_TIMEOUT_SECONDS
    proc = subprocess.Popen(
        cmd,
        cwd=str(workdir),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    buf = bytearray()
    limit = max_bytes + 1  # read one byte past the window to detect truncation
    try:
        try:
            fd = proc.stdout.fileno()
            while len(buf) < limit:
                wait = deadline - time.monotonic()
                if wait <= 0:  # wedged git — degrade like a _run_git timeout
                    _kill_process_group(proc, owned=True)
                    proc.kill()
                    with contextlib.suppress(Exception):
                        proc.wait(timeout=5.0)
                    return None
                ready, _, _ = select.select([fd], [], [], min(wait, 1.0))
                if not ready:
                    continue
                chunk = os.read(fd, min(65536, limit - len(buf)))
                if not chunk:
                    break
                buf += chunk
            truncated = len(buf) > max_bytes
            if truncated:
                del buf[max_bytes:]
                # The tail is never needed — stop git instead of draining it.
                _kill_process_group(proc, owned=True)
                proc.kill()
                with contextlib.suppress(Exception):
                    proc.wait(timeout=5.0)
                return bytes(buf), True
            try:
                rc = proc.wait(timeout=max(deadline - time.monotonic(), 5.0))
            except subprocess.TimeoutExpired:
                _kill_process_group(proc, owned=True)
                proc.kill()
                with contextlib.suppress(Exception):
                    proc.wait(timeout=5.0)
                return None
            if rc != 0:
                return None
            return bytes(buf), False
        except BaseException:
            with contextlib.suppress(Exception):
                _kill_process_group(proc, owned=True)
                proc.kill()
            with contextlib.suppress(Exception):
                proc.wait(timeout=5.0)
            raise
    finally:
        _close_process_streams(proc)


def _git_diff_excerpt(
    workdir: Path,
    base_commit: str | None = None,
    *,
    max_bytes: int = 12_000,
    git_dir: Path | None = None,
) -> str | None:
    """Truncation-aware diff excerpt for the judge prompt (#116).

    Produces only what the prompt will keep: ``--stat`` (a quarter of the
    budget) plus a byte-bounded textual diff head — never ``--binary``, never a
    full patch materialized in memory. Still stages the tree (``git add -A``)
    so untracked files enter the diff; the cost removed is the full-patch
    materialization, not the index work. ``None`` on any failure (non-git dir,
    wedged git) — the judge section degrades to report-only.
    """
    base = base_commit or "HEAD"
    try:
        add = _run_git(
            ["git", "add", "-A"], capture_output=True, cwd=str(workdir),
            env=pinned_git_env(workdir, git_dir), timeout=_GIT_TIMEOUT_SECONDS,
        )
        if add.returncode != 0:
            return None
        # --stat is ONE LINE PER CHANGED FILE, so it is unbounded in the
        # changed-file count and has to stream under the same head window as
        # the diff body — capturing it whole first would reintroduce exactly
        # the peak-memory problem this helper exists to remove.
        stat_budget = max(1, max_bytes // 4)
        stat_head = _git_stdout_head(
            git_diff_argv("--cached", "--stat", base),
            workdir,
            stat_budget,
            git_dir=git_dir,
        )
        if stat_head is None:
            return None
        stat_bytes, stat_truncated = stat_head
        stat_text = stat_bytes.decode("utf-8", errors="replace")
        if stat_truncated:
            stat_text += _EXCERPT_TRUNCATION_MARKER + "\n"
        diff_budget = max(1, max_bytes - len(stat_bytes))
        head = _git_stdout_head(
            git_diff_argv("-U3", "--cached", base), workdir, diff_budget,
            git_dir=git_dir,
        )
        if head is None:
            return None
        diff_bytes, diff_truncated = head
        excerpt = stat_text + diff_bytes.decode("utf-8", errors="replace")
        if diff_truncated:
            excerpt += _EXCERPT_TRUNCATION_MARKER
        return excerpt
    except Exception:
        return None


def _gate_accepts(
    result: TaskResult, worktree: Worktree, gate: QualityGate | None
) -> bool:
    """Run the quality gate against a COMPLETED result's worktree and judge it.

    Returns ``True`` when the result is accepted — no gate configured, or the gate
    passed. On a gate failure it returns ``False`` and **downgrades the result in
    place** to FAILED with a gate error, so the rejection is reported through the
    existing failure plumbing (RouteStrategy's aggregate, the Compete aggregate,
    the pipeline failure) rather than silently accepted. The ``GateReport`` is
    attached to ``result.gate`` either way (pass or fail) — an annotation like
    ``files_changed``, so callers/CLI can surface the verdict.

    The candidate is captured BEFORE the gate runs: it is what the agent produced,
    and a gate's test reports or build output must not enter its patch (#268). A
    rejected result drops the capture, since nothing may apply it. A capture that
    fails is only recorded here; ``_collect_files_changed`` raises it if this
    candidate wins.

    Shared by every strategy so "passed the gate" means exactly one thing across
    them. Call only on a COMPLETED result — a failed agent is never gated (there's
    nothing trustworthy to check).
    """
    if gate is None:
        return True
    try:
        _collect_files_changed(result, worktree)
    except PatchCaptureError as exc:
        result.capture_error = str(exc)
    report = gate.evaluate(worktree)
    result.gate = report
    if report.passed:
        return True
    result.status = TaskStatus.FAILED
    result.error = f"quality gate failed: {report.summary()}"
    result.files_changed = []
    result.patch = None
    result.capture_error = None
    return False


# ── Progress lines ───────────────────────────────────────────────────────

_PROGRESS: contextvars.ContextVar[Callable[[str], None] | None] = (
    contextvars.ContextVar("syncmill_progress", default=None)
)

#: How much of a failure's text a progress line quotes.
_PROGRESS_REASON_CHARS = 200
#: The start of the first line that is not blank, one character past the limit
#: so a cut shows. Matched, not split: an error can be megabytes long.
_FIRST_LINE = re.compile(rf"\S[^\r\n]{{0,{_PROGRESS_REASON_CHARS}}}")


@contextlib.contextmanager
def progress_to(callback: Callable[[str], None]) -> Iterator[None]:
    """Hand the sequential strategies' progress lines to ``callback``.

    Ambient, like ``stream_to``: neither ``Strategy.execute`` nor an agent knows
    about it. The callback runs on the orchestration thread, between agent
    calls, and gets unescaped text.
    """
    token = _PROGRESS.set(callback)
    try:
        yield
    finally:
        _PROGRESS.reset(token)


def _progress(message: str) -> None:
    """Report one line; a no-op without a listener. A listener's error never
    fails the run, but a Ctrl-C that lands in it must stop the run, so only
    ``Exception`` is caught."""
    callback = _PROGRESS.get()
    if callback is None:
        return
    try:
        callback(message)
    except Exception:
        logger.debug("progress listener failed", exc_info=True)


def _progress_skipped(agents: list[AgentRunner], runnable: list[AgentRunner]) -> None:
    """Name the agents ``_breaker_runnable`` dropped."""
    kept = {agent.agent_id for agent in runnable}
    for agent in agents:
        if agent.agent_id not in kept:
            _progress(f"{agent.agent_id} skipped: its circuit breaker is open")


def _progress_started(agent_id: str, timeout: int) -> None:
    _progress(f"{agent_id} started (limit {format_duration(timeout)})")


def _progress_fallback(result: TaskResult, agent_id: str, next_id: str) -> None:
    """Why this attempt did not win, and who runs next. Quotes the first line
    of the agent's error or of the gate's verdict, the text a run where every
    agent fails prints."""
    found = _FIRST_LINE.search(result.error or "")
    reason = found[0].rstrip() if found else f"exit code {result.exit_code}"
    if len(reason) > _PROGRESS_REASON_CHARS:
        reason = reason[:_PROGRESS_REASON_CHARS] + "…"
    _progress(f"{agent_id} failed: {reason}; trying {next_id}")


def _breaker_runnable(
    agents: list[AgentRunner], breaker: CircuitBreaker | None
) -> list[AgentRunner]:
    """Agents whose circuit allows a run (CLOSED or HALF-OPEN); all of them when
    no breaker is configured.

    Skipping an OPEN agent is reactive back-off from its *recorded* past failures
    — never a liveness probe (no ``health_check``). Shared by every strategy so
    "is this agent currently allowed to run" means one thing across them.
    """
    if breaker is None:
        return list(agents)
    runnable: list[AgentRunner] = []
    for agent in agents:
        if breaker.allows(agent.agent_id):
            runnable.append(agent)
        else:
            logger.info(
                "circuit breaker open for %s — skipping this run", agent.agent_id
            )
    return runnable


def _breaker_record(
    breaker: CircuitBreaker | None, agent_id: str, status: TaskStatus
) -> None:
    """Record an agent's RAW execution outcome (no-op without a breaker).

    Called immediately after the agent runs and **before** the quality gate, so
    the breaker tracks *execution reliability* (did it run to completion?) — a
    gate rejection is a quality verdict on a working agent and must not trip the
    breaker. Shared by every strategy so recording stays identical across them.
    """
    if breaker is not None:
        breaker.record(agent_id, status)


def _breaker_all_open_failure(
    task: Task, agents: list[AgentRunner]
) -> TaskResult:
    """Failure returned when every candidate agent's circuit is OPEN.

    Distinct from ``_no_stages_failure``/"no agents available" so the user knows
    it's the breaker cooling down after repeated failures, not a config gap.

    Failing fast here is deliberate, not the breaker "aborting" work: every agent
    is within its cooldown after recent recorded failures, so honoring the
    back-off means there is nothing to run this invocation — the same shape as the
    quality gate failing the run when every output is rejected. (The *advisory*
    property — never blocking work — applies to a DEGRADED breaker, whose
    ``allows`` returns True for everyone; an OPEN circuit is the back-off working
    as designed.) The error tells the user how to recover: wait for a cooldown,
    or disable the breaker.
    """
    names = ", ".join(a.agent_id for a in agents)
    return TaskResult(
        task_id=task.id,
        agent_id="none",
        status=TaskStatus.FAILED,
        output="",
        exit_code=-1,
        duration_seconds=0.0,
        error=(
            f"All agents are circuit-open (cooling down after repeated failures): "
            f"{names}. Retry once a cooldown elapses, or disable the breaker."
        ),
    )


def _monitor_phase(monitor: Monitor | None, name: str) -> None:
    """Announce a phase to the live monitor (no-op without one). Shared so every
    concurrent strategy labels its phases through one seam."""
    if monitor is not None:
        monitor.phase(name)


def _monitor_streaming(monitor: Monitor | None, agent_ids: list[str]):
    """Open the output-streaming seam around a fan-out for ``agent_ids`` (and ensure
    each has a live pane); a plain no-op context when no monitor is configured.

    Wrap a concurrent strategy's ``run_async(aexecute_*)`` in this: every agent
    task the fan-out creates inherits the monitor's ``OutputSink`` (via the
    ``stream_to`` ContextVar), so its output tees to the agent's tmux pane live.
    """
    if monitor is None:
        return contextlib.nullcontext()
    return monitor.streaming(agent_ids)


def _monitor_status(
    monitor: Monitor | None, agent_id: str, status: TaskStatus
) -> None:
    """Report an agent's final outcome to the live monitor (no-op without one)."""
    if monitor is not None:
        monitor.status(agent_id, status)


def _trace_record(tracer: Tracer | None, span: SpanRecord) -> None:
    """Append one completed span to the tracer (no-op without one). Shared so
    every strategy records through one seam — like ``_monitor_status``."""
    if tracer is not None:
        tracer.record(span)


def _span_status(raw_status: TaskStatus, error: str | None) -> str:
    """Map a RAW (pre-gate) execution outcome to the span-status vocabulary.

    ``TaskStatus`` has no TIMEOUT member — a timed-out agent is FAILED with the
    ``"Timed out after {n}s"`` error (``agents._failure``), which is the only
    timeout signal there is. ``cancelled`` exists in the contract vocabulary but
    is unreachable here: a cancelled agent never becomes a ``TaskResult`` (the
    cancellation re-raises out of the fan-out).
    """
    if raw_status == TaskStatus.COMPLETED:
        return "completed"
    if error is not None and error.startswith("Timed out after"):
        return "timeout"
    return "failed"


def _attempt_span(
    agent_id: str,
    *,
    node_id: str,
    parent: str,
    attempt: int,
    raw_status: TaskStatus,
    error: str | None,
    exit_code: int,
    end: float,
    duration: float,
    start: float | None = None,
    phase: str = "attempt",
    name: str | None = None,
    round_no: int | None = None,
    links: tuple[str, ...] = (),
    winner: bool = False,
    files_changed_count: int | None = None,
    worktree_slot: int | None = None,
) -> SpanRecord:
    """One agent execution as a span record — EVERY strategy's agent-run spans
    (attempt/stage/propose/critique/synthesize/plan/subtask) flow through this
    one builder so naming/attribute semantics can't drift between strategies.

    ``raw_status``/``error`` are the PRE-GATE snapshot — a gate rejection is a
    quality verdict on a *working* agent, so the attempt span keeps the raw
    ``completed`` and the verdict rides the separate gate span (the same reason
    ``_breaker_record`` takes the raw status). A concurrent phase passes the
    ``start`` its fan-out recorded for this execution, and the span then covers
    ``start`` to ``start + duration``. Without one — a sequential step, or a
    runner that bypasses ``CLIAgent.aexecute`` — the start is approximated as
    ``end − duration``, which for a fan-out anchors every item at the slowest
    one's end. Either is safe because tracegraph never promotes timestamps to
    causality (they are only a prerank tiebreak). The OTLP error message is a
    bounded literal (``timeout`` | ``exit_code=N``), never raw agent output.
    ``syncmill.exit_code`` is emitted only for a real process exit (the ``-1``
    no-clean-exit sentinel is noise, not an exit code).

    Cross-strategy conventions (S6):
    - ``name`` defaults to ``{phase}:{agent_id}`` — a diff-stable structural
      label (only decompose's ``subtask:{i}:{agent}`` overrides it, since the
      round-robin repeats agent ids and the label needs the index).
    - ``attempt`` is the index embedded in the node id (route ``i``, pipeline
      stage ``i``, decompose subtask ``i``) and ``0`` for index-free nodes
      (compete attempts, propose/critique/synthesize/plan).
    - ``round_no`` is the council critique round → ``syncmill.round``.
    - ``links`` are the nodes whose results were PUBLISHED to ``shared`` at the
      previous phase boundary — declared availability, never claimed
      consumption: the cross-agent handoff is a relevance-ranked best-effort
      search, so syncmill cannot know what was actually consumed (the design's
      finding-6 approximation).
    - ``worktree_slot`` only on spans whose phase concurrently acquired fresh
      worktrees (compete attempts, council propose, decompose subtask/
      synthesize) — sequential steps and reused-worktree phases omit it.
    """
    status = _span_status(raw_status, error)
    attrs: dict[str, str | int | bool] = {
        "phase": phase,
        "agent_id": agent_id,
        "attempt": attempt,
        "status": status,
    }
    if round_no is not None:
        attrs["round"] = round_no
    if exit_code >= 0:
        attrs["exit_code"] = exit_code
    if worktree_slot is not None:
        attrs["worktree_slot"] = worktree_slot
    if winner:
        attrs["winner"] = True
    if files_changed_count is not None:
        attrs["files_changed_count"] = files_changed_count
    return SpanRecord(
        name=name if name is not None else f"{phase}:{agent_id}",
        kind="AGENT",
        node_id=node_id,
        node_parent=parent,
        links=links,
        start=start if start is not None else max(end - duration, 0.0),
        end=start + duration if start is not None else end,
        status=status,
        error=None if status == "completed" else (
            "timeout" if status == "timeout" else f"exit_code={exit_code}"
        ),
        attrs=attrs,
    )


def _trace_attempt(tracer: Tracer | None, span: SpanRecord, result: TaskResult) -> None:
    """Record one attempt and body-free observed MCP calls below it."""
    _trace_record(tracer, span)
    telemetry = result.tool_telemetry
    if tracer is None or telemetry is None:
        return
    calls_by_sequence = {}
    for call in telemetry.calls:
        if call.sequence in calls_by_sequence:
            logger.warning(
                "ignored duplicate tool call sequence=%d; keeping first observed call",
                call.sequence,
            )
            continue
        calls_by_sequence[call.sequence] = call

    # Parent-before-child recording is required by the streaming Phoenix sink. Sorting the
    # de-duplicated projection also keeps the buffered file artifact deterministic when a
    # controlled producer supplies otherwise valid calls out of order.
    for call in sorted(calls_by_sequence.values(), key=lambda item: item.sequence):
        tool_parent = span.node_id
        if call.retry_of_sequence is not None:
            prior = calls_by_sequence.get(call.retry_of_sequence)
            valid_retry = (
                telemetry.complete
                and prior is not None
                and prior.sequence < call.sequence
                and prior.tool_key == call.tool_key
            )
            if valid_retry:
                marker_id = f"{span.node_id}:retry:{call.sequence}"
                _trace_record(
                    tracer,
                    SpanRecord(
                        name=f"retry:{call.tool_key}",
                        kind="CHAIN",
                        node_id=marker_id,
                        node_parent=f"{span.node_id}:tool:{prior.sequence}",
                        start=span.end,
                        end=span.end,
                        status="completed",
                        attrs={
                            "phase": "retry",
                            "agent_id": result.agent_id,
                            "status": "completed",
                            "tool.key": call.tool_key,
                            "tool.sequence": call.sequence,
                        },
                    ),
                )
                tool_parent = marker_id
            else:
                logger.warning(
                    "ignored invalid explicit tool retry relation sequence=%d retry_of=%d; "
                    "recording call without retry causality",
                    call.sequence,
                    call.retry_of_sequence,
                )
        status = (
            "completed"
            if call.outcome == ToolOutcome.SUCCEEDED
            else "failed"
            if call.outcome == ToolOutcome.FAILED
            else "unknown"
        )
        _trace_record(
            tracer,
            SpanRecord(
                name=call.tool_key,
                kind="TOOL",
                node_id=f"{span.node_id}:tool:{call.sequence}",
                node_parent=tool_parent,
                start=span.end,
                end=span.end,
                status=status,
                error="tool_failed" if status == "failed" else None,
                attrs={
                    "phase": "tool",
                    "agent_id": result.agent_id,
                    "status": status,
                    "tool.key": call.tool_key,
                    "tool.sequence": call.sequence,
                    "telemetry.source": telemetry.source,
                    "telemetry.complete": telemetry.complete,
                },
            ),
        )


def _gate_span(
    agent_id: str,
    *,
    node_id: str,
    parent: str,
    report: GateReport,
    end: float,
) -> SpanRecord:
    """One gate evaluation as a CHAIN span caused by its attempt. Emitted for
    every candidate that was actually gated (``result.gate is not None``), pass
    or fail — the verdict is the point. The error message is the bounded
    ``gate: <summary>`` form (check names/counts, never check output)."""
    duration = sum(check.duration_seconds for check in report.checks)
    status = "completed" if report.passed else "failed"
    return SpanRecord(
        name=f"gate:{agent_id}",
        kind="CHAIN",
        node_id=node_id,
        node_parent=parent,
        start=max(end - duration, 0.0),
        end=end,
        status=status,
        error=None if report.passed else f"gate: {report.summary()}",
        attrs={
            "phase": "gate",
            "agent_id": agent_id,
            "status": status,
            "gate.passed": report.passed,
        },
    )


def _select_span(
    *,
    winner_node: str | None,
    links: list[str],
    start: float,
    end: float,
) -> SpanRecord:
    """The convergence (``_select_winner``) as a span: parented on the winning
    attempt (the promoted single cause — the win path stays a clean tree), or on
    ``run`` when nobody won; ``links`` carry the other raw-COMPLETED candidates
    (fan-in: the pool the selection was made over — the T1-golden reading of
    "examined", computable without changing lazy ``_select_winner``)."""
    return SpanRecord(
        name="select",
        kind="CHAIN",
        node_id="select",
        node_parent=winner_node if winner_node is not None else "run",
        links=tuple(links),
        start=start,
        end=end,
        status="completed",
        attrs={"phase": "select", "agent_id": "supervisor", "status": "completed"},
    )


def _no_stages_failure(task: Task) -> TaskResult:
    """Defensive failure when a strategy is handed no agents to run."""
    return TaskResult(
        task_id=task.id,
        agent_id="none",
        status=TaskStatus.FAILED,
        output="",
        exit_code=-1,
        duration_seconds=0.0,
        error="No agents available",
    )


def _failure_reason(result: TaskResult) -> str:
    """One failed attempt's reason, as a failure built from several attempts
    quotes it. That failure is a new result and does not carry the attempt's
    ``permission_denials``, so the tool calls its CLI reported as denied are
    named here, beside the attempt they belong to."""
    reason = result.error or f"exit_code={result.exit_code}"
    if result.permission_denials:
        reason += f" (denied tool calls: {denial_summary(result.permission_denials)})"
    return reason


def _aggregate_failure(
    task: Task, errors: list[TaskResult], *, duration_seconds: float | None = None
) -> TaskResult:
    """Combine all failure reasons into a single TaskResult.

    ``duration_seconds`` defaults to the *sum* of the attempts — correct for the
    sequential RouteStrategy, whose agents run one after another. A concurrent
    strategy (CompeteStrategy) overrides it with the *max*, since its agents ran
    at once and the wall-clock is the slowest one, not their sum.
    """
    lines = []
    for e in errors:
        lines.append(f"  [{e.agent_id}] {_failure_reason(e)}")
    combined_error = "All agents failed:\n" + "\n".join(lines)

    if duration_seconds is None:
        duration_seconds = sum(e.duration_seconds for e in errors)

    # The run fails for a known reason only when every attempt failed for the
    # same one (#114): one rate-limited agent beside one that simply got it
    # wrong is an ordinary failure, not an environment one.
    kinds = {e.failure_kind for e in errors}
    failure_kind = kinds.pop() if len(kinds) == 1 else None

    return TaskResult(
        task_id=task.id,
        agent_id="none",
        status=TaskStatus.FAILED,
        output="",
        exit_code=-1,
        duration_seconds=duration_seconds,
        error=combined_error,
        failure_kind=failure_kind,
    )


def _select_winner(
    worktrees: list[Worktree],
    results: list[TaskResult],
    gate: QualityGate | None = None,
    *,
    mode: str = "verified",
    agents: list[AgentRunner] | None = None,
    pool: WorktreePool | None = None,
    config: SyncmillConfig | None = None,
    tracer: Tracer | None = None,
    candidate_node_prefix: str = "attempt",
    trace_out: dict | None = None,
) -> tuple[TaskResult, Worktree] | None:
    """Select one COMPLETED candidate under ``mode`` and pair it with its worktree.

    Deterministic: ``results`` (and the aligned ``worktrees``) arrive in the
    caller-fixed priority order — gather preserves submission order, and the
    strategy acquired worktrees in that same order — so selection iterates
    priority, never gather's completion order and never ``duration_seconds``.
    Identical inputs always pick the same winner. Failed/timed-out candidates are
    never eligible; losing is observed by running, not probing (no
    ``health_check``).

    Three modes, all reading the same priority-ordered candidate list:
    ``verified`` (the default) walks gate-passing candidates in priority order;
    ``priority`` checks only the first completed candidate; ``judge`` gates every
    completer, lets an agent rank the verified pool, and degrades to verified
    priority if judging fails.

    This is the seam quality gates (#10) extend — the promised hook is now live.
    With a ``gate``, each COMPLETED candidate it examines is verified against that
    candidate's own worktree (via ``_gate_accepts``): a candidate that fails is
    downgraded to FAILED with a gate error *in place* (so the caller's aggregate
    failure names it) and is not eligible. Under ``verified`` the winner is then
    the first candidate that both completed and passed, in priority order — the
    ranking is "verified score (binary pass) with priority index as the final
    deterministic tie-break", all passers scoring 1.0 so priority breaks the tie —
    and evaluation is lazy: it stops at the first passer, so candidates after the
    winner aren't gated (losers, discarded anyway). ``judge`` deliberately is not
    lazy: it must gate every completer to know the verified pool it ranks. Without
    a gate (``None``) both reduce to the original "first COMPLETED in priority
    order".

    Introduced by CompeteStrategy as its convergence seam and reused verbatim by
    CouncilStrategy and DecomposeStrategy for synthesized candidates — the single,
    shared definition of "which finished candidate wins".
    """
    if mode not in {"verified", "priority", "judge"}:
        # SelectionConfig's Literal makes this unreachable from config; a
        # programmatic caller with a typo'd mode used to silently degrade to
        # `verified` via an implicit `!=` — fail like _make_strategy instead.
        raise ValueError(f"unknown selection mode: {mode!r}")
    completed = [
        (worktree, result)
        for worktree, result in zip(worktrees, results)
        if result.status == TaskStatus.COMPLETED
    ]
    if mode == "priority":
        if not completed:
            return None
        worktree, result = completed[0]
        return (result, worktree) if _gate_accepts(result, worktree, gate) else None

    if mode == "verified":
        for worktree, result in completed:
            if _gate_accepts(result, worktree, gate):
                return result, worktree
        return None

    verified = [
        (worktree, result)
        for worktree, result in completed
        if _gate_accepts(result, worktree, gate)
    ]
    if not verified:
        return None
    if len(verified) == 1 or not agents or pool is None or config is None:
        result_wt, result = verified[0]
        return result, result_wt

    judge_id = config.selection.judge_agent
    judge = next((agent for agent in agents if agent.agent_id == judge_id), None)
    if judge is None:
        judge = agents[0]
    candidate_ids = {result.agent_id for _, result in verified}
    # Judging is a preference between candidates that ALREADY passed the gate, so
    # every step of it is best-effort: acquiring the judge's worktree can raise
    # WorkspaceError (disk pressure, a git failure) and executing the judge is a
    # real subprocess. Letting either escape would unwind through the strategy
    # into the Supervisor's `except BaseException`, marking a run that has a
    # perfectly good verified winner as recovery-required. Any failure degrades to
    # the same verified-priority fallback a bad verdict already uses.
    try:
        sections: list[str] = []
        for worktree, result in verified:
            # Bounded excerpt, never the full --binary patch (#116). A gated
            # candidate is judged on its captured patch: the tree now also holds
            # whatever its gate wrote, which is not what would be kept (#268).
            if result.gate is not None:
                excerpt = _bounded_head(result.patch or "", 12_000)
            elif worktree.is_git:
                excerpt = _git_diff_excerpt(
                    worktree.path, getattr(worktree, "base_commit", None),
                    max_bytes=12_000,
                    git_dir=getattr(worktree, "git_dir", None),
                )
            else:
                excerpt = None
            sections.append(
                f"CANDIDATE {result.agent_id}\n"
                f"REPORT:\n{_bounded_head(result.output, 6000)}\n"
                f"PATCH:\n{excerpt or ''}"
            )
        judge_prompt = (
            "Act as a read-only coding judge. Compare the verified candidates below "
            "for correctness, scope, maintainability, and test evidence. Do not edit "
            "files. End with exactly `WINNER: <agent-id>`.\n\n"
            + "\n\n---\n\n".join(sections)
        )
        judge_worktree = pool.acquire(f"{judge.agent_id}-judge")
        # No provider session for the judge: its worktree is a throwaway path,
        # so a session keyed on it would mint a fresh conversation per run —
        # and on a continuation (seed set) the seeded PARENT conversation would
        # be attached to the judge key, appending this read-only ranking prompt
        # to the user's continued conversation history.
        with provider_session_scope(enabled=False):
            judge_start = time.time()
            verdict = judge.execute(
                judge_prompt,
                judge_worktree.path,
                config.agent_config(judge.agent_id).timeout_seconds,
            )
            judge_end = time.time()
    except Exception:
        logger.warning(
            "LLM judge could not run; using verified priority", exc_info=True
        )
        worktree, result = verified[0]
        return result, worktree
    # The judge is a whole agent invocation — without a span the trace
    # under-reports the run's agent calls by exactly the +1 the RunPlan
    # promises. Parent = run (like any fan-out root); raw status, per the
    # attempt-span convention. Causality can't ride timestamps (the trace
    # contract), so the judged candidates feed the judge via `links` (the
    # caller's node naming, `candidate_node_prefix`), and the judge node is
    # handed back through `trace_out` so the caller's select span can link
    # the verdict the selection depended on. With `trace_out` the emission is
    # DEFERRED — the caller records it after its candidate spans land: this
    # runs BEFORE the strategy has recorded those spans, and a streaming sink
    # (PhoenixSpanSink) drops any span whose link targets it hasn't seen —
    # which would take the select span down with it.
    judge_node = f"judge:{judge.agent_id}"
    judge_span = _attempt_span(
        judge.agent_id,
        node_id=judge_node,
        parent="run",
        attempt=0,
        raw_status=verdict.status,
        error=verdict.error,
        exit_code=verdict.exit_code,
        end=judge_end,
        duration=verdict.duration_seconds or (judge_end - judge_start),
        phase="judge",
        links=tuple(
            f"{candidate_node_prefix}:{result.agent_id}"
            for _, result in verified
        ),
    )
    if tracer is not None and trace_out is not None:
        trace_out["judge_node"] = judge_node
        trace_out["judge_span"] = (judge_span, verdict)
    else:
        _trace_attempt(tracer, judge_span, verdict)
    if verdict.status == TaskStatus.COMPLETED:
        matches = re.findall(r"(?im)^WINNER:\s*([^\s]+)\s*$", verdict.output)
        if matches and matches[-1] in candidate_ids:
            chosen = matches[-1]
            for worktree, result in verified:
                if result.agent_id == chosen:
                    if trace_out is not None:
                        trace_out["judged"] = True
                    return result, worktree
    logger.warning("LLM judge returned no valid winner; using verified priority")
    worktree, result = verified[0]
    return result, worktree
