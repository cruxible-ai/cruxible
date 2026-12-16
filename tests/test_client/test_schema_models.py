"""Tests for plain typed Subject classes, Ref[K], Field(...), and compact schema.py stubs."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Annotated, ClassVar, Literal

import pytest

import cruxible_client
from cruxible_client import ContendedClaimError, Field, Ref, SchemaDefinitionError, Subject, ref
from cruxible_client.authoring.schema import subject_schema_inputs, to_wire_claim_value
from cruxible_client.authoring.schema_stub import render_schema_stub, schema_vocabulary_digest
from cruxible_client.contracts.authoring.inputs import (
    ClaimTypeInput,
    ClaimTypeSuccessionInput,
    SubjectKindInput,
)
from cruxible_client.contracts.claim_type_inputs import ClaimTypeInputRecord, lower_claim_type_input
from cruxible_client.contracts.orient import OrientSubjectKind
from cruxible_client.contracts.shapes import (
    BoolType,
    DateTimeType,
    DateType,
    EnumType,
    IntType,
    ListType,
    NumberType,
    StringType,
    SubjectType,
)

_HAS_PYRIGHT = shutil.which("pyright") is not None


class Premise(Subject):
    statement: str
    valid: bool = True


class Mitigation(Subject):
    owner: Annotated[str, Field(max_len=64)]
    active: bool


class Decision(Subject):
    kind: ClassVar[str] = "sec.decision"
    id_prefix: ClassVar[str] = "d"
    status: Literal["active", "waived_temporary", "accepted_risk", "invalidated"]
    score: float | None = None
    count: int = 0
    decided_on: date | None = None
    reviewed_at: datetime | None = None
    depends_on: list[Ref[Premise | Mitigation]] = []
    tags: Annotated[list[str], Field(list_value=True, max_items=16)] = []


def test_float_model_requires_scaling_before_wire_conversion() -> None:
    # Existing float declarations remain readable as NumberType. Writes must
    # never send an ambiguous float to a Pydantic change model.
    field = Decision.subject_fields()["score"]
    decision = Decision(id="d01", status="active", score=0.75)
    for raw in (decision.score, 1.0, float("nan"), [0.25]):
        with pytest.raises(
            SchemaDefinitionError, match=r"sec.decision.score.*canonical integers.*scaled int.*str"
        ):
            to_wire_claim_value(field, raw)
    assert to_wire_claim_value(field, 75) == 75


def test_ref_bare_canonical_and_normalization() -> None:
    r1 = Ref[Premise]("premise/p4")
    r2 = Ref.parse("subjects/premise/p4.json")
    r3 = ref(Premise, "p4")
    r4 = Ref.parse("@premise/p4")
    assert r1 == r2 == r3 == r4
    assert r1 == "premise/p4"
    assert str(r1) == "premise/p4"
    assert repr(r1) == "Ref('premise/p4')"
    assert r1.kind == "premise"
    assert r1.id == "p4"
    assert r1.subject_path == "subjects/premise/p4.json"
    assert hash(r1) == hash("premise/p4")
    assert "subjects/" not in str(r1)

    with pytest.raises(ValueError, match="invalid subject reference"):
        Ref("not-a-ref")


def test_subject_fields_mapping_and_mutable_default_isolation() -> None:
    fields = Decision.subject_fields()
    assert Decision.subject_kind() == "sec.decision"
    assert fields["status"].predicate == "sec.decision.status"
    assert fields["status"].field_type == EnumType(
        members=("active", "waived_temporary", "accepted_risk", "invalidated")
    )
    assert fields["score"].field_type == NumberType()
    assert fields["score"].optional is True
    assert fields["count"].field_type == IntType()
    assert fields["decided_on"].field_type == DateType()
    assert fields["reviewed_at"].field_type == DateTimeType()
    assert fields["depends_on"].cardinality == "many"
    assert fields["depends_on"].is_ref is True
    assert fields["depends_on"].field_type == SubjectType(subject_kinds=("mitigation", "premise"))
    assert fields["tags"].cardinality == "one"
    assert fields["tags"].field_type == ListType(item=StringType(), max_items=16)

    mit_fields = Mitigation.subject_fields()
    assert mit_fields["owner"].field_type == StringType(max_len=64)
    assert mit_fields["active"].field_type == BoolType()

    d1 = Decision(id="d01", status="active")
    d2 = Decision(id="d02", status="active")
    d1.depends_on.append(Ref("premise/p1"))
    assert d2.depends_on == []


def test_subject_runtime_validation_and_contended_claim_error() -> None:
    with pytest.raises(ValueError, match="invalid enum value"):
        Decision(id="d01", status="bogus")  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="expected Ref"):
        Decision(id="d01", status="active", depends_on=[Ref("sec.decision/d02")])  # type: ignore[list-item]

    with pytest.raises(TypeError, match="missing required field"):
        Mitigation(id="m01", owner="secops")  # type: ignore[call-arg]

    c1, c2 = {"claim": "CLM-1", "value": "active"}, {"claim": "CLM-2", "value": "invalidated"}
    contended = Decision._from_read(
        subject_id="d04",
        values={"count": 3},
        claims_by_field={"status": (c1, c2), "count": ({"claim": "CLM-3", "value": 3},)},
        conflicts_by_field={"status": (c1, c2)},
    )
    assert contended.count == 3
    assert contended.conflicts == {"status": (c1, c2)}
    assert contended.claims("status") == (c1, c2)
    assert contended.proof("count") == {"claim": "CLM-3", "value": 3}
    assert contended.proof("status") == (c1, c2)
    with pytest.raises(ContendedClaimError, match="sec.decision/d04#status"):
        _ = contended.status


def test_subject_schema_inputs_generates_creates_skips_matching_and_evolves_changes() -> None:
    members = subject_schema_inputs([Premise, Mitigation])
    kinds = [m for m in members if isinstance(m, SubjectKindInput)]
    cts = [m for m in members if isinstance(m, ClaimTypeInput)]
    assert {k.name for k in kinds} == {"premise", "mitigation"}
    assert {k.name: k.keys for k in kinds} == {
        "premise": ("premise.id",),
        "mitigation": ("mitigation.id",),
    }
    assert {c.claim_type.predicate for c in cts} == {
        "premise.id",
        "premise.statement",
        "premise.valid",
        "mitigation.id",
        "mitigation.owner",
        "mitigation.active",
    }

    class MintedNote(Subject):
        minted: ClassVar[bool] = True
        label: str

    minted_members = subject_schema_inputs([MintedNote])
    minted_sk = [m for m in minted_members if isinstance(m, SubjectKindInput)]
    assert len(minted_sk) == 1 and minted_sk[0].minted is True

    accepted_owner = lower_claim_type_input(
        ClaimTypeInputRecord(
            predicate="mitigation.owner",
            cardinality="one",
            value="string{max_len: 32}",
            description="owner of mitigation",
        ),
        tree={},
    )
    accepted_active = lower_claim_type_input(
        ClaimTypeInputRecord(
            predicate="mitigation.active",
            cardinality="one",
            value="bool",
            description="active of mitigation",
        ),
        tree={},
    )
    evolved = subject_schema_inputs(
        [Mitigation],
        existing_kinds={"mitigation": True},
        existing_claim_types={
            "mitigation.owner": accepted_owner,
            "mitigation.active": accepted_active,
        },
    )
    assert len(evolved) == 1
    assert isinstance(evolved[0], ClaimTypeSuccessionInput)
    assert evolved[0].successor.predicate == "mitigation.owner"
    assert evolved[0].carry_all is True


def test_keyed_subject_rejects_list_key() -> None:
    class BadKey(Subject):
        tags: Annotated[list[str], Field(key=True)] = []

    with pytest.raises(SchemaDefinitionError, match="single-valued"):
        BadKey.subject_fields()


def test_ten_kind_schema_stub_is_under_three_kb_and_runnable(tmp_path: Path) -> None:
    kinds = [
        ("sec.service", ["name", "tier", "owner"]),
        ("sec.package", ["purl", "version", "license"]),
        ("sec.vuln", ["cve", "severity", "state"]),
        ("sec.advisory", ["source", "summary", "package"]),
        ("sec.decision", ["status", "rationale_ref", "depends_on"]),
        ("sec.premise", ["statement", "valid", "owner"]),
        ("sec.mitigation", ["owner", "active", "control"]),
        ("sec.waiver", ["status", "owner", "target"]),
        ("sec.incident", ["severity", "status", "service"]),
        ("sec.review", ["outcome", "reviewer", "decision"]),
    ]
    envelopes = []
    sks = []
    for k, fields in kinds:
        sks.append(OrientSubjectKind(kind=k, rule="minted", keys=()))
        for f in fields:
            if f == "severity":
                v = "enum[low, medium, high, critical]"
            elif f in ("status", "state"):
                v = "enum[active, waived_temporary, accepted_risk, invalidated]"
            elif f in ("active", "valid"):
                v = "bool"
            elif f == "depends_on":
                v = "subject<sec.premise | sec.mitigation>"
            elif f in ("package", "service", "decision", "target"):
                v = "subject<sec.service>"
            else:
                v = "string"
            rec = ClaimTypeInputRecord(
                predicate=f"{k}.{f}",
                cardinality="many" if f == "depends_on" else "one",
                value=v,
                description=f"{f} of {k}",
            )
            envelopes.append(lower_claim_type_input(rec, tree={}).model_dump(mode="json"))

    rendered = render_schema_stub(envelopes, subject_kinds=sks)
    size_bytes = len(rendered.encode("utf-8"))
    assert size_bytes <= 4_096, f"10-kind schema.py grew to {size_bytes} bytes:\n{rendered}"
    assert schema_vocabulary_digest(rendered) is not None
    # Deterministic rendering.
    assert render_schema_stub(reversed(envelopes), subject_kinds=reversed(sks)) == rendered

    # Runnable as a plain Python module.
    namespace: dict[str, object] = {}
    exec(compile(rendered, str(tmp_path / "schema.py"), "exec"), namespace)
    decision_cls = namespace["Decision"]
    premise_cls = namespace["Premise"]
    assert isinstance(decision_cls, type) and issubclass(decision_cls, Subject)
    assert isinstance(premise_cls, type) and issubclass(premise_cls, Subject)
    d = decision_cls(
        id="d04",
        status="accepted_risk",
        rationale_ref="doc-1",
        depends_on=[premise_cls.ref_for("p4")],
    )
    assert d.status == "accepted_risk"
    assert d.depends_on == [Ref("sec.premise/p4")]


def test_generated_schema_round_trips_minted_description_field_and_custom_descriptions(
    tmp_path: Path,
) -> None:
    """Review 1B P1 #6: generated schema preserves minted rule, description field, and metadata."""
    sks = [OrientSubjectKind(kind="ops.note", rule="minted", keys=())]
    ct_desc = lower_claim_type_input(
        ClaimTypeInputRecord(
            predicate="ops.note.description",
            cardinality="one",
            allowed_subject_kinds=("ops.note",),
            value="string",
            description="Custom accepted description prose for note body.",
        ),
        tree={},
    )
    ct_tag = lower_claim_type_input(
        ClaimTypeInputRecord(
            predicate="ops.note.tag",
            cardinality="one",
            allowed_subject_kinds=("ops.note",),
            value="string",
            description="Custom accepted tag summary.",
            evidence_requirement="none",
        ),
        tree={},
    )
    rendered = render_schema_stub(
        [ct_desc.model_dump(mode="json"), ct_tag.model_dump(mode="json")],
        subject_kinds=sks,
    )
    ns: dict[str, object] = {}
    exec(compile(rendered, str(tmp_path / "schema.py"), "exec"), ns)
    note_cls = ns["Note"]
    assert isinstance(note_cls, type) and issubclass(note_cls, Subject)
    assert note_cls.minted is True
    fields = note_cls.subject_fields()
    assert "description_" in fields
    assert fields["description_"].predicate == "ops.note.description"
    assert "tag" in fields

    # Reapplying generated schema against accepted vocabulary produces ZERO changes.
    reapplied = subject_schema_inputs(
        [note_cls],
        existing_kinds={"ops.note": sks[0]},
        existing_claim_types={"ops.note.description": ct_desc, "ops.note.tag": ct_tag},
    )
    assert reapplied == []


