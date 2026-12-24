"""room_compare: the read-only candidate comparison read model (#172 PR 1).

Candidates are seeded through the production write path
(``RoomCandidateStore.save`` + ``RoomStore.add_candidate``), never hand-written
rows, so every manifest/row shape here is one ``run_round`` can produce; the
damage cases then edit those real records.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from uuid import uuid4

import pytest

from syncmill import room_compare
from syncmill.models import GateCheck, GateReport, TaskResult, TaskStatus, TokenUsage
from syncmill.room_compare import (
    build_room_comparison,
    comparison_to_dict,
    render_room_comparison,
)
from syncmill.rooms import RoomError, RoomStore
from syncmill.worktree import WorkspaceError

FP = "fp-1"
PATCH = "diff --git a/a.py b/a.py\n+SECRET-PATCH\n"


def _gate(*checks: tuple[str, bool]) -> GateReport:
    return GateReport.from_checks(
        [
            GateCheck(command=c, passed=p, exit_code=0 if p else 1, output="SECRET-GATE")
            for c, p in checks
        ]
    )


class Room:
    """A room in a real RoomStore, driven through the store's write API."""

    def __init__(self, tmp_path: Path, members: list[str]):
        self.store = RoomStore(tmp_path / "rooms")
        self.members = members
        self.room = self.store.create_room(
            repo_root=tmp_path, prompt="SECRET-PROMPT", agents=members
        )
        self.id = self.room["id"]

    def start(
        self,
        *,
        progress: list[str] | None = None,
        lease: int = 3600,
        owner: str = "worker",
        provenance: dict | None = None,
    ) -> dict:
        rnd = self.store.start_round(
            self.id,
            prompt="SECRET-PROMPT",
            source_fingerprint=FP,
            snapshot_commit="base",
            lease_owner=owner,
            lease_timeout_seconds=lease,
            max_rounds=10,
            provenance=provenance,
        )
        names = self.members if progress is None else progress
        self.store.init_round_members(
            self.id, rnd["id"], [{"member_id": m, "provider_id": m} for m in names]
        )
        return rnd

    def save(
        self,
        rnd: dict,
        member: str,
        *,
        status: TaskStatus = TaskStatus.COMPLETED,
        patch: str | None = PATCH,
        files: tuple[str, ...] = ("a.py",),
        gate: GateReport | None = None,
        usage: TokenUsage | None = None,
        duration: float = 1.5,
    ) -> dict:
        state = "completed" if status == TaskStatus.COMPLETED else "failed"
        result = TaskResult(
            task_id=uuid4(),
            agent_id=member,
            status=status,
            output="SECRET-OUTPUT",
            exit_code=0 if state == "completed" else 1,
            duration_seconds=duration,
            usage=usage,
        )
        manifest = self.store.candidates.save(
            candidate_id=str(uuid4()),
            room_id=self.id,
            round_id=rnd["id"],
            member_id=member,
            provider_id=member,
            attempt=1,
            result=result,
            attempt_state=state,
            patch=patch,
            files_changed=list(files),
            gate=gate if state == "completed" else None,
            base_commit="base",
            source_fingerprint=FP,
        )
        self.store.add_candidate(manifest)
        self.store.set_member_state(rnd["id"], member, state)
        return manifest

    def finish(self, rnd: dict) -> None:
        self.store.finish_round(self.id, rnd["id"])

    def compare(self, **kwargs):
        kwargs.setdefault("source_check", lambda recorded: recorded == FP)
        return build_room_comparison(self.store, self.id, **kwargs)


def _gate_dict(passed: bool, *checks: tuple[str, bool]) -> dict:
    """A gate block in exactly the shape RoomCandidateStore.save writes."""
    return {
        "passed": passed,
        "score": 1.0 if passed else 0.0,
        "checks": [
            {"command": c, "passed": ok, "exit_code": 0 if ok else 1, "output": "", "duration_seconds": 0.1}
            for c, ok in checks
        ],
    }


def _edit_manifest(manifest: dict, **changes) -> None:
    path = Path(manifest["artifact_path"]) / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data.update(changes)
    path.write_text(json.dumps(data), encoding="utf-8")


def _row(cmp, candidate_id: str):
    for group in cmp.groups:
        for row in group.rows:
            if row.candidate_id == candidate_id:
                return row
    raise AssertionError(candidate_id)


@pytest.fixture
def close_stores():
    stores: list[RoomStore] = []
    yield stores
    for store in stores:
        store.close()


@pytest.fixture
def make_room(tmp_path, close_stores):
    def factory(members: list[str]) -> Room:
        room = Room(tmp_path / uuid4().hex, members)
        close_stores.append(room.store)
        return room

    return factory


# ------------------------------------------------------------------ gate


def test_gate_verdicts_are_distinct_and_never_fold_into_pass(make_room):
    room = make_room(["a", "b", "c"])
    rnd = room.start()
    passed = room.save(rnd, "a", gate=_gate(("pytest -q", True)))
    failed = room.save(rnd, "b", gate=_gate(("pytest -q", False)))
    not_run = room.save(rnd, "c", status=TaskStatus.FAILED)
    room.finish(rnd)
    cmp = room.compare()

    assert _row(cmp, passed["candidate_id"]).gate.verdict == "passed"
    assert _row(cmp, failed["candidate_id"]).gate.verdict == "failed"
    assert _row(cmp, failed["candidate_id"]).not_eligible_reason == "quality gate failed"
    nr = _row(cmp, not_run["candidate_id"])
    assert (nr.gate.verdict, nr.gate.reason) == ("not_run", "agent did not complete")
    assert cmp.groups[0].gate_profile.kind == "commands"
    assert cmp.groups[0].gate_profile.commands == ("pytest -q",)

    verdicts = {
        r["member_id"]: r["gate"]["verdict"]
        for r in comparison_to_dict(cmp)["rounds"][0]["candidates"]
    }
    assert verdicts == {"a": "passed", "b": "failed", "c": "not_run"}
    text = render_room_comparison(cmp)
    assert "gate: not run (agent did not complete)" in text
    assert "✓ pytest -q" in text and "× pytest -q" in text


def test_null_gate_reads_no_report_never_pass_or_not_configured(make_room):
    room = make_room(["a"])
    rnd = room.start()
    saved = room.save(rnd, "a")
    room.finish(rnd)
    cmp = room.compare()
    row = _row(cmp, saved["candidate_id"])
    assert row.gate.verdict == "no_report"
    assert cmp.groups[0].gate_profile.kind == "no_report"
    text = render_room_comparison(cmp)
    assert "gate: no gate report" in text
    assert "configured" not in text


def test_failed_attempt_whose_manifest_claims_completed_stays_not_run(make_room):
    # SQLite is authoritative for completion: editing the manifest state of a
    # failed attempt to "completed" (gate null) must not make a single-member
    # round read "no gate report on any completed candidate".
    room = make_room(["a"])
    rnd = room.start()
    saved = room.save(rnd, "a", status=TaskStatus.FAILED)
    room.finish(rnd)
    _edit_manifest(saved, state="completed")
    cmp = room.compare()
    assert _row(cmp, saved["candidate_id"]).gate.verdict == "not_run"
    assert cmp.groups[0].gate_profile.kind == "unknown"


def test_manifest_state_disagreeing_with_sqlite_is_unrecognized(make_room):
    room = make_room(["a"])
    rnd = room.start()
    saved = room.save(rnd, "a", gate=_gate(("pytest -q", True)))
    room.finish(rnd)
    _edit_manifest(saved, state="failed")
    gate = _row(room.compare(), saved["candidate_id"]).gate
    assert (gate.verdict, gate.reason) == ("unknown", "unrecognized record")


def test_failed_gate_edited_to_null_contradicts_stored_eligibility(make_room):
    room = make_room(["a"])
    rnd = room.start()
    saved = room.save(rnd, "a", gate=_gate(("pytest -q", False)))
    room.finish(rnd)
    _edit_manifest(saved, gate=None)
    cmp = room.compare()
    gate = _row(cmp, saved["candidate_id"]).gate
    assert (gate.verdict, gate.reason) == (
        "unknown",
        "record contradicts stored eligibility",
    )
    assert cmp.groups[0].gate_profile.kind == "unknown"


def test_passed_gate_edited_to_failed_contradicts_stored_eligibility(make_room):
    room = make_room(["a"])
    rnd = room.start()
    saved = room.save(rnd, "a", gate=_gate(("pytest -q", True)))
    room.finish(rnd)
    _edit_manifest(
        saved,
        gate=_gate_dict(False, ("pytest -q", False)),
    )
    assert _row(room.compare(), saved["candidate_id"]).gate.verdict == "unknown"


def test_disagreeing_gate_commands_make_the_round_profile_mixed(make_room):
    room = make_room(["a", "b"])
    rnd = room.start()
    room.save(rnd, "a", gate=_gate(("pytest -q", True)))
    edited = room.save(rnd, "b", gate=_gate(("pytest -q", True)))
    room.finish(rnd)
    _edit_manifest(
        edited,
        gate=_gate_dict(True, ("true", True)),
    )
    group = room.compare().groups[0]
    assert group.gate_profile.kind == "mixed"
    assert any("disagree" in w for w in group.warnings)


@pytest.mark.parametrize(
    "changes",
    [
        {"gate": "passed"},
        {"gate": {"passed": True, "checks": "pytest"}},
        {"gate": {"passed": "yes", "checks": []}},
        {"schema_version": 2},
        {"schema_version": True},
        {"gate": {"passed": True, "checks": []}},  # no score
        {"gate": {"passed": 1, "score": 1.0, "checks": []}},
    ],
)
def test_unrecognized_gate_records_read_unknown(make_room, changes):
    room = make_room(["a"])
    rnd = room.start()
    saved = room.save(rnd, "a", gate=_gate(("pytest -q", True)))
    room.finish(rnd)
    _edit_manifest(saved, **changes)
    cmp = room.compare()
    gate = _row(cmp, saved["candidate_id"]).gate
    assert (gate.verdict, gate.reason) == ("unknown", "unrecognized record")
    assert cmp.groups[0].gate_profile.kind == "unknown"


@pytest.mark.parametrize(
    "field", ["command", "passed", "exit_code", "output", "duration_seconds"]
)
def test_a_gate_check_missing_any_field_is_unrecognized(make_room, field):
    room = make_room(["a"])
    rnd = room.start()
    saved = room.save(rnd, "a", gate=_gate(("pytest -q", True)))
    room.finish(rnd)
    gate = _gate_dict(True, ("pytest -q", True))
    del gate["checks"][0][field]
    _edit_manifest(saved, gate=gate)
    verdict = _row(room.compare(), saved["candidate_id"]).gate
    assert (verdict.verdict, verdict.reason) == ("unknown", "unrecognized record")


def test_a_missing_gate_key_is_not_an_explicit_null(make_room):
    room = make_room(["a"])
    rnd = room.start()
    saved = room.save(rnd, "a")
    room.finish(rnd)
    path = Path(saved["artifact_path"]) / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    del data["gate"]
    path.write_text(json.dumps(data), encoding="utf-8")
    gate = _row(room.compare(), saved["candidate_id"]).gate
    assert (gate.verdict, gate.reason) == ("unknown", "unrecognized record")


# --------------------------------------------------------- usage / patch


