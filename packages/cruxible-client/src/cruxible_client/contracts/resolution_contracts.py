"""Governed tests of exact Claim versions, independent of an investigating method."""

from __future__ import annotations

import json
import re
from typing import Annotated, Literal, TypeAlias

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator

from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactLifecycle, ArtifactPin
from cruxible_client.contracts.canonical import (
    ArtifactDigest,
    Sha256Value,
    pretty_canonical_bytes,
    typed_digest,
)
from cruxible_client.contracts.claim_handles import CLAIM_ANY_ID_RE, parse_claim_slot_ref
from cruxible_client.contracts.claims import (
    ClaimArtifact,
    claim_artifact_digest,
    claim_statement_digest,
)
from cruxible_client.contracts.errors import (
    FormatError,
    path_addressable_refusal,
    path_addressable_value_error,
)
from cruxible_client.contracts.procedures.windows import (
    BoundObservationWindow,
    ObservationWindow,
)
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.resolution_rules import (
    PredictionObservationSelector,
    PredictionRule,
)

_NAME = re.compile(r"^[a-z][a-z0-9_.-]{0,255}$")


class _ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, json_schema_mode_override="validation")


class ClaimVersionReference(_ContractModel):
    identity: ArtifactIdentity
    artifact_digest: str
    statement_digest: str
    coordinate: AcceptedCoordinate

    @field_validator("artifact_digest", "statement_digest")
    @classmethod
    def _digest(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value

    @model_validator(mode="after")
    def _claim(self) -> ClaimVersionReference:
        if self.identity.kind != "Claim":
            raise ValueError("resolution hypothesis must be a Claim")
        return self

    def verify(self, claim: ClaimArtifact) -> None:
        if (
            claim.identity != self.identity
            or claim_artifact_digest(claim).tagged != self.artifact_digest
            or claim_statement_digest(claim.statement).tagged != self.statement_digest
        ):
            raise FormatError("resolution hypothesis does not reproduce its exact Claim")


def _claim_id_input(value: str) -> str:
    if CLAIM_ANY_ID_RE.fullmatch(value):
        return value.removeprefix("Claim:")
    slot = parse_claim_slot_ref(value)
    if slot is not None:
        return f"{slot[0]}#{slot[1]}"
    raise ValueError(
        "a Claim reference is kind/id#field or CLM-<12+ hex> (optionally Claim:-prefixed)"
    )


#: A Claim reference (``kind/id#field`` or ``CLM-…`` / ``Claim:CLM-…``).
ClaimIdInput: TypeAlias = Annotated[str, AfterValidator(_claim_id_input)]

#: Where a request needs one exact Claim version: a Claim reference (``kind/id#field``
#: or ``CLM-…``), which the daemon resolves to its version at the accepted head
#: (statement digest and accepting coordinate included), or -- the advanced form --
#: the exact reference itself.
ClaimVersionInput: TypeAlias = Annotated[
    ClaimIdInput | ClaimVersionReference,
    Field(
        description=(
            "A Claim reference (kind/id#field or CLM-<12+ hex>); the daemon resolves its "
            "accepted version. An exact ClaimVersionReference object is accepted as the "
            "advanced form."
        )
    ),
]


class ResolutionContract(_ContractModel):
    artifact_format: Literal["playbill-resolution-contract-v1"] = "playbill-resolution-contract-v1"
    identity: ArtifactIdentity
    hypothesis: ClaimVersionReference
    observation: PredictionObservationSelector
    rule: PredictionRule
    window: ObservationWindow
    outcome_class: str = "prediction-correctness"
    lifecycle: ArtifactLifecycle = ArtifactLifecycle()

    @model_validator(mode="after")
    def _identity(self) -> ResolutionContract:
        if self.identity.kind != "ResolutionContract" or not _NAME.fullmatch(self.identity.name):
            raise path_addressable_value_error(
                code="cruxible.resolution_contract.identity_invalid",
                kind="ResolutionContract",
                value=self.identity.qualified,
                pattern=_NAME.pattern,
                detail="kind must be ResolutionContract"
                if self.identity.kind != "ResolutionContract"
                else None,
            )
        if not _NAME.fullmatch(self.outcome_class):
            raise ValueError("resolution outcome class must be canonical")
        return self

    def verify_hypothesis(self, claim: ClaimArtifact) -> None:
        from cruxible_client.contracts.claims import LiteralClaimObject

        self.hypothesis.verify(claim)
        obj = claim.statement.object
        if not isinstance(obj, LiteralClaimObject):
            raise FormatError("mechanical resolution requires a canonical literal hypothesis")
        if self.rule.operator in {"threshold", "presence"} and not isinstance(obj.value, bool):
            raise FormatError("threshold and presence hypotheses must predict a boolean")

    @property
    def pins(self) -> tuple[ArtifactPin, ...]:
        # The historical hypothesis is evidence, not a requirement that the
        # currently live Claim retain the original version.
        return ()


def resolution_contract_path(name: str) -> str:
    if not _NAME.fullmatch(name):
        raise path_addressable_refusal(
            FormatError,
            code="cruxible.resolution_contract.identity_invalid",
            kind="ResolutionContract",
            value=name,
            pattern=_NAME.pattern,
        )
    return f"resolution-contracts/{name}.json"


def render_resolution_contract(contract: ResolutionContract) -> bytes:
    return pretty_canonical_bytes(contract.model_dump(mode="json"))


def resolution_contract_digest(contract: ResolutionContract) -> ArtifactDigest:
    return typed_digest(
        ArtifactDigest, "playbill-resolution-contract-artifact-v1", contract.model_dump(mode="json")
    )


def parse_resolution_contract(content: bytes, *, path: str) -> ResolutionContract:
    try:
        contract = ResolutionContract.model_validate(json.loads(content))
    except (ValueError, UnicodeDecodeError) as exc:
        raise FormatError("ResolutionContract failed strict validation") from exc
    if resolution_contract_path(contract.identity.name) != path:
        raise FormatError("ResolutionContract identity/path disagreement")
    if render_resolution_contract(contract) != content:
        raise FormatError("ResolutionContract bytes are not canonical")
    return contract


class ResolutionContractReference(_ContractModel):
    identity: ArtifactIdentity
    artifact_digest: str
    coordinate: AcceptedCoordinate

    @field_validator("artifact_digest")
    @classmethod
    def _digest(cls, value: str) -> str:
        ArtifactDigest.from_tagged(value)
        return value

    @model_validator(mode="after")
    def _kind(self) -> ResolutionContractReference:
        if self.identity.kind != "ResolutionContract":
            raise ValueError("investigation must reference a ResolutionContract")
        return self


class InvestigationBinding(_ContractModel):
    contract: ResolutionContractReference
    hypothesis: ClaimVersionReference
    window: BoundObservationWindow


class ResolutionContractsRequest(_ContractModel):
    hypothesis: ClaimVersionInput
    at: AcceptedCoordinate | None = None


class ResolutionContractView(_ContractModel):
    reference: ResolutionContractReference
    contract: ResolutionContract


class ResolutionContractsResult(_ContractModel):
    coordinate: AcceptedCoordinate
    contracts: tuple[ResolutionContractView, ...]
