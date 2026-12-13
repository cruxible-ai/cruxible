"""Architectural boundaries and frozen provenance pins for legacy verifiers.

Frozen legacy verifiers (ProviderV1-V4, ClaimAttestationV1, CaptureEnvelopeV1,
TerminalEgressReceiptV3, capture_landing, seed_identity) live under
``cruxible_client.contracts._legacy``. Active authoring, service, CLI, MCP,
server, and consumer layers must not import from ``_legacy``; only a closed,
reviewed allowlist of historical parsers, verifiers, and the frozen genesis
seed may reach it.
"""

from __future__ import annotations

import ast
import hashlib
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from tests.support.operation_world import VALUE, operation

from cruxible_client.contracts._legacy.captures import (
    CaptureEnvelopeV1,
    CaptureRunCoordinateV1,
)
from cruxible_client.contracts._legacy.claim_attestations import (
    ClaimAttestationStatementV1,
    ClaimAttestationV1,
    claim_attestation_digest,
    claim_attestation_statement_bytes,
    render_claim_attestation,
)
from cruxible_client.contracts._legacy.providers import (
    Provider,
    ProviderBuild,
    ProviderRuntimeArtifactPayloadV1,
    ProviderV1,
    ProviderV2,
)
from cruxible_client.contracts._legacy.receipts import (
    LEGACY_TERMINAL_EGRESS_RECEIPT_TAGS,
    TerminalEgressReceiptV3,
    parse_terminal_egress_receipt,
)
from cruxible_client.contracts._provider_shared import (
    ProviderDistributionRef,
    ProviderImplementationManifest,
    ProviderLocalDistributionPin,
    ProviderLocalEnvBackendPin,
    ProviderRuntimeArtifactPayload,
    ProviderRuntimeManifest,
    ProviderSigningKey,
    provider_build_key,
    provider_expected_implementation_records,
    provider_manifest_digest,
)
from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.canonical import (
    ArtifactDigest,
    CasDigest,
    canonical_bytes,
    typed_digest,
)
from cruxible_client.contracts.captures import (
    CaptureEnvelope,
    CaptureRunCoordinate,
    SourceAdmissionCaptureEvidence,
    capture_digest,
    parse_capture_envelope,
    render_capture_envelope,
)
from cruxible_client.contracts.claim_attestations import ClaimAttestation
from cruxible_client.contracts.procedures.egress_receipts import (
    TerminalEgressChildReceiptV1,
    TerminalEgressChildReceiptV2,
    TerminalEgressChildReceiptV3,
    TerminalEgressChildReceiptV4,
    TerminalEgressReceiptV1,
    TerminalEgressReceiptV2,
    TerminalEgressReceiptV4,
    TerminalEgressStillCurrentReceiptV1,
    TerminalEgressUnchangedReceiptV1,
)
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.provider_registration import ProviderDeclares
from cruxible_client.contracts.providers import (
    NamedProviderBuild,
    NamedProviderIdentity,
    parse_provider,
    provider_digest,
    provider_path,
    render_provider,
)
from cruxible_client.contracts.semantic import SemanticAddress, SemanticSelector
from cruxible_client.contracts.shapes import ContractRef, contract_digest
from cruxible_client.contracts.source_references import (
    CasSourceReference,
    EvidenceCommitment,
)

ROOT = Path(__file__).resolve().parents[2]
CLIENT_ROOT = ROOT / "packages" / "cruxible-client" / "src" / "cruxible_client"
CORE_ROOT = ROOT / "src" / "cruxible_core"
LEGACY_ROOT = CLIENT_ROOT / "contracts" / "_legacy"

