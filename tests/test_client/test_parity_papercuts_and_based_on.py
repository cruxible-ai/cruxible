"""Commit 3 tests: client/SDK/CLI/provider parity papercuts, Capture-grouped Subject evidence,
diagnostic surfacing, next --delta exclusion, based_on=() on Procedure revisions, and
dev.law/client-sdk-cli-provider-parity + dev.law/dedup-held-findings-zero-wake (2nd half)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import pytest
from fastapi.testclient import TestClient

from cruxible_client import (
    CaptureView,
    Cruxible,
    Field,
    Subject,
)
from cruxible_client.advanced import ClaimRef
from cruxible_client.authoring.sdk_types import CaptureRef
from cruxible_client.contracts import AcceptedCoordinate
from cruxible_client.contracts.errors import ProposalIntegrityError
from cruxible_client.contracts.get_reads import GetSubjectEvidence
from cruxible_client.contracts.get_text import claim_proof_based_on, render_get
from cruxible_client.contracts.repairs import served_repair_for_refusal
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.runtime import host_api
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.service.discovery.get import service_playbill_get
from cruxible_core.service.proposals.summary import service_review_summary
from cruxible_core.storage.cas import BodyAccessContext
from tests.test_server.conftest import playbill_http  # noqa: F401


class ParItem(Subject):
    kind: ClassVar[str] = "par.item"
    title: Annotated[
        str,
        Field(role="normative", permitted_roles=("normative", "observation")),
    ]
    status: Annotated[
        Literal["open", "pending", "done"],
        Field(role="normative", permitted_roles=("normative", "observation")),
    ] = "open"


def _make_sdk(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    workspace.mkdir(parents=True, exist_ok=True)
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
    )


def _setup_workspace_file(workspace: Path, rel_path: str, content: str) -> Path:
    target = workspace / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def test_law_client_sdk_cli_provider_parity(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Enforces ``dev.law/client-sdk-cli-provider-parity``:
    - ``CaptureView.text`` is a ``@property`` with ``.decode()``, ``.raw_bytes``,
      ``.coordinate`` (source coordinate), ``.accepted_coordinate``, ``.path``,
      ``.source_identity``, ``.bytes_digest``, ``.observed_at``.
    - ``CaptureRef`` ignores ``coordinate`` in equality/hash/repr.
    - ``tx.note(..., about=["kind/id"])`` resolves same-tx string targets identically to ``Ref``.
    - ``cx.list(Model, limit=...)`` and ``cx.list("kind", limit=...)`` both auto-paginate
      past a single query page (>200 subjects), hydrate live fields, and reject ``limit > 5000``.
    - Single-arg ``tx.retire("CLM-...")`` retires a single Claim cleanly (parity with ``rebind``).
    - ``get <subject> --detail evidence`` returns bounded Capture-grouped ``GetSubjectEvidence``
      with C14 ``BodyRestricted`` fail-closed withholding.
    """
    client, instance_id, _ = playbill_http
    ws = tmp_path / "ws"
    cx = _make_sdk(client, instance_id, ws)

    # 1. CaptureView property & provider-runtime attribute parity
    assert isinstance(CaptureView.text, property)
    try:
        from cruxible_provider_runtime.capture_view import (
            CaptureView as ProviderCaptureView,
        )
    except ImportError:
        ProviderCaptureView = None  # type: ignore[assignment,misc]
    if ProviderCaptureView is not None:
        for attr in (
            "text",
            "raw_bytes",
            "json",
            "coordinate",
            "source_identity",
            "bytes_digest",
            "observed_at",
        ):
            assert hasattr(CaptureView, attr), f"SDK CaptureView missing {attr}"
            assert hasattr(ProviderCaptureView, attr), f"Provider CaptureView missing {attr}"

    # 2. CaptureRef equality/hash/repr exclude coordinate
    c1 = AcceptedCoordinate(
        git_oid="a" * 40,
        semantic_root="sha256:" + "1" * 64,
        generation_root="sha256:" + "2" * 64,
        compiler_digest="sha256:" + "3" * 64,
    )
    c2 = AcceptedCoordinate(
        git_oid="b" * 40,
        semantic_root="sha256:" + "4" * 64,
        generation_root="sha256:" + "5" * 64,
        compiler_digest="sha256:" + "6" * 64,
    )
    cap_digest = "sha256:" + "9" * 64
    ref1 = CaptureRef(
        capture_digest=cap_digest,
        contract_address="CaptureContract:cruxible.file.read",
        coordinate=c1,
        citation_role="evidence",
    )
    ref2 = CaptureRef(
        capture_digest=cap_digest,
        contract_address="CaptureContract:cruxible.file.read",
        coordinate=c2,
        citation_role="evidence",
    )
    assert ref1 == ref2
    assert hash(ref1) == hash(ref2)
    assert "@" not in repr(ref1)
    assert "aaaa" not in repr(ref1)

    # Seed schema + workspace files
    notes_md = _setup_workspace_file(ws, "notes.md", "# Notes\n\nInitial log.\n")
    _setup_workspace_file(ws, "evidence.txt", '{"item": "alpha", "note": "observed"}\n')
    with cx.tx(because="register schema") as tx:
        tx.schema(ParItem)

    # 3. tx.note(..., about=["kind/id"]) same-tx resolution
    with cx.tx(because="create subject and attach note by string ref in same tx") as tx:
        tx.put(ParItem(id="n1", title="Alpha", status="open"), cite="evidence.txt")
        tx.note(
            "notes.md",
            heading="Alpha Note",
            text="Linked to par.item/n1 inside the exact same transaction.",
            about=["par.item/n1"],
        )
    notes_card = cx.get("par.item/n1", detail="notes")
    assert len(notes_card.value.notes) == 1
    assert "Alpha Note" in notes_card.value.notes[0].section
    assert "Alpha Note" in notes_md.read_text(encoding="utf-8")

    # 4. Capture-grouped bounded get <subject> --detail evidence + CaptureView live properties
    subj_ev_card = cx.get("par.item/n1", detail="evidence")
    subj_ev = subj_ev_card.value
    assert isinstance(subj_ev, GetSubjectEvidence)
    assert subj_ev.subject == "par.item/n1"
    # Keyed Subject holds 3 live Claims: id (key), title, and status.
    assert subj_ev.claims_total == 3
    assert subj_ev.captures_total >= 2
    indep = [item for item in subj_ev.captures if item.origin == "independent"]
    assert indep
    assert {f for item in indep for f in item.fields} == {"title", "status"}
    assert not subj_ev.truncated
    rendered = str(subj_ev_card)
    assert "fields=" in rendered

    cap_view = cx.capture(indep[0].digest)
    assert isinstance(cap_view, CaptureView)
    assert isinstance(cap_view.text, str)
    assert "alpha" in cap_view.text
    assert cap_view.decode("utf-8") == cap_view.text
    assert cap_view.raw_bytes == cap_view.content
    assert cap_view.json()["item"] == "alpha"
    assert isinstance(cap_view.accepted_coordinate, AcceptedCoordinate)
    assert isinstance(cap_view.coordinate, dict)
    assert cap_view.bytes_digest.startswith("sha256:")
    assert cap_view.source_identity is not None
    assert cap_view.observed_at is not None

    # Verify multiple fields citing the SAME CaptureRef group into a single Capture row!
    with cx.tx(because="cite one shared CaptureRef across title and status") as tx:
        tx.put(ParItem(id="n2", title="Beta", status="pending"), cite=cap_view.ref)
    n2_ev = cx.get("par.item/n2", detail="evidence").value
    assert isinstance(n2_ev, GetSubjectEvidence)
    n2_indep = [item for item in n2_ev.captures if item.origin == "independent"]
    assert len(n2_indep) == 1
    assert n2_indep[0].digest == cap_view.ref.capture_digest
    assert set(n2_indep[0].fields) == {"title", "status"}
    assert len(n2_indep[0].claims) == 2

    # 5. Single-arg tx.retire("CLM-...") and ClaimRef parity
    subj_card = cx.get("par.item/n1")
    claim_by_field = {
        row.predicate: row.claim if isinstance(row.claim, str) else row.claim[0]
        for row in subj_card.value.claims
    }
    status_claim_id = claim_by_field["status"]
    title_claim_id = claim_by_field["title"]
    with cx.tx(because="retire single claim by bare CLM handle") as tx:
        tx.retire(status_claim_id)
    after_retire = cx.get("par.item/n1")
    remaining_fields = {row.predicate for row in after_retire.value.claims}
    assert "status" not in remaining_fields
    assert "title" in remaining_fields

    # Also verify ClaimRef single-arg retirement
    with cx.tx(because="retire single claim by ClaimRef") as tx:
        tx.retire(ClaimRef(address=f"Claim:{title_claim_id}", coordinate=after_retire.coordinate))
    after_second = {row.predicate for row in cx.get("par.item/n1").value.claims}
    assert "title" not in after_second

    # 6. cx.list(Model, limit=...) & cx.list("kind", limit=...) auto-paginate past 200
    for batch_start in (0, 105):
        batch_end = min(batch_start + 105, 205)
        with cx.tx(because=f"seed bulk subjects {batch_start}..{batch_end}") as tx:
            for idx in range(batch_start, batch_end):
                tx.put(ParItem(id=f"bulk-{idx:03d}", title=f"Item {idx}", status="open"))

    typed_rows = cx.list(ParItem, limit=250)
    raw_rows = cx.list("par.item", limit=250)
    # n1 + n2 + 205 bulk items = 207 total live subjects
    assert len(typed_rows) == 207
    assert len(raw_rows) == 207
    bulk_typed = {item.id: item for item in typed_rows if item.id.startswith("bulk-")}
    bulk_raw = {row["subject_id"]: row for row in raw_rows if row["subject_id"].startswith("bulk-")}
    assert len(bulk_typed) == 205
    assert len(bulk_raw) == 205
    assert bulk_typed["bulk-204"].title == "Item 204"
    assert bulk_typed["bulk-204"].status == "open"
    assert bulk_raw["bulk-204"]["title"] == "Item 204"
    assert bulk_raw["bulk-204"]["status"] == "open"
    assert len(cx.list("par.item", limit=15)) == 15
    with pytest.raises(ValueError, match="5000"):
        cx.list("par.item", limit=5001)


