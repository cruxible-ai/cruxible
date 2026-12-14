"""Wave 2 F5.1: Declarative cx.pipeline(...), w.<kind>.emit(...), review view, and staging."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, Field, Subject
from cruxible_client.advanced import (
    PipelineError,
    PipelineStalePreviewError,
)
from cruxible_client.contracts.authoring.inputs import (
    CaptureContractInput,
    ContractInput,
)
from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
from cruxible_client.contracts.proposal_summary import ReviewProcedureDefinition
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.cli.provider_publish import _PipelineBinding, _stage_pipeline_source
from cruxible_core.errors import ConfigError


class _Advisory(Subject):
    kind: ClassVar[str] = "sec.advisory"
    slug: Annotated[str, Field(key=True, max_len=32)]
    status: Annotated[
        Literal["affected", "not_affected"],
        Field(role="observation", contracts=("sec.raw_source",)),
    ]
    summary: Annotated[
        str | None,
        Field(max_len=256, role="observation", contracts=("sec.raw_source",)),
    ] = None


def _connect(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime.now(UTC),
    )


def _seed_advisory_world(cx: Cruxible) -> None:
    with cx.tx(because="seed advisory vocabulary for pipeline tests") as seed:
        seed.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="sec.raw_source",
                    shape="http_response",
                    grade="observed",
                ),
            )
        )
        seed.schema(_Advisory)
    assert seed.receipt is not None and seed.receipt.status == "accepted", seed.receipt


def test_emit_validation_pipeline_review_summary_and_stale_preview(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    """w.<kind>.emit() + cx.pipeline() synthesize artifacts, show review summary, guard drift."""

    client, instance_id, reviewer_key = playbill_http
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cx = _connect(client, instance_id, workspace)
    _seed_advisory_world(cx)

    # Key ClaimType in emit(fields=...) with create='if_absent' refuses immediately.
    with pytest.raises(PipelineError, match="do not include key ClaimType"):
        cx.target("sec.advisory", fields=("slug", "status"), create="if_absent")

    # Unknown field refuses immediately.
    with pytest.raises(Exception, match="not declared on SubjectKind"):
        cx.target("sec.advisory", fields=("nonexistent_field",))

    target = cx.target("sec.advisory", fields=("status",), create="if_absent")
    assert target.subject_kind == "sec.advisory"
    assert target.predicates == ("sec.advisory.status",)

    pipe = cx.pipeline(
        "sec.triage",
        inputs=cx.file_input(
            "source",
            capture_contract="sec.raw_source",
            logical_source="advisory.feed",
        ),
        outputs=target,
        refusals=("unknown_package", "missing_cve"),
        description="Reduce advisory feed into advisory status claims.",
        rationale="Create declarative triage pipeline.",
    )
    plan = pipe.plan()
    assert plan.capability_ref == "sec.triage.reduce@1"
    assert plan.input_contract == "sec.triage.in@1"
    assert plan.output_contract == "sec.triage.out@1"
    assert plan.derived_capture_contract == "sec.triage.derived"
    assert plan.record_sets == (("advisory", "sec.triage.advisory.row@1"),)
    assert plan.refusal_contract == "sec.triage.refusal@1"
    assert plan.refusal_codes == ("missing_cve", "unknown_package")
    assert plan.claim_type_evidence_updates == ()

    with cx.tx(because="Preview declarative triage pipeline.", dry_run=True) as preview_tx:
        preview_tx.stage(pipe)
    assert preview_tx.receipt is not None and preview_tx.receipt.status == "would_accept"

    # Advancing accepted head after planning triggers stale-coordinate refusal on tx.stage.
    with cx.tx(because="unrelated contract bump") as bump_tx:
        bump_tx.add_definitions(
            ContractInput(
                kind="contract", name="sec.unrelated_bump", version=1, fields={"x": "string"}
            )
        )
    assert bump_tx.receipt is not None and bump_tx.receipt.status == "accepted"
    with pytest.raises(PipelineStalePreviewError, match="accepted head moved"):
        with cx.tx(because="Stage stale pipeline") as stale_tx:
            stale_tx.stage(pipe)

    # Fresh pipeline staged via cx.tx(accept="never") -> inspect proposal review summary.
    pipe2 = cx.pipeline(
        "sec.triage",
        inputs=cx.file_input(
            "source",
            capture_contract="sec.raw_source",
            logical_source="advisory.feed",
        ),
        outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
        refusals=("unknown_package", "missing_cve"),
        description="Reduce advisory feed into advisory status claims.",
        rationale="Create declarative triage pipeline.",
    )
    with cx.tx(because="Create declarative triage pipeline.", accept="never") as prop_tx:
        prop_tx.stage(pipe2)
    assert prop_tx.receipt is not None and prop_tx.receipt.proposal_id is not None
    proposal = cx.proposal(prop_tx.receipt.proposal_id)

    reviewed = proposal.review()
    summary = reviewed.summary
    proc_defs = [d for d in summary.definitions if d.kind == "Procedure" and d.name == "sec.triage"]
    assert len(proc_defs) == 1
    proc_detail = proc_defs[0].detail
    assert isinstance(proc_detail, ReviewProcedureDefinition)
    assert proc_detail.authority == "settle"
    assert "reduce -> sec.triage.reduce@1" in proc_detail.slots
    assert "read_file -> workspace.file@1" in proc_detail.slots
    assert len(proc_detail.emissions) == 1
    em = proc_detail.emissions[0]
    assert em.subject_kind == "sec.advisory"
    assert em.create == "if_absent"
    assert em.keys == ("slug",)
    assert em.fields == ("sec.advisory.status",)
    assert em.evidence_captures == ("sec.triage.derived",)
    assert em.evidence_grade == "derived"

    # Underlying ledger artifacts remain individually inspectable in proposal review.
    def_kinds = {d.kind for d in summary.definitions}
    assert {"Contract", "CaptureContract", "Capability", "Procedure"} == def_kinds

    # Human text rendering surfaces emitted fields, keys, evidence grade, and creation authority.
    rendered = str(summary)
    assert "sec.advisory" in rendered
    assert "create=if_absent" in rendered
    assert "keys=slug" in rendered
    assert "fields=sec.advisory.status" in rendered
    assert "[derived]" in rendered

    # Approve and activate the pipeline proposal.
    proposal.approve(signer=cx.signer("reviewer", key=reviewer_key), reviewed=reviewed, hold=True)
    activation = proposal.activate()
    assert activation.status == "accepted"


def test_pipeline_idempotent_reuse_and_incompatible_capture_contract_succession(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    """Identical re-planning reuses artifacts; incompatible layout allocates a new CC name."""

    client, instance_id, _key = playbill_http
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cx = _connect(client, instance_id, workspace)
    _seed_advisory_world(cx)

    pipe1 = cx.pipeline(
        "sec.triage",
        inputs=cx.file_input(
            "source",
            capture_contract="sec.raw_source",
            logical_source="advisory.feed",
        ),
        outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
    )
    with cx.tx(because="Register sec.triage v1") as tx1:
        tx1.stage(pipe1)
    assert tx1.receipt is not None and tx1.receipt.status == "accepted", tx1.receipt

    # Identical schema re-plan reuses every synthesized Contract, CaptureContract, and Capability.
    pipe2 = cx.pipeline(
        "sec.triage",
        inputs=cx.file_input(
            "source",
            capture_contract="sec.raw_source",
            logical_source="advisory.feed",
        ),
        outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
    )
    plan2 = pipe2.plan()
    assert plan2.created_artifacts == ()
    assert "CaptureContract:sec.triage.derived" in plan2.reused_artifacts
    assert "Capability:sec.triage.reduce@1" in plan2.reused_artifacts
    assert plan2.claim_type_evidence_updates == ()

    # Adding a second emitted field changes row Contract & CaptureContract layout:
    # allocates row@2, derived CaptureContract `sec.triage.derived.v2`, out@2, reduce@2,
    # with the new CaptureContract admitted through the same family.
    pipe3 = cx.pipeline(
        "sec.triage",
        inputs=cx.file_input(
            "source",
            capture_contract="sec.raw_source",
            logical_source="advisory.feed",
        ),
        outputs=cx.target("sec.advisory", fields=("status", "summary"), create="if_absent"),
    )
    plan3 = pipe3.plan()
    assert plan3.record_sets == (("advisory", "sec.triage.advisory.row@2"),)
    assert plan3.derived_capture_contract == "sec.triage.derived.v2"
    assert plan3.output_contract == "sec.triage.out@2"
    assert plan3.capability_ref == "sec.triage.reduce@2"
    assert plan3.claim_type_evidence_updates == ()
    with cx.tx(because="Register sec.triage v2") as tx3:
        tx3.stage(pipe3)
    assert tx3.receipt is not None and tx3.receipt.status == "accepted", tx3.receipt

    # Explicit capture_contract colliding with an incompatible existing CaptureContract refuses.
    bad_pipe = cx.pipeline(
        "sec.other",
        inputs=cx.file_input(
            "source",
            capture_contract="sec.raw_source",
            logical_source="advisory.feed",
        ),
        outputs=cx.target("sec.advisory", fields=("summary",), create="if_absent"),
        capture_contract="sec.triage.derived",
    )
    with pytest.raises(PipelineError, match="incompatible shape, grade, decoding, or layout"):
        bad_pipe.plan()


def test_stage_pipeline_source_validation_and_explicit_derive_refusal(tmp_path: Path) -> None:
    """Staging enforces plain-function rules, --fn selection, and explicit @derive refusal."""

    binding = _PipelineBinding(
        pipeline="sec.triage",
        coordinate=None,
        slot_name="reduce",
        operation_name="sec.triage.reduce",
        serves="sec.triage.reduce",
        input_contract="sec.triage.in@1",
        output_contract="sec.triage.out@1",
        description="Pure reducer for pipeline sec.triage.",
        capture_inputs=("source",),
        out_capture_field="reduced",
        record_sets=("advisory",),
        refusals={"unknown_package": {"contract": "sec.triage.refusal@1", "absorbable": False}},
    )
    py_file = tmp_path / "triage.py"

    # 1. Single public def (plus private helper) auto-selects cleanly.
    plain = b"def _helper(x):\n    return x\n\ndef reduce(source):\n    return []\n"
    staged, chosen = _stage_pipeline_source(plain, file=py_file, fn=None, binding=binding)
    assert chosen == "reduce"
    assert b"__cruxible_pipeline_op__" in staged
    assert b"sec.triage.reduce" in staged
    assert b"unknown_package" in staged
    # Determinism: exact same bytes every time.
    staged2, _ = _stage_pipeline_source(plain, file=py_file, fn=None, binding=binding)
    assert staged == staged2

    # 2. Multiple public defs require --fn, and --fn selects the named function.
    multi = b"def one(source):\n    return []\n\ndef two(source):\n    return []\n"
    with pytest.raises(ConfigError, match="multiple top-level functions.*--fn"):
        _stage_pipeline_source(multi, file=py_file, fn=None, binding=binding)
    _, chosen2 = _stage_pipeline_source(multi, file=py_file, fn="two", binding=binding)
    assert chosen2 == "two"

    # 3. Explicit @derive refuses --pipeline.
    explicit = (
        b"from cruxible_provider_runtime import derive\n"
        b"@derive('x', serves='x', input_contract='a@1', output_contract='b@1')\n"
        b"def f(x):\n    return {}\n"
    )
    with pytest.raises(ConfigError, match="already defines an explicit @derive"):
        _stage_pipeline_source(explicit, file=py_file, fn=None, binding=binding)

    # 4. Async / generator functions refuse cleanly.
    with pytest.raises(ConfigError, match="async"):
        _stage_pipeline_source(
            b"async def reduce(source):\n    return []\n", file=py_file, fn=None, binding=binding
        )
    with pytest.raises(ConfigError, match="generator"):
        _stage_pipeline_source(
            b"def reduce(source):\n    yield {}\n", file=py_file, fn=None, binding=binding
        )


def test_state_input_accepts_compact_query_spec_envelope(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    """cx.state_input(query=...) handles compact QuerySpecInput envelopes with and without row."""

    from cruxible_client.contracts.authoring.inputs import QueryDefinitionInput
    from cruxible_client.contracts.query.authored import QuerySpecInput

    client, instance_id, _key = playbill_http
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cx = _connect(client, instance_id, workspace)
    _seed_advisory_world(cx)

    with cx.tx(
        because="Seed compact saved queries with and without pinned row_contract."
    ) as seed_q:
        seed_q.add_definitions(
            ContractInput(
                kind="contract",
                name="sec.compact_row",
                version=1,
                fields={"status": "enum[affected, not_affected]"},
                description="Row contract for compact saved query.",
            ),
            QueryDefinitionInput(
                kind="query_definition",
                query_definition=QuerySpecInput.model_validate(
                    {
                        "query": "sec.compact_typed",
                        "row": "sec.compact_row@1",
                        "from": {"a": "sec.advisory"},
                        "fields": [{"status": "a.status"}],
                    }
                ),
            ),
            QueryDefinitionInput(
                kind="query_definition",
                query_definition=QuerySpecInput.model_validate(
                    {
                        "query": "sec.compact_untyped",
                        "from": {"a": "sec.advisory"},
                        "fields": [{"status": "a.status"}],
                    }
                ),
            ),
        )
    assert seed_q.receipt is not None and seed_q.receipt.status == "accepted", seed_q.receipt

    # Confirm the daemon actually serves both envelopes in compact QuerySpecInput form.
    typed_proof = cx._get("QueryDefinition:sec.compact_typed", "proof", None, None).proof  # noqa: SLF001
    assert isinstance(typed_proof, dict)
    typed_env = typed_proof["envelope"]
    assert "query" in typed_env and "from" in typed_env and "artifact_format" not in typed_env
    assert typed_env["row"] == "sec.compact_row@1"

    untyped_proof = cx._get("QueryDefinition:sec.compact_untyped", "proof", None, None).proof  # noqa: SLF001
    assert isinstance(untyped_proof, dict)
    untyped_env = untyped_proof["envelope"]
    assert "query" in untyped_env and "row" not in untyped_env

    target = cx.target("sec.advisory", fields=("status",), create="if_absent")

    # Compact query without pinned row contract raises PipelineError (not ValidationError).
    with pytest.raises(PipelineError, match="row_contract"):
        cx.pipeline(
            "sec.compact_missing_row",
            inputs=[cx.state_input("baseline", query="sec.compact_untyped")],
            outputs=target,
        ).plan()

    # Compact query with pinned row contract plans and previews cleanly.
    pipe = cx.pipeline(
        "sec.compact_ok",
        inputs=[cx.state_input("baseline", query="sec.compact_typed")],
        outputs=target,
        description="Read compact saved query baseline into pipeline reducer.",
        rationale="Verify compact QuerySpecInput envelope support in state_input.",
    )
    plan = pipe.plan()
    assert plan.input_contract == "sec.compact_ok.in@1"
    with cx.tx(because="Preview compact query pipeline", dry_run=True) as prev_q:
        prev_q.stage(pipe)
    assert prev_q.receipt is not None and prev_q.receipt.status == "would_accept"
    synth = pipe._synthesize()
    in_contract = next(
        spec for name, _ver, spec, _desc in synth.contracts_to_author if name == "sec.compact_ok.in"
    )
    assert in_contract["baseline"].startswith("list<sec.compact_row@1>")


def test_state_input_rejects_non_canonical_subject_at_construction_and_preview(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    """cx.state_input and pipeline preview reject kind-prefixed and non-canonical subject IDs."""

    from cruxible_client.authoring.pipeline import StatePipelineInput

    # Kind-prefixed subject with subject_kind suggests the bare canonical id.
    with pytest.raises(
        PipelineError, match=r"pass the bare subject id 'w01' instead of 'waiver/w01'"
    ):
        Cruxible.state_input(
            "waiver_state",
            claim_type="waiver.status",
            subject="waiver/w01",
            subject_kind="waiver",
        )

    # Kind-prefixed subject without subject_kind also suggests subject_kind.
    with pytest.raises(
        PipelineError,
        match=r"pass the bare subject id 'w01' with subject_kind='waiver' instead of 'waiver/w01'",
    ):
        Cruxible.state_input(
            "waiver_state",
            claim_type="waiver.status",
            subject="waiver/w01",
        )

    # Qualified Subject:<kind>/<id> form suggests the bare canonical id.
    with pytest.raises(
        PipelineError,
        match=r"pass the bare subject id 'w01' instead of 'Subject:waiver/w01'",
    ):
        Cruxible.state_input(
            "waiver_state",
            claim_type="waiver.status",
            subject="Subject:waiver/w01",
            subject_kind="waiver",
        )

    # Uppercase bare subject suggests the lowercase canonical id.
    with pytest.raises(
        PipelineError, match=r"pass the lowercase bare subject id 'adv-1' instead of 'ADV-1'"
    ):
        Cruxible.state_input(
            "adv_state",
            claim_type="sec.advisory.status",
            subject="ADV-1",
            subject_kind="sec.advisory",
        )

    # Leading digit / empty / overlong / unfixable strings refuse with canonical rules.
    for bad in ("", "123", "-w01", "waiver/", "a" * 257, "w01 bad"):
        with pytest.raises(PipelineError, match="not a canonical subject id"):
            Cruxible.state_input(
                "bad_state",
                claim_type="waiver.status",
                subject=bad,
                subject_kind="waiver",
            )

    # Canonical bare subject ids are accepted.
    ok = Cruxible.state_input(
        "waiver_state",
        claim_type="waiver.status",
        subject="w01",
        subject_kind="waiver",
    )
    assert ok.subject == "w01"

    # Lowering / preview also defends against a bypassed StatePipelineInput instance.
    client, instance_id, _key = playbill_http
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cx = _connect(client, instance_id, workspace)
    _seed_advisory_world(cx)
    bypassed = object.__new__(StatePipelineInput)
    object.__setattr__(bypassed, "name", "adv_state")
    object.__setattr__(bypassed, "query", None)
    object.__setattr__(bypassed, "claim_type", "sec.advisory.status")
    object.__setattr__(bypassed, "subject", "sec.advisory/adv-1")
    object.__setattr__(bypassed, "subject_kind", "sec.advisory")
    object.__setattr__(bypassed, "subject_param", None)
    object.__setattr__(bypassed, "params", ())
    object.__setattr__(bypassed, "all", None)
    object.__setattr__(bypassed, "description", None)
    with pytest.raises(
        PipelineError,
        match=r"pass the bare subject id 'adv-1' instead of 'sec\.advisory/adv-1'",
    ):
        cx.pipeline(
            "sec.bad_subject_preview",
            inputs=bypassed,
            outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
        ).plan()


def test_glob_and_optional_inputs_compile_and_run_locally(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    client, instance_id, _ = playbill_http
    cx = _connect(client, instance_id, tmp_path)
    _seed_advisory_world(cx)

    def reduce(feeds: list[Any], config: Any) -> list[dict[str, str]]:
        status = config.text if config is not None else "affected"
        return [{"slug": item.text, "status": status} for item in feeds]

    pipe = cx.pipeline(
        "sec.files",
        inputs=[
            cx.files_input("feeds", glob="feeds/**/*.json", max_files=2),
            cx.file_input(
                "config",
                capture_contract="sec.raw_source",
                logical_source="sec.config",
                optional=True,
            ),
        ],
        outputs=cx.target("sec.advisory", fields=("status",)),
        fn=reduce,
    )
    rows, result = pipe.test(feeds=["one", "two"])
    assert result.status == "would_write"
    assert result.settled is False
    assert rows and rows["advisory"][1] == {"slug": "two", "status": "affected"}
    empty_result = pipe.test(feeds=[], config=None)
    assert empty_result.writes == {"advisory": []}
    assert empty_result.status == "no_changes"
    assert empty_result.settled is False
    with pytest.raises(PipelineError, match="at most 2"):
        pipe.test(feeds=[1, 2, 3])
    with cx.tx(because="Preview glob/optional pipeline", dry_run=True) as prev_glob:
        prev_glob.stage(pipe)
    assert prev_glob.receipt is not None and prev_glob.receipt.status == "would_accept"

    def hold_only() -> dict[str, list[dict[str, str]]]:
        return {"advisory": [], "holds": [{"target": "two", "reason": "No status"}]}

    held_rows, held_gate = pipe.test(hold_only, feeds=[])
    assert held_rows == hold_only()
    assert held_gate.status == "held" and held_gate.settled is False
    with pytest.raises(PipelineError, match="invalid holds"):
        pipe.test(lambda: {"advisory": [], "holds": [{"target": "two"}]}, feeds=[])