# Closed allowlist of production modules permitted to import from
# ``cruxible_client.contracts._legacy``. Every entry is a historical parser,
# verifier, or frozen genesis-seed boundary. Live authoring, transport,
# service, server, CLI, MCP, and consumer modules must never appear here.
ALLOWED_LEGACY_IMPORTERS: frozenset[str] = frozenset(
    {
        # Historical V1/V2 ClaimAttestation union and accepted-Claim verification.
        "packages/cruxible-client/src/cruxible_client/contracts/accepted_attestations.py",
        "packages/cruxible-client/src/cruxible_client/contracts/claims.py",
        # Historical V1/V2 Capture envelope parsing and verification.
        "packages/cruxible-client/src/cruxible_client/contracts/captures.py",
        # Historical V1-V4 Provider parsing, union, and digest dispatch.
        "packages/cruxible-client/src/cruxible_client/contracts/providers.py",
        # Historical V1 Capture source-reader builder.
        "src/cruxible_core/evidence/source_readers.py",
        # Frozen genesis seed artifact (`cruxible-builtin.json`, `playbill-provider-v3`).
        "src/cruxible_core/governance/seed_artifacts/workspace_file.py",
        # Historical V3 receipt verifier (`verify_terminal_egress_receipt`) and V1 fallback.
        "src/cruxible_core/procedures/egress.py",
        # TYPE_CHECKING historical V1 attestation explanation union.
        "src/cruxible_core/query/explanation.py",
    }
)

FORBIDDEN_LIVE_PREFIXES: tuple[str, ...] = (
    "packages/cruxible-client/src/cruxible_client/authoring/",
    "packages/cruxible-client/src/cruxible_client/transport/",
    "src/cruxible_core/authoring/",
    "src/cruxible_core/cli/",
    "src/cruxible_core/consumers/",
    "src/cruxible_core/mcp/",
    "src/cruxible_core/server/",
    "src/cruxible_core/service/",
)


def _imports_legacy(path: Path, package_root: Path, package_name: str) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    rel_parts = path.relative_to(package_root).parts
    pkg_parts = [package_name, *rel_parts[:-1]]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "cruxible_client.contracts._legacy" or alias.name.startswith(
                    "cruxible_client.contracts._legacy."
                ):
                    return True
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                prefix = pkg_parts[: len(pkg_parts) - node.level + 1]
                target = ".".join([*prefix, *([] if not node.module else node.module.split("."))])
            else:
                target = node.module or ""
            if target == "cruxible_client.contracts._legacy" or target.startswith(
                "cruxible_client.contracts._legacy."
            ):
                return True
            if target == "cruxible_client.contracts" and any(
                alias.name == "_legacy" for alias in node.names
            ):
                return True
    return False


def test_live_code_never_imports_legacy_verifiers_outside_allowlist() -> None:
    """Only the closed historical parser/verifier/seed allowlist imports ``_legacy``."""

    importers: set[str] = set()
    for root, package_name in ((CLIENT_ROOT, "cruxible_client"), (CORE_ROOT, "cruxible_core")):
        for path in sorted(root.rglob("*.py")):
            if not path.is_file() or path.is_relative_to(LEGACY_ROOT):
                continue
            if _imports_legacy(path, root, package_name):
                importers.add(path.relative_to(ROOT).as_posix())

    unexpected = sorted(importers - ALLOWED_LEGACY_IMPORTERS)
    stale = sorted(ALLOWED_LEGACY_IMPORTERS - importers)
    forbidden = sorted(item for item in importers if item.startswith(FORBIDDEN_LIVE_PREFIXES))
    assert forbidden == [], f"live surface imports from contracts._legacy: {forbidden}"
    assert unexpected == [], f"undeclared imports from contracts._legacy: {unexpected}"
    assert stale == [], f"stale entries in ALLOWED_LEGACY_IMPORTERS: {stale}"


def test_active_contracts_do_not_inherit_from_frozen_legacy_verifiers() -> None:
    """Active contract models are structurally decoupled from frozen legacy versions."""

    for active_provider in (NamedProviderBuild, NamedProviderIdentity):
        for legacy_provider in (ProviderV1, ProviderV2, Provider, ProviderBuild):
            assert not issubclass(active_provider, legacy_provider)
    assert not issubclass(ProviderRuntimeArtifactPayload, ProviderRuntimeArtifactPayloadV1)

    assert not issubclass(ClaimAttestation, ClaimAttestationV1)
    assert not issubclass(ClaimAttestation, ClaimAttestationStatementV1)

    assert not issubclass(CaptureEnvelope, CaptureEnvelopeV1)
    assert not issubclass(CaptureRunCoordinate, CaptureRunCoordinateV1)

    for receipt_cls in (
        TerminalEgressReceiptV2,
        TerminalEgressReceiptV3,
        TerminalEgressReceiptV4,
        TerminalEgressUnchangedReceiptV1,
        TerminalEgressStillCurrentReceiptV1,
    ):
        assert not issubclass(receipt_cls, TerminalEgressReceiptV1)
    assert not issubclass(TerminalEgressReceiptV3, TerminalEgressReceiptV2)
    assert not issubclass(TerminalEgressReceiptV4, TerminalEgressReceiptV2)
    assert not issubclass(TerminalEgressReceiptV4, TerminalEgressReceiptV3)

    for child_cls in (
        TerminalEgressChildReceiptV2,
        TerminalEgressChildReceiptV3,
        TerminalEgressChildReceiptV4,
    ):
        assert not issubclass(child_cls, TerminalEgressChildReceiptV1)
    assert not issubclass(TerminalEgressChildReceiptV3, TerminalEgressChildReceiptV2)
    assert not issubclass(TerminalEgressChildReceiptV4, TerminalEgressChildReceiptV2)


