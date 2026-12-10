"""Enforceable dev.law/floor-complete-and-scan-clean tests (0.7.3 Batch 1).

Verifies:
1. ontology/lines/<name>.yaml, ontology/procedures/<name>.yaml,
   ontology/mandates/<name>.yaml (and INDEX files) render compact, grep-native
   cards (Option 1B hoisted scope_defaults + 1 full predicate per line, inline
   overrides only when non-default).
2. ontology/contracts/INDEX includes NamedCaptureContract (v3) and excludes
   auto-synthesized snapshot-source, foreign-source, and pipeline .derived contracts.
3. .cruxible/.ignore + .git/info/exclude keep repo-root `rg --files` and
   `rg --files -g '.cruxible/**'` free of floor paths while explicit
   `rg <pattern> .cruxible/floor` searches *.yaml cards with zero flags.
4. .cruxible/schema.py splits *Patch/*Row TypedDicts into .cruxible/schema_types.py
   and stays compact per model.
"""

from __future__ import annotations

import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from cruxible_client.authoring.schema_stub import render_schema_stub, write_schema_stub
from cruxible_client.authoring.workspace import write_projection_index
from cruxible_client.contracts.artifacts import (
    ArtifactIdentity,
    ArtifactNameRef,
    ArtifactPin,
)
from cruxible_client.contracts.captures import (
    CanonicalDuration,
    capture_contract_path,
    foreign_source_capture_contract,
    render_capture_contract,
)
from cruxible_client.contracts.claim_type_inputs import (
    ClaimTypeInputRecord,
    lower_claim_type_input,
)
from cruxible_client.contracts.claim_types import claim_type_digest
from cruxible_client.contracts.mandate_scope import MandateValueCondition
from cruxible_client.contracts.orient import OrientSubjectKind
from cruxible_client.contracts.procedure_mandates import (
    MandateChanges,
    MandateClaimScope,
    ProcedureMandate,
    procedure_mandate_path,
    render_procedure_mandate,
)
from cruxible_client.contracts.procedures.artifacts import (
    ProcedureArtifact,
    compute_procedure_definition_digest,
    procedure_artifact_digest,
)
from cruxible_client.contracts.procedures.claims import ClaimsNode, ClaimsSubject, ClaimTemplate
from cruxible_client.contracts.procedures.line_specs import (
    LineBudgets,
    LineFindings,
    LineSpec,
    line_spec_digest,
    line_spec_path,
    render_line_spec,
)
from cruxible_client.contracts.procedures.models import (
    ProcedureDefinition,
    ProcedureHardCaps,
)
from cruxible_client.contracts.procedures.nodes import ReadNode
from cruxible_core.service.floor.floor_index import advance_floor_index
from cruxible_core.service.floor.floor_ontology import (
    CONTRACTS_INDEX,
    LINES_INDEX,
    MANDATES_INDEX,
    PROCEDURES_INDEX,
    contract_card_path,
    is_synthesized_contract,
    line_card_path,
    mandate_card_path,
    procedure_card_path,
)
from tests.core_support._write_support import KIND, seed_write_surface
from tests.test_floor.test_floor_index import accept_edit

_HAS_RG = shutil.which("rg") is not None


def test_is_synthesized_contract_filters_plumbing_only() -> None:
    assert is_synthesized_contract("cruxible.snapshot-source.snap-current_tick-1234abcd")
    assert is_synthesized_contract("playbill.foreign-source.doc-starlette-cors.py")
    assert is_synthesized_contract("cruxible.foreign-source.doc-pyproject.toml")
    assert is_synthesized_contract("release.gate_m1.derived")
    assert is_synthesized_contract("release.gate_m1.derived.v3")

    assert not is_synthesized_contract("cruxible.coordinator-self-source-v1")
    assert not is_synthesized_contract("playbill.coordinator-self-source-v1")
    assert not is_synthesized_contract("sec.kev-v1")
    assert not is_synthesized_contract("repo.notes")


