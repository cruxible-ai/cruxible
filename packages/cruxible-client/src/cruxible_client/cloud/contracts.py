"""Cloud control-plane v1 wire types. Credentials are excluded from public dumps."""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, model_validator

from cruxible_client._error_base import CoreError
from cruxible_client.contracts.runtime_credentials import (
    RuntimeCredentialPermissionMode,
    RuntimeCredentialPrincipalProof,
)

Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
Oid = Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
SNAPSHOT_FORMAT = "cruxible-world-snapshot-v1"
MAX_ARCHIVE = 128 * 1024**2
MAX_INLINE = 8 * 1024**2


class _Response(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True, frozen=True)


class _Request(_Response):
    model_config = ConfigDict(extra="forbid", strict=True)


class DeviceAuthStartResponse(_Response):
    device_code: str = Field(repr=False, exclude=True, min_length=1)
    user_code: str
    verification_uri: str
    expires_in: PositiveInt
    interval: PositiveInt


class DeviceAuthTokenRequest(_Request):
    device_code: str = Field(repr=False, exclude=True, min_length=1)


class DeviceSessionGrantResponse(_Response):
    session_token: str = Field(repr=False, exclude=True, min_length=1)
    token_type: Literal["Bearer"]
    expires_at: str
    session_id: str


class DeployFromSnapshotRef(_Request):
    sha256: Digest
    snapshot_id: str | None = Field(default=None, min_length=1, max_length=128)
    archive_base64: str | None = Field(
        default=None, repr=False, min_length=1, max_length=4 * ((MAX_INLINE + 2) // 3)
    )

    @model_validator(mode="after")
    def one_source(self) -> Self:
        if (self.snapshot_id is None) == (self.archive_base64 is None):
            raise ValueError("Supply exactly one snapshot source")
        return self


class ProviderBuild(_Request):
    package: str
    version: str
    wheel_sha256: Digest
    lock_sha256: Digest


class Provider(_Request):
    package: str
    version: str | None = None
    wheel_sha256: Digest | None = None
    lock_sha256: Digest | None = None
    delivery: str | None = None
    source_code: str | None = None
    python_source: str | None = None
    wheel_base64: str | None = None
    entry_point: str | None = None
    local_path: str | None = None
    local_distribution: dict[str, object] | None = None


class PythonGate(_Request):
    name: str
    function_name: str | None = None
    module: str | None = None
    python_source: str | None = None
    source_code: str | None = None
    target: str | None = None


class SecretBinding(_Request):
    realm: str
    name: str
    resolver_kind: str | None = None
    line_name: str | None = None
    slot: str | None = None
    secret_slot: str | None = None


class Principal(_Request):
    tag: Literal["playbill-principal-v1"] = "playbill-principal-v1"
    principal_id: str
    public_key: str
    algorithm: str = "ed25519-v1"
    kind: Literal["ordinary", "recovery", "daemon"]
    status: Literal["active", "revoked"] = "active"


class Init(_Request):
    principals: list[Principal] = []
    operating_profile: Literal["cloud", "local"] | None = None
    git_object_format: Literal["sha1", "sha256"] | None = None
    require_independent_approval: bool | None = None
    mirror_url: str | None = None
    workspace_root: str | None = None


class PrincipalBinding(_Request):
    principal_id: str
    permission_mode: RuntimeCredentialPermissionMode
    principal_proof: RuntimeCredentialPrincipalProof | None = None
    label: str | None = None
    dry_run: bool | None = None
    at: str | None = None


class DeclarativeDeployRequest(_Request):
    instance_id: str | None = Field(default=None, min_length=1, max_length=128)
    kits: list[str] = []
    provider_builds: list[ProviderBuild] = []
    providers: list[Provider] = []
    python_gates: list[PythonGate] = []
    definitions: list[dict[str, object]] = Field(default_factory=list, repr=False)
    secret_bindings: list[SecretBinding] = []
    init: Init | None = None
    principal_binding: PrincipalBinding | None = None
    rationale: str | None = Field(default=None, max_length=2000)
    accept: Literal["if_allowed", "never"] = "if_allowed"
    dry_run: bool = False
    from_snapshot: DeployFromSnapshotRef | None = None

    @model_validator(mode="after")
    def one_init(self) -> Self:
        if self.init and self.from_snapshot:
            raise ValueError("Cannot combine init and from_snapshot")
        return self


class DeploymentUrls(_Response):
    api_base_url: str | None = None
    api_url: str
    console_url: str | None = None
    mcp_url: str
    proposal_approval_url: str | None = None


class Deployment(_Response):
    deployment_id: str
    org_id: str
    instance_id: str
    action: str
    mode: str
    spec_digest: Digest
    kits: list[str]
    secret_bindings: list[SecretBinding]
    definition_count: int
    warm_pool_claimed: bool
    init_completed: bool
    init_digest: str | None = None
    proposal_id: str | None = None
    proposal_status: str | None = None
    accepted_git_oid: str | None = None
    actor_principal_type: str
    actor_principal_id: str
    cruxible_principal_id: str | None = None
    operation_id: str | None = None
    created_at: str


class DeclarativeDeployResponse(_Response):
    mode: Literal["create", "update"]
    action: Literal[
        "created", "landed", "proposed", "no_change", "refused", "validated", "previewed"
    ]
    dry_run: bool
    instance_id: str
    spec_digest: Digest
    kits: list[str]
    provider_builds: list[dict[str, object]]
    secret_bindings: list[SecretBinding]
    warm_pool_claimed: bool
    urls: DeploymentUrls
    deployment: Deployment | None = None
    proposal_id: str | None = None
    proposal_status: str | None = None
    proposal_reason: str | None = None
    proposal_message: str | None = None
    proposal_next: str | None = None
    accepted_coordinate: dict[str, object] | None = None
    instance: dict[str, object] | None = None
    provision_operation: dict[str, object] | None = None
    snapshot_import: dict[str, object] | None = None
    init: dict[str, object] | None = Field(default=None, repr=False, exclude=True)
    principal_binding: dict[str, object] | None = Field(default=None, repr=False, exclude=True)
    authoring: dict[str, object] | None = Field(default=None, repr=False, exclude=True)


class DeploymentListResponse(_Response):
    deployments: list[Deployment]


class DeploymentDetailResponse(_Response):
    deployment: Deployment
    urls: DeploymentUrls


class Generation(_Request):
    sequence: int = Field(ge=0)
    git_oid: Oid
    semantic_root: Digest
    generation_root: Digest


class StagedSnapshot(_Response):
    snapshot_id: str
    org_id: str
    source_instance_id: str
    archive_sha256: Digest
    manifest_sha256: Digest
    archive_bytes: int
    git_object_format: Literal["sha1", "sha256"]
    target_generation: Generation
    cas_object_count: int
    exhaust_segment_count: int
    status: Literal["staged", "consuming", "consumed", "deleted"]
    consumed_instance_id: str | None = None
    consumed_at: str | None = None
    created_by_principal_type: str
    created_by_principal_id: str
    created_at: str
    expires_at: str


class StagedSnapshotDetailResponse(_Response):
    snapshot: StagedSnapshot


class StagedSnapshotUploadResponse(StagedSnapshotDetailResponse):
    verified: dict[str, object]


class WorldExportRequest(_Request):
    at: int | str | None = None


class WorldExportResult(_Response):
    archive_bytes: bytes = Field(repr=False, exclude=True)
    format: Literal["cruxible-world-snapshot-v1"]
    archive_sha256: Digest
    manifest_sha256: Digest
    generation_sequence: int = Field(ge=0)
    generation_git_oid: Oid
    generation_semantic_root: Digest
    generation_root: Digest
    request_id: str = Field(min_length=1)


class CloudError(_Response):
    error_type: str
    error_code: str | None = None
    message: str


class CloudApiError(CoreError):
    def __init__(self, error: CloudError, status_code: int, retry_after: int | None = None):
        self.error = error
        self.error_code = error.error_code
        self.status_code = status_code
        self.retry_after = retry_after
        super().__init__(f"Cloud HTTP {status_code} ({error.error_code or error.error_type})")