def test_missing_usage_is_not_reported_never_zero(make_room):
    room = make_room(["a", "b"])
    rnd = room.start()
    none = room.save(rnd, "a")
    some = room.save(
        rnd, "b", usage=TokenUsage(total_input_tokens=1200, output_tokens=34)
    )
    room.finish(rnd)
    cmp = room.compare()
    assert _row(cmp, none["candidate_id"]).usage is None
    data = comparison_to_dict(cmp)["rounds"][0]["candidates"]
    assert [c["usage"] for c in data if c["member_id"] == "a"] == [None]
    text = render_room_comparison(cmp)
    assert "usage: not reported" in text
    assert "input 1,200, output 34" in text
    assert _row(cmp, some["candidate_id"]).usage.total_input_tokens == 1200


def test_cache_write_alone_is_reported_usage(make_room):
    room = make_room(["a"])
    rnd = room.start()
    room.save(rnd, "a", usage=TokenUsage(cache_creation_tokens=123))
    room.finish(rnd)
    text = render_room_comparison(room.compare())
    assert "usage: cache write 123" in text
    assert "not reported" not in text


def test_malformed_usage_is_normalized_not_copied(make_room):
    room = make_room(["a"])
    rnd = room.start()
    saved = room.save(rnd, "a")
    room.finish(rnd)
    _edit_manifest(saved, usage={"total_input_tokens": -5, "output_tokens": True, "x": 1})
    row = _row(room.compare(), saved["candidate_id"])
    assert row.usage is not None
    assert row.usage.total_input_tokens is None and row.usage.output_tokens is None
    assert "usage: not reported" in render_room_comparison(room.compare())


def test_patch_size_binary_and_large_come_from_the_verified_stream(
    make_room, monkeypatch
):
    monkeypatch.setattr(room_compare, "LARGE_PATCH_BYTES", 40)
    room = make_room(["a", "b"])
    rnd = room.start()
    binary = room.save(rnd, "a", patch="diff --git a/x b/x\nGIT binary patch\nliteral 3\n")
    small = room.save(rnd, "b", patch="d\n")
    room.finish(rnd)
    # A lying manifest size is ignored: the size comes from the digest-verified file.
    _edit_manifest(small, patch_bytes=10**9)
    cmp = room.compare()
    b = _row(cmp, binary["candidate_id"])
    assert (b.patch_binary, b.patch_large) == (True, True)
    s = _row(cmp, small["candidate_id"])
    assert (s.patch_bytes, s.patch_binary, s.patch_large) == (2, False, False)
    assert "binary, large" in render_room_comparison(cmp)


# ---------------------------------------------------- damage stays visible


def test_unreadable_candidate_keeps_its_row_and_an_apply_blocker(make_room):
    room = make_room(["a", "b"])
    rnd = room.start()
    broken = room.save(rnd, "a")
    fine = room.save(rnd, "b")
    room.finish(rnd)
    patch = Path(broken["artifact_path"]) / "candidate.patch"
    patch.write_bytes(patch.read_bytes() + b"tamper")
    cmp = room.compare()
    row = _row(cmp, broken["candidate_id"])
    assert row.readable is False
    assert "digest mismatch" in row.unreadable_reason
    assert row.eligible is True  # the stored verdict is still shown ...
    assert row.apply_blockers[0].startswith("artifact unreadable:")  # ... but blocked
    assert (row.gate.verdict, row.gate.reason) == ("unknown", "artifact unreadable")
    assert row.files_changed is None
    assert _row(cmp, fine["candidate_id"]).apply_blockers == ()
    assert cmp.groups[0].overlap.unknown == (broken["candidate_id"],)
    data = comparison_to_dict(cmp)["rounds"][0]["candidates"]
    blockers = {c["candidate_id"]: c["apply_blockers"] for c in data}
    assert blockers[broken["candidate_id"]][0].startswith("artifact unreadable:")
    text = render_room_comparison(cmp)
    assert "unreadable:" in text and "artifact unreadable:" in text


def test_malformed_fields_degrade_one_row_field_by_field(make_room):
    room = make_room(["a", "b"])
    rnd = room.start()
    odd = room.save(rnd, "a", files=("a.py",))
    fine = room.save(rnd, "b", files=("a.py", "b.py"))
    room.finish(rnd)
    _edit_manifest(odd, files_changed=None, duration_seconds="slow", patch_bytes=None)
    cmp = room.compare()
    row = _row(cmp, odd["candidate_id"])
    assert row.files_changed is None
    assert row.duration_seconds is None
    assert row.patch_bytes == len(PATCH)  # verified size, unaffected
    assert any("files_changed" in w for w in row.warnings)
    overlap = cmp.groups[0].overlap
    assert overlap.unknown == (odd["candidate_id"],)
    # An unknown file set is excluded, never treated as empty.
    assert overlap.compared == (fine["candidate_id"],)
    assert "file set unknown" in render_room_comparison(cmp)


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"files_changed": None}, "files_changed"),
        ({"duration_seconds": "slow"}, "duration_seconds"),
        ({"exit_code": "x"}, "exit_code"),
    ],
)
def test_metadata_apply_cannot_convert_is_an_apply_blocker(make_room, changes, field):
    room = make_room(["a"])
    rnd = room.start()
    saved = room.save(rnd, "a")
    room.finish(rnd)
    _edit_manifest(saved, **changes)
    cmp = room.compare()
    row = _row(cmp, saved["candidate_id"])
    assert row.readable is True  # the artifact itself verifies ...
    assert row.apply_blockers == (f"artifact metadata apply cannot use: {field}",)
    data = comparison_to_dict(cmp)["rounds"][0]["candidates"][0]
    assert data["apply_blockers"] == [f"artifact metadata apply cannot use: {field}"]
    assert f"- artifact metadata apply cannot use: {field}" in render_room_comparison(cmp)


def test_metadata_apply_accepts_is_not_a_blocker(make_room):
    # Display validation is stricter than apply (a numeric string is not a
    # duration here), but the blocker follows apply: float("1.5") succeeds.
    room = make_room(["a"])
    rnd = room.start()
    saved = room.save(rnd, "a")
    room.finish(rnd)
    _edit_manifest(saved, duration_seconds="1.5")
    row = _row(room.compare(), saved["candidate_id"])
    assert row.duration_seconds is None
    assert row.apply_blockers == ()


def test_member_without_candidate_reports_progress_evidence(make_room):
    room = make_room(["a", "b"])
    rnd = room.start()
    room.save(rnd, "a")
    room.store.reconcile_round_members(rnd["id"])
    room.store.recovery_required(room.id, "boom", None)
    cmp = room.compare()
    [missing] = cmp.groups[0].missing
    assert missing.status == "no_candidate"
    assert missing.evidence == ("member state: interrupted", "room needs recovery")
    assert "b (b): no candidate retained (member state: interrupted; room needs recovery)" in (
        render_room_comparison(cmp)
    )


def test_member_without_progress_row_reads_not_recorded(make_room):
    # A round can fail before progress rows exist; expected members come from
    # the room, not from round_members.
    room = make_room(["a", "b"])
    rnd = room.start(progress=["a"])
    room.save(rnd, "a")
    room.store.recovery_required(room.id, "provider resolution failed", None)
    [missing] = room.compare().groups[0].missing
    assert missing.member_id == "b"
    assert missing.evidence[0] == "member state: not recorded"


def test_running_round_with_live_lease_reads_in_progress(make_room):
    room = make_room(["a", "b"])
    rnd = room.start()
    room.save(rnd, "a")
    cmp = room.compare()
    [missing] = cmp.groups[0].missing
    assert missing.status == "in_progress"
    assert "b (b): in progress" in render_room_comparison(cmp)
    # The running room is not selectable yet: that is an apply blocker.
    assert "room is running" in cmp.groups[0].rows[0].apply_blockers


def test_running_round_with_expired_lease_is_not_in_progress(make_room):
    room = make_room(["a", "b"])
    rnd = room.start(lease=1)
    room.save(rnd, "a")
    [missing] = room.compare(now=time.time() + 60).groups[0].missing
    assert missing.status == "no_candidate"
    assert "lease expired" in missing.evidence


def test_a_live_worker_past_its_lease_is_still_in_progress(make_room):
    """Reading must not collect the worker either: its exit status belongs to
    whoever started it."""
    import subprocess
    import sys

    worker = subprocess.Popen([sys.executable, "-c", "input(); raise SystemExit(7)"],
                              stdin=subprocess.PIPE)
    try:
        room = make_room(["a"])
        room.start(lease=1, owner=f"{worker.pid}-token")
        later = time.time() + 60
        [missing] = room.compare(now=later).groups[0].missing
        assert (missing.status, missing.evidence) == ("in_progress", ())
        worker.stdin.write(b"\n")
        worker.stdin.close()
        # Exited but not collected yet, at some point in here.
        for _ in range(40):
            room.compare(now=later)
            time.sleep(0.01)
        assert worker.wait(timeout=10) == 7
        [missing] = room.compare(now=later).groups[0].missing
        assert missing.status == "no_candidate" and "lease expired" in missing.evidence
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.wait()


# ------------------------------------------------------- rounds / source


def test_default_is_latest_round_and_round_selects_another(make_room):
    room = make_room(["a"])
    first = room.start()
    one = room.save(first, "a")
    room.finish(first)
    second = room.start()
    two = room.save(second, "a")
    room.finish(second)

    latest = room.compare()
    assert [g.number for g in latest.groups] == [2]
    assert latest.groups[0].rows[0].candidate_id == two["candidate_id"]
    assert latest.groups[0].starting_tree == "not_recorded"
    earlier = room.compare(round_number=1)
    assert earlier.groups[0].rows[0].candidate_id == one["candidate_id"]
    assert earlier.groups[0].starting_tree == "snapshot"
    with pytest.raises(RoomError, match=r"no round 7 \(rounds: 1, 2\)"):
        room.compare(round_number=7)
    assert "not recorded (this round predates lineage records)" in render_room_comparison(latest)


def test_all_rounds_groups_rounds_by_gate_profile(make_room):
    room = make_room(["a"])
    for gate in (_gate(("pytest -q", True)), _gate(("pytest -q", True)), None):
        rnd = room.start()
        room.save(rnd, "a", gate=gate)
        room.finish(rnd)
    rnd = room.start()
    room.save(rnd, "a", status=TaskStatus.FAILED)
    room.finish(rnd)
    cmp = room.compare(all_rounds=True)
    assert [g.number for g in cmp.groups] == [1, 2, 3, 4]
    assert list(cmp.cross_round) == [
        {"rounds": [1, 2], "gate_profile": "commands", "commands": ["pytest -q"], "reason": None},
        # A missing report establishes nothing about the round's settings.
        {"rounds": [3], "gate_profile": "undecidable", "commands": [], "reason": "no gate report recorded"},
        {
            "rounds": [4],
            "gate_profile": "undecidable",
            "commands": [],
            "reason": "no completed candidate with a usable record",
        },
    ]
    text = render_room_comparison(cmp)
    assert "rounds 1, 2: same commands: pytest -q" in text
    assert "round 3: cannot establish equality (no gate report recorded)" in text


def test_round_and_all_rounds_are_mutually_exclusive(make_room):
    room = make_room(["a"])
    with pytest.raises(ValueError):
        room.compare(round_number=1, all_rounds=True)