def test_subject_evidence_c14_withholding_fails_closed(
    tmp_path: Path,
) -> None:
    """``get <subject> --detail evidence`` withholds restricted Capture metadata fail-closed."""
    from cruxible_client.contracts.get_reads import GetRequest
    from cruxible_client.contracts.write import WriteRequest
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from tests.core_support._support import initialize_local
    from tests.core_support._write_support import (
        KIND,
        REPORTS,
        caller,
        report_evidence,
        seed_write_vocabulary,
    )

    instance, _owner = initialize_local(tmp_path)
    restricted_reports = REPORTS.model_copy(update={"body_access": "restricted"})
    seed_write_vocabulary(instance, capture_contracts=(restricted_reports,))
    workspace = tmp_path / "workspace"

    seed = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Cite restricted capture on subject for C14 withholding check.",
                "changes": [
                    {"op": "create", "label": "a", "subject_kind": KIND, "key": "c14-a"},
                    {
                        "op": "set",
                        "subject": {"created": "a"},
                        "field": "measured",
                        "value": 10,
                        "evidence": report_evidence(workspace, "Baseline count: 10"),
                    },
                ],
            }
        ),
        caller=caller(),
    )
    assert seed.status == "accepted", seed

    # Unprivileged reader (can_read_restricted=False) sees fail-closed withholding
    unprivileged = BodyAccessContext(
        principal_id="reader", can_read_body=True, can_read_restricted=False
    )
    res_restricted = service_playbill_get(
        instance,
        request=GetRequest(ref=f"{KIND}/c14-a", detail="evidence", surface="cli"),
        access=unprivileged,
    )
    assert isinstance(res_restricted.evidence, GetSubjectEvidence)
    assert res_restricted.evidence.withheld is not None
    secret_entries = [item for item in res_restricted.evidence.captures if item.withheld]
    assert len(secret_entries) == 1
    entry = secret_entries[0]
    assert entry.withheld is True
    assert entry.contract is None
    assert entry.source is None
    assert entry.path is None
    assert entry.origin is None
    assert "measured" in entry.fields
    text = render_get(res_restricted)
    assert text is not None
    assert "withheld (body restricted)" in text
    assert "repo.reports" not in text

    # Privileged reader sees full metadata
    privileged = BodyAccessContext(
        principal_id="admin", can_read_body=True, can_read_restricted=True
    )
    res_full = service_playbill_get(
        instance,
        request=GetRequest(ref=f"{KIND}/c14-a", detail="evidence", surface="cli"),
        access=privileged,
    )
    assert isinstance(res_full.evidence, GetSubjectEvidence)
    assert res_full.evidence.withheld is None
    full_entry = next(item for item in res_full.evidence.captures if item.digest == entry.digest)
    assert full_entry.withheld is False
    assert full_entry.contract == f"CaptureContract:{REPORTS.identity.name}"
    assert "measured" in full_entry.fields