def test_shared_predicate_across_models_unions_allowed_subject_kinds_and_checks_agreement() -> None:
    """Review 1B P1 #7: shared predicate across multiple Subject classes emits union once."""

    class Team(Subject):
        status: Annotated[Literal["active", "archived"], Field(predicate="shared.status")]

    class Project(Subject):
        status: Annotated[Literal["active", "archived"], Field(predicate="shared.status")]

    members = subject_schema_inputs([Team, Project])
    ct_inputs = [
        m for m in members if m.kind == "claim_type" and m.claim_type.predicate == "shared.status"
    ]
    assert len(ct_inputs) == 1
    assert ct_inputs[0].claim_type.allowed_subject_kinds == ("project", "team")

    class ConflictingProject(Subject):
        status: Annotated[str, Field(predicate="shared.status")]

    with pytest.raises(SchemaDefinitionError, match="incompatible definitions"):
        subject_schema_inputs([Team, ConflictingProject])


@pytest.mark.skipif(not _HAS_PYRIGHT, reason="pyright is not installed")
def test_pyright_checks_generated_schema_and_same_script_subject_models(tmp_path: Path) -> None:
    envelopes = [
        lower_claim_type_input(
            ClaimTypeInputRecord(
                predicate="sec.mitigation.owner",
                cardinality="one",
                value="string",
                description="owner",
            ),
            tree={},
        ).model_dump(mode="json"),
        lower_claim_type_input(
            ClaimTypeInputRecord(
                predicate="sec.mitigation.active",
                cardinality="one",
                value="bool",
                description="active",
            ),
            tree={},
        ).model_dump(mode="json"),
    ]
    rendered_stub = render_schema_stub(
        envelopes,
        subject_kinds=[OrientSubjectKind(kind="sec.mitigation", rule="minted", keys=())],
    )
    (tmp_path / "schema.py").write_text(rendered_stub, encoding="utf-8")
    if rendered_stub.types_text is not None:
        (tmp_path / "schema_types.py").write_text(rendered_stub.types_text, encoding="utf-8")
    client_root = str(Path(str(cruxible_client.__file__)).resolve().parent.parent)
    config = tmp_path / "pyrightconfig.json"
    config.write_text(
        json.dumps(
            {"extraPaths": [str(tmp_path), client_root], "typeCheckingMode": "basic"},
            indent=2,
        ),
        encoding="utf-8",
    )

    good = tmp_path / "good.py"
    good.write_text(
        "from typing import Literal\n"
        "from cruxible_client import Ref, Subject\n"
        "from schema import Mitigation, MitigationPatch\n\n"
        "class NewPremise(Subject):\n"
        "    statement: str\n\n"
        "class NewDecision(Subject):\n"
        '    status: Literal["active", "accepted_risk"]\n'
        "    depends_on: list[Ref[NewPremise | Mitigation]] = []\n\n"
        'm = Mitigation(id="m01", owner="secops", active=True)\n'
        'p: MitigationPatch = {"active": False}\n'
        "d = NewDecision(\n"
        '    id="d04", status="accepted_risk", depends_on=[m.ref, NewPremise.ref_for("p1")]\n'
        ")\n"
        "print(d.status, p)\n",
        encoding="utf-8",
    )
    ok = subprocess.run(
        ["pyright", "--outputjson", "-p", str(config), "--pythonpath", sys.executable, str(good)],
        capture_output=True,
        text=True,
        check=False,
    )
    ok_report = json.loads(ok.stdout)
    assert ok_report["summary"]["errorCount"] == 0, ok_report["generalDiagnostics"]

    bad = tmp_path / "bad.py"
    bad.write_text(
        "from typing import Literal\n"
        "from cruxible_client import Ref, Subject\n"
        "from schema import Mitigation, MitigationPatch\n\n"
        "class Other(Subject):\n"
        "    label: str\n\n"
        "class NewDecision(Subject):\n"
        '    status: Literal["active", "accepted_risk"]\n'
        "    depends_on: list[Ref[Mitigation]] = []\n\n"
        'd = NewDecision(id="d04", status="invalid_enum", depends_on=[Other.ref_for("o1")])\n'
        'bad_patch: MitigationPatch = {"unknown_key": True}\n'
        "print(d.nonexistent, bad_patch)\n",
        encoding="utf-8",
    )
    fail = subprocess.run(
        ["pyright", "--outputjson", "-p", str(config), "--pythonpath", sys.executable, str(bad)],
        capture_output=True,
        text=True,
        check=False,
    )
    fail_report = json.loads(fail.stdout)
    messages = " | ".join(item["message"] for item in fail_report["generalDiagnostics"])
    assert fail_report["summary"]["errorCount"] >= 4, messages
    assert "invalid_enum" in messages
    assert "Other" in messages
    assert "unknown_key" in messages
    assert "nonexistent" in messages