def test_floor_automation_cards_and_v4_contract_filtering(tmp_path: Path) -> None:
    instance, _owner = seed_write_surface(tmp_path)
    # 1. Commit an authored v4 NamedCaptureContract + a synthesized foreign-source contract
    authored_cc = foreign_source_capture_contract("repo.authored").model_copy(
        update={"identity": ArtifactIdentity(kind="CaptureContract", name="sec.authored-feed-v1")}
    )
    synth_cc = foreign_source_capture_contract("doc-starlette-cors.py")

    ct1 = lower_claim_type_input(
        ClaimTypeInputRecord(
            predicate=f"{KIND}.triage_status",
            cardinality="one",
            allowed_subject_kinds=(KIND,),
            value="enum[open, closed]",
            description="Item triage status",
        ),
        tree={},
    )
    ct2 = lower_claim_type_input(
        ClaimTypeInputRecord(
            predicate=f"{KIND}.triage_severity",
            cardinality="one",
            allowed_subject_kinds=(KIND,),
            value="enum[low, high]",
            description="Item triage severity",
        ),
        tree={},
    )
    from cruxible_client.contracts.claim_types import claim_type_path, render_claim_type
    from cruxible_client.contracts.shapes import Contract
    from tests.support.procedures import contract_files, procedure_members

    c_in = Contract(name="sec.gate_in", version=1, fields={})
    c_out = Contract(name="sec.gate_out", version=1, fields={})

    # 2. Commit a Procedure, a Line, and a ProcedureMandate with 1 default + 1 override
    defn = ProcedureDefinition(
        name="sec.gate_proc",
        description="Evaluate release advisories.",
        contract_in=ArtifactNameRef(
            target=ArtifactIdentity(kind="Contract", name="sec.gate_in/v1")
        ),
        contract_out=ArtifactNameRef(
            target=ArtifactIdentity(kind="Contract", name="sec.gate_out/v1")
        ),
        terminal_capability=3,
        hard_caps=ProcedureHardCaps(
            max_wall_clock=CanonicalDuration(microseconds=60_000_000),
            max_provider_calls=10,
            max_capture_bytes=1024 * 1024,
            max_items=1000,
            max_repeat_attempts=3,
        ),
        nodes=(
            ReadNode(
                node_id="read_status",
                claim_type=ArtifactNameRef(
                    target=ArtifactIdentity(kind="ClaimType", name=ct1.predicate)
                ),
                subject_kind=KIND,
                subject_id="wi-1",
                cardinality="one",
                **{"as": "prev"},
            ),
            ClaimsNode(
                node_id="emit_claims",
                for_each={"$ref": "prev"},
                subject=ClaimsSubject(kind=KIND, key={f"{KIND}.slug": "wi-1"}),
                claims=(
                    ClaimTemplate(
                        type=ArtifactNameRef(
                            target=ArtifactIdentity(kind="ClaimType", name=ct1.predicate)
                        ),
                        value="open",
                        role="normative",
                    ),
                    ClaimTemplate(
                        type=ArtifactNameRef(
                            target=ArtifactIdentity(kind="ClaimType", name=ct2.predicate)
                        ),
                        value="low",
                        role="normative",
                    ),
                ),
            ),
        ),
    )
    proc = ProcedureArtifact(
        identity=ArtifactIdentity(kind="Procedure", name="sec.gate_proc"),
        definition=defn,
        definition_digest=compute_procedure_definition_digest(defn).tagged,
        activation_policy="snapshot",
    )
    proc_dig = procedure_artifact_digest(proc).tagged

    line = LineSpec(
        identity=ArtifactIdentity(kind="Line", name="sec.gate_line"),
        occurrence_epoch=1,
        procedure=ArtifactPin(
            role="procedure",
            target=proc.identity,
            artifact_digest=proc_dig,
        ),
        parameters={},
        findings=LineFindings(inbox=("item_held",)),
        max_authority="settle",
        budgets=LineBudgets(
            max_wall_clock_microseconds=30_000_000,
            max_provider_calls=5,
            max_capture_bytes=512 * 1024,
        ),
        epsilon={"$decimal": "0"},
    )
    line_bytes = render_line_spec(line)
    line_dig = line_spec_digest(line).tagged

    now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    default_changes = MandateChanges.model_validate(
        {
            "create": {"basis": ["extracted", "derived"]},
            "revise": {"basis": ["extracted", "derived"]},
        }
    )
    mandate = ProcedureMandate(
        identity=ArtifactIdentity(kind="ProcedureMandate", name="sec.m1"),
        line=ArtifactPin(role="line", target=line.identity, artifact_digest=line_dig),
        grants="settle",
        namespace=("claims",),
        valid_from=now,
        expires_at=now + timedelta(hours=1),
        subject_creation=(KIND,),
        scope=(
            MandateClaimScope(
                claim_type=ArtifactPin(
                    role="claim-type",
                    target=ct2.identity,
                    artifact_digest=claim_type_digest(ct2).tagged,
                ),
                changes=default_changes,
                value=MandateValueCondition(to=("low",)),
            ),
            MandateClaimScope(
                claim_type=ArtifactPin(
                    role="claim-type",
                    target=ct1.identity,
                    artifact_digest=claim_type_digest(ct1).tagged,
                ),
                changes=default_changes,
            ),
        ),
    )
    accept_edit(
        instance,
        "floor-law-test",
        {
            capture_contract_path(authored_cc.identity.name): render_capture_contract(authored_cc),
            capture_contract_path(synth_cc.identity.name): render_capture_contract(synth_cc),
            claim_type_path(ct1.predicate): render_claim_type(ct1),
            claim_type_path(ct2.predicate): render_claim_type(ct2),
            **contract_files(c_in, c_out),
            **procedure_members(proc),
            line_spec_path(line.identity.name): line_bytes,
            procedure_mandate_path(mandate.identity.name): render_procedure_mandate(mandate),
        },
    )

    render = advance_floor_index(instance)
    files = {path: content for path, (content, _stamp) in render.files.items()}

    # 1. Indexes exist and v3 authored contract is listed while synthesized contract is omitted
    assert LINES_INDEX in files
    assert PROCEDURES_INDEX in files
    assert MANDATES_INDEX in files
    assert CONTRACTS_INDEX in files

    contracts_idx = files[CONTRACTS_INDEX].decode("utf-8")
    assert "cruxible.coordinator-self-source-v1" in contracts_idx
    assert "sec.authored-feed-v1" in contracts_idx
    assert "doc-starlette-cors.py" not in contracts_idx
    assert contract_card_path(authored_cc.identity.name) in files
    assert contract_card_path(synth_cc.identity.name) not in files

    # 2. Automation cards exist, parse cleanly as YAML, and use Option 1B flat grep-native lines
    l_path = line_card_path("sec.gate_line")
    p_path = procedure_card_path("sec.gate_proc")
    m_path = mandate_card_path("sec.m1")
    assert l_path in files and p_path in files and m_path in files

    line_text = files[l_path].decode("utf-8")
    proc_text = files[p_path].decode("utf-8")
    mandate_text = files[m_path].decode("utf-8")

    line_doc = yaml.safe_load(line_text)
    proc_doc = yaml.safe_load(proc_text)
    mandate_doc = yaml.safe_load(mandate_text)

    assert line_doc["line"] == "sec.gate_line"
    assert line_doc["procedure"] == "sec.gate_proc"
    assert line_doc["findings_inbox"] == ["item_held"]

    assert proc_doc["procedure"] == "sec.gate_proc"
    assert proc_doc["lines"] == ["sec.gate_line"]
    assert ct1.predicate in proc_doc["outputs"]
    assert ct2.predicate in proc_doc["outputs"]

    assert mandate_doc["mandate"] == "sec.m1"
    assert mandate_doc["line"] == "sec.gate_line"
    assert "scope_defaults" in mandate_doc
    assert mandate_doc["scope"] == [ct2.predicate, ct1.predicate] or set(mandate_doc["scope"]) == {
        ct1.predicate,
        ct2.predicate,
    }
    assert "# override:" in mandate_text