class ParFeedItem(Subject):
    kind: ClassVar[str] = "par.feed_item"
    title: Annotated[
        str,
        Field(role="normative", permitted_roles=("normative", "observation")),
    ]
    status: Annotated[
        Literal["open", "pending", "done"],
        Field(
            role="normative",
            permitted_roles=("normative", "observation"),
            evidence="self",
            contracts=("par.status_feed",),
        ),
    ] = "open"


def _setup_status_feed_line(
    cx: Cruxible,
    instance_id: str,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    prefix: str,
    target_id: str,
    new_status: str = "done",
) -> str:
    """Register par.status_feed + ParFeedItem + a workspace.file@1 Line revising status."""
    import json

    from cruxible_client.contracts.authoring.inputs import (
        CaptureContractInput,
        ContractFieldInput,
        ContractInput,
        LineInput,
        ProcedureInput,
        ProcedureMandateInput,
    )
    from cruxible_client.contracts.authoring.models import MandateScopeAuthoring
    from cruxible_client.contracts.capture_contract_inputs import (
        CaptureContractInputRecord as _CCRec,
    )
    from cruxible_client.contracts.procedures.authored import CallStep, ClaimsStep
    from cruxible_client.contracts.procedures.extract import CaptureLayout
    from tests.core_support._light_capture_support import JSON_DECODING
    from tests.support.layouts import record_set, thin_step
    from tests.support.procedures import procedure_spec, ref

    workspace.mkdir(parents=True, exist_ok=True)
    host_api.attach_workspace(instance_id, str(workspace))
    manager = get_playbill_manager()
    operator = manager.provider_runtime_operator()
    monkeypatch.setattr(
        operator,
        "config",
        operator.config.model_copy(update={"workspace_allowed_roots": (str(workspace.resolve()),)}),
    )
    feed_file = f"{prefix}_status.json"
    (workspace / feed_file).write_text(
        json.dumps({"items": [{"id": target_id, "status": new_status}]}),
        encoding="utf-8",
    )

    row_contract = f"{prefix}.row"
    feed_contract = "par.status_feed"
    proc_name = f"{prefix}.proc"
    line_name = f"{prefix}.line"
    mandate_name = f"{prefix}.mandate"

    layout = CaptureLayout.model_validate(
        {
            "records": {
                "items": record_set(
                    at="/items/*",
                    row=f"{row_contract}@1",
                    fields={"id": {"at": "id"}, "status": {"at": "status"}},
                )
            }
        }
    )
    with cx.tx(because=f"register {prefix} row and feed contracts") as tx:
        tx.add_definitions(
            ContractInput(
                kind="contract",
                name=row_contract,
                version=1,
                fields={
                    "id": ContractFieldInput(type="string{min_len: 1}"),
                    "status": ContractFieldInput(type='enum["open", "pending", "done"]'),
                },
            ),
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=_CCRec(
                    name=feed_contract,
                    shape="foreign_span",
                    grade="observed",
                    decoding=JSON_DECODING,
                    layout=layout,
                ),
            ),
        )
    with cx.tx(because="register ParFeedItem schema admitting par.status_feed") as tx:
        tx.schema(ParFeedItem)

    expires_at = (datetime.now(UTC) + timedelta(days=30)).isoformat()
    proc_spec = procedure_spec(
        reference_text=True,
        procedure=proc_name,
        input={},
        output={},
        slots={"read_file": {"capability": "workspace.file@1"}},
        steps=[
            CallStep(
                call="read_feed",
                slot="read_file",
                input={"relative_path": feed_file, "logical_source": f"{prefix}.src"},
                captures={"capture": feed_contract},
            ),
            thin_step("ext", capture="$read_feed.capture", records="items"),
            ClaimsStep(
                for_each=ref("$steps.ext.records"),
                subject={
                    "kind": "par.feed_item",
                    "key": {"id": target_id},
                    "create": "never",
                },
                claims=[
                    {
                        "type": "par.feed_item.status",
                        "value": ref("$item.fields.status"),
                        "role": "normative",
                    }
                ],
            ),
        ],
    )
    with cx.tx(because=f"register {prefix} procedure, line, and mandate") as tx:
        tx.add_definitions(
            ProcedureInput(kind="procedure", spec=proc_spec),
            LineInput(
                kind="line",
                name=line_name,
                procedure_name=proc_name,
                max_authority="settle",
            ),
            ProcedureMandateInput(
                kind="procedure_mandate",
                name=mandate_name,
                line_name=line_name,
                grants="settle",
                namespace=("claims",),
                valid_from=datetime.now(UTC) - timedelta(minutes=5),
                expires_at=expires_at,
                scope=(
                    MandateScopeAuthoring.model_validate(
                        {
                            "claim_type": "par.feed_item.status",
                            "changes": {
                                "create": {"basis": ["extracted", "derived"]},
                                "revise": {"basis": ["extracted", "derived"]},
                            },
                            "binds": "subject",
                        }
                    ),
                ),
            ),
        )
    cx.line(line_name).enable()
    return line_name