def test_source_inputs_never_constructs_legacy_capture_envelope_v1(tmp_path: Path) -> None:
    """``source_inputs.py`` constructs active CaptureEnvelope v2, never V1."""

    source_path = CORE_ROOT / "service" / "procedures" / "source_inputs.py"
    source_text = source_path.read_text(encoding="utf-8")
    tree = ast.parse(source_text, filename=str(source_path))
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)} | {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names
    }
    assert "CaptureEnvelopeV1" not in names
    assert "CaptureRunCoordinateV1" not in names

    from cruxible_client.contracts.cas_contracts import BodyAccessContext
    from cruxible_core.service.procedures.source_inputs import _build_source_capture_envelope
    from cruxible_core.storage.cas import ContentAddressedBodyStore

    cas_dir = tmp_path / "cas"
    cas_dir.mkdir()
    store = ContentAddressedBodyStore(cas_dir)
    digest = "sha256:" + "1" * 64
    envelope, stored_digest = _build_source_capture_envelope(
        cast(Any, SimpleNamespace(body_store=lambda: store)),
        source=cast(Any, SimpleNamespace(source_id="src-1", source_class="workspace_file")),
        src_digest=digest,
        contract=cast(
            Any,
            SimpleNamespace(identity=ArtifactIdentity(kind="CaptureContract", name="doc.cap")),
        ),
        contract_digest=digest,
        logical_source="source.src-1",
        body_digest=digest,
        byte_length=12,
        observed_at=datetime(2026, 12, 1, tzinfo=UTC),
        coordinate=AcceptedCoordinate(
            git_oid="0" * 40,
            semantic_root=digest,
            generation_root=digest,
            compiler_digest=digest,
        ),
        actor_id="owner",
        coord_type="workspace-file-v1",
        sel_type="workspace-file-selector-v1",
        replayability="exact",
    )
    assert isinstance(envelope, CaptureEnvelope)
    assert not isinstance(envelope, CaptureEnvelopeV1)
    assert envelope.tag == "playbill-capture-envelope-v2"
    assert isinstance(envelope.production_evidence, SourceAdmissionCaptureEvidence)
    assert envelope.production_evidence.tag == "cruxible-capture-source-admission-evidence-v1"
    assert stored_digest == capture_digest(envelope).tagged
    raw = store.read(
        stored_digest, access=BodyAccessContext(principal_id="owner", can_read_body=True)
    )
    assert parse_capture_envelope(raw) == envelope