def test_room_without_rounds_renders_a_notice(make_room):
    cmp = make_room(["a"]).compare()
    assert cmp.groups == () and cmp.source_status == "not_recorded"
    assert "No rounds have run" in render_room_comparison(cmp)


def test_changed_source_is_an_apply_blocker(make_room):
    room = make_room(["a"])
    rnd = room.start()
    saved = room.save(rnd, "a")
    room.finish(rnd)
    cmp = room.compare(source_check=lambda recorded: recorded == "fp-2")
    assert cmp.source_status == "changed"
    assert _row(cmp, saved["candidate_id"]).apply_blockers == (
        "source changed since the room started",
    )


@pytest.mark.parametrize(
    "error", [WorkspaceError("fatal: not a git repository"), OSError("git missing")]
)
def test_source_check_failure_is_unavailable_never_current(make_room, error):
    room = make_room(["a"])
    rnd = room.start()
    saved = room.save(rnd, "a")
    room.finish(rnd)

    def check(recorded):
        raise error

    cmp = room.compare(source_check=check)
    assert cmp.source_status == "unavailable"
    assert str(error) in cmp.source_reason
    assert _row(cmp, saved["candidate_id"]).apply_blockers[0].startswith(
        "source check unavailable:"
    )
    assert "check unavailable" in render_room_comparison(cmp)


def test_selected_candidate_is_marked_as_a_human_choice(make_room):
    room = make_room(["a", "b"])
    rnd = room.start()
    chosen = room.save(rnd, "a")
    other = room.save(rnd, "b")
    room.finish(rnd)
    room.store.select_candidate(room.id, chosen["candidate_id"])
    cmp = room.compare()
    assert _row(cmp, chosen["candidate_id"]).selected is True
    assert _row(cmp, other["candidate_id"]).selected is False
    assert "[selected (human)]" in render_room_comparison(cmp)


def test_ineligible_candidate_names_why(make_room):
    room = make_room(["a"])
    rnd = room.start()
    saved = room.save(rnd, "a", patch="", files=())
    room.finish(rnd)
    row = _row(room.compare(), saved["candidate_id"])
    assert row.not_eligible_reason == "no patch captured"
    assert row.apply_blockers == ("not eligible: no patch captured",)


# ------------------------------------------------------------- files


def test_file_overlap_splits_common_only_and_partial(make_room):
    room = make_room(["a", "b", "c"])
    rnd = room.start()
    a = room.save(rnd, "a", files=("shared.py", "a.py", "ab.py"))
    b = room.save(rnd, "b", files=("shared.py", "ab.py"))
    c = room.save(rnd, "c", files=("shared.py", "c.py"))
    room.finish(rnd)
    cmp = room.compare()
    overlap = cmp.groups[0].overlap
    assert overlap.common == ("shared.py",)
    assert overlap.only == {
        a["candidate_id"]: ("a.py",),
        b["candidate_id"]: (),
        c["candidate_id"]: ("c.py",),
    }
    assert overlap.partial == {"ab.py": (a["candidate_id"], b["candidate_id"])}
    text = render_room_comparison(cmp)
    assert "common to all (1): shared.py" in text
    assert "changed by some, not all:\n      ab.py: " in text


def test_a_candidate_that_changed_nothing_counts_against_common(make_room):
    # "Common to all" must be literally true: a known-empty file set is in the
    # denominator, so one candidate that changed nothing empties the common set.
    room = make_room(["a", "b", "c"])
    rnd = room.start()
    a = room.save(rnd, "a", files=("shared.py",))
    b = room.save(rnd, "b", files=("shared.py",))
    c = room.save(rnd, "c", patch="", files=())
    room.finish(rnd)
    overlap = room.compare().groups[0].overlap
    assert overlap.common == ()
    assert overlap.no_changes == (c["candidate_id"],)
    assert overlap.partial == {"shared.py": (a["candidate_id"], b["candidate_id"])}


# ------------------------------------------------ redaction / terminal


def test_json_and_text_carry_no_bodies(make_room):
    room = make_room(["a", "b"])
    rnd = room.start()
    room.save(rnd, "a", gate=_gate(("pytest -q", True)))
    room.save(rnd, "b", status=TaskStatus.FAILED)
    room.finish(rnd)
    cmp = room.compare(all_rounds=True)
    data = comparison_to_dict(cmp)
    assert data["schema_version"] == 1 and data["kind"] == "syncmill.room-compare"
    blob = json.dumps(data) + render_room_comparison(cmp)
    for secret in ("SECRET-PROMPT", "SECRET-OUTPUT", "SECRET-PATCH", "SECRET-GATE"):
        assert secret not in blob


def test_untrusted_strings_cannot_drive_the_terminal_or_forge_lines(make_room):
    hostile = "x\x1b]52;c;AAAA\x07\x1b[2J\nforged: line"
    room = make_room(["a"])
    rnd = room.start()
    room.save(rnd, "a", files=(hostile,), gate=_gate((hostile, True)))
    room.finish(rnd)
    cmp = room.compare()
    text = render_room_comparison(cmp)
    assert "\x1b" not in text and "\x07" not in text
    assert not any(line.startswith("forged") for line in text.splitlines())
    assert "\\x1b]52" in text
    # JSON keeps the raw value (json.dumps escapes it on output).
    data = comparison_to_dict(cmp)
    assert data["rounds"][0]["candidates"][0]["files_changed"] == [hostile]
    assert "\x1b" not in json.dumps(data)


# ------------------------------------------- whole-record damage boundaries


def test_a_corrupt_candidate_row_degrades_only_that_row(make_room):
    room = make_room(["a", "b"])
    rnd = room.start()
    broken = room.save(rnd, "a")
    fine = room.save(rnd, "b")
    room.finish(rnd)
    room.store._conn.execute(
        "UPDATE candidates SET attempt='broken' WHERE id=?", (broken["candidate_id"],)
    )
    cmp = room.compare()
    row = _row(cmp, broken["candidate_id"])
    assert row.readable is False
    # The stored verdict survives and nothing is invented for the bad field.
    assert row.eligible is True and row.attempt is None
    assert row.unreadable_reason.startswith("candidate record unreadable:")
    assert row.apply_blockers[0].startswith("artifact unreadable:")
    assert _row(cmp, fine["candidate_id"]).readable is True
    data = comparison_to_dict(cmp)["rounds"][0]["candidates"]
    damaged = next(c for c in data if c["candidate_id"] == broken["candidate_id"])
    assert (damaged["attempt"], damaged["eligible"]) == (None, True)
    text = render_room_comparison(cmp)
    assert "candidate record unreadable" in text
    assert f"{broken['candidate_id']}  a (a) #?" in text
    assert "(None)" not in text


@pytest.mark.parametrize("bad", ["broken", 0, -1])
def test_a_damaged_round_is_listed_and_other_rounds_still_render(make_room, bad):
    room = make_room(["a"])
    for _ in range(3):
        rnd = room.start()
        room.save(rnd, "a")
        room.finish(rnd)
    second = room.store.list_rounds(room.id)[1]
    room.store._conn.execute(
        "UPDATE rounds SET number=? WHERE id=?", (bad, second["id"])
    )
    cmp = room.compare(all_rounds=True)
    assert [g.number for g in cmp.groups] == [1, 3]
    assert [d["round_id"] for d in cmp.damaged_rounds] == [second["id"]]
    # The default view picks the latest READABLE round, and still lists the damage.
    latest = room.compare()
    assert [g.number for g in latest.groups] == [3]
    assert latest.damaged_rounds == cmp.damaged_rounds
    assert f"Damaged round {second['id']}" in render_room_comparison(latest)
    assert comparison_to_dict(latest)["damaged_rounds"][0]["round_id"] == second["id"]


def test_a_zero_numbered_latest_round_is_reported_not_skipped_silently(make_room):
    room = make_room(["a"])
    for _ in range(3):
        rnd = room.start()
        room.save(rnd, "a")
        room.finish(rnd)
    third = room.store.list_rounds(room.id)[2]
    room.store._conn.execute("UPDATE rounds SET number=0 WHERE id=?", (third["id"],))
    cmp = room.compare()
    assert [g.number for g in cmp.groups] == [2]
    assert [d["round_id"] for d in cmp.damaged_rounds] == [third["id"]]
    assert "malformed round number 0" in render_room_comparison(cmp)


@pytest.mark.parametrize("damage", ["tamper", "delete"])
def test_output_file_damage_blocks_apply(make_room, damage):
    room = make_room(["a"])
    rnd = room.start()
    saved = room.save(rnd, "a")
    room.finish(rnd)
    output = Path(saved["artifact_path"]) / "output.txt"
    if damage == "tamper":
        output.write_bytes(output.read_bytes() + b"x")
    else:
        output.unlink()
    row = _row(room.compare(), saved["candidate_id"])
    assert row.readable is False
    assert row.apply_blockers[0].startswith("artifact unreadable:")


def test_gate_report_contradicting_its_own_checks_is_unrecognized(make_room):
    room = make_room(["a"])
    rnd = room.start()
    saved = room.save(rnd, "a", gate=_gate(("pytest -q", True)))
    room.finish(rnd)
    _edit_manifest(
        saved,
        gate=_gate_dict(True, ("pytest -q", False)),
    )
    gate = _row(room.compare(), saved["candidate_id"]).gate
    assert (gate.verdict, gate.reason) == ("unknown", "unrecognized record")


def test_recorded_base_commit_is_displayed(make_room):
    room = make_room(["a"])
    rnd = room.start()
    saved = room.save(rnd, "a")
    room.finish(rnd)
    cmp = room.compare()
    assert _row(cmp, saved["candidate_id"]).base_commit == "base"
    assert comparison_to_dict(cmp)["rounds"][0]["candidates"][0]["base_commit"] == "base"
    assert "base: base" in render_room_comparison(cmp)


# ---------------------------------------------- Details metadata (#172 PR 2)


def test_details_metadata_reaches_the_row_but_error_text_stays_out_of_json(make_room):
    room = make_room(["a"])
    rnd = room.start()
    saved = room.save(rnd, "a", gate=_gate(("pytest -q", True)))
    room.finish(rnd)
    _edit_manifest(saved, error="SECRET-ERROR quoting agent output", provider_session_id="sess-1")
    cmp = room.compare()
    row = _row(cmp, saved["candidate_id"])
    assert row.error == "SECRET-ERROR quoting agent output"
    assert row.provider_session_id == "sess-1"
    assert row.exit_code == 0 and row.output_bytes is not None
    assert row.output_sha256 == saved["output_sha256"]  # the SQLite-bound digest
    assert row.gate.checks[0].exit_code == 0
    data = comparison_to_dict(cmp)
    blob = json.dumps(data)
    assert "SECRET-ERROR" not in blob
    candidate = data["rounds"][0]["candidates"][0]
    assert candidate["provider_session_id"] == "sess-1"
    assert candidate["output"]["sha256"] == saved["output_sha256"]
    assert candidate["gate"]["checks"][0]["exit_code"] == 0


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1.0])
def test_malformed_check_durations_serialize_as_null(make_room, bad):
    room = make_room(["a"])
    rnd = room.start()
    saved = room.save(rnd, "a", gate=_gate(("pytest -q", True)))
    room.finish(rnd)
    gate = _gate_dict(True, ("pytest -q", True))
    gate["checks"][0]["duration_seconds"] = bad
    path = Path(saved["artifact_path"]) / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["gate"] = gate
    path.write_text(json.dumps(data), encoding="utf-8")  # NaN/Infinity tokens
    cmp = room.compare()
    check = _row(cmp, saved["candidate_id"]).gate.checks[0]
    assert check.duration_seconds is None
    json.dumps(comparison_to_dict(cmp), allow_nan=False)  # strict JSON holds