def test_refused_proposal_review_and_settle_publication_refused_diagnostics(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refused proposals surface real diagnostic codes/messages on ``proposal review`` and
    ``settle_publication_refused`` carries a truthful repair pointing to ``get Proposal:<id>``."""
    from cruxible_client.contracts.canonical import canonical_bytes
    from cruxible_client.contracts.claim_types import claim_type_path
    from cruxible_core.proposals.proposals import (
        AuthenticatedActor,
        ProposalAdmissionRequest,
        ProposalService,
    )
    from tests.test_claims.test_claim_types import literal_claim_type

    _client, instance_id, _ = playbill_http
    manager = get_playbill_manager()
    instance = manager.get(instance_id)

    # 1. Verify repair text for settle_publication_refused points to Proposal inspection,
    #    not hand-editing a JSON file.
    repair = served_repair_for_refusal("settle_publication_refused")
    repair_text = repair.hand_edit.required_change
    assert "Proposal" in repair_text or "proposal" in repair_text
    assert "Fix the file" not in repair_text

    # 2. Submit a refused proposal and verify service_review_summary surfaces
    #    the real diagnostic code, first message, and cruxible get Proposal:<id> hint.
    payload = literal_claim_type().model_dump(mode="json")
    payload["evidence_freshness"] = {
        "tag": "playbill-claim-evidence-freshness-v1",
        "stale_after": {"tag": "playbill-duration-v1", "microseconds": 0},
    }
    base = instance.accepted_coordinate()
    tree = instance.tree_at(base.git_oid)
    tree[claim_type_path(literal_claim_type().predicate)] = canonical_bytes(payload) + b"\n"
    refused = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id="reviewer"),
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/reviewer/bad-freshness",
            proposed_base_oid=base.git_oid,
        ),
        candidate_tree=tree,
        timestamp="2026-08-24T21:00:00.000000Z",
    )
    proposal_id = refused.admission.proposal_id
    assert refused.evaluation.verdict == "refused"
    expected_code = refused.evaluation.diagnostics[0].code
    expected_msg = refused.evaluation.diagnostics[0].message

    with pytest.raises(ProposalIntegrityError) as caught:
        service_review_summary(instance, proposal_id=proposal_id)
    err_text = str(caught.value)
    assert expected_code in err_text
    assert expected_msg in err_text
    assert f"cruxible get Proposal:{proposal_id}" in err_text

    # 3. Trigger live settle_publication_refused in proposal_delivery.py and verify
    #    real underlying validation diagnostic codes & messages are surfaced (not swallowed).
    ws = tmp_path / "ws_settle"
    cx = _make_sdk(_client, instance_id, ws)
    line_name = _setup_status_feed_line(
        cx, instance_id, ws, monkeypatch, prefix="par.bad", target_id="bad1", new_status="done"
    )
    with cx.tx(because="seed target subject") as tx:
        tx.put(ParFeedItem(id="bad1", title="Target", status="pending"))
    orig_submit = ProposalService.submit
    bad_path = claim_type_path(literal_claim_type().predicate)
    bad_bytes = canonical_bytes(payload) + b"\n"

    def _submit_with_bad_member(self: ProposalService, *args: Any, **kwargs: Any) -> Any:
        cand = dict(kwargs["candidate_tree"])
        cand[bad_path] = bad_bytes
        kwargs["candidate_tree"] = cand
        return orig_submit(self, *args, **kwargs)

    ProposalService.submit = _submit_with_bad_member  # type: ignore[method-assign]
    try:
        bad_run = cx.line(line_name).run()
    finally:
        ProposalService.submit = orig_submit  # type: ignore[method-assign]
    assert bad_run.status == "node_refused", str(
        cx.get(f"ProcedureRun:{bad_run.run_id}", detail="proof").value.get("terminal")
    )
    run_proof = cx.get(f"ProcedureRun:{bad_run.run_id}", detail="proof").value
    assert isinstance(run_proof, dict)
    terminal = run_proof.get("terminal") or {}
    assert terminal.get("code") == "settle_publication_refused"
    assert expected_code in str(terminal.get("message", ""))
    assert expected_msg in str(terminal.get("message", ""))
    details = terminal.get("details") or {}
    assert expected_code in (details.get("codes") or [])
    assert expected_msg in (details.get("messages") or [])
    assert details.get("diagnostics")


def test_law_dedup_held_findings_zero_wake_procedure_revision_clears_based_on(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Enforces 2nd half of ``dev.law/dedup-held-findings-zero-wake``:
    Procedure-authored Claim revisions pass ``based_on=()`` so they NEVER silently inherit
    stale manual ``based_on`` pins from their predecessor Claim."""
    client, instance_id, _ = playbill_http
    ws = tmp_path / "ws"
    cx = _make_sdk(client, instance_id, ws)

    # 1. Register ParFeedItem + workspace.file@1 Line revising par.feed_item/down#status -> "done"
    line_name = _setup_status_feed_line(
        cx, instance_id, ws, monkeypatch, prefix="par.rev", target_id="down", new_status="done"
    )

    # 2. Seed upstream Claim (up) + downstream Claim (down) manually pinned based_on=[up]
    with cx.tx(because="seed upstream subject") as tx:
        tx.put(ParFeedItem(id="up", title="Upstream", status="open"))
    up_card = cx.get("par.feed_item/up")
    up_status_claim = next(row.claim for row in up_card.value.claims if row.predicate == "status")
    assert isinstance(up_status_claim, str)

    with cx.tx(because="seed downstream subject with manual based_on pin") as tx:
        tx.put(
            ParFeedItem(id="down", title="Downstream", status="pending"),
            based_on=[up_status_claim],
        )
    down_card_before = cx.get("par.feed_item/down")
    down_status_claim = next(
        row.claim for row in down_card_before.value.claims if row.predicate == "status"
    )
    assert isinstance(down_status_claim, str)

    # Confirm the predecessor Claim really carries the manual based_on pin before the Procedure runs
    proof_before = cx.get(down_status_claim, detail="proof").value.model_dump(mode="json")
    pins_before = claim_proof_based_on(proof_before)
    assert len(pins_before) == 1
    assert pins_before[0].startswith(up_status_claim[:12])

    # 3. Run the Line to revise par.feed_item/down#status -> "done"
    run = cx.line(line_name).run()
    assert run.status == "succeeded", str(
        cx.get(f"ProcedureRun:{run.run_id}", detail="proof").value.get("terminal")
    )

    # 4. Assert Procedure revision cleared inherited based_on pins (based_on=())!
    down_card_after = cx.get("par.feed_item/down")
    down_status_row = next(row for row in down_card_after.value.claims if row.predicate == "status")
    assert down_status_row.value == "done", str(
        cx.get(f"ProcedureRun:{run.run_id}", detail="proof").value.get("nodes")
    )
    assert isinstance(down_status_row.claim, str)
    proof_after = cx.get(down_status_row.claim, detail="proof").value.model_dump(mode="json")
    assert claim_proof_based_on(proof_after) == ()

    # 5. Mutating/retiring the upstream Claim MUST NOT flag par.feed_item/down#status as stale
    with cx.tx(because="change upstream claim after procedure revision") as tx:
        tx.update(ParFeedItem, "up", status="done")
    down_after_upstream_change = cx.get("par.feed_item/down")
    status_row_final = next(
        row for row in down_after_upstream_change.value.claims if row.predicate == "status"
    )
    assert "stale" not in status_row_final.flags
    # Confirm zero stale findings for par.feed_item/down in next
    next_res = cx.next()
    stale_on_down = [
        item
        for item in next_res.items
        if down_status_row.claim in str(item.subject_identity)
        and "stale" in str(item.reason).lower()
    ]
    assert stale_on_down == []
