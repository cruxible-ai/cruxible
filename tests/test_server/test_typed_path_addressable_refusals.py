"""Tests for core-072-typed-path-addressable-refusals."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from cruxible_client import Cruxible
from cruxible_client.authoring.tx import TxRefusalError
from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactPin
from cruxible_client.contracts.canonical import ArtifactDigest
from cruxible_client.contracts.capabilities import CapabilityFormatError, capability_path
from cruxible_client.contracts.captures import (
    CaptureFormatError,
    capture_contract_path,
    foreign_source_contract_id,
    snapshot_source_contract_id,
)
from cruxible_client.contracts.claim_types import ClaimTypeFormatError, claim_type_path
from cruxible_client.contracts.errors import FormatError
from cruxible_client.contracts.notes import NoteFormatError, note_path
from cruxible_client.contracts.procedure_mandates import (
    ProcedureMandate,
    ProcedureMandateError,
    procedure_mandate_path,
)
from cruxible_client.contracts.procedures.artifacts import ProcedureFormatError, procedure_path
from cruxible_client.contracts.procedures.line_specs import LineSpecFormatError, line_spec_path
from cruxible_client.contracts.providers import ProviderFormatError, provider_path
from cruxible_client.contracts.query.definitions import (
    QueryDefinitionFormatError,
    query_definition_path,
)
from cruxible_client.contracts.repairs import HandEditRepair
from cruxible_client.contracts.resolution_contracts import resolution_contract_path
from cruxible_client.contracts.runbooks import RunbookFormatError, runbook_path
from cruxible_client.contracts.shapes import ContractFormatError, contract_path
from cruxible_client.contracts.sources import SourceFormatError, source_path
from cruxible_client.contracts.subject_kinds import SubjectKindFormatError, subject_kind_path
from cruxible_client.contracts.triggers import TriggerFormatError, trigger_path
from cruxible_client.errors import response_to_error
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.exhaust.promotions import ExhaustPromotionError, exhaust_promotion_path
from cruxible_core.server.errors import error_to_response

CANONICAL_NAME_PATTERN = r"^[a-z][a-z0-9_.-]{0,255}$"
SHORT_NAME_PATTERN = r"^[a-z][a-z0-9_.-]{0,127}$"


@pytest.mark.parametrize(
    ("fn", "expected_cls", "expected_code", "expected_pattern"),
    [
        (
            lambda: procedure_mandate_path("Bad Mandate!"),
            ProcedureMandateError,
            "cruxible.procedure_mandate.identity_invalid",
            CANONICAL_NAME_PATTERN,
        ),
        (
            lambda: procedure_mandate_path("../escape"),
            ProcedureMandateError,
            "cruxible.procedure_mandate.identity_invalid",
            CANONICAL_NAME_PATTERN,
        ),
        (
            lambda: line_spec_path("UPPER_LINE"),
            LineSpecFormatError,
            "cruxible.line.identity_invalid",
            CANONICAL_NAME_PATTERN,
        ),
        (
            lambda: procedure_path("Bad/Proc"),
            ProcedureFormatError,
            "cruxible.procedure.identity_invalid",
            CANONICAL_NAME_PATTERN,
        ),
        (
            lambda: trigger_path("123-starts-with-digit"),
            TriggerFormatError,
            "cruxible.trigger.identity_invalid",
            CANONICAL_NAME_PATTERN,
        ),
        (
            lambda: runbook_path("Runbook:bad"),
            RunbookFormatError,
            "cruxible.runbook.identity_invalid",
            CANONICAL_NAME_PATTERN,
        ),
        (
            lambda: query_definition_path("Bad Query"),
            QueryDefinitionFormatError,
            "cruxible.query.identity_invalid",
            CANONICAL_NAME_PATTERN,
        ),
        (
            lambda: resolution_contract_path("BAD"),
            FormatError,
            "cruxible.resolution_contract.identity_invalid",
            CANONICAL_NAME_PATTERN,
        ),
        (
            lambda: source_path("Source:bad"),
            SourceFormatError,
            "cruxible.source.identity_invalid",
            CANONICAL_NAME_PATTERN,
        ),
        (
            lambda: capture_contract_path("BAD_CONTRACT"),
            CaptureFormatError,
            "cruxible.capture_contract.identity_invalid",
            CANONICAL_NAME_PATTERN,
        ),
        (
            lambda: foreign_source_contract_id("BAD_SOURCE"),
            CaptureFormatError,
            "cruxible.capture_contract.source_identity_invalid",
            CANONICAL_NAME_PATTERN,
        ),
        (
            lambda: foreign_source_contract_id("a" * 250),
            CaptureFormatError,
            "cruxible.capture_contract.source_identity_invalid",
            CANONICAL_NAME_PATTERN,
        ),
        (
            lambda: snapshot_source_contract_id("BAD_SNAPSHOT"),
            CaptureFormatError,
            "cruxible.capture_contract.source_identity_invalid",
            CANONICAL_NAME_PATTERN,
        ),
        (
            lambda: snapshot_source_contract_id("a" * 250),
            CaptureFormatError,
            "cruxible.capture_contract.source_identity_invalid",
            CANONICAL_NAME_PATTERN,
        ),
        (
            lambda: claim_type_path("not_dotted"),
            ClaimTypeFormatError,
            "cruxible.claim_type.identity_invalid",
            r"^[a-z][a-z0-9_]{0,63}(?:\.[a-z][a-z0-9_]{0,63})+$",
        ),
        (
            lambda: subject_kind_path("BadKind!"),
            SubjectKindFormatError,
            "cruxible.subject_kind.identity_invalid",
            r"^[a-z][a-z0-9_]{0,63}(?:\.[a-z][a-z0-9_]{0,63})*$",
        ),
        (
            lambda: contract_path("BadContract", 1),
            ContractFormatError,
            "cruxible.contract.identity_invalid",
            SHORT_NAME_PATTERN,
        ),
        (
            lambda: contract_path("good.contract", 0),
            ContractFormatError,
            "cruxible.contract.identity_invalid",
            SHORT_NAME_PATTERN,
        ),
        (
            lambda: capability_path("BadCap", 1),
            CapabilityFormatError,
            "cruxible.capability.identity_invalid",
            SHORT_NAME_PATTERN,
        ),
        (
            lambda: capability_path("good.cap", 0),
            CapabilityFormatError,
            "cruxible.capability.identity_invalid",
            SHORT_NAME_PATTERN,
        ),
        (
            lambda: note_path("bad-note"),
            NoteFormatError,
            "cruxible.note.identity_invalid",
            r"^NOTE-[0-9a-f]{32}$",
        ),
        (
            lambda: provider_path("BAD_PROV"),
            ProviderFormatError,
            "cruxible.provider.identity_invalid",
            CANONICAL_NAME_PATTERN,
        ),
        (
            lambda: provider_path("good.prov/not-64-hex"),
            ProviderFormatError,
            "cruxible.provider.identity_invalid",
            r"^[0-9a-f]{64}$",
        ),
        (
            lambda: exhaust_promotion_path("BAD_PROMO"),
            ExhaustPromotionError,
            "cruxible.exhaust_promotion.identity_invalid",
            CANONICAL_NAME_PATTERN,
        ),
    ],
)
def test_path_validators_raise_typed_refusals_with_grammar_hints(
    fn: Callable[[], str],
    expected_cls: type[FormatError],
    expected_code: str,
    expected_pattern: str,
) -> None:
    """Every path-addressable validator raises a typed refusal with code, repair, and grammar."""
    with pytest.raises(expected_cls) as exc_info:
        fn()
    exc = exc_info.value
    assert getattr(exc, "error_code", None) == expected_code
    assert expected_code in str(exc)
    assert "path-addressable" in str(exc)
    assert expected_pattern in str(exc)
    repair = getattr(exc, "repair", None)
    assert isinstance(repair, HandEditRepair)
    assert expected_pattern in repair.hand_edit.required_change
    repair_line = getattr(exc, "repair_line", None)
    assert isinstance(repair_line, str) and expected_pattern in repair_line
    context = getattr(exc, "context", None)
    assert isinstance(context, dict) and expected_pattern in str(context.get("pattern"))


def test_model_validator_carries_typed_code_and_grammar() -> None:
    """Pydantic model identity validators emit typed refusal codes and canonical grammar hints."""
    digest = ArtifactDigest.from_tagged("sha256:" + "0" * 64).tagged
    with pytest.raises(ValidationError) as exc_info:
        ProcedureMandate(
            identity=ArtifactIdentity(kind="ProcedureMandate", name="UPPER_BAD"),
            line=ArtifactPin(
                role="line",
                target=ArtifactIdentity(kind="Line", name="good.line"),
                artifact_digest=digest,
            ),
            grants="propose",
            namespace=("claims",),
            valid_from=datetime(2026, 8, 1, tzinfo=UTC),
            expires_at=datetime(2026, 9, 1, tzinfo=UTC),
        )
    msg = str(exc_info.value)
    assert "cruxible.procedure_mandate.identity_invalid" in msg
    assert CANONICAL_NAME_PATTERN in msg


def test_http_error_round_trip_preserves_typed_code_repair_and_context() -> None:
    """HTTP error_to_response -> response_to_error preserves FormatError, code, repair, context."""
    with pytest.raises(ProcedureMandateError) as exc_info:
        procedure_mandate_path("Mandate:Bad")
    status, body = error_to_response(exc_info.value)
    assert status == 400
    assert body.error_code == "cruxible.procedure_mandate.identity_invalid"
    assert isinstance(body.repair, HandEditRepair)
    assert CANONICAL_NAME_PATTERN in body.repair.hand_edit.required_change
    assert body.context["pattern"] == CANONICAL_NAME_PATTERN
    assert body.context["kind"] == "ProcedureMandate"

    decoded = response_to_error(status, body)
    assert isinstance(decoded, FormatError)
    assert getattr(decoded, "error_code", None) == "cruxible.procedure_mandate.identity_invalid"
    assert isinstance(getattr(decoded, "repair", None), HandEditRepair)
    assert CANONICAL_NAME_PATTERN in str(getattr(decoded, "repair_line", ""))
    assert getattr(decoded, "context", {}).get("pattern") == CANONICAL_NAME_PATTERN


def test_tx_surfaces_typed_identity_refusal_instead_of_untyped_core_error(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """Bad artifact names in cx.tx refuse with typed cruxible.* codes."""
    from cruxible_client.contracts.authoring.inputs import ProcedureMandateInput, TriggerInput
    from cruxible_client.contracts.triggers import GenerationAcceptedSchedule

    client, instance_id, _key = playbill_http
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    cx = Cruxible._from_client(transport, instance_id=instance_id, workspace=ws)  # noqa: SLF001

    # 1. cx.tx.retire_mandate with invalid ProcedureMandate name -> typed TxRefusalError.
    with pytest.raises(TxRefusalError) as tx_exc:
        with cx.tx(because="Retire invalid mandate name") as tx:
            tx.retire_mandate("Bad Mandate!")
    assert tx_exc.value.error_code == "cruxible.procedure_mandate.identity_invalid"
    assert CANONICAL_NAME_PATTERN in str(tx_exc.value)
    assert CANONICAL_NAME_PATTERN in (tx_exc.value.repair_line or "")

    # 2. cx.tx.add_definitions with invalid ProcedureMandate name -> typed TxRefusalError.
    with pytest.raises(TxRefusalError) as auth_exc:
        with cx.tx(because="Author bad mandate name") as tx:
            tx.add_definitions(
                ProcedureMandateInput(
                    kind="procedure_mandate",
                    name="UPPER_MANDATE",
                    line_name="some.line",
                    grants="propose",
                    expires="P7D",
                )
            )
    assert auth_exc.value.error_code == "cruxible.procedure_mandate.identity_invalid"
    assert CANONICAL_NAME_PATTERN in str(auth_exc.value)
    assert CANONICAL_NAME_PATTERN in (auth_exc.value.repair_line or "")

    # 3. cx.tx.add_definitions with invalid Trigger name -> typed TxRefusalError.
    with pytest.raises(TxRefusalError) as trig_exc:
        with cx.tx(because="Author bad trigger name") as tx:
            tx.add_definitions(
                TriggerInput(
                    kind="trigger",
                    name="../escape",
                    line_name="some.line",
                    schedule=GenerationAcceptedSchedule(),
                )
            )
    assert trig_exc.value.error_code == "cruxible.trigger.identity_invalid"
    assert CANONICAL_NAME_PATTERN in str(trig_exc.value)