# ------------------------------------------ selection integrity (#172 PR 3)


def _selected_room(make_room):
    room = make_room(["a", "b"])
    rnd = room.start()
    chosen = room.save(rnd, "a")
    other = room.save(rnd, "b")
    room.finish(rnd)
    return room, chosen, other


def _selection_events(room) -> list[dict]:
    return [e for e in room.store.events(room.id) if e["kind"] == "candidate.selected"]


def _set_selection_json(room, value) -> None:
    with room.store._tx() as conn:
        conn.execute("UPDATE rooms SET selection_json=? WHERE id=?", (value, room.id))


def _damage_patch(manifest):
    (Path(manifest["artifact_path"]) / "candidate.patch").write_bytes(b"tampered")


def _damage_output(manifest):
    (Path(manifest["artifact_path"]) / "output.txt").write_bytes(b"tampered")


def _damage_manifest_missing(manifest):
    (Path(manifest["artifact_path"]) / "manifest.json").unlink()


def _damage_manifest_binding(manifest):
    _edit_manifest(manifest, member_id="someone-else")


def _damage_patch_missing(manifest):
    (Path(manifest["artifact_path"]) / "candidate.patch").unlink()


@pytest.mark.parametrize(
    "damage",
    [
        _damage_patch,
        _damage_output,
        _damage_manifest_missing,
        _damage_manifest_binding,
        _damage_patch_missing,
    ],
)
def test_select_refuses_a_damaged_artifact_and_changes_nothing(make_room, damage):
    room, chosen, _ = _selected_room(make_room)
    before = room.store.get_room(room.id)
    damage(chosen)
    with pytest.raises(RoomError, match="corrupt candidate artifact|mismatch"):
        room.store.select_candidate(room.id, chosen["candidate_id"])
    after = room.store.get_room(room.id)
    assert after["revision"] == before["revision"]
    assert after["state"] == "awaiting_decision"
    assert after["selected_candidate_id"] is None
    assert after["selection_json"] is None
    assert _selection_events(room) == []


def test_cheap_checks_keep_their_precedence_over_artifact_damage(make_room):
    room, chosen, _ = _selected_room(make_room)
    _damage_patch(chosen)
    # Wrong digest is reported as such, before anything is streamed.
    with pytest.raises(RoomError, match="differs from the one you reviewed"):
        room.store.select_candidate(
            room.id, chosen["candidate_id"], expected_patch_sha256="0" * 64
        )
    with pytest.raises(RoomError, match="review the candidate again"):
        room.store.select_candidate(room.id, chosen["candidate_id"], expected_revision=0)


def test_cheap_checks_run_before_the_artifact_is_streamed(make_room, monkeypatch):
    room, chosen, _ = _selected_room(make_room)
    streamed: list[str] = []
    monkeypatch.setattr(
        room.store, "verify_candidate_artifact", lambda cid: streamed.append(cid)
    )
    with pytest.raises(RoomError, match="differs from the one you reviewed"):
        room.store.select_candidate(
            room.id, chosen["candidate_id"], expected_patch_sha256="0" * 64
        )
    assert streamed == []


def test_expected_digest_must_match_the_row_digest(make_room):
    room, chosen, _ = _selected_room(make_room)
    with pytest.raises(RoomError, match="differs from the one you reviewed"):
        room.store.select_candidate(
            room.id, chosen["candidate_id"], expected_patch_sha256="f" * 64
        )
    room.store.select_candidate(
        room.id, chosen["candidate_id"], expected_patch_sha256=chosen["patch_sha256"]
    )
    assert room.store.get_room(room.id)["selected_candidate_id"] == chosen["candidate_id"]


def test_checks_run_again_inside_the_transaction(make_room, monkeypatch):
    room, chosen, other = _selected_room(make_room)
    revision = room.store.get_room(room.id)["revision"]
    original = room.store.verify_candidate_artifact

    def verify_then_race(candidate_id):
        result = original(candidate_id)
        # Another surface selects between the unlocked checks and the CAS.
        RoomStore(room.store.root).select_candidate(room.id, other["candidate_id"])
        return result

    monkeypatch.setattr(room.store, "verify_candidate_artifact", verify_then_race)
    with pytest.raises(RoomError, match="review the candidate again"):
        room.store.select_candidate(
            room.id, chosen["candidate_id"], expected_revision=revision
        )
    assert room.store.get_room(room.id)["selected_candidate_id"] == other["candidate_id"]


def test_a_verified_digest_that_disagrees_with_the_row_is_refused(make_room, monkeypatch):
    room, chosen, _ = _selected_room(make_room)
    monkeypatch.setattr(
        room.store,
        "verify_candidate_artifact",
        lambda cid: {"patch_sha256": "0" * 64, "output_sha256": chosen["output_sha256"]},
    )
    with pytest.raises(RoomError, match="changed during verification"):
        room.store.select_candidate(room.id, chosen["candidate_id"])
    assert room.store.get_room(room.id)["selection_json"] is None


def test_selection_record_binds_candidate_digests_and_revisions(make_room):
    room, chosen, other = _selected_room(make_room)
    revision = room.store.get_room(room.id)["revision"]
    selected = room.store.select_candidate(
        room.id,
        chosen["candidate_id"],
        expected_revision=revision,
        rationale="  smaller diff\n\tkeeps the API  ",
        surface="cli",
    )
    record = json.loads(selected["selection_json"])
    assert record == {
        "schema_version": 1,
        "candidate_id": chosen["candidate_id"],
        "patch_sha256": chosen["patch_sha256"],
        "output_sha256": chosen["output_sha256"],
        "confirmed_revision": revision,
        "revision": selected["revision"],
        "rationale": "smaller diff\n\tkeeps the API",
        "surface": "cli",
        "selected_at": record["selected_at"],
    }
    assert selected["revision"] == revision + 1
    event = _selection_events(room)[-1]["payload"]
    assert event == {
        "candidate_id": chosen["candidate_id"],
        "patch_sha256": chosen["patch_sha256"],
        "confirmed_revision": revision,
        "revision": revision + 1,
        "rationale": "smaller diff\n\tkeeps the API",
        "surface": "cli",
    }

    # Without an expected revision nothing is recorded as confirmed; a
    # re-selection replaces the current record and keeps the history.
    again = room.store.select_candidate(room.id, other["candidate_id"])
    record = json.loads(again["selection_json"])
    assert record["candidate_id"] == other["candidate_id"]
    assert record["confirmed_revision"] is None
    assert record["rationale"] is None
    assert record["surface"] == "api"
    assert [e["payload"]["candidate_id"] for e in _selection_events(room)] == [
        chosen["candidate_id"],
        other["candidate_id"],
    ]


@pytest.mark.parametrize(
    "rationale, match",
    [
        ("x" * 2001, "limit is 2000"),
        ("é" * 1001, "limit is 2000"),
        ("ok\x1b[2J", "control characters"),
        ("ok\rforged", "control characters"),
        ("ok\x85inner", "control characters"),
        # str.strip() would drop these from the ends; they are refused instead.
        ("\rwhy\r", "control characters"),
        ("\x85why\x85", "control characters"),
        ("\x1c", "control characters"),
        ("why\x1f", "control characters"),
        ("ok\udcff", "not valid UTF-8"),
        (42, "must be text"),
    ],
)
def test_invalid_rationale_is_refused(make_room, rationale, match):
    room, chosen, _ = _selected_room(make_room)
    with pytest.raises(RoomError, match=match):
        room.store.select_candidate(room.id, chosen["candidate_id"], rationale=rationale)
    assert room.store.get_room(room.id)["selection_json"] is None


@pytest.mark.parametrize("blank", ["", "   \n\t "])
def test_blank_rationale_records_none(make_room, blank):
    room, chosen, _ = _selected_room(make_room)
    selected = room.store.select_candidate(room.id, chosen["candidate_id"], rationale=blank)
    assert json.loads(selected["selection_json"])["rationale"] is None


def test_rationale_at_the_byte_limit_is_accepted(make_room):
    room, chosen, _ = _selected_room(make_room)
    text = "é" * 1000  # 2000 bytes
    selected = room.store.select_candidate(room.id, chosen["candidate_id"], rationale=text)
    assert json.loads(selected["selection_json"])["rationale"] == text


def test_unknown_selection_surface_is_refused(make_room):
    room, chosen, _ = _selected_room(make_room)
    with pytest.raises(RoomError, match="unknown selection surface"):
        room.store.select_candidate(room.id, chosen["candidate_id"], surface="web")


def test_selection_column_migrates_onto_an_old_database(tmp_path):
    import sqlite3

    root = tmp_path / "rooms"
    seed = RoomStore(root)
    db = seed.db_path
    seed.close()
    conn = sqlite3.connect(db)
    conn.execute("ALTER TABLE rooms DROP COLUMN selection_json")
    conn.commit()
    conn.close()
    store = RoomStore(root)
    try:
        columns = {r["name"] for r in store._conn.execute("PRAGMA table_info(rooms)")}
        assert "selection_json" in columns
    finally:
        store.close()


# ------------------------------------------------ selection in the read model


def _bound_record(room) -> dict:
    return json.loads(room.store.get_room(room.id)["selection_json"])


def test_bound_selection_reaches_json_and_text(make_room):
    room, chosen, _ = _selected_room(make_room)
    revision = room.store.get_room(room.id)["revision"]
    room.store.select_candidate(
        room.id, chosen["candidate_id"], expected_revision=revision,
        rationale="line one\nline two", surface="tui",
    )
    cmp = room.compare()
    assert cmp.selection.status == "bound"
    data = comparison_to_dict(cmp)["room"]["selection"]
    assert data == {
        "status": "bound",
        "candidate_id": chosen["candidate_id"],
        "reason": None,
        "patch_sha256": chosen["patch_sha256"],
        "confirmed_revision": revision,
        "revision": revision + 1,
        "rationale": "line one\nline two",
        "surface": "tui",
        "selected_at": data["selected_at"],
    }
    text = render_room_comparison(cmp)
    assert f"revision {revision} confirmed; recorded as revision {revision + 1} via TUI" in text
    assert "    line one\n    line two" in text
    assert "selection record inconsistent" not in text
    assert not any(
        b.startswith("selection record") for b in _row(cmp, chosen["candidate_id"]).apply_blockers
    )


def test_no_selection_reads_none(make_room):
    room, _, _ = _selected_room(make_room)
    cmp = room.compare()
    assert cmp.selection is None
    assert comparison_to_dict(cmp)["room"]["selection"] is None
    assert "Selected: none" in render_room_comparison(cmp)


def test_a_selection_without_a_record_reads_not_recorded(make_room):
    room, chosen, _ = _selected_room(make_room)
    room.store.select_candidate(room.id, chosen["candidate_id"])
    _set_selection_json(room, None)  # a selection made before records existed
    cmp = room.compare()
    assert cmp.selection.status == "not_recorded"
    assert cmp.selection.candidate_id == chosen["candidate_id"]
    assert "not recorded (selected before records were kept)" in render_room_comparison(cmp)
    assert not any(
        b.startswith("selection record") for b in _row(cmp, chosen["candidate_id"]).apply_blockers
    )


