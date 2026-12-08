"""Wave 2 F5.2: Unified single-pass preflight across ProcedureSequence, ChangeSetDraft, and core."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient

from cruxible_client.authoring.procedures import Sequence, item
from cruxible_client.authoring.sdk import Cruxible
from cruxible_client.contracts.authoring.inputs import ProcedureInput
from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
from cruxible_client.contracts.procedures.authored import ClaimsSubjectSpec, ClaimTemplateSpec
from cruxible_client.contracts.workspace_file import (
    WORKSPACE_PROTECTED_PATH,
    workspace_static_path_problem,
)
from cruxible_client.transport.http import CruxibleClient


def _connect(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime.now(UTC),
    )


def _setup_advisory_world(cx: Cruxible) -> None:
    """Create a keyed advisory SubjectKind with a captured-evidence status ClaimType."""

    cs = cx.change_set(rationale="seed advisory vocabulary")
    cs.contract(
        "sec.item_row",
        version=1,
        fields={
            "status": "enum[affected, not_affected]",
        },
    )
    _decoding = {"format": "json", "limits": {"decoded_bytes": 65536, "depth": 16, "records": 256}}
    _layout = {
        "records": {
            "items": {
                "at": "/items/*",
                "row": "sec.item_row@1",
                "key": {"slug": {"at": "slug", "type": "string{max_len: 32}"}},
                "fields": {"status": {"at": "status"}},
            }
        }
    }
    cs.capture_contract(
        CaptureContractInputRecord(
            name="sec.raw_source",
            shape="http_response",
            grade="observed",
            decoding=_decoding,
            layout=_layout,
        )
    )
    cs.field("sec.advisory", "slug", "string{max_len: 32}", key=True)
    cs.field(
        "sec.advisory",
        "status",
        "enum[affected, not_affected]",
        default_role="observation",
        evidence=("sec.raw_source",),
    )
    cs.subject_kind(name="sec.advisory", description="Advisory under review.")
    outcome = cs.submit()
    assert outcome.outcome is not None and getattr(outcome.outcome, "status", None) == "landed", (
        outcome.outcome,
        outcome.diagnostics,
    )


def test_static_workspace_protected_path_refused_in_preview_and_prepare(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    """Protected literal paths fail in Sequence.preview() and prepare(); dynamic refs pass."""

    client, instance_id, _key = playbill_http
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cx = _connect(client, instance_id, workspace)
    _setup_advisory_world(cx)

    # Pure unit check across protected path classes.
    for bad in (
        ".cruxible/world.pyi",
        "sub/.CRUXIBLE/floor/index.md",
        ".git/HEAD",
        "keys/reviewer.ed25519",
        "../outside.txt",
        "/etc/passwd",
    ):
        prob = workspace_static_path_problem(
            "workspace.file", {"relative_path": bad, "logical_source": "x"}
        )
        assert prob is not None and prob.code == WORKSPACE_PROTECTED_PATH, bad

    assert (
        workspace_static_path_problem(
            "workspace.file", {"relative_path": "$input.path", "logical_source": "x"}
        )
        is None
    )
    assert (
        workspace_static_path_problem(
            "workspace.file", {"relative_path": "docs/feed.json", "logical_source": "x"}
        )
        is None
    )

    # Sequence.preview() AND daemon prepare() both refuse `.cruxible/world.pyi` statically.
    bad_seq = Sequence(
        "sec.read_protected",
        input={"note": "string"},
        slots={"read_file": {"capability": "workspace.file@1"}},
    )
    fetched = bad_seq.call(
        "fetch",
        slot="read_file",
        input={"relative_path": ".cruxible/world.pyi", "logical_source": "advisory.feed"},
        captures={"capture": "sec.raw_source"},
    )
    bad_seq.returns(fetched)

    local_preview = bad_seq.preview()
    assert not local_preview.ready_for_prepare
    assert any(err.code == WORKSPACE_PROTECTED_PATH for err in local_preview.errors)

    prepared = (
        cx.change_set(rationale="bad workspace read")
        .procedure(definition=ProcedureInput(kind="procedure", spec=bad_seq.spec()))
        .prepare()
    )
    assert prepared.refused
    assert any("workspace_protected_path" in diag.code for diag in prepared.diagnostics), (
        prepared.diagnostics
    )

    # Dynamic $input.path passes static preflight cleanly (runtime checks still enforce it).
    dyn_seq = Sequence(
        "sec.read_dynamic",
        input={"path": "string{min_len: 1, max_len: 1024}"},
        slots={"read_file": {"capability": "workspace.file@1"}},
    )
    dyn_fetched = dyn_seq.call(
        "fetch",
        slot="read_file",
        input={"relative_path": dyn_seq.input["path"], "logical_source": "advisory.feed"},
        captures={"capture": "sec.raw_source"},
    )
    dyn_seq.returns(dyn_fetched)
    assert dyn_seq.preview().ready_for_prepare
    dyn_prepared = (
        cx.change_set(rationale="dynamic workspace read").procedure(definition=dyn_seq).prepare()
    )
    assert not dyn_prepared.refused, dyn_prepared.diagnostics


def test_duplicate_implicit_key_write_refused_at_preview_and_prepare(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    """Explicit SubjectKind key ClaimType write with create='if_absent' refuses preflight."""

    client, instance_id, _key = playbill_http
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cx = _connect(client, instance_id, workspace)
    _setup_advisory_world(cx)

    seq = Sequence(
        "sec.dup_key_write",
        input={"path": "string{min_len: 1, max_len: 1024}"},
        slots={"read_file": {"capability": "workspace.file@1"}},
    )
    fetched = seq.call(
        "fetch",
        slot="read_file",
        input={"relative_path": seq.input["path"], "logical_source": "advisory.feed"},
        captures={"capture": "sec.raw_source"},
    )
    rows = seq.extract("rows", capture=fetched["capture"], records="items")
    seq.claims(
        (
            ClaimTemplateSpec(type="sec.advisory.slug", value=item("key", "slug")),
            ClaimTemplateSpec(type="sec.advisory.status", value=item("fields", "status")),
        ),
        for_each=rows["records"],
        subject=ClaimsSubjectSpec(
            kind="sec.advisory",
            key={"slug": item("key", "slug")},
            create="if_absent",
        ),
    )

    draft = cx.change_set(rationale="duplicate key write").procedure(definition=seq)
    preview = draft.preview()
    assert preview.refused
    assert any(d.code == "claims_implicit_key_duplicate" for d in preview.local_diagnostics), (
        preview.local_diagnostics,
        preview.diagnostics,
    )
    assert any("claims_implicit_key_duplicate" in d.code for d in preview.diagnostics), (
        preview.diagnostics
    )


def test_derive_grade_and_claim_evidence_admission_refused_before_slot_binding(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    """Derive output grade and ClaimType evidence admission fail separately from slot_unfilled."""

    client, instance_id, _key = playbill_http
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cx = _connect(client, instance_id, workspace)
    _setup_advisory_world(cx)

    # 1. Derive call outputting an `observed` (not `derived`) CaptureContract must fail preflight
    # with derive_output_grade_mismatch even when no provider is installed for the slot.
    draft_bad_grade = (
        cx.change_set(rationale="bad derive grade")
        .contract(
            "sec.reduce_in",
            version=1,
            fields={"source": "capture<sec.raw_source>"},
        )
        .contract(
            "sec.reduce_out",
            version=1,
            fields={"reduced": "capture<sec.bad_observed_out>"},
        )
        .capture_contract(
            CaptureContractInputRecord(
                name="sec.bad_observed_out",
                shape="http_response",
                grade="observed",
                decoding={
                    "format": "json",
                    "limits": {"decoded_bytes": 65536, "depth": 16, "records": 256},
                },
                layout={
                    "records": {
                        "items": {
                            "at": "/items/*",
                            "row": "sec.item_row@1",
                            "key": {"slug": {"at": "slug", "type": "string{max_len: 32}"}},
                            "fields": {"status": {"at": "status"}},
                        }
                    }
                },
            )
        )
        .capability(
            "sec.reduce",
            version=1,
            description="Reduce advisories from source capture.",
            effect="pure",
            in_="sec.reduce_in@1",
            out="sec.reduce_out@1",
        )
    )
    seq_bad_grade = Sequence(
        "sec.bad_grade_proc",
        input={"path": "string{min_len: 1, max_len: 1024}"},
        slots={
            "read_file": {"capability": "workspace.file@1"},
            "reduce": {"capability": "sec.reduce@1"},
        },
    )
    fetched = seq_bad_grade.call(
        "fetch",
        slot="read_file",
        input={"relative_path": seq_bad_grade.input["path"], "logical_source": "advisory.feed"},
        captures={"capture": "sec.raw_source"},
    )
    reduced = seq_bad_grade.call(
        "reduce",
        slot="reduce",
        input={"source": fetched["capture"]},
        captures={"reduced": "sec.bad_observed_out"},
    )
    seq_bad_grade.returns(reduced)

    preview_grade = draft_bad_grade.procedure(definition=seq_bad_grade).preview()
    assert preview_grade.refused
    assert any("derive_output_grade_mismatch" in d.code for d in preview_grade.local_diagnostics), (
        preview_grade.local_diagnostics
    )
    assert any("derive_output_grade_mismatch" in d.code for d in preview_grade.diagnostics), (
        preview_grade.diagnostics
    )

    # 2. Valid `derived` CaptureContract NOT admitted by target ClaimType `sec.advisory.status`
    # (which only admits `sec.raw_source`) must fail with claim_evidence_inadmissible, NOT
    # slot_unfilled.
    draft_bad_evidence = (
        cx.change_set(rationale="unadmitted derived capture")
        .contract(
            "sec.reduce_in2",
            version=1,
            fields={"source": "capture<sec.raw_source>"},
        )
        .contract(
            "sec.reduce_out2",
            version=1,
            fields={"reduced": "capture<sec.unadmitted_derived>"},
        )
        .capture_contract(
            CaptureContractInputRecord(
                name="sec.unadmitted_derived",
                shape="http_response",
                grade="derived",
                decoding={
                    "format": "json",
                    "limits": {"decoded_bytes": 65536, "depth": 16, "records": 256},
                },
                layout={
                    "records": {
                        "items": {
                            "at": "/items/*",
                            "row": "sec.item_row@1",
                            "key": {"slug": {"at": "slug", "type": "string{max_len: 32}"}},
                            "fields": {"status": {"at": "status"}},
                        }
                    }
                },
            )
        )
        .capability(
            "sec.reduce2",
            version=1,
            description="Reduce advisories into derived capture.",
            effect="pure",
            in_="sec.reduce_in2@1",
            out="sec.reduce_out2@1",
        )
    )
    seq_bad_ev = Sequence(
        "sec.bad_evidence_proc",
        input={"path": "string{min_len: 1, max_len: 1024}"},
        slots={
            "read_file": {"capability": "workspace.file@1"},
            "reduce": {"capability": "sec.reduce2@1"},
        },
    )
    f2 = seq_bad_ev.call(
        "fetch",
        slot="read_file",
        input={"relative_path": seq_bad_ev.input["path"], "logical_source": "advisory.feed"},
        captures={"capture": "sec.raw_source"},
    )
    r2 = seq_bad_ev.call(
        "reduce",
        slot="reduce",
        input={"source": f2["capture"]},
        captures={"reduced": "sec.unadmitted_derived"},
    )
    rows2 = seq_bad_ev.extract("rows", capture=r2["reduced"], records="items")
    seq_bad_ev.claims(
        (ClaimTemplateSpec(type="sec.advisory.status", value=item("fields", "status")),),
        for_each=rows2["records"],
        subject=ClaimsSubjectSpec(
            kind="sec.advisory",
            key={"slug": item("key", "slug")},
            create="if_absent",
        ),
    )

    preview_ev = draft_bad_evidence.procedure(definition=seq_bad_ev).preview()
    assert preview_ev.refused
    assert any("claim_evidence_inadmissible" in d.code for d in preview_ev.local_diagnostics), (
        preview_ev.local_diagnostics,
        preview_ev.diagnostics,
    )
    assert any("claim_evidence_inadmissible" in d.code for d in preview_ev.diagnostics), (
        preview_ev.diagnostics
    )
    assert not any("slot_unfilled" in d.code for d in preview_ev.diagnostics)

    # Also verify co-authoring a Line with an unbound slot surfaces the definition error
    # (`claim_evidence_inadmissible`) rather than hiding behind `slot_unfilled`.
    preview_line = draft_bad_evidence.line(
        name="sec.bad_evidence_line",
        procedure="sec.bad_evidence_proc",
        max_authority="propose",
    ).preview()
    assert preview_line.refused
    assert any("claim_evidence_inadmissible" in d.code for d in preview_line.diagnostics), (
        preview_line.diagnostics
    )
    assert not any("slot_unfilled" in d.code for d in preview_line.diagnostics)


def test_single_pass_preview_collects_multiple_diagnostics_and_submit_exposes_handles(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    """Staged + accepted shapes return multiple diagnostics in one pass; submit gives handles."""

    client, instance_id, reviewer_key = playbill_http
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cx = _connect(client, instance_id, workspace)
    _setup_advisory_world(cx)

    # Pack 4 distinct faults into one ProcedureSpec:
    # (1) protected path `.cruxible/secret.json`,
    # (2) nonexistent layout record set `missing_records`,
    # (3) duplicate implicit key write `sec.advisory.slug` with create="if_absent",
    # (4) invalid enum literal `"bogus_status"` on `sec.advisory.status`.
    multi_bad = Sequence(
        "sec.multi_fault",
        input={"x": "string"},
        slots={"read_file": {"capability": "workspace.file@1"}},
    )
    fetched = multi_bad.call(
        "fetch",
        slot="read_file",
        input={"relative_path": ".cruxible/secret.json", "logical_source": "advisory.feed"},
        captures={"capture": "sec.raw_source"},
    )
    rows = multi_bad.extract("rows", capture=fetched["capture"], records="missing_records")
    multi_bad.claims(
        (
            ClaimTemplateSpec(type="sec.advisory.slug", value=item("key", "slug")),
            ClaimTemplateSpec(type="sec.advisory.status", value="bogus_status"),
        ),
        for_each=rows["records"],
        subject=ClaimsSubjectSpec(
            kind="sec.advisory",
            key={"slug": item("key", "slug")},
            create="if_absent",
        ),
    )

    preview = (
        cx.change_set(rationale="multi fault")
        .procedure(definition=ProcedureInput(kind="procedure", spec=multi_bad.spec()))
        .preview()
    )
    assert preview.refused
    local_codes = {d.code for d in preview.local_diagnostics}
    assert WORKSPACE_PROTECTED_PATH in local_codes
    assert "claims_implicit_key_duplicate" in local_codes
    assert "claims_literal_invalid" in local_codes
    assert any("record" in d.code or "layout" in d.code for d in preview.local_diagnostics)

    # Valid submission with accept="never" returns exact review/approve/activate handles on Intent.
    intent = (
        cx.change_set(rationale="add valid contract")
        .contract("sec.handle_check", version=1, fields={"x": "string"})
        .submit(accept="never")
    )
    assert intent.proposal_id is not None
    assert intent.proposal is not None
    reviewed = intent.review()
    assert reviewed.proposal_id == intent.proposal_id
    approval = intent.approve(
        signer=cx.signer("reviewer", key=reviewer_key), reviewed=reviewed, hold=True
    )
    assert approval is not None
    activation = intent.activate()
    assert activation.status == "accepted"