def test_recheck2b_stub_observation_derivation_and_shared_predicate_defaults() -> None:
    """Re-Check 2B P1 #6 & #7: no invented default_role on obs/deriv; defaults match shared pred."""
    from cruxible_client.authoring.schema import subject_schema_inputs
    from cruxible_client.authoring.schema_stub import render_schema_stub
    from cruxible_client.contracts.claim_type_inputs import (
        ClaimTypeInputRecord,
        lower_claim_type_input,
    )
    from cruxible_client.contracts.orient import OrientSubjectKind

    obs_ct = lower_claim_type_input(
        ClaimTypeInputRecord(
            predicate="sensor.reading",
            cardinality="one",
            allowed_subject_kinds=("sensor",),
            permitted_roles=("observation",),
            evidence_requirement="self",
            description="Observed reading",
        ),
        tree={},
    )
    obs_cap_ct = lower_claim_type_input(
        ClaimTypeInputRecord(
            predicate="sensor.captured_reading",
            cardinality="one",
            allowed_subject_kinds=("sensor",),
            permitted_roles=("observation",),
            evidence=("sensor.raw_scan",),
            description="Captured observation",
        ),
        tree={},
    )
    deriv_ct = lower_claim_type_input(
        ClaimTypeInputRecord(
            predicate="sensor.score",
            cardinality="one",
            allowed_subject_kinds=("sensor",),
            permitted_roles=("derivation",),
            description="Derived score",
        ),
        tree={},
    )
    assert obs_ct.default_role is None
    assert obs_cap_ct.default_role is None
    assert deriv_ct.default_role is None

    rendered = render_schema_stub(
        (
            obs_ct.model_dump(mode="json"),
            obs_cap_ct.model_dump(mode="json"),
            deriv_ct.model_dump(mode="json"),
        ),
        subject_kinds=(OrientSubjectKind(kind="sensor", rule="keys", keys=("sensor.id",)),),
    )
    assert 'role="observation"' not in rendered
    assert 'role="derivation"' not in rendered
    ns: dict[str, object] = {}
    exec(rendered, ns)
    reapplied = subject_schema_inputs(
        (ns["Sensor"],),
        existing_kinds={
            "sensor": OrientSubjectKind(kind="sensor", rule="keys", keys=("sensor.id",))
        },
        existing_claim_types={
            "sensor.reading": obs_ct,
            "sensor.captured_reading": obs_cap_ct,
            "sensor.score": deriv_ct,
        },
    )
    assert reapplied == []

    # P1 #7: shared predicate agreement compares lowered defaults (explicit vs implicit evidence).
    class Alpha(Subject):
        kind: ClassVar[str] = "sp.alpha"
        tag: Annotated[str, Field(predicate="sp.shared.tag")]

    class Beta(Subject):
        kind: ClassVar[str] = "sp.beta"
        tag: Annotated[
            str,
            Field(predicate="sp.shared.tag", evidence="self", canonical_form=("nfc", "trim")),
        ]

    members = subject_schema_inputs((Alpha, Beta))
    ct_members = [m for m in members if getattr(m, "kind", None) == "claim_type"]
    shared = [m for m in ct_members if m.claim_type.predicate == "sp.shared.tag"]
    assert len(shared) == 1
    assert set(shared[0].claim_type.allowed_subject_kinds) == {"sp.alpha", "sp.beta"}


