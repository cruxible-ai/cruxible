"""Thin HTTP client for the daemon surface."""

from __future__ import annotations

import functools
import os
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, TypeVar
from urllib.parse import quote

import httpx
from pydantic import BaseModel, TypeAdapter, ValidationError

from cruxible_client import contracts
from cruxible_client.contracts.errors import (
    ProposalStale,
    ReviewedBindingUnsupported,
    SinceRequestInvalid,
)
from cruxible_client.contracts.principals import (
    EFFECTIVE_PERMISSION_MODE_HEADER,
    PRINCIPAL_ID_ENV,
    PRINCIPAL_ID_HEADER,
    is_canonical_principal_id,
)
from cruxible_client.errors import (
    ConfigError,
    CoreError,
    ErrorResponse,
    ServerUnreachableError,
    response_to_error,
)
from cruxible_client.transport import _http_types as _t

ModelT = TypeVar("ModelT", bound=BaseModel)


@functools.cache
def _proposal_review_response_adapter() -> TypeAdapter[contracts.ProposalReviewResponse]:
    return TypeAdapter(contracts.ProposalReviewResponse)


@functools.cache
def _claim_type_migration_response_adapter() -> TypeAdapter[contracts.ClaimTypeMigrationResponse]:
    return TypeAdapter(contracts.ClaimTypeMigrationResponse)


def validate_principal_id(principal_id: str) -> str:
    """Refuse a principal ID no registry could hold, before it reaches the wire."""

    if not is_canonical_principal_id(principal_id):
        raise ConfigError(
            f"principal ID {principal_id!r} is not a canonical lowercase identifier "
            "(a letter, then up to 127 of a-z 0-9 . _ -); repair: set "
            f"{PRINCIPAL_ID_ENV} or --principal-id to a registered principal ID"
        )
    return principal_id


def configured_principal_id(environ: Mapping[str, str] | None = None) -> str | None:
    """The principal ID this process is configured to act as, if any."""

    env = os.environ if environ is None else environ
    raw = (env.get(PRINCIPAL_ID_ENV) or "").strip()
    return validate_principal_id(raw) if raw else None


# The per-request budget an ordinary call is given.
CLIENT_TIMEOUT_ENV = "CRUXIBLE_CLIENT_TIMEOUT_S"
DEFAULT_CLIENT_TIMEOUT_S = 180.0


