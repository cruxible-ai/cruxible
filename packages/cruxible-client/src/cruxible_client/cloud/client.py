"""Synchronous Cloud management API. An injected client remains caller-owned."""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Self

import httpx
from pydantic import ValidationError

from . import contracts as c
from .sessions import normalize_api_url, resolve_auth


def _id(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", value):
        raise ValueError("Invalid Cloud resource ID")
    return value


def _error(response: httpx.Response, secrets: list[str]) -> c.CloudApiError:
    try:
        body = bytearray()
        for chunk in response.iter_bytes():
            if len(body) + len(chunk) > 65536:
                raise ValueError()
            body.extend(chunk)
        error = c.CloudError.model_validate_json(body)
        message = error.message
        for secret in secrets:
            if not secret:
                continue
            if secret in error.error_type or (
                error.error_code is not None and secret in error.error_code
            ):
                raise ValueError()
            message = message.replace(secret, "[redacted]")
        error = error.model_copy(update={"message": message})
        if not re.fullmatch("[a-zA-Z0-9_.-]+", error.error_type):
            raise ValueError()
        if error.error_code is not None and not re.fullmatch("[a-zA-Z0-9_.-]+", error.error_code):
            raise ValueError()
    except ValueError:
        error = c.CloudError(
            error_type="CloudError", error_code="invalid_response", message="Cloud request failed"
        )
    delay = response.headers.get("Retry-After", "")
    return c.CloudApiError(
        error, response.status_code, int(delay) if re.fullmatch("[0-9]{1,9}", delay) else None
    )


class CruxibleCloudClient:
    def __init__(
        self,
        api_base_url: str,
        *,
        api_key: str | None = None,
        session_token: str | None = None,
        sessions_path: Path | None = None,
        client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 60,
    ):
        self.api_base_url = normalize_api_url(api_base_url)
        self._owns_client = client is None
        self._client = client or httpx.Client(transport=transport, timeout=timeout)
        self._api_key = api_key
        self._token = session_token
        self._path = sessions_path

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _send(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, str | int] | None = None,
        content: bytes | None = None,
        data: dict[str, object] | None = None,
    ) -> httpx.Response:
        auth = (
            {}
            if path.startswith("/auth/")
            else resolve_auth(
                self.api_base_url, api_key=self._api_key, session_token=self._token, path=self._path
            )
        )
        # Construct independently so injected client defaults cannot add auth,
        # cookies, or control-plane-owned headers to this request.
        request = httpx.Request(
            method,
            self.api_base_url + "/api/v1/control-plane" + path,
            headers={**auth, **(headers or {})},
            params=params,
            content=content,
            json=data,
        )
        response = self._client.send(request, auth=None, follow_redirects=False, stream=True)
        try:
            if not response.is_success:
                secrets = [v.removeprefix("Bearer ") for v in auth.values()]
                if data and "device_code" in data:
                    secrets.append(str(data["device_code"]))
                raise _error(response, secrets)
            size = 0
            chunks = []
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > c.MAX_ARCHIVE:
                    raise ValueError("Cloud response exceeds size limit")
                chunks.append(chunk)
            return httpx.Response(
                response.status_code,
                headers={
                    k: v for k, v in response.headers.items() if k.lower().startswith("x-cruxible-")
                },
                content=b"".join(chunks),
            )
        finally:
            response.close()

    def start_device_auth(self) -> c.DeviceAuthStartResponse:
        return c.DeviceAuthStartResponse.model_validate_json(
            self._send("POST", "/auth/device").content
        )

    def poll_device_token(self, device_code: str) -> c.DeviceSessionGrantResponse:
        token = c.DeviceAuthTokenRequest(device_code=device_code)
        return c.DeviceSessionGrantResponse.model_validate_json(
            self._send(
                "POST", "/auth/device/token", data={"device_code": token.device_code}
            ).content
        )

    def complete_device_login(
        self,
        *,
        on_code: Callable[[c.DeviceAuthStartResponse], None],
        sleep: Callable[[float], None] = time.sleep,
        timeout: float | None = None,
    ) -> c.DeviceSessionGrantResponse:
        start = self.start_device_auth()
        remaining = min(start.expires_in, timeout if timeout is not None else start.expires_in)
        deadline = time.monotonic() + remaining
        on_code(start)
        interval = start.interval
        while interval < remaining and time.monotonic() + interval < deadline:
            sleep(interval)
            remaining -= interval
            if time.monotonic() >= deadline:
                break
            try:
                return self.poll_device_token(start.device_code)
            except c.CloudApiError as exc:
                if exc.error_code == "slow_down":
                    interval = max(interval + 1, exc.retry_after or interval + 5)
                elif exc.error_code == "authorization_pending":
                    interval = max(interval, exc.retry_after or 0)
                else:
                    raise
        raise TimeoutError("Device login timed out. Run cruxible login again.")

    def upload_snapshot(
        self, org_id: str, archive_bytes: bytes, *, sha256: str | None = None
    ) -> c.StagedSnapshotUploadResponse:
        digest = "sha256:" + hashlib.sha256(archive_bytes).hexdigest()
        if len(archive_bytes) > c.MAX_ARCHIVE or sha256 is not None and digest != sha256:
            raise ValueError("Invalid snapshot size or SHA-256")
        response = self._send(
            "POST",
            f"/orgs/{_id(org_id)}/snapshots",
            content=archive_bytes,
            headers={"Content-Type": "application/gzip", "X-Cruxible-Snapshot-Sha256": digest},
        )
        result = c.StagedSnapshotUploadResponse.model_validate_json(response.content)
        if result.snapshot.archive_sha256 != digest or result.snapshot.org_id != org_id:
            raise ValueError("Staged snapshot identity mismatch")
        return result

    def get_snapshot(self, org_id: str, snapshot_id: str) -> c.StagedSnapshotDetailResponse:
        return c.StagedSnapshotDetailResponse.model_validate_json(
            self._send("GET", f"/orgs/{_id(org_id)}/snapshots/{_id(snapshot_id)}").content
        )

    def delete_snapshot(self, org_id: str, snapshot_id: str) -> c.StagedSnapshotDetailResponse:
        return c.StagedSnapshotDetailResponse.model_validate_json(
            self._send("DELETE", f"/orgs/{_id(org_id)}/snapshots/{_id(snapshot_id)}").content
        )

    def deploy(
        self, org_id: str, request: c.DeclarativeDeployRequest, *, principal_id: str | None = None
    ) -> c.DeclarativeDeployResponse:
        return c.DeclarativeDeployResponse.model_validate_json(
            self._send(
                "POST",
                f"/orgs/{_id(org_id)}/deployments",
                data=request.model_dump(mode="json", exclude_unset=True),
                headers={"X-Cruxible-Principal-Id": principal_id} if principal_id else None,
            ).content
        )

    def list_deployments(
        self, org_id: str, *, instance_id: str | None = None, limit: int = 100
    ) -> c.DeploymentListResponse:
        params: dict[str, str | int] = {"limit": limit}
        if instance_id:
            params["instance_id"] = instance_id
        return c.DeploymentListResponse.model_validate_json(
            self._send("GET", f"/orgs/{_id(org_id)}/deployments", params=params).content
        )

    def get_deployment(self, org_id: str, deployment_id: str) -> c.DeploymentDetailResponse:
        return c.DeploymentDetailResponse.model_validate_json(
            self._send("GET", f"/orgs/{_id(org_id)}/deployments/{_id(deployment_id)}").content
        )

    def export_world(
        self, org_id: str, instance_id: str, *, at: int | str | None = None
    ) -> c.WorldExportResult:
        response = self._send(
            "POST",
            f"/orgs/{_id(org_id)}/instances/{_id(instance_id)}/exports",
            data=c.WorldExportRequest(at=at).model_dump(),
        )
        h = response.headers
        try:
            result = c.WorldExportResult.model_validate(
                dict(
                    archive_bytes=response.content,
                    format=h["X-Cruxible-Snapshot-Format"],
                    archive_sha256=h["X-Cruxible-Snapshot-Sha256"],
                    manifest_sha256=h["X-Cruxible-Snapshot-Manifest-Sha256"],
                    generation_sequence=h["X-Cruxible-Generation-Sequence"],
                    generation_git_oid=h["X-Cruxible-Generation-Git-Oid"],
                    generation_semantic_root=h["X-Cruxible-Generation-Semantic-Root"],
                    generation_root=h["X-Cruxible-Generation-Root"],
                    request_id=h["X-Cruxible-Request-ID"],
                )
            )
        except (KeyError, ValidationError):
            raise ValueError("Invalid Cloud snapshot headers") from None
        if result.archive_sha256 != "sha256:" + hashlib.sha256(response.content).hexdigest():
            raise ValueError("Cloud snapshot SHA-256 mismatch")
        return result