@pytest.mark.skipif(not _HAS_RG, reason="ripgrep (rg) is not installed")
def test_floor_scan_hygiene_blocks_root_rg_files_but_allows_direct_floor_rg(
    tmp_path: Path,
) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "app.py").write_text("print('hi')\n", encoding="utf-8")
    floor_root = tmp_path / ".cruxible" / "floor"
    (floor_root / "current" / "release.advisory").mkdir(parents=True)
    (floor_root / "sources").mkdir(parents=True)
    (floor_root / "sources" / "LEDGER").write_text(
        "# sources LEDGER  0 sources  "
        "columns: source, contracts, locator, citing claims, changed gen  changed gen 1\n",
        encoding="utf-8",
    )
    (floor_root / "current" / "release.advisory" / "adv-001.yaml").write_text(
        "# release.advisory/adv-001  kind=release.advisory  changed gen 1\nstatus: affected\n",
        encoding="utf-8",
    )
    write_projection_index(tmp_path)

    assert (tmp_path / ".cruxible" / ".ignore").read_text(encoding="utf-8") == "floor/\ninspect/\n"
    exclude_text = (tmp_path / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert "/.cruxible/floor/" in exclude_text
    assert "/.cruxible/inspect/" in exclude_text
    assert "/.cruxible/schema_types.py" in exclude_text

    root_files = subprocess.run(
        ["rg", "--files"], cwd=tmp_path, capture_output=True, text=True, check=True
    ).stdout.splitlines()
    assert not any(f.startswith(".cruxible/floor") for f in root_files)

    glob_files = subprocess.run(
        ["rg", "--files", "-g", ".cruxible/**"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    ).stdout.splitlines()
    assert not any(f.startswith(".cruxible/floor") for f in glob_files)

    direct_hit = subprocess.run(
        ["rg", "-l", "affected", ".cruxible/floor"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert ".cruxible/floor/current/release.advisory/adv-001.yaml" in direct_hit


def test_schema_stub_splits_typed_dicts_and_meets_size_budget(tmp_path: Path) -> None:
    envelopes = []
    sks = []
    for i in range(10):
        kind = f"sec.item_{i}"
        sks.append(OrientSubjectKind(kind=kind, rule="keys", keys=(f"{kind}.id",)))
        for field in ("id", "status", "owner", "summary"):
            rec = ClaimTypeInputRecord(
                predicate=f"{kind}.{field}",
                cardinality="one",
                value="enum[open, closed, waived]" if field == "status" else "string",
                description=f"{field} of {kind}",
            )
            envelopes.append(lower_claim_type_input(rec, tree={}).model_dump(mode="json"))

    rendered = render_schema_stub(envelopes, subject_kinds=sks)
    assert rendered.types_text is not None
    assert "class Item0Patch" not in str(rendered)
    assert "class Item0Patch" in rendered.types_text
    assert "class Item0Row" in rendered.types_text
    assert len(str(rendered).encode("utf-8")) <= 2_500

    (tmp_path / ".cruxible").mkdir()
    write_schema_stub(tmp_path, rendered)
    assert (tmp_path / ".cruxible" / "schema.py").is_file()
    assert (tmp_path / ".cruxible" / "schema_types.py").is_file()