def test_legacy_verifiers_preserve_frozen_tags_and_byte_identical_digests() -> None:
    """Every isolated legacy verifier preserves its exact frozen tag and digest preimage."""

    digest_a = "sha256:" + "a" * 64
    digest_b = "sha256:" + "b" * 64
    observed = datetime(2026, 8, 16, 12, 0, 0, tzinfo=UTC)
    key = ProviderSigningKey(key_id="primary", public_key="11" * 32, valid_from=observed)

    # 1. Provider V1-V4 frozen tags, round-trips, and domain-separated digests.
    v1 = ProviderV1(
        identity=ArtifactIdentity(kind="Provider", name="acme.legacy"),
        control_domain="acme",
        signing_keys=(key,),
        capture_contract_digests=(digest_a,),
    )
    manifest = ProviderRuntimeManifest(
        provider_id="acme-legacy",
        distribution=ProviderDistributionRef(name="acme-legacy", version="1.0.0"),
        supported_protocol_majors=(2,),
        implementations=(
            ProviderImplementationManifest(
                entrypoint="acme.runtime:Provider",
                backends=("local_env",),
                requires_extras=("engine",),
                deterministic=True,
            ),
        ),
    )
    dist_pin = ProviderLocalDistributionPin(
        name="acme-legacy",
        version="1.0.0",
        filename="acme_legacy-1.0.0-py3-none-any.whl",
        sha256=digest_a,
    )
    local_env = ProviderLocalEnvBackendPin(
        lock_sha256=digest_b,
        materialization_digests={"linux-cp311+engine": "sha256:" + "c" * 64},
    )
    op = operation(entrypoint="acme.runtime:Provider").model_copy(
        update={
            "in_": ContractRef(
                name=VALUE.name, version=VALUE.version, digest=contract_digest(VALUE).tagged
            ),
            "out": ContractRef(
                name=VALUE.name, version=VALUE.version, digest=contract_digest(VALUE).tagged
            ),
        }
    )
    rt_v1 = ProviderRuntimeArtifactPayloadV1(
        provider_id="acme-legacy",
        status="accepted",
        manifest=manifest,
        manifest_digest=provider_manifest_digest(manifest),
        distribution=dist_pin,
        local_env=local_env,
    )
    declares = ProviderDeclares(contracts=(VALUE,))
    v2 = ProviderV2(
        identity=ArtifactIdentity(kind="Provider", name="acme-legacy"),
        control_domain="acme-legacy",
        signing_keys=(key,),
        capture_contract_digests=(),
        runtime_artifact=rt_v1,
        implementations=provider_expected_implementation_records(rt_v1),
        operations=(op,),
        declares=declares,
    )
    rt_v2 = ProviderRuntimeArtifactPayload(
        provider_id="acme-legacy",
        status="accepted",
        manifest=manifest,
        manifest_digest=provider_manifest_digest(manifest),
        distribution=dist_pin,
        local_env=local_env,
    )
    v3 = Provider(
        identity=ArtifactIdentity(kind="Provider", name="acme-legacy"),
        control_domain="acme-legacy",
        signing_keys=(key,),
        capture_contract_digests=(),
        runtime_artifact=rt_v2,
        implementations=provider_expected_implementation_records(rt_v2),
        operations=(op,),
        declares=declares,
    )
    build_key = provider_build_key(rt_v2).value
    v4 = ProviderBuild(
        identity=ArtifactIdentity(kind="Provider", name=f"acme-legacy/{build_key}"),
        control_domain="acme-legacy",
        signing_keys=(key,),
        capture_contract_digests=(),
        runtime_artifact=rt_v2,
        implementations=provider_expected_implementation_records(rt_v2),
        operations=(op,),
        declares=declares,
    )
    expected_domains = {
        "playbill-provider-v1": "playbill-envelope-v1",
        "playbill-provider-v2": "playbill-provider-v2",
        "playbill-provider-v3": "playbill-provider-v3",
        "cruxible-provider-v4": "cruxible-provider-v4",
    }
    for provider in (v1, v2, v3, v4):
        raw = render_provider(provider)
        assert parse_provider(raw, path=provider_path(provider.identity.name)) == provider
        expected = typed_digest(
            ArtifactDigest,
            expected_domains[provider.artifact_format],
            provider.model_dump(mode="json"),
        )
        assert provider_digest(provider) == expected

    # 2. ClaimAttestationV1 frozen tag, signing preimage, and CAS digest.
    attestation = ClaimAttestationV1(
        instance_id="inst_legacy",
        referent_coordinate=AcceptedCoordinate(
            git_oid="0" * 40,
            semantic_root=digest_a,
            generation_root=digest_b,
            compiler_digest=digest_a,
        ),
        subject=SemanticAddress(
            artifact_path="subjects/acme.order.json",
            selector=SemanticSelector(scheme="artifact-v1", value=""),
        ),
        subject_content_digest=digest_a,
        claim_statement_digest=digest_b,
        stance="support",
        provider_or_principal=ArtifactIdentity(kind="Principal", name="owner"),
        signing_key_id="primary",
        capture_digests=(digest_a,),
        observed_at=observed,
        signature="ab" * 64,
    )
    assert attestation.tag == "playbill-claim-attestation-v1"
    assert claim_attestation_statement_bytes(attestation) == canonical_bytes(
        {
            "algorithm": "ed25519",
            "domain": "playbill-claim-attestation-signature-v1",
            "instance_id": "inst_legacy",
            "statement": attestation.statement.model_dump(mode="json"),
        }
    )
    assert claim_attestation_digest(attestation) == CasDigest(
        hashlib.sha256(render_claim_attestation(attestation)).hexdigest()
    )
    assert ClaimAttestationV1.model_validate_json(render_claim_attestation(attestation)) == (
        attestation
    )

    # 3. CaptureEnvelopeV1 frozen tags, round-trip, and CAS digest.
    envelope_v1 = CaptureEnvelopeV1(
        capture_contract_digest=digest_a,
        source=CasSourceReference(content_digest=digest_b),
        commitment=EvidenceCommitment(
            digest_kind="exact_bytes",
            digest=digest_b,
            byte_length=12,
            materialization="cas",
        ),
        run_coordinate=CaptureRunCoordinateV1(
            run_kind="procedure",
            run_id="legacy-run-1",
            bound_generation=digest_a,
            executable_identity=ArtifactIdentity(kind="Procedure", name="legacy.proc"),
            executable_digest=digest_b,
        ),
        run_receipt_digest=digest_a,
        producer=ArtifactIdentity(kind="Procedure", name="legacy.proc"),
        producer_binding_digest=digest_b,
        observed_at=observed,
    )
    assert envelope_v1.tag == "playbill-capture-envelope-v1"
    assert envelope_v1.run_coordinate.tag == "playbill-capture-run-coordinate-v1"
    assert parse_capture_envelope(render_capture_envelope(envelope_v1)) == envelope_v1
    assert capture_digest(envelope_v1) == CasDigest(
        hashlib.sha256(render_capture_envelope(envelope_v1)).hexdigest()
    )

    # 4. Terminal egress receipts V1-V4 + unchanged + still-current frozen tags & round-trips.
    claim_path = "claims/aa/CLM-" + "a" * 32 + ".json"
    other_path = "claims/bb/CLM-" + "b" * 32 + ".json"
    child_v1 = TerminalEgressChildReceiptV1(child_index=0, item_key="k0", egress_digest=digest_a)
    child_v2 = TerminalEgressChildReceiptV2(
        child_index=0, item_key="k0", egress_digest=digest_a, path=claim_path
    )
    child_v3 = TerminalEgressChildReceiptV3(
        child_index=0,
        item_key="k0",
        egress_digest=digest_a,
        path=other_path,
        reobserving_capture_digest=digest_b,
        reobserved_at=observed,
    )
    receipts = (
        TerminalEgressReceiptV1(
            kind="post_inbox",
            run_id="run-1",
            node_id="inbox",
            disposition="posted",
            children=(child_v1,),
        ),
        TerminalEgressReceiptV2(
            kind="emit_capture",
            run_id="run-1",
            node_id="emit",
            disposition="emitted",
            bound_artifact_digest=digest_a,
            producer_receipt_digest=digest_b,
            children=(child_v1,),
        ),
        TerminalEgressReceiptV3(
            kind="claims",
            run_id="run-1",
            node_id="propose",
            disposition="received",
            operation_key=digest_a,
            proposal_id=digest_a,
            candidate_digest=digest_b,
            target_paths=(claim_path,),
            children=(child_v2,),
        ),
        TerminalEgressReceiptV4(
            kind="claims",
            run_id="run-1",
            node_id="settle",
            disposition="settled",
            operation_key=digest_a,
            proposal_id=digest_a,
            candidate_digest=digest_b,
            target_paths=(claim_path,),
            children=(child_v2,),
            outcome="settled",
            procedure_mandate_digest=digest_b,
            accepted_git_oid="0" * 40,
        ),
        TerminalEgressUnchangedReceiptV1(
            kind="claims",
            run_id="run-1",
            node_id="settle",
            children=(child_v3,),
        ),
        TerminalEgressStillCurrentReceiptV1(
            kind="claims",
            run_id="run-1",
            node_id="settle",
            open_proposal_id=digest_a,
            children=(child_v1,),
        ),
    )
    assert {r.tag for r in receipts} == LEGACY_TERMINAL_EGRESS_RECEIPT_TAGS
    for receipt in receipts:
        assert parse_terminal_egress_receipt(receipt.model_dump_json()) == receipt
        assert parse_terminal_egress_receipt(receipt.model_dump(mode="json")) == receipt