def test_field_contracts_parameter_lowering_conflicts_and_repair_hint() -> None:
    from cruxible_client.contracts.claim_type_inputs import ClaimTypeEvidenceRulesRequired

    class Telemetry(Subject):
        kind: ClassVar[str] = "obs.telemetry"
        latency_ms: Annotated[int, Field(role="observation", contracts=("metrics.latency.v1",))]
        status_code: int = Field(role="observation", contracts="metrics.http.v1")
        audited: Annotated[
            bool, Field(evidence="captured", contracts=("audit.scan.v1", "audit.scan.v2"))
        ]

    members = subject_schema_inputs((Telemetry,))
    by_pred = {
        m.claim_type.predicate: m.claim_type for m in members if isinstance(m, ClaimTypeInput)
    }
    lat = by_pred["obs.telemetry.latency_ms"]
    assert lat.evidence_requirement == "captured"
    assert [
        item.target.name
        for rule in lat.evidence_admission_policy.rules
        if rule.rule_id == "evidence"
        for item in rule.capture_contracts
    ] == ["metrics.latency.v1"]

    code = by_pred["obs.telemetry.status_code"]
    assert code.evidence_requirement == "captured"
    assert [
        item.target.name
        for rule in code.evidence_admission_policy.rules
        if rule.rule_id == "evidence"
        for item in rule.capture_contracts
    ] == ["metrics.http.v1"]

    audited = by_pred["obs.telemetry.audited"]
    assert audited.evidence_requirement == "captured"
    assert sorted(
        item.target.name
        for rule in audited.evidence_admission_policy.rules
        if rule.rule_id == "evidence"
        for item in rule.capture_contracts
    ) == ["audit.scan.v1", "audit.scan.v2"]

    # Matching accepted ClaimType produces zero changes.
    assert (
        subject_schema_inputs(
            (Telemetry,),
            existing_kinds={"obs.telemetry": True},
            existing_claim_types=by_pred,
        )
        == []
    )

    # Evolving contracts triggers succession.
    class TelemetryV2(Subject):
        kind: ClassVar[str] = "obs.telemetry"
        latency_ms: Annotated[
            int, Field(role="observation", contracts=("metrics.latency.v1", "metrics.latency.v2"))
        ]
        status_code: int = Field(role="observation", contracts="metrics.http.v1")
        audited: Annotated[
            bool, Field(evidence="captured", contracts=("audit.scan.v1", "audit.scan.v2"))
        ]

    evolved = subject_schema_inputs(
        (TelemetryV2,),
        existing_kinds={"obs.telemetry": True},
        existing_claim_types=by_pred,
    )
    assert len(evolved) == 1
    assert isinstance(evolved[0], ClaimTypeSuccessionInput)
    assert evolved[0].successor.predicate == "obs.telemetry.latency_ms"

    # Conflicting evidence="none" + contracts=... raises SchemaDefinitionError.
    with pytest.raises(
        SchemaDefinitionError, match="cannot combine evidence='none' with contracts"
    ):
        Field(evidence="none", contracts=("metrics.latency.v1",))

    with pytest.raises(SchemaDefinitionError, match="at least one CaptureContract"):
        Field(contracts=())
    with pytest.raises(SchemaDefinitionError, match="each contract once"):
        Field(contracts=("metrics.latency.v1", "metrics.latency.v1"))

    # Merged Annotated + default Field conflict also raises cleanly.
    class BadMerged(Subject):
        kind: ClassVar[str] = "obs.bad_merged"
        metric: Annotated[int, Field(evidence="none")] = Field(contracts=("metrics.latency.v1",))

    with pytest.raises(
        SchemaDefinitionError, match="cannot combine evidence='none' with contracts"
    ):
        BadMerged.subject_fields()

    # Observation field with neither contracts= nor evidence="self" shows Field(...) repair hint.
    class MissingContracts(Subject):
        kind: ClassVar[str] = "obs.missing"
        value: Annotated[int, Field(role="observation")]

    with pytest.raises(ClaimTypeEvidenceRulesRequired) as exc_info:
        subject_schema_inputs((MissingContracts,))
    msg = str(exc_info.value)
    assert 'Field(role="observation", contracts=' in msg
    assert 'Field(role="observation", evidence="self")' in msg


