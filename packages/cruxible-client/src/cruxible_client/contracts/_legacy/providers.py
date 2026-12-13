"""Frozen legacy verifiers for historical Provider v1–v4 formats.

Active provider artifacts (``NamedProviderBuild`` v6/v7 and
``NamedProviderIdentity`` v3) live in ``cruxible_client.contracts.providers``
and do not inherit from any class in this module. Historical formats remain
here strictly for exact ledger parsing, genesis-seed reproduction
(``playbill-provider-v3``), and replay verification under their frozen preimages.
"""

from __future__ import annotations

from typing import Annotated, Literal, TypeAlias

from pydantic import Field, field_validator, model_validator

from cruxible_client.contracts._provider_shared import (
    ProviderRuntimeArtifactPayload,
    _ProviderBase,
    _ProviderRuntimeArtifactBase,
    _RuntimeProviderBase,
    _validate_capture_contract_digests,
    _validate_pins,
    _validate_provider_identity,
    provider_build_key,
)
from cruxible_client.contracts.artifacts import ArtifactPin

#: Frozen v4 build format tag; active builds use ``cruxible-provider-v6``/``v7``.
PROVIDER_BUILD_FORMAT = "cruxible-provider-v4"


class ProviderRuntimeArtifactPayloadV1(_ProviderRuntimeArtifactBase):
    """Frozen schema-1 runtime payload carried by historical ``ProviderV2``."""

    schema_version: Literal[1] = 1


class ProviderV1(_ProviderBase):
    """Frozen v1 signing Provider identity (``playbill-provider-v1``)."""

    artifact_format: Literal["playbill-provider-v1"] = "playbill-provider-v1"
    capture_contract_digests: tuple[str, ...]
    pins: tuple[ArtifactPin, ...] = ()

    _contracts = field_validator("capture_contract_digests")(_validate_capture_contract_digests)
    _pins = field_validator("pins")(_validate_pins)

    @model_validator(mode="after")
    def _validate_v1(self) -> ProviderV1:
        _validate_provider_identity(self.identity, built=False)
        if not self.signing_keys:
            raise ValueError("Provider v1 signing keys must be nonempty")
        return self


class ProviderV2(_RuntimeProviderBase):
    """Frozen v2 runtime Provider (``playbill-provider-v2``)."""

    artifact_format: Literal["playbill-provider-v2"] = "playbill-provider-v2"
    capture_contract_digests: tuple[str, ...]
    pins: tuple[ArtifactPin, ...] = ()
    runtime_artifact: ProviderRuntimeArtifactPayloadV1

    _contracts = field_validator("capture_contract_digests")(_validate_capture_contract_digests)
    _pins = field_validator("pins")(_validate_pins)

    @model_validator(mode="after")
    def _validate_v2(self) -> ProviderV2:
        _validate_provider_identity(self.identity, built=False)
        self._validate_runtime_correspondence(self.runtime_artifact)
        return self


class Provider(_RuntimeProviderBase):
    """Frozen v3 package Provider (``playbill-provider-v3``).

    Retained for historical ledger replay and the frozen ``cruxible-builtin``
    genesis seed artifact.
    """

    artifact_format: Literal["playbill-provider-v3"] = "playbill-provider-v3"
    capture_contract_digests: tuple[str, ...]
    pins: tuple[ArtifactPin, ...] = ()
    runtime_artifact: ProviderRuntimeArtifactPayload

    _contracts = field_validator("capture_contract_digests")(_validate_capture_contract_digests)
    _pins = field_validator("pins")(_validate_pins)

    @model_validator(mode="after")
    def _validate_v3(self) -> Provider:
        _validate_provider_identity(self.identity, built=False)
        self._validate_runtime_correspondence(self.runtime_artifact)
        return self


class ProviderBuild(_RuntimeProviderBase):
    """Frozen v4 build-keyed Provider (``cruxible-provider-v4``)."""

    artifact_format: Literal["cruxible-provider-v4"] = "cruxible-provider-v4"
    capture_contract_digests: tuple[str, ...]
    pins: tuple[ArtifactPin, ...] = ()
    runtime_artifact: ProviderRuntimeArtifactPayload

    _contracts = field_validator("capture_contract_digests")(_validate_capture_contract_digests)
    _pins = field_validator("pins")(_validate_pins)

    @model_validator(mode="after")
    def _validate_v4(self) -> ProviderBuild:
        _validate_provider_identity(self.identity, built=True)
        self._validate_runtime_correspondence(self.runtime_artifact)
        if self.build_key != provider_build_key(self.runtime_artifact).value:
            raise ValueError(
                "build_key_mismatch: the identity's build key is not the key of the "
                "runtime artifact it carries"
            )
        return self


LegacyProviderAny: TypeAlias = Annotated[
    ProviderV1 | ProviderV2 | Provider | ProviderBuild,
    Field(discriminator="artifact_format"),
]


__all__ = [
    "PROVIDER_BUILD_FORMAT",
    "LegacyProviderAny",
    "Provider",
    "ProviderBuild",
    "ProviderRuntimeArtifactPayloadV1",
    "ProviderV1",
    "ProviderV2",
]