def _mutations():
    def edit(**changes):
        return lambda record: {**record, **changes}

    def drop(key):
        return lambda record: {k: v for k, v in record.items() if k != key}

    return {
        "schema_version": edit(schema_version=2),
        "schema_version_bool": edit(schema_version=True),
        "candidate": edit(candidate_id="other"),
        "patch_digest": edit(patch_sha256="0" * 64),
        "output_digest": edit(output_sha256="0" * 64),
        "revision_type": edit(revision="3"),
        "revision_zero": edit(revision=0),
        "confirmed_gap": lambda r: {**r, "confirmed_revision": r["revision"] - 2},
        "confirmed_type": edit(confirmed_revision=1.0),
        "confirmed_missing": drop("confirmed_revision"),
        "rationale_missing": drop("rationale"),
        "rationale_unstripped": edit(rationale=" padded "),
        "rationale_control": edit(rationale="bad\x1b"),
        "surface": edit(surface="web"),
        "surface_list": edit(surface=[]),
        "surface_dict": edit(surface={}),
        "selected_at": drop("selected_at"),
    }


@pytest.mark.parametrize("name", sorted(_mutations()))
def test_every_record_violation_reads_mismatch_and_blocks_apply(make_room, name):
    room, chosen, _ = _selected_room(make_room)
    revision = room.store.get_room(room.id)["revision"]
    room.store.select_candidate(
        room.id, chosen["candidate_id"], expected_revision=revision, rationale="why"
    )
    _set_selection_json(room, json.dumps(_mutations()[name](_bound_record(room))))
    cmp = room.compare()
    assert cmp.selection.status == "mismatch", name
    assert cmp.selection.patch_sha256 is None  # a mismatched record is not believed
    assert cmp.selection.rationale is None
    blockers = _row(cmp, chosen["candidate_id"]).apply_blockers
    assert any(b.startswith("selection record inconsistent") for b in blockers)
    assert "INCONSISTENT" in render_room_comparison(cmp)


@pytest.mark.parametrize("raw", ["not json", "[1]", '"text"', "[" * 100_000])
def test_unparseable_records_read_mismatch(make_room, raw):
    room, chosen, _ = _selected_room(make_room)
    room.store.select_candidate(room.id, chosen["candidate_id"])
    _set_selection_json(room, raw)
    assert room.compare().selection.status == "mismatch"


def test_a_record_without_a_selected_candidate_reads_mismatch(make_room):
    room, chosen, _ = _selected_room(make_room)
    room.store.select_candidate(room.id, chosen["candidate_id"])
    record = room.store.get_room(room.id)["selection_json"]
    with room.store._tx() as conn:
        conn.execute(
            "UPDATE rooms SET selected_candidate_id=NULL WHERE id=?", (room.id,)
        )
    assert room.store.get_room(room.id)["selection_json"] == record
    cmp = room.compare()
    assert cmp.selection.status == "mismatch"
    assert cmp.selection.candidate_id is None


def test_hostile_rationale_cannot_drive_the_terminal(make_room):
    room, chosen, _ = _selected_room(make_room)
    hostile = "fine\u202eevil\nforged: line"
    room.store.select_candidate(room.id, chosen["candidate_id"], rationale=hostile)
    text = render_room_comparison(room.compare())
    assert "\u202e" not in text
    assert "\\u202e" in text
    assert not any(line.startswith("forged") for line in text.splitlines())


def test_selection_shows_in_compare_table_and_only_the_selected_details(make_room):
    from syncmill.room_compare import render_round_table
    from syncmill.tui_collaboration import render_candidate_details

    room, chosen, other = _selected_room(make_room)
    room.store.select_candidate(room.id, chosen["candidate_id"], rationale="why this")
    cmp = room.compare()
    table = render_round_table(cmp, 1)
    assert f"Selected: {chosen['candidate_id']} (human)" in table
    assert "    why this" in table
    selected = render_candidate_details(
        _row(cmp, chosen["candidate_id"]), round_number=1, selection=cmp.selection
    )
    assert "    why this" in selected
    unselected = render_candidate_details(
        _row(cmp, other["candidate_id"]), round_number=1, selection=cmp.selection
    )
    assert "why this" not in unselected and "Selected:" not in unselected


_UUID = __import__("re").compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)
_ISO_TIME = __import__("re").compile(r"\d{4}-\d{2}-\d{2}T[0-9:.]+\+00:00")
_PRE_PR3_GOLDEN = Path(__file__).parent / "fixtures" / "room_compare" / "pre_pr3.json"


def _normalize_ids(doc):
    """Replace uuids (numbered by first appearance) and timestamps, so a
    document of freshly created rooms can equal a fixed fixture."""
    names: dict[str, str] = {}

    def walk(value):
        if isinstance(value, dict):
            return {walk(k): walk(v) for k, v in value.items()}
        if isinstance(value, list):
            return [walk(v) for v in value]
        if isinstance(value, str):
            value = _UUID.sub(lambda m: names.setdefault(m[0], f"<id-{len(names)}>"), value)
            return _ISO_TIME.sub("<time>", value)
        return value

    return walk(doc)


def _golden_comparison(room):
    rnd = room.start()
    chosen = room.save(
        rnd, "a", gate=_gate(("pytest -q", True)),
        usage=TokenUsage(total_input_tokens=100, output_tokens=20),
    )
    room.save(rnd, "b", status=TaskStatus.FAILED)
    room.finish(rnd)
    second = room.start()
    room.save(second, "a", files=("a.py", "b.py"))
    room.finish(second)
    room.store.select_candidate(room.id, chosen["candidate_id"], rationale="why")
    return room.compare(all_rounds=True)


def _strip_pr4_keys(data: dict) -> list:
    """Remove the round-provenance (#187) and conversation (#188) additive
    keys; return them for inspection."""
    removed = [data.pop("cross_round_settings")]
    for group in data["rounds"]:
        removed.append(
            (group.pop("lineage"), group.pop("gate_settings"), group.pop("conversation"))
        )
        for candidate in group["candidates"]:
            removed.append(candidate.pop("starts_from"))
            removed.append(candidate.pop("conversation"))
    return removed


def test_json_is_the_pre_pr3_document_plus_additive_keys(make_room):
    """Values and types, not only key sets: drop `room.selection` (PR 3),
    `room.outcome` and `room.goal` (#174) and the round provenance keys (PR 4) and the document equals the one the PR 2
    serializer produced for the same room (fixture generated with
    `comparison_to_dict` at 7d73955)."""
    data = comparison_to_dict(_golden_comparison(make_room(["a", "b"])))
    assert data["room"].pop("selection")["status"] == "bound"
    # #174: the human outcome is additive too; this room is selected only.
    assert data["room"].pop("outcome")["status"] == "selected_not_applied"
    # #174: the room goal is additive; a room created without one reads null.
    assert data["room"].pop("goal") is None
    settings, *per_round = _strip_pr4_keys(data)
    # A legacy room: every round reads not_recorded, nothing is grouped.
    assert [entry["settings"] for entry in settings] == ["undecidable", "undecidable"]
    for item in per_round:
        if isinstance(item, tuple):
            assert [part["status"] for part in item] == ["not_recorded"] * 3
        else:
            assert item is None
    expected = json.loads(_PRE_PR3_GOLDEN.read_text(encoding="utf-8"))
    assert _normalize_ids(data) == expected


def _reselect_after_commit(monkeypatch, store_root, room_id, other_id):
    """Once, right after a transaction commits, select `other_id` from a
    second connection — the window between COMMIT and any later reread."""
    from contextlib import contextmanager

    original = RoomStore._tx
    state = {"done": False}

    @contextmanager
    def racing_tx(self):
        with original(self) as conn:
            yield conn
        if not state["done"]:
            state["done"] = True
            racer = RoomStore(store_root)
            try:
                racer.select_candidate(room_id, other_id)
            finally:
                racer.close()

    monkeypatch.setattr(RoomStore, "_tx", racing_tx)
    return state


def test_select_returns_the_room_as_its_own_transaction_committed_it(
    make_room, monkeypatch
):
    room, chosen, other = _selected_room(make_room)
    state = _reselect_after_commit(
        monkeypatch, room.store.root, room.id, other["candidate_id"]
    )
    selected = room.store.select_candidate(room.id, chosen["candidate_id"])
    assert state["done"]
    record = json.loads(selected["selection_json"])
    assert selected["selected_candidate_id"] == chosen["candidate_id"]
    assert record["candidate_id"] == chosen["candidate_id"]
    assert record["patch_sha256"] == chosen["patch_sha256"]
    # The race really happened: the store now holds the other selection.
    assert room.store.get_room(room.id)["selected_candidate_id"] == other["candidate_id"]


# ------------------------------------------------------ review export (PR 3b)

from markdown_it import MarkdownIt  # noqa: E402

from syncmill.room_compare import REVIEW_FOOTER, render_review_markdown  # noqa: E402

_GENERATED = "2026-10-18T00:00:00+00:00"

#: Each value would form structure if it reached the Markdown unescaped:
#: a setext heading, autolinks (URL, www, e-mail), a table row with a link and
#: HTML, an ATX heading, a list item, and a backtick run longer than a fence.
_INJECTED = {
    "member_a": "www.x.com",
    "member_b": "| a | [x](http://e) <b>",
    "files": ("reviewed title\n===", "https://x.invalid", "a@b.com", "# h", "- item"),
    "commands": ("pytest ``````", "<b>x</b> [y](http://e)"),
    "rationale": "reviewed title\n===\n\n\n| a | [x](http://e) <b>\n# h\n- item\nhttps://x.invalid\n``````",
}
_BENIGN = {
    "member_a": "alpha",
    "member_b": "beta",
    "files": ("one.py", "two.py", "three.py", "four.py", "five.py"),
    "commands": ("pytest", "ruff check"),
    "rationale": "plain\nreason\n\n\nhere\nmore\nlines\nend\nok",
}


def _review_room(make_room, texts):
    a, b = texts["member_a"], texts["member_b"]
    room = make_room([a, b])
    rnd = room.start(
        provenance={
            "schema_version": 1,
            "requested_lineage": "continue-own",
            "tree": {"kind": "snapshot"},
            "gate": {"kind": "commands", "commands": list(texts["commands"]), "timeout_seconds": 9},
        }
    )
    checks = [(c, True) for c in texts["commands"]]
    chosen = room.save(rnd, a, files=texts["files"], gate=_gate(*checks))
    room.save(rnd, b, files=texts["files"][:1], gate=_gate(*checks))
    room.finish(rnd)
    room.store.select_candidate(
        room.id, chosen["candidate_id"], rationale=texts["rationale"]
    )
    return room


def _md_tokens(text: str):
    return MarkdownIt("gfm-like").parse(text)


def _assert_inline_plain(tokens) -> None:
    """Inline values stay plain text: no link, autolink, HTML or emphasis."""
    for token in tokens:
        assert not token.type.startswith("html"), token
        for child in token.children or ():
            assert child.type == "text", (child.type, child.content)