def _budget(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number of seconds") from exc
    if value <= 0:
        raise ConfigError(f"{name} must be a positive number of seconds")
    return value


def _default_timeout() -> httpx.Timeout:
    budget = _budget(CLIENT_TIMEOUT_ENV, DEFAULT_CLIENT_TIMEOUT_S)
    return httpx.Timeout(connect=5.0, read=budget, write=budget, pool=5.0)


class _TransportGuard:
    def __init__(self, client: httpx.Client, target: str) -> None:
        self._client = client
        self._target = target
        #: Set by the compatibility probe when the daemon's authoring contract
        #: differs within one release series: reads proceed, writes refuse here.
        self.write_refusal: _t.IncompatibleDaemonVersion | None = None

    def _guard(self, method: str, *args: Any, **kwargs: Any) -> httpx.Response:
        try:
            response: httpx.Response = getattr(self._client, method)(*args, **kwargs)
        except (httpx.ReadTimeout, httpx.WriteTimeout) as exc:
            budget = os.environ.get(CLIENT_TIMEOUT_ENV, str(int(DEFAULT_CLIENT_TIMEOUT_S)))
            raise ServerUnreachableError(
                self._target,
                (
                    f"no response after {budget}s — the request reached the server and "
                    "may still be running or may already have completed. Do not assume "
                    "failure: verify state before retrying, and raise "
                    "CRUXIBLE_CLIENT_TIMEOUT_S for long operations"
                ),
            ) from exc
        except httpx.TransportError as exc:
            raise ServerUnreachableError(self._target, str(exc) or exc.__class__.__name__) from exc
        return response

    def get(self, *args: Any, **kwargs: Any) -> httpx.Response:
        return self._guard("get", *args, **kwargs)

    def post(self, path: str, *args: Any, **kwargs: Any) -> httpx.Response:
        if self.write_refusal is not None and not _is_read_post(path):
            raise self.write_refusal
        return self._guard("post", path, *args, **kwargs)

    def close(self) -> None:
        self._client.close()


#: The POST routes that only read (their bodies carry a selection, not a
#: change). Every GET reads. Any other POST is a write: under authoring-contract
#: skew it refuses before it is sent, so a new write route is gated by default.
_READ_POST_ROUTE = re.compile(
    r"^/api/v1/(?:server/(?:restart|stop)"
    r"|[^/]+/(?:projections/check|projections/sync-backing|blocks/observe"
    r"|floor/deliver-now|floor/export|floor/delta|captures/read|files/check"
    r"|predictions/query|claims/read-batch|claims/backings|backlinks|get|get-batch"
    r"|query|next|since|duplicates|audit|coverage/resolve"
    r"|proposals/[^/]+/review|procedures/[^/]+/readings))$"
)


def _is_read_post(path: str) -> bool:
    return _READ_POST_ROUTE.match(path) is not None


def _change_control(dry_run: bool | None, at: str | None) -> dict[str, Any]:
    """The R12 change-control fields a change request carries, when set."""

    body: dict[str, Any] = {}
    if dry_run is not None:
        body["dry_run"] = dry_run
    if at is not None:
        body["at"] = at
    return body


def _reviewed(candidate_digest: str | None) -> dict[str, str]:
    """An approval's reviewed-candidate binding; nothing on the wire when unbound."""

    return {} if candidate_digest is None else {"reviewed_candidate_digest": candidate_digest}


def _refuse_unbindable(
    response: httpx.Response, proposal_id: str, candidate_digest: str | None
) -> None:
    """Refuse, typed, when an older daemon rejected the reviewed-candidate field.

    Such a daemon's request models forbid unknown fields, so a bound request
    fails its validation naming ``reviewed_candidate_digest``. That is version
    skew, not a fault in the request: the caller is told so. The field is never
    dropped and the approval retried unbound.
    """

    if candidate_digest is None or response.status_code != 422:
        return
    try:
        body = ErrorResponse.model_validate(response.json())
    except Exception:
        return
    if body.error_type == "RequestValidationError" and any(
        "reviewed_candidate_digest" in error for error in body.errors
    ):
        from cruxible_client import __version__

        raise ReviewedBindingUnsupported(proposal_id, client_version=__version__)


class CruxibleClient:
    """Synchronous client for daemon host, credential, and Cruxible operations."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        socket_path: str | None = None,
        token: str | None = None,
        principal_id: str | None = None,
        permission_ceiling: Literal["read_only", "governed_write", "graph_write"] | None = None,
    ) -> None:
        """``permission_ceiling`` caps every request this client makes at that tier.

        The daemon serves the lower of it and the request's own authority (a
        credential's tier, or an auth-off daemon's ceiling), so a client can only
        ever lower what it may do; an MCP server under ``CRUXIBLE_MODE`` sends its cap.
        """

        if bool(base_url) == bool(socket_path):
            raise ConfigError("Configure exactly one of base_url or socket_path for CruxibleClient")
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if principal_id is not None:
            headers[PRINCIPAL_ID_HEADER] = validate_principal_id(principal_id)
        if permission_ceiling is not None:
            headers[EFFECTIVE_PERMISSION_MODE_HEADER] = permission_ceiling
        self.principal_id = principal_id
        self.socket_path = socket_path
        self.base_url = base_url
        if socket_path is not None:
            target = f"unix:{socket_path}"
            raw_client = httpx.Client(
                base_url="http://cruxible",
                headers=headers,
                transport=httpx.HTTPTransport(uds=socket_path),
                timeout=_default_timeout(),
            )
        else:
            assert base_url is not None
            target = base_url
            raw_client = httpx.Client(
                base_url=base_url,
                headers=headers,
                timeout=_default_timeout(),
            )
        self._client = _TransportGuard(raw_client, target)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> CruxibleClient:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    @staticmethod
    def _check_error(response: httpx.Response) -> None:
        if response.status_code < 400:
            return
        try:
            body = ErrorResponse.model_validate(response.json())
        except Exception as exc:
            detail = response.text[:500]
            err = CoreError(f"Server request failed with status {response.status_code}: {detail}")
            setattr(err, "http_status", response.status_code)
            raise err from exc
        raise response_to_error(response.status_code, body)

    def _parse_model(self, response: httpx.Response, model_cls: type[ModelT]) -> ModelT:
        self._check_error(response)
        return model_cls.model_validate(response.json())

    def _parse_json(self, response: httpx.Response) -> dict[str, Any]:
        self._check_error(response)
        payload = response.json()
        if not isinstance(payload, dict):
            raise CoreError("Expected JSON object response from Cruxible server")
        return payload

    def version(self) -> str:
        version, _snapshot_digest = self._version_info()
        return version

    def daemon_identity(self, *, timeout: float | None = None) -> tuple[str, str | None]:
        """Return the daemon's version and the boot id of its process image.

        ``timeout`` bounds this one probe (connect and read), for a caller that
        polls against its own deadline; by default the client's budget applies.
        """

        if timeout is None:
            response = self._client.get("/version")
        else:
            response = self._client.get("/version", timeout=httpx.Timeout(timeout))
        payload = self._parse_json(response)
        version = payload.get("version")
        if not isinstance(version, str):
            raise CoreError("Server /version response missing version string")
        boot_id = payload.get("boot_id")
        return version, boot_id if isinstance(boot_id, str) else None

    def _version_info(self) -> tuple[str, str | None]:
        """Return package and served authoring-contract versions from the public probe."""

        response = self._client.get("/version")
        payload = self._parse_json(response)
        version = payload.get("version")
        if not isinstance(version, str):
            raise CoreError("Server /version response missing version string")
        snapshot_digest = payload.get("sdk_contract_snapshot_digest")
        return version, snapshot_digest if isinstance(snapshot_digest, str) else None

    def check_projection_blocks(
        self,
        instance_id: str,
        *,
        request: contracts.ProjectionCheckRequest,
    ) -> contracts.ProjectionCheckResult:
        response = self._client.post(
            f"/api/v1/{instance_id}/projections/check",
            json=request.model_dump(mode="json"),
        )
        return self._parse_model(response, contracts.ProjectionCheckResult)

    def read_block_sync_backing(
        self,
        instance_id: str,
        *,
        request: contracts.BlockSyncReadRequest,
    ) -> contracts.BlockSyncReadResult:
        response = self._client.post(
            f"/api/v1/{instance_id}/projections/sync-backing",
            json=request.model_dump(mode="json"),
        )
        return self._parse_model(response, contracts.BlockSyncReadResult)

    def server_info(self) -> contracts.ServerInfoResult:
        response = self._client.get("/api/v1/server/info")
        return self._parse_model(response, contracts.ServerInfoResult)

    def server_restart(self) -> contracts.ServerRestartResult:
        response = self._client.post("/api/v1/server/restart")
        return self._parse_model(response, contracts.ServerRestartResult)

    def server_stop(self) -> contracts.ServerStopResult:
        response = self._client.post("/api/v1/server/stop")
        return self._parse_model(response, contracts.ServerStopResult)

    def create_host(
        self,
        *,
        instance_id: str | None = None,
        workspace_root: str | None = None,
        dry_run: bool | None = None,
        at: str | None = None,
    ) -> contracts.HostResult:
        payload: dict[str, Any] = {"instance_id": instance_id, **_change_control(dry_run, at)}
        if workspace_root is not None:
            payload["workspace_root"] = workspace_root
        response = self._client.post(
            "/api/v1/runtime/instances",
            json=payload,
        )
        return self._parse_model(response, contracts.HostResult)

    def declare_block(
        self, instance_id: str, stamp: Mapping[str, Any]
    ) -> contracts.BlockDeclareResult:
        response = self._client.post(
            f"/api/v1/{instance_id}/blocks/declare",
            json={"stamp": dict(stamp)},
        )
        return self._parse_model(response, contracts.BlockDeclareResult)

    def observe_blocks(
        self,
        instance_id: str,
        *,
        pages: Sequence[_t.DeclaredBlockPageObservation],
        dry_run: bool | None = None,
        at: str | None = None,
    ) -> contracts.BlockObserveResult:
        """Record the declared blocks read on these pages, for block-churn detection."""
        response = self._client.post(
            f"/api/v1/{instance_id}/blocks/observe",
            json={
                "tag": "playbill-block-observe-request-v1",
                "pages": [page.model_dump(mode="json") for page in pages],
                **_change_control(dry_run, at),
            },
        )
        return self._parse_model(response, contracts.BlockObserveResult)

    def depublish_block(
        self,
        instance_id: str,
        file_id: str,
        block_id: str,
        *,
        dry_run: bool | None = None,
        at: str | None = None,
    ) -> contracts.BlockDepublishResult:
        response = self._client.post(
            f"/api/v1/{instance_id}/blocks/depublish",
            json={"file_id": file_id, "block_id": block_id, **_change_control(dry_run, at)},
        )
        return self._parse_model(response, contracts.BlockDepublishResult)

    def host_workspace_detach(
        self, instance_id: str, *, dry_run: bool | None = None, at: str | None = None
    ) -> contracts.WorkspaceDetachResult:
        response = self._client.post(
            f"/api/v1/{instance_id}/workspace-detach",
            json=_change_control(dry_run, at),
        )
        return self._parse_model(response, contracts.WorkspaceDetachResult)

    def host_workspace_attach(
        self,
        instance_id: str,
        *,
        workspace_root: str,
        dry_run: bool | None = None,
        at: str | None = None,
    ) -> contracts.HostWorkspaceAttachResult:
        """Attach the host to a Git worktree, initialized or not (local socket only)."""

        response = self._client.post(
            f"/api/v1/{instance_id}/workspace-attach",
            json={"workspace_root": workspace_root, **_change_control(dry_run, at)},
        )
        return self._parse_model(response, contracts.HostWorkspaceAttachResult)

    def host_workspace_registration(
        self, instance_id: str, *, workspace_root: str | None = None
    ) -> contracts.HostWorkspaceRegistration:
        """The daemon's workspace registration; naming ``workspace_root`` also
        answers whether the daemon delivers that workspace's floor."""

        response = self._client.get(
            f"/api/v1/{instance_id}/workspace-registration",
            params={} if workspace_root is None else {"workspace_root": workspace_root},
        )
        return self._parse_model(response, contracts.HostWorkspaceRegistration)

    def set_floor_delivery(
        self,
        instance_id: str,
        *,
        enabled: bool,
    ) -> contracts.HostWorkspaceRegistration:
        response = self._client.post(
            f"/api/v1/{instance_id}/workspace/floor-delivery", json={"enabled": enabled}
        )
        return self._parse_model(response, contracts.HostWorkspaceRegistration)

    def deliver_floor_now(
        self,
        instance_id: str,
        *,
        include: tuple[contracts.FloorExportPart, ...] = (),
        at: contracts.AcceptedCoordinate | None = None,
    ) -> contracts.FloorDeliveryResult:
        request = contracts.FloorDeliverNowRequest(include=include, at=at)
        response = self._client.post(
            f"/api/v1/{instance_id}/floor/deliver-now",
            json=request.model_dump(mode="json"),
        )
        return self._parse_model(response, contracts.FloorDeliveryResult)

    def show_host(self, instance_id: str) -> contracts.HostInspection:
        response = self._client.get(f"/api/v1/{instance_id}/host")
        return self._parse_model(response, contracts.HostInspection)

    def claim_runtime_bootstrap(
        self,
        instance_id: str,
        bootstrap_secret: str,
        *,
        dry_run: bool | None = None,
        at: str | None = None,
    ) -> contracts.RuntimeCredentialBootstrapResult:
        response = self._client.post(
            f"/api/v1/{instance_id}/runtime/bootstrap/claim",
            json={"bootstrap_secret": bootstrap_secret, **_change_control(dry_run, at)},
        )
        return self._parse_model(response, contracts.RuntimeCredentialBootstrapResult)

    def create_runtime_credential(
        self,
        instance_id: str,
        *,
        principal_id: str,
        permission_mode: contracts.RuntimeCredentialPermissionMode,
        label: str | None = None,
        principal_proof: _t.AnyRuntimeCredentialPrincipalProof | None = None,
        dry_run: bool | None = None,
        at: str | None = None,
    ) -> contracts.RuntimeCredentialResult:
        """Mint a credential that acts as ``principal_id``.

        The daemon refuses unless the principal is active and this request
        carries its authority: the request already acts as that principal, or
        ``principal_proof`` is the principal's signed consent. ``label`` is a
        description only.
        """

        body: dict[str, object] = {
            "principal_id": principal_id,
            "permission_mode": permission_mode,
        }
        if label is not None:
            body["label"] = label
        if principal_proof is not None:
            body["principal_proof"] = principal_proof.model_dump(mode="json")
        body.update(_change_control(dry_run, at))
        response = self._client.post(f"/api/v1/{instance_id}/runtime/credentials", json=body)
        return self._parse_model(response, contracts.RuntimeCredentialResult)

    def list_runtime_credentials(self, instance_id: str) -> contracts.RuntimeCredentialListResult:
        response = self._client.get(f"/api/v1/{instance_id}/runtime/credentials")
        return self._parse_model(response, contracts.RuntimeCredentialListResult)

    def revoke_runtime_credential(
        self,
        instance_id: str,
        credential_id: str,
        *,
        dry_run: bool | None = None,
        at: str | None = None,
    ) -> contracts.RuntimeCredentialResult:
        """Revoke a credential. It cannot be undone: it previews unless ``dry_run`` is
        false, and then commits only with ``at`` (the preview's coordinate)."""

        response = self._client.post(
            f"/api/v1/{instance_id}/runtime/credentials/{credential_id}/revoke",
            json=_change_control(dry_run, at),
        )
        return self._parse_model(response, contracts.RuntimeCredentialResult)

    def rotate_runtime_credential(
        self,
        instance_id: str,
        credential_id: str,
        *,
        principal_proof: _t.AnyRuntimeCredentialPrincipalProof | None = None,
        dry_run: bool | None = None,
        at: str | None = None,
    ) -> contracts.RuntimeCredentialResult:
        """Replace a credential's token; a bound one needs its principal's authority.

        The old token is revoked, which cannot be undone: it previews unless
        ``dry_run`` is false, and then commits only with ``at``.
        """

        body: dict[str, Any] = _change_control(dry_run, at)
        if principal_proof is not None:
            body["principal_proof"] = principal_proof.model_dump(mode="json")
        response = self._client.post(
            f"/api/v1/{instance_id}/runtime/credentials/{credential_id}/rotate", json=body
        )
        return self._parse_model(response, contracts.RuntimeCredentialResult)

    @staticmethod
    def _coordinate_params(
        at: contracts.AcceptedCoordinate | Mapping[str, Any] | None,
    ) -> dict[str, str]:
        if at is None:
            return {}
        value = at.model_dump(mode="json") if isinstance(at, BaseModel) else dict(at)
        return {
            name: str(value[name])
            for name in ("git_oid", "semantic_root", "generation_root", "compiler_digest")
        }

    def init(
        self,
        instance_id: str,
        *,
        principals: Sequence[Mapping[str, Any]],
        operating_profile: Literal["local", "cloud"] = "local",
        require_independent_approval: bool = False,
        workspace_root: str | None = None,
        git_object_format: Literal["sha1", "sha256"] | None = None,
        mirror_url: str | None = None,
    ) -> contracts.InitResult:
        payload: dict[str, Any] = {
            "principals": [dict(item) for item in principals],
            "operating_profile": operating_profile,
            "require_independent_approval": require_independent_approval,
        }
        if workspace_root is not None:
            payload["workspace_root"] = workspace_root
        if git_object_format is not None:
            payload["git_object_format"] = git_object_format
        if mirror_url is not None:
            payload["mirror_url"] = mirror_url
        response = self._client.post(
            f"/api/v1/{instance_id}/init",
            json=payload,
        )
        return self._parse_model(response, contracts.InitResult)

    def store_body(self, instance_id: str, content: bytes) -> contracts.CasObjectResult:
        import base64

        response = self._client.post(
            f"/api/v1/{instance_id}/bodies",
            json={"content_base64": base64.b64encode(content).decode("ascii")},
        )
        return self._parse_model(response, contracts.CasObjectResult)

    def open_capture_upload(
        self,
        instance_id: str,
        *,
        byte_length: int,
        sha256: str,
        filename: str,
        target: Literal["procedure", "cas"] = "procedure",
    ) -> _t.CaptureUploadSession:
        """Open an upload session for one file of exactly these bytes."""

        from cruxible_client.contracts.uploads import CaptureUploadOpenRequest, CaptureUploadSession

        request = CaptureUploadOpenRequest(
            byte_length=byte_length, sha256=sha256, filename=filename, target=target
        )
        response = self._client.post(
            f"/api/v1/{instance_id}/uploads", json=request.model_dump(mode="json")
        )
        return self._parse_model(response, CaptureUploadSession)

    def capture_upload_status(self, instance_id: str, upload_id: str) -> _t.CaptureUploadSession:
        from cruxible_client.contracts.uploads import CaptureUploadSession

        response = self._client.get(f"/api/v1/{instance_id}/uploads/{upload_id}")
        return self._parse_model(response, CaptureUploadSession)

    def put_capture_upload_part(
        self, instance_id: str, upload_id: str, part: int, content: bytes
    ) -> _t.CaptureUploadSession:
        """Send one part as raw octets (at most ``UPLOAD_PART_SIZE`` bytes)."""

        from cruxible_client.contracts.uploads import CaptureUploadSession

        response = self._client.post(
            f"/api/v1/{instance_id}/uploads/{upload_id}/parts/{part}",
            content=content,
            headers={"content-type": "application/octet-stream"},
        )
        return self._parse_model(response, CaptureUploadSession)

    def complete_capture_upload(
        self, instance_id: str, upload_id: str, request: _t.CaptureUploadCompleteRequest
    ) -> _t.CaptureUploadCompleteResult:
        from cruxible_client.contracts.uploads import CaptureUploadCompleteResult

        response = self._client.post(
            f"/api/v1/{instance_id}/uploads/{upload_id}/complete",
            json=request.model_dump(mode="json", exclude_none=True),
        )
        return self._parse_model(response, CaptureUploadCompleteResult)

    def complete_capture_upload_cas(
        self, instance_id: str, upload_id: str
    ) -> contracts.CasObjectResult:
        """Complete a CAS-targeted chunked upload and store its verified bytes in CAS."""

        response = self._client.post(f"/api/v1/{instance_id}/uploads/{upload_id}/complete-cas")
        return self._parse_model(response, contracts.CasObjectResult)

    def upload_cas_bytes(
        self, instance_id: str, content: bytes, *, filename: str = "snapshot.bin"
    ) -> contracts.CasObjectResult:
        """Store raw bytes in CAS: inline for <= 512 KiB, chunked /uploads for larger bodies."""

        import hashlib

        from cruxible_client.contracts.uploads import UPLOAD_PART_SIZE, sanitize_upload_filename

        if len(content) <= UPLOAD_PART_SIZE:
            return self.store_body(instance_id, content)
        digest = "sha256:" + hashlib.sha256(content).hexdigest()
        session = self.open_capture_upload(
            instance_id,
            byte_length=len(content),
            sha256=digest,
            filename=sanitize_upload_filename(filename),
            target="cas",
        )
        for part in range(session.part_count):
            start = part * session.part_size
            end = min(len(content), start + session.part_size)
            self.put_capture_upload_part(instance_id, session.upload_id, part, content[start:end])
        return self.complete_capture_upload_cas(instance_id, session.upload_id)

    def _list_sources_raw_json(
        self,
        instance_id: str,
        *,
        source_class: Literal["workspace", "remote", "snapshot"] | None = None,
        include_retired: bool = False,
        cited_only: bool = False,
        include_unregistered_cited: bool = False,
        source_id: str | None = None,
        source_ids: tuple[str, ...] | list[str] | None = None,
        root: str | None = None,
        path: str | None = None,
        after: str | None = None,
        limit: int = 200,
        at: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit}
        if source_class is not None:
            params["source_class"] = source_class
        if include_retired:
            params["include_retired"] = "true"
        if cited_only:
            params["cited_only"] = "true"
        if include_unregistered_cited:
            params["include_unregistered_cited"] = "true"
        if source_id is not None:
            params["source_id"] = source_id
        if source_ids is not None:
            ids = list(source_ids)
            params["source_ids"] = ids if ids else [""]
        if root is not None:
            params["root"] = root
        if path is not None:
            params["path"] = path
        if after is not None:
            params["after"] = after
        if at is not None:
            params["at"] = at
        response = self._client.get(f"/api/v1/{instance_id}/sources", params=params)
        return self._parse_json(response)

    def list_sources(
        self,
        instance_id: str,
        *,
        source_class: Literal["workspace", "remote", "snapshot"] | None = None,
        include_retired: bool = False,
        cited_only: bool = False,
        include_unregistered_cited: bool = False,
        source_id: str | None = None,
        source_ids: tuple[str, ...] | list[str] | None = None,
        root: str | None = None,
        path: str | None = None,
        after: str | None = None,
        limit: int = 200,
        at: str | None = None,
    ) -> Any:
        """List governed SourceRegistrations (keyset-paged or O(1) id/locator seek)."""

        from cruxible_client.contracts.sources import SourceListResponse

        payload = self._list_sources_raw_json(
            instance_id,
            source_class=source_class,
            include_retired=include_retired,
            cited_only=cited_only,
            include_unregistered_cited=include_unregistered_cited,
            source_id=source_id,
            source_ids=source_ids,
            root=root,
            path=path,
            after=after,
            limit=limit,
            at=at,
        )
        return SourceListResponse.model_validate(payload)

    def admit_source_capture(
        self,
        instance_id: str,
        source_id: str,
        request: Any,
    ) -> Any:
        """Admit one verified external observation under a live governed SourceRegistration."""

        from cruxible_client.contracts.sources import (
            SourceCaptureAdmissionRequest,
            SourceCaptureAdmissionResult,
        )

        payload = (
            request.model_dump(mode="json", exclude_none=True)
            if isinstance(request, SourceCaptureAdmissionRequest)
            else dict(request)
        )
        response = self._client.post(
            f"/api/v1/{instance_id}/sources/{quote(source_id, safe='')}/admit-capture",
            json=payload,
        )
        return self._parse_model(response, SourceCaptureAdmissionResult)

    def upload_capture(
        self,
        instance_id: str,
        content: bytes,
        *,
        filename: str,
        procedure: str,
        input: Mapping[str, object] | None = None,
        input_path_field: str = "relative_path",
        at: contracts.AcceptedCoordinate | None = None,
    ) -> _t.CaptureUploadCompleteResult:
        """Upload a scan or log and read it as a Capture through ``procedure``.

        Opens a session, sends each part of at most ``UPLOAD_PART_SIZE`` bytes,
        and completes it; the daemon runs the acquire Procedure on the staged
        file and deletes it.
        """

        import hashlib

        from cruxible_client.contracts.uploads import CaptureUploadCompleteRequest

        session = self.open_capture_upload(
            instance_id,
            byte_length=len(content),
            sha256=f"sha256:{hashlib.sha256(content).hexdigest()}",
            filename=filename,
        )
        for part in session.missing_parts:
            start = part * session.part_size
            self.put_capture_upload_part(
                instance_id, session.upload_id, part, content[start : start + session.part_size]
            )
        return self.complete_capture_upload(
            instance_id,
            session.upload_id,
            CaptureUploadCompleteRequest(
                procedure=procedure,
                input=dict(input or {}),
                input_path_field=input_path_field,
                at=at,
            ),
        )

    def decommission_instance(
        self,
        instance_id: str,
        *,
        reason: str,
        dry_run: bool | None = None,
        at: str | None = None,
    ) -> contracts.InstanceDecommissionResult:
        """Decommission the instance. It cannot be undone: it previews unless
        ``dry_run`` is false, and then commits only with ``at``."""

        response = self._client.post(
            f"/api/v1/{instance_id}/instance/decommission",
            json={"reason": reason, **_change_control(dry_run, at)},
        )
        return self._parse_model(response, contracts.InstanceDecommissionResult)

    def rebuild_next(self, instance_id: str) -> contracts.NextRebuildResult:
        """Drop the next worker's facts and rows and derive them again from nothing.

        An operator's repair: it changes no accepted state and no evidence."""

        response = self._client.post(f"/api/v1/{instance_id}/instance/rebuild-next")
        return self._parse_model(response, contracts.NextRebuildResult)

    def set_ledger_mirror(
        self, instance_id: str, *, url: str, dry_run: bool | None = None, at: str | None = None
    ) -> contracts.LedgerMirror:
        """Bind a mirror and publish to it. A disclosure cannot be called back: it
        previews unless ``dry_run`` is false, and then commits only with ``at``."""

        response = self._client.post(
            f"/api/v1/{instance_id}/ledger/mirror",
            json={"url": url, **_change_control(dry_run, at)},
        )
        return self._parse_model(response, contracts.LedgerMirror)

    def clear_ledger_mirror(
        self, instance_id: str, *, dry_run: bool | None = None, at: str | None = None
    ) -> contracts.LedgerMirrorCleared:
        """Unbind the mirror so nothing more is published; what was sent stays sent."""

        response = self._client.post(
            f"/api/v1/{instance_id}/ledger/mirror/clear",
            json=_change_control(dry_run, at),
        )
        return self._parse_model(response, contracts.LedgerMirrorCleared)

    def publish_ledger(
        self,
        instance_id: str,
        *,
        timeout: float = 60.0,
        dry_run: bool | None = None,
        at: str | None = None,
    ) -> contracts.LedgerMirror:
        if isinstance(timeout, bool) or not 0 <= timeout <= 60:
            raise ValueError("timeout must be between 0 and 60 seconds")
        response = self._client.post(
            f"/api/v1/{instance_id}/ledger/publish",
            json={"timeout": timeout, **_change_control(dry_run, at)},
        )
        return self._parse_model(response, contracts.LedgerMirror)

    def list_provider_packages(self, instance_id: str) -> _t.ProviderCatalog:
        from cruxible_client.contracts.provider_installation import ProviderCatalog

        response = self._client.get(f"/api/v1/{instance_id}/providers")
        return self._parse_model(response, ProviderCatalog)

    def install_provider(
        self,
        instance_id: str,
        request: _t.ProviderInstallRequest,
    ) -> _t.ProviderInstallResult:
        from cruxible_client.contracts.provider_installation import ProviderInstallResult

        response = self._client.post(
            f"/api/v1/{instance_id}/providers/install",
            json=request.model_dump(mode="json"),
            timeout=600,
        )
        return self._parse_model(response, ProviderInstallResult)

    def retire_provider(
        self, instance_id: str, request: _t.ProviderRetireRequest
    ) -> _t.ProviderRetireResult:
        from cruxible_client.contracts.provider_installation import ProviderRetireResult

        response = self._client.post(
            f"/api/v1/{instance_id}/providers/retire", json=request.model_dump(mode="json")
        )
        return self._parse_model(response, ProviderRetireResult)

    def move_provider(
        self, instance_id: str, request: _t.ProviderMoveRequest
    ) -> _t.ProviderMoveResult:
        from cruxible_client.contracts.provider_installation import ProviderMoveResult

        response = self._client.post(
            f"/api/v1/{instance_id}/providers/move", json=request.model_dump(mode="json")
        )
        return self._parse_model(response, ProviderMoveResult)

    def build_kit(self, instance_id: str, request: _t.KitBuildRequest) -> _t.KitBuildResult:
        from cruxible_client.contracts.kits import KitBuildResult

        response = self._client.post(
            f"/api/v1/{instance_id}/kits/build", json=request.model_dump(mode="json")
        )
        return self._parse_model(response, KitBuildResult)

    def kit_status(self, instance_id: str, *, kit_id: str | None = None) -> _t.KitStatus:
        """Installed kits; with ``kit_id``, only that kit (its receipt read directly)."""

        from cruxible_client.contracts.kits import KitStatus

        params = None if kit_id is None else {"kit_id": kit_id}
        response = self._client.get(f"/api/v1/{instance_id}/kits", params=params)
        return self._parse_model(response, KitStatus)

    def add_kit(self, instance_id: str, request: _t.KitAddRequest) -> _t.KitChangeResult:
        from cruxible_client.contracts.kits import KitChangeResult

        response = self._client.post(
            f"/api/v1/{instance_id}/kits", json=request.model_dump(mode="json")
        )
        return self._parse_model(response, KitChangeResult)

    def remove_kit(self, instance_id: str, request: _t.KitRemoveRequest) -> _t.KitChangeResult:
        from cruxible_client.contracts.kits import KitChangeResult

        response = self._client.post(
            f"/api/v1/{instance_id}/kits/remove", json=request.model_dump(mode="json")
        )
        return self._parse_model(response, KitChangeResult)

    def propose_document(
        self,
        instance_id: str,
        *,
        shell: Mapping[str, Any],
        proposal_name: str,
        source_compilation_digest: str | None = None,
        base: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
        dry_run: bool | None = None,
        at: str | None = None,
        accept: _t.AuthoringAccept = "if_allowed",
    ) -> contracts.ProposalInspection:
        """Propose one Document; it lands when policy and the caller allow it.

        ``accept="never"`` keeps the proposal; ``outcome`` says which happened.
        """
        payload: dict[str, Any] = {
            "shell": dict(shell),
            "proposal_name": proposal_name,
            "source_compilation_digest": source_compilation_digest,
            "accept": accept,
            **_change_control(dry_run, at),
        }
        if base is not None:
            payload["base"] = (
                base.model_dump(mode="json") if isinstance(base, BaseModel) else dict(base)
            )
        response = self._client.post(f"/api/v1/{instance_id}/documents/proposals", json=payload)
        return self._parse_model(response, contracts.ProposalInspection)

    def propose_compiler_upgrade(
        self,
        instance_id: str,
        *,
        target: _t.CompilerCoordinate | None = None,
        base: _t.AcceptedCoordinate | contracts.AcceptedCoordinate | None = None,
        proposal_name: str | None = None,
        dry_run: bool | None = None,
        at: str | None = None,
    ) -> contracts.ProposalInspection:
        """Propose a compiler upgrade; omitted fields take the daemon's defaults.

        No ``target``: the compiler the daemon runs. No ``base``: the current
        accepted coordinate. No ``proposal_name``: ``upgrade-to-<revision>``.
        """
        payload: dict[str, Any] = {**_change_control(dry_run, at)}
        if target is not None:
            payload["target"] = target.model_dump(mode="json")
        if base is not None:
            payload["base"] = base.model_dump(mode="json")
        if proposal_name is not None:
            payload["proposal_name"] = proposal_name
        response = self._client.post(f"/api/v1/{instance_id}/compiler/proposals", json=payload)
        return self._parse_model(response, contracts.ProposalInspection)

    def propose_principal_change(
        self,
        instance_id: str,
        *,
        principal: Mapping[str, Any],
        proposal_name: str,
        base: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
        dry_run: bool | None = None,
        at: str | None = None,
    ) -> contracts.ProposalInspection:
        payload: dict[str, Any] = {
            "principal": dict(principal),
            "proposal_name": proposal_name,
            **_change_control(dry_run, at),
        }
        if base is not None:
            payload["base"] = (
                base.model_dump(mode="json") if isinstance(base, BaseModel) else dict(base)
            )
        response = self._client.post(f"/api/v1/{instance_id}/principals/proposals", json=payload)
        return self._parse_model(response, contracts.ProposalInspection)

    def propose_daemon_key_rotation(
        self,
        instance_id: str,
        *,
        proposal_name: str,
        base: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
        dry_run: bool | None = None,
        at: str | None = None,
    ) -> contracts.ProposalInspection:
        """Ask the daemon to stage a fresh Ed25519 key in managed custody and propose succession."""

        payload: dict[str, Any] = {
            "proposal_name": proposal_name,
            **_change_control(dry_run, at),
        }
        if base is not None:
            payload["base"] = (
                base.model_dump(mode="json") if isinstance(base, BaseModel) else dict(base)
            )
        response = self._client.post(
            f"/api/v1/{instance_id}/principals/daemon/rotate", json=payload
        )
        return self._parse_model(response, contracts.ProposalInspection)

    def whoami(self, instance_id: str) -> contracts.WhoAmI:
        response = self._client.get(f"/api/v1/{instance_id}/whoami")
        return self._parse_model(response, contracts.WhoAmI)

    def head(
        self,
        instance_id: str,
        *,
        at: contracts.AcceptedCoordinate | Mapping[str, Any] | str | None = None,
    ) -> contracts.Head:
        """The accepted head (or ``at``) as a coordinate and its generation; nothing else."""

        params: dict[str, Any] = (
            {"at": at} if isinstance(at, str) else dict(self._coordinate_params(at))
        )
        response = self._client.get(f"/api/v1/{instance_id}/head", params=params)
        return self._parse_model(response, contracts.Head)

    def _orient_raw_json(
        self,
        instance_id: str,
        *,
        kind: str | None = None,
        section: contracts.OrientSection | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        at: contracts.AcceptedCoordinate | Mapping[str, Any] | str | None = None,
        evaluation_time: str | None = None,
        surface: contracts.OrientSurface = "sdk",
        caller_tools: Sequence[str] | None = None,
        vocabulary_at: str | None = None,
        full_ids: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = (
            {"at": at} if isinstance(at, str) else dict(self._coordinate_params(at))
        )
        params["surface"] = surface
        if caller_tools is not None:
            params["caller_tools"] = list(caller_tools) or [""]
        for name, value in (
            ("kind", kind),
            ("section", section),
            ("limit", limit),
            ("cursor", cursor),
            ("evaluation_time", evaluation_time),
            ("vocabulary_at", vocabulary_at),
        ):
            if value is not None:
                params[name] = value
        if full_ids:
            params["full_ids"] = "true"
        response = self._client.get(f"/api/v1/{instance_id}/orient", params=params)
        return self._parse_json(response)

    def orient(
        self,
        instance_id: str,
        *,
        kind: str | None = None,
        section: contracts.OrientSection | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        at: contracts.AcceptedCoordinate | Mapping[str, Any] | str | None = None,
        evaluation_time: str | None = None,
        surface: contracts.OrientSurface = "sdk",
        caller_tools: Sequence[str] | None = None,
        vocabulary_at: str | None = None,
        full_ids: bool = False,
    ) -> contracts.OrientResult:
        """The orient map: kinds, artifacts, you, attention and next calls for ``surface``.

        ``at`` is an accepted coordinate or one accepted generation's Git OID, or a
        unique prefix of it of at least 12 hex characters.
        ``kind`` reads one kind in full; ``section`` pages one artifact family.
        ``vocabulary_at`` is the Git OID a vocabulary file was exported at.
        """
        payload = self._orient_raw_json(
            instance_id,
            kind=kind,
            section=section,
            limit=limit,
            cursor=cursor,
            at=at,
            evaluation_time=evaluation_time,
            surface=surface,
            caller_tools=caller_tools,
            vocabulary_at=vocabulary_at,
            full_ids=full_ids,
        )
        return contracts.OrientResult.model_validate(payload)

    def list_proposals(
        self,
        instance_id: str,
        *,
        status: Literal["open", "awaiting_readmit", "settled", "incomplete"] | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> contracts.ProposalList:
        """One page of proposals; follow ``next_cursor`` while ``truncated``."""
        params: dict[str, Any] = {} if status is None else {"status": status}
        if limit is not None:
            params["limit"] = limit
        if cursor is not None:
            params["cursor"] = cursor
        response = self._client.get(
            f"/api/v1/{instance_id}/proposals",
            params=params,
        )
        return self._parse_model(response, contracts.ProposalList)

    def resolve_proposal_selector(
        self,
        instance_id: str,
        selector: str,
    ) -> contracts.ProposalSelectorResult:
        response = self._client.get(
            f"/api/v1/{instance_id}/proposal-selector",
            params={"selector": selector},
        )
        return self._parse_model(response, contracts.ProposalSelectorResult)

    def readmit_proposal(
        self,
        instance_id: str,
        proposal_id: str,
        *,
        dry_run: bool | None = None,
        at: str | None = None,
    ) -> contracts.ProposalReadmitResult:
        response = self._client.post(
            f"/api/v1/{instance_id}/proposals/{proposal_id}/readmit",
            json={"tag": "playbill-proposal-readmit-request-v1", **_change_control(dry_run, at)},
        )
        return self._parse_model(response, contracts.ProposalReadmitResult)

    def withdraw_proposal(
        self,
        instance_id: str,
        proposal_id: str,
        *,
        reason: str,
        reason_code: str | None = None,
        dry_run: bool | None = None,
        at: str | None = None,
    ) -> contracts.ProposalWithdrawResult:
        response = self._client.post(
            f"/api/v1/{instance_id}/proposals/{proposal_id}/withdraw",
            json={
                "tag": "playbill-proposal-withdraw-request-v1",
                "reason": reason,
                **({"reason_code": reason_code} if reason_code is not None else {}),
                **_change_control(dry_run, at),
            },
        )
        return self._parse_model(response, contracts.ProposalWithdrawResult)

    def reject_proposal(
        self,
        instance_id: str,
        proposal_id: str,
        *,
        reason: str,
        reason_code: str | None = None,
        dry_run: bool | None = None,
        at: str | None = None,
    ) -> contracts.ProposalRejectResult:
        response = self._client.post(
            f"/api/v1/{instance_id}/proposals/{proposal_id}/reject",
            json={
                "tag": "playbill-proposal-reject-request-v1",
                "reason": reason,
                **({"reason_code": reason_code} if reason_code is not None else {}),
                **_change_control(dry_run, at),
            },
        )
        return self._parse_model(response, contracts.ProposalRejectResult)

    def review_proposal(
        self,
        instance_id: str,
        proposal_id: str,
        *,
        include_body: bool | None = None,
        workspace_observation: Mapping[str, Any] | None = None,
        item_reasons_after: str | None = None,
        item_reasons_limit: int | None = None,
        detail: bool = False,
        summary_after: str | None = None,
        summary_group: str | None = None,
        rows_after: str | None = None,
        rows_limit: int = 5,
        groups_limit: int = 5,
        findings_after: str | None = None,
        changes_from: int = 0,
        changes_limit: int | None = None,
        definitions_from: int = 0,
        groups: bool = True,
        include_changes: bool = True,
        include_blast_radius: bool = True,
    ) -> contracts.ProposalReviewResponse:
        payload: dict[str, Any] = {
            "detail": detail,
            "changes_from": changes_from,
            "definitions_from": definitions_from,
            "groups": groups,
            "summary_after": summary_after,
            "summary_group": summary_group,
            "rows_after": rows_after,
            "rows_limit": rows_limit,
            "groups_limit": groups_limit,
            "findings_after": findings_after,
            "include_body": include_body,
            "workspace_observation": (
                None if workspace_observation is None else dict(workspace_observation)
            ),
            "item_reasons_after": item_reasons_after,
            "item_reasons_limit": item_reasons_limit,
        }
        if changes_limit is not None:
            from cruxible_client.contracts.proposal_summary import REVIEW_CHANGES_PAGE

            if changes_limit != REVIEW_CHANGES_PAGE:
                payload["changes_limit"] = changes_limit
        if not include_changes:
            payload["include_changes"] = False
        if not include_blast_radius:
            payload["include_blast_radius"] = False
        response = self._client.post(
            f"/api/v1/{instance_id}/proposals/{proposal_id}/review",
            json=payload,
        )
        self._check_error(response)
        return _proposal_review_response_adapter().validate_json(response.content)

    def prepare_approval(
        self,
        instance_id: str,
        proposal_id: str,
        *,
        signer_id: str,
        include_body: bool = False,
        reviewed_candidate_digest: str | None = None,
        workspace_observation: Mapping[str, Any] | None = None,
    ) -> contracts.ApprovalChallenge:
        """The statement to sign. ``reviewed_candidate_digest`` binds it to the
        candidate the signer reviewed: any other candidate is refused."""
        payload: dict[str, Any] = {
            "signer_id": signer_id,
            "include_body": include_body,
            **_reviewed(reviewed_candidate_digest),
        }
        if workspace_observation is not None:
            payload["workspace_observation"] = dict(workspace_observation)
        response = self._client.post(
            f"/api/v1/{instance_id}/proposals/{proposal_id}/approval-challenge",
            json=payload,
        )
        _refuse_unbindable(response, proposal_id, reviewed_candidate_digest)
        return self._parse_model(response, contracts.ApprovalChallenge)

    def submit_approval(
        self,
        instance_id: str,
        proposal_id: str,
        *,
        attestation: Mapping[str, Any],
        hold: bool = False,
        reviewed_candidate_digest: str | None = None,
        workspace_observation: Mapping[str, Any] | None = None,
    ) -> contracts.ProposalApprovalResult:
        """Submit one approval; the daemon activates a candidate it completes.

        ``hold=True`` signs only and leaves activation to someone else.
        ``reviewed_candidate_digest`` binds the approval to the candidate the
        signer reviewed: a proposal proposed again at the head since is refused
        (``cruxible.approval.reviewed_candidate_changed``), naming its successor
        and whether its members are identical. Without it the successor comes
        back as a ``ProposalRecompiled``, which records no approval.
        """
        payload: dict[str, Any] = {
            "attestation": dict(attestation),
            "hold": hold,
            **_reviewed(reviewed_candidate_digest),
        }
        if workspace_observation is not None:
            payload["workspace_observation"] = dict(workspace_observation)
        response = self._client.post(
            f"/api/v1/{instance_id}/proposals/{proposal_id}/approvals",
            json=payload,
        )
        _refuse_unbindable(response, proposal_id, reviewed_candidate_digest)
        if response.is_success and response.json().get("tag") == "cruxible-proposal-recompiled-v1":
            return self._parse_model(response, contracts.ProposalRecompiled)
        if response.is_success and response.json().get("tag") == "playbill-activation-receipt-v1":
            return self._parse_model(response, contracts.ActivationReceipt)
        return self._parse_model(response, contracts.ApprovalReceipt)

    def approve_proposal(
        self,
        instance_id: str,
        proposal_id: str,
        *,
        signer_id: str,
        signer: Callable[[dict[str, Any]], Mapping[str, Any]],
        include_body: bool = False,
        hold: bool = False,
        workspace_observation: Mapping[str, Any] | None = None,
        workspace: str | Path | None = None,
        observe_workspace: Callable[[tuple[str, ...]], Mapping[str, Any]] | None = None,
    ) -> contracts.ProposalApprovalResult:
        """Prepare, sign, and submit an approval for ``proposal_id``.

        When a late signer lands a proposal at the head during challenge
        preparation, the signature is submitted to the landed
        ``challenge.proposal_id`` rather than the superseded input id. For
        workspace-backed repin proposals that require fresh per-phase coverage
        observations, supply ``workspace`` or ``observe_workspace`` so
        ``prepare_approval`` and ``submit_approval`` each receive an independent
        single-use receipt; a static ``workspace_observation`` is never replayed
        across both phases.
        """

        def _fresh_observation(required_sources: tuple[str, ...]) -> Mapping[str, Any] | None:
            if observe_workspace is not None:
                return observe_workspace(required_sources)
            if workspace is not None:
                from cruxible_client.authoring.workspace import (
                    observe_next_workspace_with_coverage,
                )

                observed, _scanned = observe_next_workspace_with_coverage(
                    self,
                    instance_id,
                    Path(workspace),
                    only_source_ids=frozenset(required_sources),
                )
                return observed
            return None

        has_observer = observe_workspace is not None or workspace is not None
        remaining_static_obs = None if has_observer else workspace_observation
        try:
            challenge = self.prepare_approval(
                instance_id,
                proposal_id,
                signer_id=signer_id,
                include_body=include_body,
            )
        except ProposalStale as exc:
            if (
                exc.reason != "cruxible.repin.workspace_observation_required"
                or not exc.required_workspace_sources
            ):
                raise
            prep_obs = _fresh_observation(exc.required_workspace_sources)
            if prep_obs is None:
                if remaining_static_obs is None:
                    raise
                prep_obs = remaining_static_obs
                remaining_static_obs = None
            challenge = self.prepare_approval(
                instance_id,
                proposal_id,
                signer_id=signer_id,
                include_body=include_body,
                workspace_observation=prep_obs,
            )
        target_proposal_id = challenge.proposal_id
        if target_proposal_id != proposal_id:
            # Any pre-landing static observation predates the landed successor.
            remaining_static_obs = None
        attestation = signer(dict(challenge.statement))
        submit_initial_obs: Mapping[str, Any] | None = remaining_static_obs
        if has_observer and challenge.required_workspace_sources:
            submit_initial_obs = _fresh_observation(challenge.required_workspace_sources)
        try:
            return self.submit_approval(
                instance_id,
                target_proposal_id,
                attestation=attestation,
                hold=hold,
                workspace_observation=submit_initial_obs,
            )
        except ProposalStale as exc:
            if (
                exc.reason != "cruxible.repin.workspace_observation_required"
                or not exc.required_workspace_sources
            ):
                raise
            submit_obs = _fresh_observation(exc.required_workspace_sources)
            if submit_obs is None:
                raise
            return self.submit_approval(
                instance_id,
                target_proposal_id,
                attestation=attestation,
                hold=hold,
                workspace_observation=submit_obs,
            )

    def activate_proposal(
        self,
        instance_id: str,
        proposal_id: str,
        *,
        workspace_observation: Mapping[str, Any] | None = None,
    ) -> contracts.ProposalActivationResult:
        kwargs: dict[str, Any] = {}
        if workspace_observation is not None:
            kwargs["json"] = {"workspace_observation": dict(workspace_observation)}
        response = self._client.post(
            f"/api/v1/{instance_id}/proposals/{proposal_id}/activate",
            **kwargs,
        )
        if response.is_success and response.json().get("tag") == "cruxible-proposal-recompiled-v1":
            return self._parse_model(response, contracts.ProposalRecompiled)
        return self._parse_model(response, contracts.ActivationReceipt)

    def read_capture(self, instance_id: str, request: _t.CaptureReadRequest) -> _t.CaptureRead:
        from cruxible_client.contracts.capture_reads import CaptureRead

        response = self._client.post(
            f"/api/v1/{instance_id}/captures/read",
            json=request.model_dump(mode="json"),
        )
        return self._parse_model(response, CaptureRead)

    def erase_capture(
        self, instance_id: str, request: _t.CaptureEraseRequest
    ) -> _t.CaptureEraseResult:
        """Erase one Capture's retained body. It cannot be undone: it previews unless
        ``request.dry_run`` is false, and then commits only with ``request.at``."""

        from cruxible_client.contracts.capture_erasure import CaptureEraseResult

        response = self._client.post(
            f"/api/v1/{instance_id}/captures/erase",
            json=request.model_dump(mode="json", exclude_none=True),
        )
        return self._parse_model(response, CaptureEraseResult)

    def file_context(
        self, instance_id: str, *, documents: Sequence[str] | None = None
    ) -> contracts.FileContext:
        """Accepted Documents for compiling files: all, or only the ``documents`` named."""

        response = self._client.get(
            f"/api/v1/{instance_id}/files/context",
            params=None if documents is None else {"document": list(documents)},
        )
        return self._parse_model(response, contracts.FileContext)

    def check_file_bundle(
        self, instance_id: str, *, bundle: Mapping[str, Any]
    ) -> contracts.FileCheckResult:
        response = self._client.post(
            f"/api/v1/{instance_id}/files/check",
            json={"bundle": dict(bundle)},
        )
        return self._parse_model(response, contracts.FileCheckResult)

    def propose_file_bundle(
        self,
        instance_id: str,
        *,
        bundle: Mapping[str, Any],
        file: str,
        proposal_name: str,
        dry_run: bool | None = None,
        at: str | None = None,
        accept: _t.AuthoringAccept = "if_allowed",
    ) -> contracts.ProposalInspection:
        """Propose one catalogued file's change; it lands when policy and caller allow.

        ``accept="never"`` keeps the proposal; ``outcome`` says which happened.
        """
        response = self._client.post(
            f"/api/v1/{instance_id}/files/proposals",
            json={
                "bundle": dict(bundle),
                "file": file,
                "proposal_name": proposal_name,
                "accept": accept,
                **_change_control(dry_run, at),
            },
        )
        return self._parse_model(response, contracts.ProposalInspection)

    @staticmethod
    def _coordinate_body(
        at: contracts.AcceptedCoordinate | Mapping[str, Any] | None,
    ) -> dict[str, Any] | None:
        if at is None:
            return None
        return at.model_dump(mode="json") if isinstance(at, BaseModel) else dict(at)

    def _proposal_payload(
        self,
        *,
        proposal_name: str,
        base: contracts.AcceptedCoordinate | Mapping[str, Any] | None,
        **fields: Any,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"proposal_name": proposal_name, **fields}
        base_payload = self._coordinate_body(base)
        if base_payload is not None:
            payload["base"] = base_payload
        return payload

    def propose_builtin_claim_type(
        self,
        instance_id: str,
        *,
        builtin: _t.BuiltinClaimTypeName,
        proposal_name: str,
        base: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
        dry_run: bool | None = None,
        at: str | None = None,
        accept: _t.AuthoringAccept = "if_allowed",
    ) -> contracts.ClaimTypeInputProposalResult:
        """Adopt a built-in this instance does not hold yet; lands when allowed."""
        response = self._client.post(
            f"/api/v1/{instance_id}/claim-types/proposals",
            json={
                "tag": "cruxible-builtin-claim-type-propose-request-v1",
                "builtin": builtin,
                "accept": accept,
                **self._proposal_payload(proposal_name=proposal_name, base=base),
                **_change_control(dry_run, at),
            },
        )
        return self._parse_model(response, contracts.ClaimTypeInputProposalResult)

    def propose_capture_contract_input(
        self,
        instance_id: str,
        *,
        input: Mapping[str, Any],
        proposal_name: str,
        base: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
        dry_run: bool | None = None,
        at: str | None = None,
        accept: _t.AuthoringAccept = "if_allowed",
    ) -> contracts.ProposalInspection:
        """Propose a CaptureContract input or merge patch; lands when allowed."""
        response = self._client.post(
            f"/api/v1/{instance_id}/capture-contracts/proposals",
            json={
                "input": dict(input),
                "accept": accept,
                **self._proposal_payload(proposal_name=proposal_name, base=base),
                **_change_control(dry_run, at),
            },
        )
        return self._parse_model(response, contracts.ProposalInspection)

    def propose_claim_type_input(
        self,
        instance_id: str,
        *,
        input: Mapping[str, Any],
        proposal_name: str,
        base: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
        dry_run: bool | None = None,
        at: str | None = None,
        accept: _t.AuthoringAccept = "if_allowed",
    ) -> contracts.ClaimTypeInputProposalResult:
        """Propose one ClaimType (state what differs from the defaults); lands when allowed.

        ``accept="never"`` keeps the proposal; ``proposal.outcome`` says which.
        """
        response = self._client.post(
            f"/api/v1/{instance_id}/claim-types/proposals",
            json={
                "tag": "playbill-claim-type-input-propose-request-v1",
                "input": dict(input),
                "accept": accept,
                **self._proposal_payload(proposal_name=proposal_name, base=base),
                **_change_control(dry_run, at),
            },
        )
        return self._parse_model(response, contracts.ClaimTypeInputProposalResult)

    def migrate_claim_type(
        self,
        instance_id: str,
        *,
        request: Mapping[str, Any],
    ) -> contracts.ClaimTypeMigrationResponse:
        response = self._client.post(
            f"/api/v1/{instance_id}/claim-types/migrations",
            json=dict(request),
        )
        self._check_error(response)
        return _claim_type_migration_response_adapter().validate_python(response.json())

    def prepare_claim_attestation_evidence(
        self,
        instance_id: str,
        *,
        request: _t.ClaimAttestationEvidenceRequest,
    ) -> _t.ClaimAttestationEvidenceResult:
        """The Captures an attestation will cite, made from write's evidence options."""

        from cruxible_client.contracts.attestation_evidence import ClaimAttestationEvidenceResult

        response = self._client.post(
            f"/api/v1/{instance_id}/claim-attestations/evidence",
            json=request.model_dump(mode="json"),
        )
        self._check_error(response)
        return ClaimAttestationEvidenceResult.model_validate(response.json())

    def append_claim_attestation(
        self,
        instance_id: str,
        *,
        request: _t.ClaimAttestationAppendRequest,
    ) -> _t.ClaimAttestationAppendResult:
        from cruxible_client.contracts.claim_attestations import ClaimAttestationAppendResult

        response = self._client.post(
            f"/api/v1/{instance_id}/claim-attestations",
            json=request.model_dump(mode="json"),
        )
        self._check_error(response)
        return ClaimAttestationAppendResult.model_validate(response.json())

    def list_predictions(
        self, instance_id: str, *, request: contracts.ResolutionContractsRequest
    ) -> contracts.ResolutionContractsResult:
        """The accepted predictions (resolution contracts) that test one Claim version."""
        response = self._client.post(
            f"/api/v1/{instance_id}/predictions/query",
            json=request.model_dump(mode="json"),
        )
        return self._parse_model(response, contracts.ResolutionContractsResult)

    def predict(
        self,
        instance_id: str,
        *,
        request: contracts.PredictRequest,
    ) -> contracts.PredictResult:
        response = self._client.post(
            f"/api/v1/{instance_id}/predictions",
            json=request.model_dump(mode="json"),
        )
        return self._parse_model(response, contracts.PredictResult)

    def settle_prediction(
        self,
        instance_id: str,
        prediction_id: str,
        *,
        request: contracts.SettleRequest,
    ) -> contracts.SettleResult:
        response = self._client.post(
            f"/api/v1/{instance_id}/predictions/{prediction_id}/settlements",
            json=request.model_dump(mode="json"),
        )
        return self._parse_model(response, contracts.SettleResult)

    def run_internal_action(
        self,
        instance_id: str,
        *,
        request: contracts.ActionRunRequest,
    ) -> contracts.ActionRunResult:
        """Fire one registered internal action on demand; see ``ActionRunRequest``."""
        response = self._client.post(
            f"/api/v1/{instance_id}/actions/run",
            json=request.model_dump(mode="json"),
        )
        return self._parse_model(response, contracts.ActionRunResult)

    def get_authoring_intent(
        self,
        instance_id: str,
        intent_id: str,
    ) -> contracts.AuthoringIntentViewRecord:
        response = self._client.get(f"/api/v1/{instance_id}/authoring/intents/{intent_id}")
        return self._parse_model(response, contracts.AuthoringIntentViewRecord)

    def list_pending_authoring_intents(
        self,
        instance_id: str,
    ) -> contracts.AuthoringIntentListRecord:
        response = self._client.get(f"/api/v1/{instance_id}/authoring/intents")
        return self._parse_model(response, contracts.AuthoringIntentListRecord)

    def compile_authoring(
        self,
        instance_id: str,
        *,
        payload: Mapping[str, Any],
        intent_id: str | None = None,
        reference_expectations: Sequence[Mapping[str, Any]] | None = None,
        program_stamp: Mapping[str, Any] | None = None,
    ) -> contracts.AuthoringPreflightResult:
        from cruxible_client.contracts.authoring.models import AuthoringIntentCompileRequest

        if (reference_expectations is None) != (program_stamp is None):
            raise ValueError("reference_expectations and program_stamp travel together")
        request = AuthoringIntentCompileRequest.model_validate(
            {
                "payload": dict(payload),
                "intent_id": intent_id,
                **(
                    {}
                    if reference_expectations is None
                    else {"reference_expectations": [dict(item) for item in reference_expectations]}
                ),
                **({} if program_stamp is None else {"program_stamp": dict(program_stamp)}),
            }
        )
        response = self._client.post(
            f"/api/v1/{instance_id}/authoring/compile",
            json=request.model_dump(mode="json"),
        )
        return self._parse_model(response, contracts.AuthoringPreflightResult)

    def submit_authoring(
        self,
        instance_id: str,
        *,
        payload: Mapping[str, Any],
        reference_expectations: Sequence[Mapping[str, Any]],
        program_stamp: Mapping[str, Any],
        intent_id: str | None = None,
        accept: _t.AuthoringAccept = "if_allowed",
    ) -> contracts.AuthoringSubmitResultRecord:
        """Compile, preflight and land when allowed; accept="never" keeps the proposal."""
        from cruxible_client.contracts.authoring.models import AuthoringCompileSubmitRequest

        request = AuthoringCompileSubmitRequest.model_validate(
            {
                "payload": dict(payload),
                "reference_expectations": [dict(item) for item in reference_expectations],
                "program_stamp": dict(program_stamp),
                "intent_id": intent_id,
                "accept": accept,
            }
        )
        response = self._client.post(
            f"/api/v1/{instance_id}/authoring/submit",
            json=request.model_dump(mode="json"),
        )
        return self._parse_model(response, contracts.AuthoringSubmitResultRecord)

    def compile_authoring_input(
        self,
        instance_id: str,
        *,
        input: Mapping[str, Any],
        intent_id: str | None = None,
    ) -> contracts.AuthoringPreflightResult:
        response = self._client.post(
            f"/api/v1/{instance_id}/authoring/compile",
            json={
                "tag": "playbill-authoring-input-compile-request-v1",
                "input": dict(input),
                "intent_id": intent_id,
            },
        )
        return self._parse_model(response, contracts.AuthoringPreflightResult)

    def submit_authoring_input(
        self,
        instance_id: str,
        *,
        input: Mapping[str, Any],
        intent_id: str | None = None,
        accept: _t.AuthoringAccept = "if_allowed",
    ) -> contracts.AuthoringSubmitResultRecord:
        """Submit tagless input and land when allowed; accept="never" keeps the proposal."""

        response = self._client.post(
            f"/api/v1/{instance_id}/authoring/submit",
            json={
                "tag": "playbill-authoring-input-submit-request-v1",
                "input": dict(input),
                "intent_id": intent_id,
                "accept": accept,
            },
        )
        return self._parse_model(response, contracts.AuthoringSubmitResultRecord)

    def preview_authoring_input(
        self,
        instance_id: str,
        *,
        input: Mapping[str, Any],
    ) -> contracts.AuthoringPreflightResult:
        """The preflight submitting this input would run, with no intent saved."""

        response = self._client.post(
            f"/api/v1/{instance_id}/authoring/submit",
            json={
                "tag": "playbill-authoring-input-submit-request-v1",
                "input": dict(input),
                "dry_run": True,
            },
        )
        return self._parse_model(response, contracts.AuthoringPreflightResult)

    def preflight_authoring_intent(
        self,
        instance_id: str,
        intent_id: str,
    ) -> contracts.AuthoringPreflightResult:
        response = self._client.post(
            f"/api/v1/{instance_id}/authoring/intents/{intent_id}/preflight",
            json={"tag": "playbill-authoring-intent-preflight-request-v1"},
        )
        return self._parse_model(response, contracts.AuthoringPreflightResult)

    def submit_authoring_intent(
        self,
        instance_id: str,
        intent_id: str,
        *,
        accept: _t.AuthoringAccept = "if_allowed",
    ) -> contracts.AuthoringSubmitResultRecord:
        response = self._client.post(
            f"/api/v1/{instance_id}/authoring/intents/{intent_id}/submit",
            json={"tag": "playbill-authoring-intent-submit-request-v1", "accept": accept},
        )
        return self._parse_model(response, contracts.AuthoringSubmitResultRecord)

    def authoring_intent_status(
        self,
        instance_id: str,
        intent_id: str,
    ) -> contracts.CandidateStatusRecord:
        response = self._client.get(f"/api/v1/{instance_id}/authoring/intents/{intent_id}/status")
        return self._parse_model(response, contracts.CandidateStatusRecord)

    def read_claim_batch(
        self,
        instance_id: str,
        *,
        request: _t.ClaimReadBatchRequest,
    ) -> _t.ClaimReadBatchResult:
        from cruxible_client.contracts.claim_reads import ClaimReadBatchResult

        response = self._client.post(
            f"/api/v1/{instance_id}/claims/read-batch",
            json=request.model_dump(mode="json"),
        )
        return self._parse_model(response, ClaimReadBatchResult)

    def backlinks(self, instance_id: str, *, request: _t.BacklinksRequest) -> _t.BacklinksResult:
        """Every pointer into one Subject, ClaimType, Procedure or workspace section."""
        from cruxible_client.contracts.backlinks import BacklinksResult

        response = self._client.post(
            f"/api/v1/{instance_id}/backlinks",
            json=request.model_dump(mode="json", exclude_none=True),
        )
        return self._parse_model(response, BacklinksResult)

    def _get_raw_json(
        self,
        instance_id: str,
        *,
        request: _t.GetRequest,
    ) -> dict[str, Any]:
        response = self._client.post(
            f"/api/v1/{instance_id}/get",
            params={"extended": "true"},
            json=request.model_dump(mode="json", exclude_none=True),
        )
        return self._parse_json(response)

    def get(
        self,
        instance_id: str,
        *,
        request: _t.GetRequest,
    ) -> _t.GetResult:
        """One governed thing by any reference form, values first; see ``detail``."""
        from cruxible_client.contracts.get_reads import GetResult

        return GetResult.model_validate(self._get_raw_json(instance_id, request=request))

    def get_batch(
        self,
        instance_id: str,
        *,
        request: _t.GetBatchRequest,
    ) -> _t.GetBatchResult:
        """SDK-internal: several references at one coordinate and one detail."""
        from cruxible_client.contracts.get_reads import GetBatchResult

        response = self._client.post(
            f"/api/v1/{instance_id}/get-batch",
            params={"extended": "true"},
            json=request.model_dump(mode="json", exclude_none=True),
        )
        return self._parse_model(response, GetBatchResult)

    def set(self, instance_id: str, *, request: _t.SetRequest) -> _t.WriteOutcome:
        """Put one value in one field of one Subject; a refused write is an outcome."""
        from cruxible_client.contracts.write import WriteOutcome

        response = self._client.post(
            f"/api/v1/{instance_id}/set",
            json=request.model_dump(mode="json", exclude_none=True),
        )
        return self._parse_model(response, WriteOutcome)

    def retire(self, instance_id: str, *, request: _t.RetireRequest) -> _t.WriteOutcome:
        """End one live Claim, named by ID or by its Subject and field."""
        from cruxible_client.contracts.write import WriteOutcome

        response = self._client.post(
            f"/api/v1/{instance_id}/retire",
            json=request.model_dump(mode="json", exclude_none=True),
        )
        return self._parse_model(response, WriteOutcome)

    def write(self, instance_id: str, *, request: _t.WriteRequest) -> _t.WriteOutcome:
        """Apply create, set, add and retire changes as one change set."""
        from cruxible_client.contracts.write import WriteOutcome

        response = self._client.post(
            f"/api/v1/{instance_id}/write",
            json=request.model_dump(mode="json", exclude_none=True),
        )
        return self._parse_model(response, WriteOutcome)

    def repin(self, instance_id: str, *, request: _t.RepinRequest) -> _t.RepinOutcome:
        """Re-pin stale based-on Claims onto current upstream versions."""
        from cruxible_client.contracts.repin import RepinOutcome

        response = self._client.post(
            f"/api/v1/{instance_id}/repin",
            json=request.model_dump(mode="json", exclude_none=True),
        )
        return self._parse_model(response, RepinOutcome)

    def get_claim_backings(
        self,
        instance_id: str,
        *,
        claim_ids: Sequence[str],
        at: contracts.AcceptedCoordinate | Mapping[str, Any],
    ) -> _t.ClaimBackingsResult:
        from cruxible_client.contracts.claim_reads import ClaimBackingsRequest, ClaimBackingsResult

        request = ClaimBackingsRequest.model_validate(
            {
                "at": self._coordinate_body(at),
                "claim_ids": tuple(claim_ids),
            }
        )
        response = self._client.post(
            f"/api/v1/{instance_id}/claims/backings",
            json=request.model_dump(mode="json"),
        )
        return self._parse_model(response, ClaimBackingsResult)

    def query(
        self,
        instance_id: str,
        *,
        request: contracts.QueryRequest,
    ) -> contracts.QueryResultRecord:
        """One page of a query answer; pass ``next_cursor`` back while ``truncated``."""
        response = self._client.post(
            f"/api/v1/{instance_id}/query",
            # Whole request: a spec's union members carry defaulted discriminators
            # (``kind``) that exclude_defaults would strip.
            json=request.model_dump(mode="json", by_alias=True),
        )
        return self._parse_model(response, contracts.QueryResultRecord)

    def sql(
        self,
        instance_id: str,
        *,
        request: contracts.SqlReadRequest,
    ) -> contracts.SqlReadResponse:
        """Run one bounded, CTE-safe read-only SQL query over logical projection views."""
        response = self._client.post(
            f"/api/v1/{instance_id}/sql",
            json=request.model_dump(mode="json"),
        )
        return self._parse_model(response, contracts.SqlReadResponse)

    def procedure_readiness(
        self,
        instance_id: str,
        name: str,
        *,
        at: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
    ) -> contracts.ProcedureReadiness:
        params = self._coordinate_params(at)
        response = self._client.get(
            f"/api/v1/{instance_id}/procedures/{name}/readiness",
            params=params,
        )
        return self._parse_model(response, contracts.ProcedureReadiness)

    def run_procedure(
        self,
        instance_id: str,
        name: str,
        *,
        evaluation_time: str | None,
        at: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
        input: Any,
        parameters: Mapping[str, Any] | None = None,
        bindings: Mapping[str, str] | None = None,
        secrets: Mapping[str, Mapping[str, Any]] | None = None,
        resolution_contract: contracts.ResolutionContractReference | None = None,
        trigger_event: contracts.TriggerEventReference | None = None,
    ) -> contracts.ProcedureRunState:
        serialized_secrets = (
            {
                slot: {
                    secret_slot: (
                        ref.model_dump(mode="json") if isinstance(ref, BaseModel) else ref
                    )
                    for secret_slot, ref in slot_secrets.items()
                }
                for slot, slot_secrets in secrets.items()
            }
            if secrets
            else None
        )
        response = self._client.post(
            f"/api/v1/{instance_id}/procedures/{name}/runs",
            json={
                **(
                    {"resolution_contract": resolution_contract.model_dump(mode="json")}
                    if resolution_contract is not None
                    else {}
                ),
                **(
                    {"trigger_event": trigger_event.model_dump(mode="json")}
                    if trigger_event is not None
                    else {}
                ),
                "tag": "playbill-procedure-run-request-v2",
                "at": self._coordinate_body(at),
                "evaluation_time": evaluation_time,
                "input": input,
                **({"parameters": dict(parameters)} if parameters else {}),
                **({"bindings": dict(bindings)} if bindings else {}),
                **({"secrets": serialized_secrets} if serialized_secrets else {}),
            },
        )
        return self._parse_model(response, contracts.ProcedureRunState)

    def get_procedure_run(
        self,
        instance_id: str,
        run_id: str,
    ) -> contracts.ProcedureRunState:
        response = self._client.get(f"/api/v1/{instance_id}/procedure-runs/{run_id}")
        return self._parse_model(response, contracts.ProcedureRunState)

    def measure_procedure(
        self,
        instance_id: str,
        name: str,
        *,
        request: contracts.ProcedureMeasureRequest,
    ) -> contracts.ProcedureMeasureResult:
        response = self._client.post(
            f"/api/v1/{instance_id}/procedures/{name}/measurements",
            json=request.model_dump(mode="json"),
        )
        return self._parse_model(response, contracts.ProcedureMeasureResult)

    def dispose_procedure_resolution(
        self,
        instance_id: str,
        name: str,
        *,
        request: contracts.ProcedureResolutionDispositionRequest,
    ) -> contracts.ProcedureResolutionDispositionResult:
        """Record an attributed reviewer judgment on a measurement resolution."""
        response = self._client.post(
            f"/api/v1/{instance_id}/procedures/{name}/resolution-dispositions",
            json=request.model_dump(mode="json"),
        )
        return self._parse_model(response, contracts.ProcedureResolutionDispositionResult)

    def list_procedure_readings(
        self,
        instance_id: str,
        name: str,
        *,
        request: contracts.ProcedureReadingsRequest,
    ) -> contracts.ProcedureReadingsResult:
        response = self._client.post(
            f"/api/v1/{instance_id}/procedures/{name}/readings",
            json=request.model_dump(mode="json"),
        )
        return self._parse_model(response, contracts.ProcedureReadingsResult)

    def enable_line(
        self, instance_id: str, line: str, *, dry_run: bool | None = None, at: str | None = None
    ) -> contracts.LineEnablement:
        response = self._client.post(
            f"/api/v1/{instance_id}/lines/{line}/enable",
            json=_change_control(dry_run, at),
        )
        return self._parse_model(response, contracts.LineEnablement)

    def disable_line(
        self, instance_id: str, line: str, *, dry_run: bool | None = None, at: str | None = None
    ) -> contracts.LineEnablement:
        response = self._client.post(
            f"/api/v1/{instance_id}/lines/{line}/disable",
            json=_change_control(dry_run, at),
        )
        return self._parse_model(response, contracts.LineEnablement)

    def evaluate_line(
        self, instance_id: str, line: str, *, request: contracts.LineEvaluateRequest
    ) -> contracts.LineEvaluateResult:
        response = self._client.post(
            f"/api/v1/{instance_id}/lines/{line}/evaluate",
            json=request.model_dump(mode="json"),
        )
        return self._parse_model(response, contracts.LineEvaluateResult)

    def list_inbox(
        self,
        instance_id: str,
        *,
        line: str | None = None,
        status: contracts.InboxItemStatus | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> contracts.InboxList:
        """One page of Line inbox items, most recent first; follow ``next_cursor``."""
        params: dict[str, Any] = {}
        for key, value in (
            ("line", line),
            ("status", status),
            ("limit", limit),
            ("cursor", cursor),
        ):
            if value is not None:
                params[key] = value
        response = self._client.get(f"/api/v1/{instance_id}/inbox", params=params)
        return self._parse_model(response, contracts.InboxList)

    def get_inbox_item(self, instance_id: str, item_id: str) -> contracts.InboxItem:
        """One inbox item whole: envelope, payload as posted, and its latest dispositions."""
        response = self._client.get(f"/api/v1/{instance_id}/inbox/{item_id}")
        return self._parse_model(response, contracts.InboxItem)

    def ack_inbox_item(self, instance_id: str, item_id: str) -> contracts.InboxDispositionResult:
        response = self._client.post(f"/api/v1/{instance_id}/inbox/{item_id}/ack")
        return self._parse_model(response, contracts.InboxDispositionResult)

    def dismiss_inbox_item(
        self, instance_id: str, item_id: str, *, reason: str
    ) -> contracts.InboxDispositionResult:
        response = self._client.post(
            f"/api/v1/{instance_id}/inbox/{item_id}/dismiss",
            json=contracts.InboxDismissRequest(reason=reason).model_dump(mode="json"),
        )
        return self._parse_model(response, contracts.InboxDispositionResult)

    def link_inbox_item(
        self, instance_id: str, item_id: str, *, target: contracts.InboxLinkTarget
    ) -> contracts.InboxDispositionResult:
        response = self._client.post(
            f"/api/v1/{instance_id}/inbox/{item_id}/link",
            json=contracts.InboxLinkRequest(target=target).model_dump(mode="json"),
        )
        return self._parse_model(response, contracts.InboxDispositionResult)

    def dispatch_line(
        self, instance_id: str, line: str, *, request: contracts.LineDispatchRequest
    ) -> contracts.LineDispatchResult:
        response = self._client.post(
            f"/api/v1/{instance_id}/lines/{line}/dispatch",
            json=request.model_dump(mode="json"),
        )
        return self._parse_model(response, contracts.LineDispatchResult)

    def _run_line_raw_json(
        self,
        instance_id: str,
        line: str,
        *,
        occurrence_id: str | None,
        evaluation_time: str | None = None,
        resolution_contract: contracts.ResolutionContractReference | None = None,
        event: contracts.TriggerEventReference | None = None,
        repeat: bool = False,
        parameters: Mapping[str, Any] | None = None,
        compact: bool = False,
    ) -> dict[str, Any]:
        response = self._client.post(
            f"/api/v1/{instance_id}/lines/{line}/runs",
            json={
                **({"parameters": dict(parameters)} if parameters is not None else {}),
                **(
                    {"resolution_contract": resolution_contract.model_dump(mode="json")}
                    if resolution_contract is not None
                    else {}
                ),
                **({"event": event.model_dump(mode="json")} if event is not None else {}),
                **({"repeat": True} if repeat else {}),
                **({"compact": True} if compact else {}),
                "tag": "playbill-line-run-request-v1",
                "line": line,
                "occurrence_id": occurrence_id,
                "evaluation_time": evaluation_time,
            },
        )
        return self._parse_json(response)

    def run_line(
        self,
        instance_id: str,
        line: str,
        *,
        occurrence_id: str | None,
        evaluation_time: str | None = None,
        resolution_contract: contracts.ResolutionContractReference | None = None,
        event: contracts.TriggerEventReference | None = None,
        repeat: bool = False,
        parameters: Mapping[str, Any] | None = None,
        compact: bool = False,
    ) -> contracts.ProcedureRunState:
        payload = self._run_line_raw_json(
            instance_id,
            line,
            occurrence_id=occurrence_id,
            evaluation_time=evaluation_time,
            resolution_contract=resolution_contract,
            event=event,
            repeat=repeat,
            parameters=parameters,
            compact=compact,
        )
        return contracts.ProcedureRunState.model_validate(payload)

    def run_runbook(self, instance_id: str, runbook: str) -> _t.RunbookRunResult:
        """Run an accepted Runbook now; the result lists every step's outcome."""

        from cruxible_client.contracts.runbooks import RunbookRunResult

        response = self._client.post(f"/api/v1/{instance_id}/runbooks/{runbook}/runs")
        return self._parse_model(response, RunbookRunResult)

    def preview_runbook(self, instance_id: str, runbook: str) -> _t.RunbookPreview:
        """A Runbook's static preview, from accepted definitions only."""

        from cruxible_client.contracts.runbooks import RunbookPreview

        response = self._client.get(f"/api/v1/{instance_id}/runbooks/{runbook}/preview")
        return self._parse_model(response, RunbookPreview)

    def next(
        self,
        instance_id: str,
        *,
        evaluation_time: str,
        access_profile: Mapping[str, Any],
        at: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
        expiring_within: Mapping[str, Any] | None = None,
        workspace_observation: Mapping[str, Any] | None = None,
        since_result_digest: str | None = None,
        at_attestation_head_digest: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        caller_surface: Literal["cli", "mcp", "sdk"] | None = None,
        caller_tools: Sequence[str] | None = None,
        full_ids: bool = False,
    ) -> contracts.NextResult:
        payload: dict[str, Any] = {
            "tag": "playbill-next-request-v2",
            "at": self._coordinate_body(at),
            "evaluation_time": evaluation_time,
            "access_profile": dict(access_profile),
            "workspace_observation": (
                None if workspace_observation is None else dict(workspace_observation)
            ),
        }
        if expiring_within is not None:
            payload["expiring_within"] = dict(expiring_within)
        if since_result_digest is not None:
            payload["since_result_digest"] = since_result_digest
        if at_attestation_head_digest is not None:
            payload["at_attestation_head_digest"] = at_attestation_head_digest
        if limit is not None:
            payload["limit"] = limit
        if cursor is not None:
            payload["cursor"] = cursor
        if caller_surface is not None:
            payload["caller_surface"] = caller_surface
        if caller_tools is not None:
            payload["caller_tools"] = list(caller_tools)
        if full_ids:
            payload["full_ids"] = True
        response = self._client.post(f"/api/v1/{instance_id}/next", json=payload)
        return self._parse_model(response, contracts.NextResult)

    def since(
        self,
        instance_id: str,
        *,
        generation: int,
        access_profile: Mapping[str, Any],
        at: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
        max_rows: int = 100,
        max_bytes: int = 65_536,
        cursor: contracts.SinceCursor | Mapping[str, Any] | None = None,
    ) -> contracts.SinceResult:
        try:
            request = contracts.SinceRequest.model_validate(
                {
                    "generation": generation,
                    "at": None
                    if at is None
                    else (
                        at
                        if isinstance(at, Mapping)
                        and not isinstance(at, contracts.AcceptedCoordinate)
                        else self._coordinate_body(at)
                    ),
                    "access_profile": access_profile,
                    "max_rows": max_rows,
                    "max_bytes": max_bytes,
                    "cursor": cursor,
                }
            )
        except ValidationError as exc:
            raise SinceRequestInvalid.from_validation_errors(exc.errors(include_url=False)) from exc
        response = self._client.post(
            f"/api/v1/{instance_id}/since",
            json=request.model_dump(mode="json"),
        )
        return self._parse_model(response, contracts.SinceResult)

    def duplicates(
        self,
        instance_id: str,
        *,
        kind: str,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> _t.DuplicatesAuditResult:
        """One page of possible duplicates of ``kind``; follow ``next_cursor`` while truncated."""
        from cruxible_client.contracts.duplicates import (
            DuplicatesAuditRequest,
            DuplicatesAuditResult,
        )

        request = DuplicatesAuditRequest.model_validate(
            {
                "kind": kind,
                **({} if limit is None else {"limit": limit}),
                **({} if cursor is None else {"cursor": cursor}),
            }
        )
        response = self._client.post(
            f"/api/v1/{instance_id}/duplicates",
            json=request.model_dump(mode="json", exclude_none=True),
        )
        return self._parse_model(response, DuplicatesAuditResult)

    def audit(
        self,
        instance_id: str,
        *,
        evaluation_time: str,
        access_profile: Mapping[str, Any],
        at: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
        claim_type_identities: tuple[str, ...] = (),
        subject_kinds: tuple[str, ...] = (),
        max_rows: int = 100,
        max_bytes: int = 65_536,
        cursor: contracts.AuditCursor | Mapping[str, Any] | None = None,
    ) -> contracts.AuditResult:
        payload = {
            "tag": "playbill-audit-request-v1",
            "at": (
                None
                if at is None
                else at.model_dump(mode="json")
                if isinstance(at, contracts.AcceptedCoordinate)
                else dict(at)
            ),
            "evaluation_time": evaluation_time,
            "access_profile": dict(access_profile),
            "scope": {
                "tag": "playbill-audit-scope-v1",
                "claim_type_identities": list(claim_type_identities),
                "subject_kinds": list(subject_kinds),
            },
            "budget": {
                "tag": "playbill-audit-budget-v1",
                "max_rows": max_rows,
                "max_bytes": max_bytes,
            },
            "cursor": (
                None
                if cursor is None
                else cursor.model_dump(mode="json")
                if isinstance(cursor, contracts.AuditCursor)
                else dict(cursor)
            ),
        }
        response = self._client.post(
            f"/api/v1/{instance_id}/audit",
            json={key: value for key, value in payload.items() if value is not None},
        )
        return self._parse_model(response, contracts.AuditResult)

    def resolve_coverage(
        self,
        instance_id: str,
        *,
        observations: Sequence[Mapping[str, Any]],
        at: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
        budget: Mapping[str, Any] | None = None,
        scan_budget: Mapping[str, Any] | None = None,
        only_observed_sources: bool = True,
    ) -> contracts.CoverageResult:
        """Resolve coverage for a batch of already-observed working sources.

        The caller observes its own working set -- binding each path to a
        declared logical source and hashing the bytes it actually read -- and
        this call carries those observations. Coverage is delivered against
        them; the daemon reads no client filesystem.
        """

        payload: dict[str, Any] = {
            "at": self._coordinate_body(at),
            "observations": [dict(item) for item in observations],
            "only_observed_sources": bool(only_observed_sources),
        }
        if budget is not None:
            payload["budget"] = dict(budget)
        if scan_budget is not None:
            payload["scan_budget"] = dict(scan_budget)
        response = self._client.post(
            f"/api/v1/{instance_id}/coverage/resolve",
            json=payload,
        )
        return self._parse_model(response, contracts.CoverageResult)

    def floor_delta(
        self,
        instance_id: str,
        *,
        at: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
        base_generation: int | None = None,
        base_renderer: str | None = None,
    ) -> _t.FloorDelta:
        """What brings a floor at ``base_generation`` to ``at`` (default: head).

        Pass the generation and renderer of the floor you hold (from its
        ``manifest.json``); apply the answer with ``apply_floor_delta``.
        """

        from cruxible_client.contracts.floor import FloorDelta

        response = self._client.post(
            f"/api/v1/{instance_id}/floor/delta",
            json={
                "at": self._coordinate_body(at),
                "base_generation": base_generation,
                "base_renderer": base_renderer,
            },
        )
        return self._parse_model(response, FloorDelta)

    def export_floor(
        self,
        instance_id: str,
        *,
        at: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
        include: Sequence[contracts.FloorExportPart] = (),
    ) -> contracts.FloorExport:
        response = self._client.post(
            f"/api/v1/{instance_id}/floor/export",
            json={
                "at": self._coordinate_body(at),
                **({"include": sorted(set(include))} if include else {}),
            },
        )
        return self._parse_model(response, contracts.FloorExport)
