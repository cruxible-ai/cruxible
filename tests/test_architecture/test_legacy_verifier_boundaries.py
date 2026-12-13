"""Architectural boundaries and frozen provenance pins for legacy verifiers.

Frozen legacy verifiers (ProviderV1-V4, ClaimAttestationV1, CaptureEnvelopeV1,
TerminalEgressReceiptV3, capture_landing, seed_identity) live under
``cruxible_client.contracts._legacy``. Active authoring, service, CLI, MCP,
server, and consumer layers must not import from ``_legacy`` directly; only a
closed, reviewed allowlist of historical parsers, verifiers, the frozen genesis
seed, and the explicitly enumerated self-asserted/direct V1 Capture
compatibility builders inside ``contracts/captures.py`` may reach it.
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
    canonical_bytes,
    typed_digest,
)
from cruxible_client.contracts.captures import (
    CaptureEnvelope,
    CaptureRunCoordinate,
    ProcedureEgressCaptureEvidence,
    ProviderInvocationCaptureEvidence,
    SourceAdmissionCaptureEvidence,
    capture_digest,
    parse_capture_envelope,
    render_capture_envelope,
)
from cruxible_client.contracts.claim_attestations import (
    ClaimAttestation,
    ClaimAttestationStatement,
    claim_attestation_v2_envelope_digest,
    claim_attestation_v2_statement_bytes,
    claim_attestation_v2_statement_digest,
)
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
from cruxible_client.contracts.provider_execution import ProviderEgressObservation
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
        # Historical V1/V2 Capture envelope parsing, verification, and the closed
        # set of self-asserted/direct V1 compatibility builders (checked below by
        # ``ALLOWED_V1_CAPTURE_BUILDERS_IN_CAPTURES``) invoked by live authoring
        # until a self-asserted v2 Capture evidence profile is ratified.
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

# Closed compatibility exception inside ``contracts/captures.py``: live authoring
# (e.g. ``authoring/lowering.py``) still invokes self-asserted/direct builders
# that mint ``playbill-capture-envelope-v1`` envelopes because no v2 self-asserted
# production-evidence profile is ratified yet. No other function in ``captures.py``
# may construct V1 Capture envelopes or V1 run coordinates.
ALLOWED_V1_CAPTURE_BUILDERS_IN_CAPTURES: frozenset[str] = frozenset(
    {
        "build_foreign_source_capture",
        "build_working_selection_capture",
        "build_snapshot_selection_capture",
        "build_cas_capture",
        "build_coordinator_self_source_capture",
        "build_ledger_capture",
        "build_derived_cas_capture",
    }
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


def test_captures_v1_construction_is_confined_to_declared_compatibility_builders() -> None:
    """Only the explicitly enumerated self-asserted/direct builders construct V1 Captures."""

    captures_path = CLIENT_ROOT / "contracts" / "captures.py"
    tree = ast.parse(captures_path.read_text(encoding="utf-8"), filename=str(captures_path))
    v1_constructors = {
        "_CaptureEnvelopeV1",
        "CaptureEnvelopeV1",
        "_CaptureRunCoordinateV1",
        "CaptureRunCoordinateV1",
    }
    found: set[str] = set()

    def walk(node: ast.AST, enclosing: str | None) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scope = node.name if enclosing is None else f"{enclosing}.{node.name}"
            for child in ast.iter_child_nodes(node):
                walk(child, scope)
            return
        if isinstance(node, ast.Call):
            callee = node.func
            if isinstance(callee, ast.Name) and callee.id in v1_constructors:
                found.add(enclosing or "<module>")
        for child in ast.iter_child_nodes(node):
            walk(child, enclosing)

    walk(tree, None)
    unexpected = sorted(found - ALLOWED_V1_CAPTURE_BUILDERS_IN_CAPTURES)
    stale = sorted(ALLOWED_V1_CAPTURE_BUILDERS_IN_CAPTURES - found)
    assert unexpected == [], f"undeclared V1 Capture construction in captures.py: {unexpected}"
    assert stale == [], f"stale entries in ALLOWED_V1_CAPTURE_BUILDERS_IN_CAPTURES: {stale}"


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
    v6 = NamedProviderBuild(
        identity=ArtifactIdentity(kind="Provider", name=f"acme-legacy/{build_key}"),
        control_domain="acme-legacy",
        signing_keys=(key,),
        runtime_artifact=rt_v2,
        implementations=provider_expected_implementation_records(rt_v2),
        operations=(op,),
        declares=declares,
    )
    v7 = NamedProviderIdentity(
        identity=ArtifactIdentity(kind="Provider", name="acme-legacy"),
        control_domain="acme-legacy",
        signing_keys=(key,),
    )
    # Independent canonical byte SHA-256 and artifact digest pins derived from main@6f9e404d07.
    expected_providers = {
        "playbill-provider-v1": (
            "playbill-envelope-v1",
            "sha256:e20b18affcc26d36ee78fe5a0928f3bbcc77f56223b7c19c2048c798aa682955",
            "sha256:a58ebeb7a3c484ba0029bda61b0a2687e2b79fd927c92709357db566a5544429",
        ),
        "playbill-provider-v2": (
            "playbill-provider-v2",
            "sha256:1a0e97109c835023a77cde4aa182ab27ed2fb4c8436c3e0682dc4cce40da345b",
            "sha256:0ef71e50023ab5228234d7be2e10fdd0a13d8a7bf606e1b8a7c7daad71a61ee4",
        ),
        "playbill-provider-v3": (
            "playbill-provider-v3",
            "sha256:1a6131a9d658ed79720d15d58d5746c0bc74f41431dbc94f6c2b8523a68af5cd",
            "sha256:6fda53565f4cfcc560b8b8877f04dee7d6955dd43ee258f59ecd49565490f9a6",
        ),
        "cruxible-provider-v4": (
            "cruxible-provider-v4",
            "sha256:1529db066d673b57505ec4ab7ee0adb9233833c5dd5aa7cf6c90f0d7c253d0e1",
            "sha256:6f0043022c36d2efedd2e5f5852628525e082092e89e4262e5c8bc1aa43ffc12",
        ),
        "cruxible-provider-v6": (
            "cruxible-provider-v6",
            "sha256:dc913f1b0b0e4910cd3bb0b8fdc2aeb001eaf95b2d3463424e156417e1cb0465",
            "sha256:bc4d9f22a88c615493f5ae9033d32890f9e5d8144e0f632e62931ccde2573201",
        ),
        "cruxible-provider-identity-v3": (
            "playbill-envelope-v1",
            "sha256:756b622536f205a2143c115f46bf5d7486946cdeffbf705093020d625895a47f",
            "sha256:447afe256b0a607e8b70a8b524d5b1b927ee319f2b8dfeb497def74e9dd7d530",
        ),
    }
    for provider in (v1, v2, v3, v4, v6, v7):
        raw = render_provider(provider)
        domain, expected_raw_sha, expected_digest = expected_providers[provider.artifact_format]
        assert "sha256:" + hashlib.sha256(raw).hexdigest() == expected_raw_sha
        assert parse_provider(raw, path=provider_path(provider.identity.name)) == provider
        assert provider_digest(provider).tagged == expected_digest
        assert (
            typed_digest(ArtifactDigest, domain, provider.model_dump(mode="json")).tagged
            == expected_digest
        )

    # 2. ClaimAttestation V1 (legacy) and V2 (active): pinned bytes, signing preimage, digests.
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
    att_v1_preimage = claim_attestation_statement_bytes(attestation)
    assert (
        "sha256:" + hashlib.sha256(att_v1_preimage).hexdigest()
        == "sha256:e7d1ff951178a7816a2eaa4e26f44711924405378ad5c5d27c3d2da715972456"
    )
    att_v1_raw = render_claim_attestation(attestation)
    assert (
        "sha256:" + hashlib.sha256(att_v1_raw).hexdigest()
        == "sha256:8d626ad6e044fab810495f475ef58447eb7bec27b1859411167f5d8000c6a2b0"
    )
    assert (
        claim_attestation_digest(attestation).tagged
        == "sha256:8d626ad6e044fab810495f475ef58447eb7bec27b1859411167f5d8000c6a2b0"
    )
    assert ClaimAttestationV1.model_validate_json(att_v1_raw) == attestation

    attestation_v2 = ClaimAttestation(
        statement=ClaimAttestationStatement(
            instance_id="inst_legacy",
            referent_coordinate=AcceptedCoordinate(
                git_oid="0" * 40,
                semantic_root=digest_a,
                generation_root=digest_b,
                compiler_digest=digest_a,
            ),
            claim_identity=ArtifactIdentity(kind="Claim", name="CLM-" + "a" * 32),
            claim_artifact_digest=digest_a,
            claim_statement_digest=digest_b,
            subject_shell_digest=digest_a,
            attesting_principal_id="owner",
            signing_key_digest=digest_b,
            attestation_basis="examined_existing",
            stance="support",
            cited_capture_digests=(digest_a,),
            attested_at=observed,
        ),
        signature="ab" * 64,
    )
    att_v2_raw = canonical_bytes(attestation_v2.model_dump(mode="json"))
    assert (
        "sha256:" + hashlib.sha256(att_v2_raw).hexdigest()
        == "sha256:a58596dc0a4563396a78b70e2be27380267a86207594f5ff9d0456d3ee41ac59"
    )
    assert (
        "sha256:"
        + hashlib.sha256(claim_attestation_v2_statement_bytes(attestation_v2.statement)).hexdigest()
        == "sha256:6fa4a55648b881dc5585cfde18dfd15b7bfeb508056790d95be527c493970a2a"
    )
    assert (
        claim_attestation_v2_statement_digest(attestation_v2.statement)
        == "sha256:48b685ccb5c21e175b97de80f5b7b384d60f3ca1fe8fd6edb8b51eff352ea4c6"
    )
    assert (
        claim_attestation_v2_envelope_digest(attestation_v2)
        == "sha256:a58596dc0a4563396a78b70e2be27380267a86207594f5ff9d0456d3ee41ac59"
    )
    assert ClaimAttestation.model_validate_json(att_v2_raw) == attestation_v2

    # 3. CaptureEnvelope V1 (legacy) and V2 (active provider + procedure): pinned bytes & CAS.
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
    env_v1_raw = render_capture_envelope(envelope_v1)
    assert parse_capture_envelope(env_v1_raw) == envelope_v1
    assert (
        capture_digest(envelope_v1).tagged
        == "sha256:" + hashlib.sha256(env_v1_raw).hexdigest()
        == "sha256:7f4d2f392658fb75b7fb42b91210182deb112ad0df456fecc0bdd6a931498db2"
    )

    envelope_v2_provider = CaptureEnvelope(
        capture_contract_digest=digest_a,
        source=CasSourceReference(content_digest=digest_b),
        commitment=EvidenceCommitment(
            digest_kind="exact_bytes",
            digest=digest_b,
            byte_length=12,
            materialization="cas",
        ),
        run_coordinate=CaptureRunCoordinate(
            run_kind="provider",
            run_id="run-prov-1",
            bound_generation=digest_a,
            executable_identity=ArtifactIdentity(kind="Provider", name="acme-legacy"),
            executable_digest=digest_b,
        ),
        producer_receipt_digest=digest_a,
        producer=ArtifactIdentity(kind="Provider", name="acme-legacy"),
        producer_binding_digest=digest_b,
        observed_at=observed,
        production_evidence=ProviderInvocationCaptureEvidence(
            provider_artifact_digest=digest_b,
            operation="fetch",
            operation_signature_digest=digest_a,
            implementation_digest=digest_b,
            materialization_digest=digest_a,
            external_occurrence_plan_digest=digest_b,
            invocation_receipt_digest=digest_a,
            egress=ProviderEgressObservation(
                observer_backend="cruxible.local-env",
                observer_grade="attribution",
            ),
        ),
    )
    env_v2_prov_raw = render_capture_envelope(envelope_v2_provider)
    assert parse_capture_envelope(env_v2_prov_raw) == envelope_v2_provider
    assert (
        capture_digest(envelope_v2_provider).tagged
        == "sha256:" + hashlib.sha256(env_v2_prov_raw).hexdigest()
        == "sha256:d719d021777c9a1c9729a2ea7fea8f429812d72cd01160c7bb07791fee9f5ed1"
    )

    envelope_v2_procedure = CaptureEnvelope(
        capture_contract_digest=digest_a,
        source=CasSourceReference(content_digest=digest_b),
        commitment=EvidenceCommitment(
            digest_kind="exact_bytes",
            digest=digest_b,
            byte_length=12,
            materialization="cas",
        ),
        run_coordinate=CaptureRunCoordinate(
            run_kind="procedure",
            run_id="run-proc-1",
            bound_generation=digest_a,
            executable_identity=ArtifactIdentity(kind="Procedure", name="legacy.proc"),
            executable_digest=digest_b,
        ),
        producer_receipt_digest=digest_a,
        producer=ArtifactIdentity(kind="Procedure", name="legacy.proc"),
        producer_binding_digest=digest_b,
        observed_at=observed,
        production_evidence=ProcedureEgressCaptureEvidence(
            procedure_producer_receipt_digest=digest_a
        ),
    )
    env_v2_proc_raw = render_capture_envelope(envelope_v2_procedure)
    assert parse_capture_envelope(env_v2_proc_raw) == envelope_v2_procedure
    assert (
        capture_digest(envelope_v2_procedure).tagged
        == "sha256:" + hashlib.sha256(env_v2_proc_raw).hexdigest()
        == "sha256:184893bffbcbfeeafe2be6a2361c584074292b9cc9bc406e9d020027ad06e60f"
    )

    # 4. Terminal egress receipts V1-V4 + unchanged + still-current: pinned canonical SHA-256s.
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
    receipts_and_pins = (
        (
            TerminalEgressReceiptV1(
                kind="post_inbox",
                run_id="run-1",
                node_id="inbox",
                disposition="posted",
                children=(child_v1,),
            ),
            "sha256:0686e594f002e1da63c90c1e205cb6f9605a72c636835dd93f8209d44963cea3",
        ),
        (
            TerminalEgressReceiptV2(
                kind="emit_capture",
                run_id="run-1",
                node_id="emit",
                disposition="emitted",
                bound_artifact_digest=digest_a,
                producer_receipt_digest=digest_b,
                children=(child_v1,),
            ),
            "sha256:4ee13440ff918ef2c855f60b4b71a29b616c5c3e9a7d62b0cd0b89f4c07e57f5",
        ),
        (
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
            "sha256:861aa25ca43767aa77080abbfa239c01fc410691664545dc4f4678d7661c4692",
        ),
        (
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
            "sha256:b2a53fd4c431b305b09da054ebc029b279e3f2c314f28eaa01dcc74cc22fda6b",
        ),
        (
            TerminalEgressUnchangedReceiptV1(
                kind="claims",
                run_id="run-1",
                node_id="settle",
                children=(child_v3,),
            ),
            "sha256:86b2851919766813f5accc9c85e651254e45160a0680de35f7de5aa8e3365e74",
        ),
        (
            TerminalEgressStillCurrentReceiptV1(
                kind="claims",
                run_id="run-1",
                node_id="settle",
                open_proposal_id=digest_a,
                children=(child_v1,),
            ),
            "sha256:2a6444ee2b2338788522de10e738a986b64e9e286cdd8401a5b6e22dccca81c2",
        ),
    )
    assert {r.tag for r, _ in receipts_and_pins} == LEGACY_TERMINAL_EGRESS_RECEIPT_TAGS
    for receipt, expected_sha in receipts_and_pins:
        raw_receipt = canonical_bytes(receipt.model_dump(mode="json"))
        assert "sha256:" + hashlib.sha256(raw_receipt).hexdigest() == expected_sha
        assert parse_terminal_egress_receipt(receipt.model_dump_json()) == receipt
        assert parse_terminal_egress_receipt(receipt.model_dump(mode="json")) == receipt