def test_review_markdown_injected_text_forms_no_structure(make_room):
    benign = render_review_markdown(
        _review_room(make_room, _BENIGN).compare(), generated_at=_GENERATED
    )
    injected = render_review_markdown(
        _review_room(make_room, _INJECTED).compare(), generated_at=_GENERATED
    )
    benign_tokens, injected_tokens = _md_tokens(benign), _md_tokens(injected)
    # Same block structure token for token: no injected value opened a
    # heading, list, table, paragraph or code block of its own.
    assert [t.type for t in injected_tokens] == [t.type for t in benign_tokens]
    _assert_inline_plain(injected_tokens)
    # The free text survives literally inside its fences.
    fences = [t.content for t in injected_tokens if t.type == "fence"]
    assert _INJECTED["rationale"] + "\n" in fences
    assert any("  reviewed title\\x0a===\n" in f for f in fences)
    assert any("2: <b>x</b> [y](http://e)\n" in f for f in fences)
    # And the inline ids render back to their stored text.
    cells = [t.content for t in injected_tokens if t.type == "inline"]
    assert "| a | [x](http://e) <b>" in [
        MarkdownIt("gfm-like").renderInline(c).replace("&lt;", "<").replace("&gt;", ">")
        for c in cells
    ]


def test_review_markdown_fence_outlasts_the_longest_backtick_run(make_room):
    room = make_room(["a"])
    rnd = room.start()
    saved = room.save(rnd, "a", gate=_gate(("x ```````` y", True)))
    room.finish(rnd)
    room.store.select_candidate(room.id, saved["candidate_id"], rationale="ok")
    text = render_review_markdown(room.compare(), generated_at=_GENERATED)
    fences = [t for t in _md_tokens(text) if t.type == "fence"]
    assert any(t.content == "1: x ```````` y\n" and t.markup == "`" * 9 for t in fences)
    assert text.rstrip("\n").endswith(REVIEW_FOOTER)


def test_review_markdown_carries_the_comparison_qualifications(make_room):
    room = make_room(["a", "b"])
    first = room.start()
    room.save(first, "a", gate=_gate(("pytest", True), ("ruff", False)))
    room.store.set_member_state(first["id"], "b", "failed")
    room.finish(first)
    second = room.start()
    room.save(second, "a", gate=_gate(("pytest", True), ("ruff", True)))
    room.save(second, "b", gate=None)
    room.finish(second)
    text = render_review_markdown(room.compare(all_rounds=True), generated_at=_GENERATED)
    tokens = _md_tokens(text)
    paragraphs = [t.content for t in tokens if t.type == "inline"]
    assert "Starting tree: snapshot" in paragraphs
    assert "Starting tree: not recorded \\(this round predates lineage records\\)" in paragraphs
    assert "Gate settings: not recorded \\(timeout not recorded\\)" in paragraphs
    assert "Gate reports: commands (timeout not recorded):" in paragraphs
    [across] = [
        t.content.splitlines() for t in tokens
        if t.type == "fence" and t.content.startswith("recorded gate settings:")
    ]
    assert across[1:3] == [
        "  round 1: cannot establish equality (gate settings not recorded)",
        "  round 2: cannot establish equality (gate settings not recorded)",
    ]
    assert "gate commands observed in reports (reports carry no timeout):" in across
    assert "  round 2: not recorded (this round predates lineage records)" in across
    headings = [
        tokens[i + 1].content for i, t in enumerate(tokens) if t.type == "heading_open"
    ]
    assert "Round 1 of 2 (complete)" in headings
    assert "Round 2 of 2 (complete)" in headings
    assert "Across rounds" in headings
    # Every individual check, with its result, not just the verdict.
    rows = _table_rows(tokens)
    assert ["2", "fail", "1", "0\\.0s"] in rows
    assert ["2", "pass", "0", "0\\.0s"] in rows
    # The member that retained no candidate is listed with its evidence.
    assert ["b", "b", "no candidate retained"] in rows
    assert paragraphs[-1] == REVIEW_FOOTER
    # Per candidate: the ineligible one names its reason and its blocker, and
    # never reads "none known"; the eligible one reads "none known".
    cmp = room.compare(all_rounds=True)
    sections = _candidate_sections(tokens)
    for group in cmp.groups:
        for row in group.rows:
            section = sections[_escaped(row.candidate_id)]
            if row.eligible:
                assert ("inline", "Eligible: yes") in section
                assert ("inline", _NONE_KNOWN) in section
                continue
            assert _after(section, "Eligible: no, reason:") == row.not_eligible_reason + "\n"
            assert _after(section, "Apply blockers:") == "".join(
                b + "\n" for b in row.apply_blockers
            )
            assert row.apply_blockers
            assert ("inline", _NONE_KNOWN) not in section
    assert any(not row.eligible for g in cmp.groups for row in g.rows)


_NONE_KNOWN = "Apply blockers: none known (select/apply still revalidate)"


def _escaped(value: str) -> str:
    return "".join("\\" + c if not c.isalnum() else c for c in value)


def _candidate_sections(tokens) -> dict[str, list[tuple[str, str]]]:
    """Each candidate's own blocks, from its heading to the next heading, as
    (kind, content) pairs of inline paragraphs and fences."""
    sections: dict[str, list[tuple[str, str]]] = {}
    current = None
    for i, token in enumerate(tokens):
        if token.type == "heading_open":
            title = tokens[i + 1].content
            current = (
                sections.setdefault(title.removeprefix("Candidate "), [])
                if token.tag == "h3"
                else None
            )
        elif current is not None and token.type == "fence":
            current.append(("fence", token.content))
        elif (
            current is not None
            and token.type == "inline"
            and tokens[i - 1].type == "paragraph_open"
        ):
            current.append(("inline", token.content))
    return sections


def _after(section: list[tuple[str, str]], label: str) -> str:
    """The fence that directly follows the paragraph ``label``."""
    index = section.index(("inline", label))
    kind, content = section[index + 1]
    assert kind == "fence", section[index + 1]
    return content


def test_review_markdown_unreadable_candidate_keeps_its_reason(make_room):
    room = make_room(["a"])
    rnd = room.start()
    saved = room.save(rnd, "a", gate=_gate(("pytest", True)))
    room.finish(rnd)
    _damage_patch(saved)
    cmp = room.compare()
    [row] = cmp.groups[0].rows
    assert not row.readable and row.unreadable_reason and row.apply_blockers
    tokens = _md_tokens(render_review_markdown(cmp, generated_at=_GENERATED))
    section = _candidate_sections(tokens)[_escaped(row.candidate_id)]
    assert _after(section, "Unreadable, reason:") == row.unreadable_reason + "\n"
    assert _after(section, "Apply blockers:") == "".join(b + "\n" for b in row.apply_blockers)
    assert ["Readable", "no"] in _table_rows(tokens)
    assert ("inline", _NONE_KNOWN) not in section


def _table_rows(tokens) -> list[list[str]]:
    rows, current = [], None
    for i, token in enumerate(tokens):
        if token.type == "tr_open":
            current = []
        elif token.type in ("td_open", "th_open"):
            current.append(tokens[i + 1].content)
        elif token.type == "tr_close":
            rows.append(current)
    return rows


def test_review_markdown_caps_file_lists(make_room, monkeypatch):
    monkeypatch.setattr(room_compare, "TABLE_FILE_CAP", 2)
    room = make_room(["a"])
    rnd = room.start()
    room.save(rnd, "a", files=("f1", "f2", "f3"))
    room.finish(rnd)
    fences = [
        t.content
        for t in _md_tokens(render_review_markdown(room.compare(), generated_at=_GENERATED))
        if t.type == "fence"
    ]
    [files] = [f for f in fences if f.startswith("only ")]
    assert files.splitlines()[1:] == ["  f1", "  f2", "  ... 1 more"]


def test_review_markdown_source_failure_reason_is_fenced(make_room):
    room = make_room(["a"])
    rnd = room.start()
    room.save(rnd, "a")
    room.finish(rnd)

    def check(recorded):
        raise OSError("git said\n# forged https://x.invalid")

    tokens = _md_tokens(
        render_review_markdown(room.compare(source_check=check), generated_at=_GENERATED)
    )
    assert ["Source", "check unavailable"] in _table_rows(tokens)
    _assert_inline_plain(tokens)
    assert [t.type for t in tokens].count("heading_open") == 5  # title, selection, outcome, round, candidate
    assert any(
        t.type == "fence" and "# forged https://x.invalid" in t.content for t in tokens
    )


def test_review_markdown_is_body_free(make_room):
    room = make_room(["a", "b"])
    rnd = room.start()
    room.save(rnd, "a", gate=_gate(("pytest", True)))
    room.save(rnd, "b", status=TaskStatus.FAILED)
    room.finish(rnd)
    text = render_review_markdown(room.compare(all_rounds=True), generated_at=_GENERATED)
    for secret in ("SECRET-PROMPT", "SECRET-OUTPUT", "SECRET-PATCH", "SECRET-GATE"):
        assert secret not in text


# ------------------------------------------------- round provenance (PR 4)

_GATE_PYTEST = {"kind": "commands", "commands": ["pytest"], "timeout_seconds": 5}


def _prov(tree: dict | None = None, *, lineage="continue-own", gate=None, version=2) -> dict:
    """A round provenance record as the writer makes it: v2 commands gates
    carry ``env_allowlist`` (None unless the case sets it); v1 never does."""
    gate = dict(gate or {"kind": "none"})
    if gate["kind"] == "commands":
        if version >= 2:
            gate.setdefault("env_allowlist", None)
        else:
            gate.pop("env_allowlist", None)
    return {
        "schema_version": version,
        "requested_lineage": lineage,
        "tree": tree or {"kind": "snapshot"},
        "gate": gate,
    }


def _continued(previous: dict[str, dict], number: int) -> dict:
    return {
        "kind": "continued",
        "members": {
            member: {"parent_candidate_id": saved["candidate_id"], "parent_round_number": number}
            for member, saved in previous.items()
        },
    }


def _recorded_room(make_room):
    """Round 1 snapshot, round 2 continued, round 3 branch-from, round 4 a
    longer timeout — all with recorded provenance."""
    room = make_room(["a", "b"])
    r1 = room.start(provenance=_prov(gate=_GATE_PYTEST))
    first = {m: room.save(r1, m, gate=_gate(("pytest", True))) for m in ("a", "b")}
    room.finish(r1)
    r2 = room.start(provenance=_prov(_continued(first, 1), gate=_GATE_PYTEST))
    second = {m: room.save(r2, m, gate=_gate(("pytest", True))) for m in ("a", "b")}
    room.finish(r2)
    base = second["a"]
    branch = {
        "kind": "branch",
        "base_candidate_id": base["candidate_id"],
        "base_patch_sha256": base["patch_sha256"],
        "base_round_number": 2,
    }
    r3 = room.start(provenance=_prov(branch, lineage="branch-from", gate=_GATE_PYTEST))
    for m in ("a", "b"):
        room.save(r3, m, gate=_gate(("pytest", True)))
    room.finish(r3)
    r4 = room.start(
        provenance=_prov(
            lineage="fresh", gate={**_GATE_PYTEST, "timeout_seconds": 50}
        )
    )
    for m in ("a", "b"):
        room.save(r4, m, gate=_gate(("pytest", True)))
    room.finish(r4)
    return room, first, base