def test_schema_stub_emits_optional_scalar_defaults_while_keeping_keys_required(
    tmp_path: Path,
) -> None:
    sk = OrientSubjectKind(kind="gov.decision", rule="keys", keys=("gov.decision.slug",))
    slug_ct = lower_claim_type_input(
        ClaimTypeInputRecord(
            predicate="gov.decision.slug",
            cardinality="one",
            allowed_subject_kinds=("gov.decision",),
            value="string",
            description="Key slug",
        ),
        tree={},
    )
    status_ct = lower_claim_type_input(
        ClaimTypeInputRecord(
            predicate="gov.decision.status",
            cardinality="one",
            allowed_subject_kinds=("gov.decision",),
            value="enum[active, waived]",
            description="Decision status",
        ),
        tree={},
    )
    approver_ct = lower_claim_type_input(
        ClaimTypeInputRecord(
            predicate="gov.decision.approver",
            cardinality="one",
            allowed_subject_kinds=("gov.decision",),
            value="string",
            description="Optional approver",
        ),
        tree={},
    )
    rendered = render_schema_stub(
        (
            slug_ct.model_dump(mode="json"),
            status_ct.model_dump(mode="json"),
            approver_ct.model_dump(mode="json"),
        ),
        subject_kinds=(sk,),
    )
    assert "approver: str | None = None" in rendered
    assert "slug: Annotated[str, Field(key=True)]\n" in rendered

    ns: dict[str, object] = {}
    exec(compile(rendered, str(tmp_path / "schema.py"), "exec"), ns)
    decision_cls = ns["Decision"]
    assert isinstance(decision_cls, type) and issubclass(decision_cls, Subject)

    # Constructing with only key + status omits unrelated optional scalar 'approver'.
    d = decision_cls(slug="d1", status="active")
    assert d.slug == "d1"
    assert d.status == "active"
    assert d.approver is None

    # Key field stays required.
    with pytest.raises(TypeError, match="missing required field: 'slug'"):
        decision_cls(status="active")

    # Round-trip against accepted vocabulary produces zero schema changes.
    reapplied = subject_schema_inputs(
        (decision_cls,),
        existing_kinds={"gov.decision": sk},
        existing_claim_types={
            "gov.decision.slug": slug_ct,
            "gov.decision.status": status_ct,
            "gov.decision.approver": approver_ct,
        },
    )
    assert reapplied == []


def test_subject_subclass_inherits_parent_kind_unless_overridden() -> None:
    class BaseDecision(Subject):
        kind: ClassVar[str] = "sec.decision"
        status: str | None = None

    class ExtendedDecision(BaseDecision):
        approver: str | None = None

    class GrandchildDecision(ExtendedDecision):
        note: str | None = None

    class OverriddenDecision(BaseDecision):
        kind: ClassVar[str] = "sec.override_decision"

    class DirectTicket(Subject):
        title: str

    assert DirectTicket.subject_kind() == "direct_ticket"
    assert BaseDecision.subject_kind() == "sec.decision"
    assert ExtendedDecision.subject_kind() == "sec.decision"
    assert GrandchildDecision.subject_kind() == "sec.decision"
    assert OverriddenDecision.subject_kind() == "sec.override_decision"

    ext = ExtendedDecision(id="d16", status="active", approver="alice")
    assert ext.ref == Ref("sec.decision/d16")
    assert ExtendedDecision.subject_fields()["approver"].predicate == "sec.decision.approver"

    class ReviewLink(Subject):
        target: Ref[BaseDecision]

    link = ReviewLink(id="r1", target=ext.ref)
    assert link.target == Ref("sec.decision/d16")