def test_recorded_provenance_leaves_every_v1_field_unchanged(make_room):
    room, _, _ = _recorded_room(make_room)
    recorded = comparison_to_dict(room.compare(all_rounds=True))
    with room.store._tx() as conn:
        conn.execute(
            "UPDATE rounds SET provenance_json=NULL, conversation_json=NULL WHERE room_id=?",
            (room.id,),
        )
    legacy = comparison_to_dict(room.compare(all_rounds=True))
    _strip_pr4_keys(recorded)
    _strip_pr4_keys(legacy)
    assert recorded == legacy


def test_recorded_lineage_reaches_the_round_and_each_candidate(make_room):
    room, first, base = _recorded_room(make_room)
    cmp = room.compare(all_rounds=True)
    data = comparison_to_dict(cmp)
    r1, r2, r3, r4 = data["rounds"]
    assert r1["lineage"]["tree"] == "snapshot" and r1["lineage"]["requested"] == "continue-own"
    assert r2["lineage"]["tree"] == "continued"
    assert r2["lineage"]["members"] == {
        m: {"parent_candidate_id": first[m]["candidate_id"], "parent_round_number": 1}
        for m in ("a", "b")
    }
    by_member = {c["member_id"]: c["starts_from"] for c in r2["candidates"]}
    assert by_member == {
        m: {
            "kind": "continued",
            "parent_candidate_id": first[m]["candidate_id"],
            "parent_round_number": 1,
        }
        for m in ("a", "b")
    }
    assert r3["lineage"]["tree"] == "branch"
    assert r3["lineage"]["base_candidate_id"] == base["candidate_id"]
    assert r3["lineage"]["base_patch_sha256"] == base["patch_sha256"]
    assert {c["starts_from"]["kind"] for c in r3["candidates"]} == {"branch"}
    assert r4["lineage"]["requested"] == "fresh"
    # The v1 field keeps its old meaning even for recorded rounds.
    assert [r["starting_tree"] for r in data["rounds"]] == [
        "snapshot", "not_recorded", "not_recorded", "not_recorded"
    ]


def test_cross_round_settings_group_only_equal_recorded_settings(make_room):
    room, _, _ = _recorded_room(make_room)
    r5 = room.start()  # a legacy round: no record
    room.save(r5, "a", gate=_gate(("pytest", True)))
    room.save(r5, "b", gate=_gate(("pytest", True)))
    room.finish(r5)
    entries = comparison_to_dict(room.compare(all_rounds=True))["cross_round_settings"]
    assert entries == [
        {"rounds": [1, 2, 3], "settings": "commands", "commands": ["pytest"],
         "timeout_seconds": 5, "env_allowlist_status": "recorded",
         "env_allowlist": None, "reason": None, "contradicted_rounds": [],
         "indeterminate_rounds": []},
        {"rounds": [4], "settings": "commands", "commands": ["pytest"],
         "timeout_seconds": 50, "env_allowlist_status": "recorded",
         "env_allowlist": None, "reason": None, "contradicted_rounds": [],
         "indeterminate_rounds": []},
        {"rounds": [5], "settings": "undecidable", "commands": [],
         "timeout_seconds": None, "env_allowlist_status": "n/a",
         "env_allowlist": None, "reason": "gate settings not recorded",
         "contradicted_rounds": [], "indeterminate_rounds": []},
    ]


@pytest.mark.parametrize(
    "gate, reports, consistency",
    [
        (_GATE_PYTEST, [("pytest",), ("pytest",)], "consistent"),
        (_GATE_PYTEST, [("pytest",), ("ruff",)], "contradicted"),
        (_GATE_PYTEST, [("pytest",), None], "contradicted"),
        (_GATE_PYTEST, [("pytest",), "unrecognized"], "indeterminate"),
        (_GATE_PYTEST, [None, "unrecognized"], "contradicted"),
        (_GATE_PYTEST, [("pytest",), "failed-attempt"], "consistent"),
        ({"kind": "none"}, [None, None], "consistent"),
        ({"kind": "none"}, [None, ("pytest",)], "contradicted"),
        ({"kind": "none"}, [None, "unrecognized"], "indeterminate"),
    ],
)
def test_recorded_gate_settings_are_cross_checked_against_reports(
    make_room, gate, reports, consistency
):
    room = make_room(["a", "b"])
    rnd = room.start(provenance=_prov(gate=gate))
    saved = []
    for member, report in zip(("a", "b"), reports):
        if report == "failed-attempt":
            saved.append(room.save(rnd, member, status=TaskStatus.FAILED))
        elif report == "unrecognized":
            manifest = room.save(rnd, member, gate=_gate(("pytest", True)))
            _edit_manifest(manifest, gate={"passed": True})
            saved.append(manifest)
        else:
            saved.append(
                room.save(rnd, member, gate=None if report is None else _gate(*((c, True) for c in report)))
            )
    room.finish(rnd)
    group = room.compare().groups[0]
    assert group.gate_settings.status == "recorded"
    assert group.gate_settings.consistency == consistency
    joined = " ".join(group.warnings)
    if consistency == "contradicted":
        assert "contradict the recorded gate settings" in joined
    elif consistency == "indeterminate":
        assert "could not be checked against the recorded gate settings" in joined
        assert "contradict" not in joined
    else:
        assert "recorded gate settings" not in joined


@pytest.mark.parametrize(
    "raw",
    [
        "{}",
        "not json",
        json.dumps(_prov({"kind": "branch"})),
        # Unhashable kinds once raised out of the validator and dropped the
        # whole round, valid candidates included.
        json.dumps(_prov({"kind": []})),
        json.dumps(_prov({"kind": {}})),
        json.dumps(_prov(gate={"kind": []})),
    ],
)
def test_malformed_provenance_is_reported_never_believed(make_room, raw):
    room = make_room(["a"])
    rnd = room.start(provenance=_prov(gate=_GATE_PYTEST))
    room.save(rnd, "a", gate=None)
    room.finish(rnd)
    with room.store._tx() as conn:
        conn.execute("UPDATE rounds SET provenance_json=? WHERE id=?", (raw, rnd["id"]))
    cmp = room.compare()
    assert cmp.damaged_rounds == ()
    [group] = cmp.groups
    assert [r.member_id for r in group.rows] == ["a"]
    assert group.lineage.status == "malformed"
    assert group.gate_settings.status == "malformed"
    assert group.gate_settings.kind is None
    assert any(w.startswith("round provenance record unreadable: ") for w in group.warnings)
    data = comparison_to_dict(room.compare())
    assert data["rounds"][0]["candidates"][0]["starts_from"] is None


def _escaped_md(text: str) -> str:
    return "".join("\\" + c if c in _PUNCT else c for c in text)


_PUNCT = set("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")


def test_recorded_provenance_on_every_surface(make_room):
    from syncmill.room_compare import render_round_table
    from syncmill.tui_collaboration import render_candidate_details

    room, first, base = _recorded_room(make_room)
    cmp = room.compare(all_rounds=True)
    r1, r2, r3, r4 = cmp.groups
    row_a = next(r for r in r2.rows if r.member_id == "a")
    parent = first["a"]["candidate_id"]
    continued = (
        "each member continues its own retained worktree; a common starting "
        "tree is not established (requested lineage: continue-own)"
    )
    branch = (
        f"snapshot plus candidate {base['candidate_id']}'s patch (round 2, sha256 "
        f"{base['patch_sha256']}), seeded into every member (requested lineage: branch-from)"
    )

    text = render_room_comparison(cmp).splitlines()
    assert f"Round 2 of 4 (complete) — starting tree: {continued}" in text
    assert f"Round 3 of 4 (complete) — starting tree: {branch}" in text
    assert "Round 4 of 4 (complete) — starting tree: snapshot (requested lineage: fresh)" in text
    assert f"    starts from: the worktree left by candidate {parent} (round 1)" in text
    assert "  gate settings: commands, timeout 5s, environment inherited (no allowlist): pytest" in text
    assert "  gate settings: commands, timeout 50s, environment inherited (no allowlist): pytest" in text
    # Recorded settings retire the report profile's timeout qualification.
    assert "  gate reports: commands: pytest" in text
    assert not any("timeout not recorded" in line for line in text)
    assert (
        "    rounds 1, 2, 3: same settings: timeout 5s, environment inherited "
        "(no allowlist), commands: pytest"
    ) in text

    table = render_round_table(cmp, 2).splitlines()
    assert f"starting tree: {continued}" in table
    assert f"  from: {parent[:8]} (round 1)" in table
    assert "gate settings: commands, timeout 5s, environment inherited (no allowlist): pytest" in table

    details = render_candidate_details(row_a, round_number=2, group=r2).splitlines()
    assert f"Starting tree: {continued}" in details
    assert f"Starts from: the worktree left by candidate {parent} (round 1)" in details
    assert "Gate settings: commands, timeout 5s, environment inherited (no allowlist): pytest" in details
    # Rows of rounds that share a tree name no per-row parent.
    snapshot_row = r1.rows[0]
    assert not any(
        line.startswith("Starts from")
        for line in render_candidate_details(snapshot_row, round_number=1, group=r1).splitlines()
    )

    tokens = _md_tokens(render_review_markdown(cmp, generated_at=_GENERATED))
    _assert_inline_plain(tokens)
    paragraphs = [t.content for t in tokens if t.type == "inline"]
    assert "Starting tree: " + _escaped_md(continued) in paragraphs
    assert (
        "Gate settings: "
        + _escaped_md("commands, timeout 5s, environment inherited (no allowlist)")
        + ":"
    ) in paragraphs
    assert ["Starts from", _escaped_md(f"the worktree left by candidate {parent} (round 1)")] in _table_rows(tokens)


def test_contradicted_settings_are_labelled_on_the_round(make_room):
    room = make_room(["a"])
    rnd = room.start(provenance=_prov(gate=_GATE_PYTEST))
    room.save(rnd, "a", gate=_gate(("ruff", True)))
    room.finish(rnd)
    text = render_room_comparison(room.compare())
    assert (
        "  gate settings: commands, timeout 5s, environment inherited (no allowlist); "
        "gate reports CONTRADICT these "
        "settings (see warnings): pytest" in text.splitlines()
    )


def _env_room(make_room, *gates):
    """One single-member round per provenance gate (``None`` = no record),
    each with a passing pytest report."""
    room = make_room(["a"])
    for gate in gates:
        rnd = room.start(provenance=None if gate is None else gate)
        room.save(rnd, "a", gate=_gate(("pytest", True)))
        room.finish(rnd)
    return room


def _env_gate(allowlist="unset", version=2):
    gate = dict(_GATE_PYTEST)
    if allowlist != "unset":
        gate["env_allowlist"] = allowlist
    return _prov(lineage="fresh", gate=gate, version=version)


@pytest.mark.parametrize(
    "provenance, status, allowlist, label",
    [
        (_env_gate(), "recorded", None, "environment inherited (no allowlist)"),
        (_env_gate([]), "recorded", [], "environment: common variables only (empty allowlist)"),
        (_env_gate(["UV_INDEX_URL", "B"]), "recorded", ["UV_INDEX_URL", "B"],
         "environment: common variables plus UV_INDEX_URL, B"),
        (_env_gate(version=1), "not_recorded", None, "environment not recorded"),
    ],
)
def test_recorded_gate_environment_on_every_surface(make_room, provenance, status, allowlist, label):
    from syncmill.room_compare import render_round_table
    from syncmill.tui_collaboration import render_candidate_details

    room = _env_room(make_room, provenance)
    cmp = room.compare()
    [group] = cmp.groups
    settings = comparison_to_dict(cmp)["rounds"][0]["gate_settings"]
    assert settings["env_allowlist_status"] == status
    assert settings["env_allowlist"] == allowlist
    # An empty allowlist stays a list in JSON, never null.
    assert (settings["env_allowlist"] is None) is (allowlist is None)
    line = f"commands, timeout 5s, {label}: pytest"
    assert f"  gate settings: {line}" in render_room_comparison(cmp).splitlines()
    assert f"gate settings: {line}" in render_round_table(cmp, 1).splitlines()
    details = render_candidate_details(group.rows[0], round_number=1, group=group)
    assert f"Gate settings: {line}" in details.splitlines()
    tokens = _md_tokens(render_review_markdown(cmp, generated_at=_GENERATED))
    _assert_inline_plain(tokens)
    paragraphs = [t.content for t in tokens if t.type == "inline"]
    assert "Gate settings: " + _escaped_md(f"commands, timeout 5s, {label}") + ":" in paragraphs


def test_no_gate_has_no_environment(make_room):
    cmp = _env_room(make_room, _prov(lineage="fresh")).compare()
    settings = comparison_to_dict(cmp)["rounds"][0]["gate_settings"]
    assert settings["env_allowlist_status"] == "n/a"
    assert settings["env_allowlist"] is None
    assert not any(
        "environment" in line
        for line in render_room_comparison(cmp).splitlines()
        if "gate settings" in line
    )


def _settings_entries(room):
    entries = comparison_to_dict(room.compare(all_rounds=True))["cross_round_settings"]
    return [(e["rounds"], e["env_allowlist_status"], e["env_allowlist"]) for e in entries]


def test_cross_round_settings_group_by_recorded_environment(make_room):
    room = _env_room(
        make_room,
        _env_gate(),
        _env_gate([]),
        _env_gate(["A"]),
        _env_gate(["A"]),
        _env_gate(),
        _env_gate(["B"]),
    )
    # null and [] are different environments; equal name lists group.
    assert _settings_entries(room) == [
        ([1, 5], "recorded", None),
        ([2], "recorded", []),
        ([3, 4], "recorded", ["A"]),
        ([6], "recorded", ["B"]),
    ]
    text = render_room_comparison(room.compare(all_rounds=True)).splitlines()
    assert (
        "    rounds 3, 4: same settings: timeout 5s, environment: common variables "
        "plus A, commands: pytest"
    ) in text


def test_rounds_without_a_recorded_environment_never_claim_same_settings(make_room):
    room = _env_room(make_room, _env_gate(version=1), _env_gate(version=1), _env_gate())
    # Two v1 rounds keep their grouping, apart from the v2 round with the
    # same commands and timeout.
    assert _settings_entries(room) == [
        ([1, 2], "not_recorded", None),
        ([3], "recorded", None),
    ]
    text = render_room_comparison(room.compare(all_rounds=True)).splitlines()
    assert (
        "    rounds 1, 2: same commands and timeout: timeout 5s, environment not "
        "recorded, commands: pytest"
    ) in text
    assert not any(line.startswith("    rounds 1, 2: same settings") for line in text)


def test_cross_round_settings_tell_contradiction_from_uncertainty(make_room):
    room = make_room(["a"])
    first = room.start(provenance=_prov(gate=_GATE_PYTEST))
    manifest = room.save(first, "a", gate=_gate(("pytest", True)))
    _edit_manifest(manifest, gate={"passed": True})  # unreadable report
    room.finish(first)
    second = room.start(provenance=_prov(lineage="fresh", gate=_GATE_PYTEST))
    room.save(second, "a", gate=_gate(("ruff", True)))  # other commands
    room.finish(second)
    cmp = room.compare(all_rounds=True)
    [entry] = comparison_to_dict(cmp)["cross_round_settings"]
    assert entry["contradicted_rounds"] == [2]
    assert entry["indeterminate_rounds"] == [1]
    assert (
        "    rounds 1, 2: same settings: timeout 5s, environment inherited (no allowlist), "
        "commands: pytest (reports "
        "contradict them in round 2; reports could not all be checked in round 1)"
    ) in render_room_comparison(cmp).splitlines()


def test_details_show_the_round_warnings_its_labels_point_to(make_room):
    from syncmill.tui_collaboration import render_candidate_details

    room = make_room(["a"])
    rnd = room.start(provenance=_prov(gate=_GATE_PYTEST))
    room.save(rnd, "a", gate=_gate(("ruff", True)))
    room.finish(rnd)
    [group] = room.compare().groups
    details = render_candidate_details(group.rows[0], round_number=1, group=group)
    assert "see warnings" in details
    [warning] = [line for line in details.splitlines() if line.startswith("Round warning: ")]
    assert "contradict the recorded gate settings" in warning
    assert group.rows[0].candidate_id in warning


# ------------------------------------------- round conversations (#188)


def _conv_entry(session="cold", context="full", since=None, candidates=(), omitted=False, memory="none"):
    return {
        "session": session, "context": context, "since_round": since,
        "candidates": list(candidates), "omitted": omitted, "memory": memory,
    }


def _conversation_room(make_room):
    """Round 1: both cold. Round 2: a resumes on a delta (b's output only), b
    cold on the full checkpoint; memory reached a but was dropped for b."""
    from syncmill.rooms import checkpoint_eligible

    room = make_room(["a", "b"])
    r1 = room.start()
    room.store.record_round_conversation(
        room.id, r1["id"], lease_owner="worker",
        record={"schema_version": 1, "members": {"a": _conv_entry(), "b": _conv_entry()}},
    )
    first = {m: room.save(r1, m) for m in ("a", "b")}
    room.finish(r1)
    r2 = room.start()
    rows = room.store.candidate_rows(room.id)
    full = checkpoint_eligible(rows, round_number=2)
    room.store.record_round_conversation(
        room.id, r2["id"], lease_owner="worker",
        record={"schema_version": 1, "members": {
            "a": _conv_entry("resume", "delta", 1, [first["b"]["candidate_id"]], memory="included"),
            "b": _conv_entry(candidates=full, memory="dropped"),
        }},
    )
    for m in ("a", "b"):
        room.save(r2, m)
    room.finish(r2)
    return room, first, full


def test_recorded_conversation_reaches_json_with_every_member_field(make_room):
    room, first, full = _conversation_room(make_room)
    data = comparison_to_dict(room.compare(all_rounds=True))
    r2 = data["rounds"][1]
    # A v1 record predates approved lessons: null, never an empty selection.
    assert r2["conversation"] == {
        "status": "recorded",
        "reason": None,
        "members": {
            "a": {**_conv_entry("resume", "delta", 1, [first["b"]["candidate_id"]], memory="included"), "lessons": None},
            "b": {**_conv_entry(candidates=full, memory="dropped"), "lessons": None},
        },
        "lessons": None,
    }
    by_member = {c["member_id"]: c["conversation"] for c in r2["candidates"]}
    assert by_member == r2["conversation"]["members"]


def test_conversation_labels_on_every_surface(make_room):
    from syncmill.room_compare import render_round_table
    from syncmill.tui_collaboration import render_candidate_details

    room, first, full = _conversation_room(make_room)
    cmp = room.compare(all_rounds=True)
    r2 = cmp.groups[1]
    row_a = next(r for r in r2.rows if r.member_id == "a")
    row_b = next(r for r in r2.rows if r.member_id == "b")
    a_label = (
        "resume of its stored session requested; peers' outputs since round 1: "
        "1 candidate excerpt; memory context included"
    )
    b_label = "cold session; full checkpoint: 2 candidate excerpts; memory context dropped (prompt size limit)"
    round_label = (
        "each member has its own; sessions: resume 1, cold 1; memory context: "
        "included 1, dropped 1; approved lessons: not recorded (an older round); "
        "checkpoint excerpts are capped at 4,000 bytes each"
    )

    text = render_room_comparison(cmp).splitlines()
    assert f"  conversations: {round_label}" in text
    assert f"    conversation: {a_label}" in text
    assert f"    conversation: {b_label}" in text
    assert "  conversations: each member has its own; sessions: cold 2; memory context: none found; approved lessons: not recorded (an older round); checkpoint excerpts are capped at 4,000 bytes each" in text
    assert not any("same" in line for line in text if "conversation" in line)

    table = render_round_table(cmp, 2).splitlines()
    assert f"conversations: {round_label}" in table
    assert "  conv: resume, delta since r1, 1 cand, mem included" in table
    assert "  conv: cold, full, 2 cand, mem dropped" in table

    details = render_candidate_details(row_b, round_number=2, group=r2).splitlines()
    assert f"Conversations: {round_label}" in details
    assert f"Conversation: {b_label}" in details
    assert "Checkpoint candidates: " + ", ".join(full) in details
    details_a = render_candidate_details(row_a, round_number=2, group=r2).splitlines()
    assert f"Conversation: {a_label}" in details_a
    assert f"Checkpoint candidates: {first['b']['candidate_id']}" in details_a

    tokens = _md_tokens(render_review_markdown(cmp, generated_at=_GENERATED))
    _assert_inline_plain(tokens)
    paragraphs = [t.content for t in tokens if t.type == "inline"]
    assert "Conversations: " + _escaped_md(round_label) in paragraphs
    rows = _table_rows(tokens)
    assert ["Conversation", _escaped_md(a_label)] in rows
    assert ["Checkpoint candidates", _escaped_md(", ".join(full))] in rows
    assert ["Checkpoint candidates", "none"] in rows  # round 1


def test_truncated_checkpoint_label_says_older_ones_were_omitted(make_room):
    from syncmill.room_compare import conversation_label

    room = make_room(["a"])
    r1 = room.start()
    room.save(r1, "a")
    room.finish(r1)
    r2 = room.start()
    room.store.record_round_conversation(
        room.id, r2["id"], lease_owner="worker",
        record={"schema_version": 1, "members": {"a": _conv_entry(omitted=True)}},
    )
    room.save(r2, "a")
    room.finish(r2)
    group = room.compare().groups[0]
    assert conversation_label(group, group.rows[0]) == (
        "cold session; full checkpoint: 0 candidate excerpts (all omitted for size); "
        "no memory context found"
    )


def test_legacy_and_malformed_conversations_are_not_believed(make_room):
    from syncmill.room_compare import conversation_label, round_conversation_label

    room = make_room(["a"])
    rnd = room.start()
    room.save(rnd, "a")
    room.finish(rnd)
    [group] = room.compare().groups
    assert round_conversation_label(group) == (
        "not recorded (an older round, or one that stopped before any provider ran)"
    )
    assert conversation_label(group, group.rows[0]) is None
    with room.store._tx() as conn:
        conn.execute(
            "UPDATE rounds SET conversation_json=? WHERE id=?",
            (json.dumps({"schema_version": 1, "members": {"a": _conv_entry("fork")}}), rnd["id"]),
        )
    cmp = room.compare()
    [group] = cmp.groups
    assert [r.member_id for r in group.rows] == ["a"]
    assert group.conversation.status == "malformed"
    assert round_conversation_label(group) == "unknown (round conversation record unreadable, see warnings)"
    assert conversation_label(group, group.rows[0]) is None
    assert any(w.startswith("round conversation record unreadable: ") for w in group.warnings)
    assert comparison_to_dict(cmp)["rounds"][0]["candidates"][0]["conversation"] is None
