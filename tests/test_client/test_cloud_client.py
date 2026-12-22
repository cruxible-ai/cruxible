import json
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from cruxible_client.cloud import (
    CloudApiError,
    CruxibleCloudClient,
    DeclarativeDeployRequest,
    DeployFromSnapshotRef,
    DeviceSessionGrantResponse,
)
from cruxible_client.cloud.sessions import load_sessions, remove_session, resolve_auth, save_session

URL = "https://cloud.test"
GRANT = dict(
    session_id="sess_1",
    token_type="Bearer",
    expires_at="2030-01-01T00:00:00Z",
    session_token="sensitive",
)
START = dict(
    device_code="private", user_code="ABCDE-ABCDE", verification_uri=URL, interval=2, expires_in=60
)
DIGEST = "sha256:" + "0" * 64


def error(code: str) -> httpx.Response:
    return httpx.Response(
        400,
        json=dict(error_type="DeviceError", error_code=code, message="private"),
        headers={"Retry-After": "9" if code == "slow_down" else "2"},
    )


@pytest.mark.parametrize("terminal", ["expired_token", "access_denied", None])
def test_poll(terminal: str | None) -> None:
    polls = iter(
        [
            error("authorization_pending"),
            error("slow_down"),
            error(terminal) if terminal else httpx.Response(200, json=GRANT),
        ]
    )

    def handle(req: httpx.Request) -> httpx.Response:
        assert "Authorization" not in req.headers and "X-Cruxible-Session" not in req.headers
        assert req.method == "POST"
        if req.url.path.endswith("/device"):
            return httpx.Response(200, json=START)
        assert req.url.path == "/api/v1/control-plane/auth/device/token"
        assert json.loads(req.content) == {"device_code": "private"}
        return next(polls)

    waits: list[float] = []
    codes: list[str] = []
    with CruxibleCloudClient(
        URL, api_key="sensitive", transport=httpx.MockTransport(handle)
    ) as client:

        def login() -> DeviceSessionGrantResponse:
            return client.complete_device_login(
                on_code=lambda start: codes.append(start.user_code), sleep=waits.append
            )

        if terminal:
            with pytest.raises(CloudApiError) as exc:
                login()
            assert exc.value.error_code == terminal and exc.value.status_code == 400
            assert "private" not in repr(exc.value.error)
        else:
            result = login()
            assert result.session_token == "sensitive"
            assert "sensitive" not in repr(result) + result.model_dump_json()
        assert waits == [2, 2, 9] and codes == ["ABCDE-ABCDE"]
        with pytest.raises(TimeoutError):
            client.complete_device_login(on_code=lambda _: None, timeout=1)


def test_sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "cloud" / "sessions.json"
    monkeypatch.setenv("CRUXIBLE_CLOUD_SESSIONS_PATH", str(path))
    monkeypatch.delenv("CRUXIBLE_CLOUD_API_KEY", raising=False)
    monkeypatch.delenv("CRUXIBLE_CLOUD_SESSION_TOKEN", raising=False)
    grant = DeviceSessionGrantResponse.model_validate(GRANT)
    save_session("https://CLOUD.test:443/", grant, org_id="org_1")
    save_session(URL + "/other", grant)
    assert path.stat().st_mode & 0o777 == 0o600 and path.parent.stat().st_mode & 0o777 == 0o700
    assert load_sessions().sessions[URL].org_id == "org_1"
    assert resolve_auth(URL) == {"X-Cruxible-Session": "sensitive"}
    assert "sensitive" not in load_sessions().model_dump_json()
    monkeypatch.setenv("CRUXIBLE_CLOUD_SESSION_TOKEN", "env")
    assert resolve_auth(URL) == {"X-Cruxible-Session": "env"}
    monkeypatch.setenv("CRUXIBLE_CLOUD_API_KEY", "key")
    assert resolve_auth(URL) == {"Authorization": "Bearer key"}
    remove_session(URL + "/other")
    assert load_sessions().default_api_url == URL


def test_validation_and_injected_headers() -> None:
    for kwargs in ({}, {"snapshot_id": "snap", "archive_base64": "a"}):
        with pytest.raises(ValidationError):
            DeployFromSnapshotRef.model_validate(dict(sha256=DIGEST, **kwargs))
    with pytest.raises(ValidationError):
        DeclarativeDeployRequest.model_validate({"extra": 1})

    def handle(req: httpx.Request) -> httpx.Response:
        assert req.headers["Authorization"] == "Bearer key"
        assert "X-Cruxible-Operation-ID" not in req.headers
        assert "X-Cruxible-Effective-Permission-Mode" not in req.headers
        assert "X-Cruxible-Session" not in req.headers
        assert req.url.query == b"limit=7&instance_id=inst_x"
        return httpx.Response(200, json={"deployments": []})

    with httpx.Client(
        transport=httpx.MockTransport(handle),
        headers={
            "X-Cruxible-Operation-ID": "bad",
            "X-Cruxible-Effective-Permission-Mode": "bad",
            "X-Cruxible-Session": "bad",
        },
    ) as http:
        with CruxibleCloudClient(URL, api_key="key", client=http) as client:
            assert not client.list_deployments("org", instance_id="inst_x", limit=7).deployments
        assert not http.is_closed


@pytest.mark.parametrize("fmt", ["wrong", "cruxible-world-snapshot-v1"])
def test_bad_export(fmt: str) -> None:
    headers = {
        "X-Cruxible-" + k: v
        for k, v in {
            "Snapshot-Format": fmt,
            "Snapshot-Sha256": DIGEST,
            "Snapshot-Manifest-Sha256": DIGEST,
            "Generation-Sequence": "5",
            "Generation-Git-Oid": "f" * 40,
            "Generation-Semantic-Root": DIGEST,
            "Generation-Root": DIGEST,
            "Request-ID": "request",
        }.items()
    }
    with CruxibleCloudClient(
        URL,
        api_key="key",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, headers=headers, content=b"bad")
        ),
    ) as client:
        with pytest.raises(ValueError, match="headers" if fmt == "wrong" else "SHA-256"):
            client.export_world("org", "inst", at=5)


def test_pending_budget_with_injected_sleep() -> None:
    def handle(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/token"):
            return error("authorization_pending")
        return httpx.Response(200, json={**START, "expires_in": 5})

    waits: list[float] = []
    with CruxibleCloudClient(URL, transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(TimeoutError):
            client.complete_device_login(on_code=lambda _: None, sleep=waits.append)
    assert waits == [2, 2]


def test_session_auth_and_safe_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CRUXIBLE_CLOUD_API_KEY", raising=False)

    def handle(req: httpx.Request) -> httpx.Response:
        assert "Authorization" not in req.headers
        assert req.headers["X-Cruxible-Session"] == "opaque-token"
        return httpx.Response(
            403,
            content=rb'{"error_type":"Denied","error_code":"denied","message":"opaque\u002dtoken"}',
        )

    with CruxibleCloudClient(
        URL, session_token="opaque-token", transport=httpx.MockTransport(handle)
    ) as client:
        with pytest.raises(CloudApiError) as exc:
            client.get_snapshot("org", "snap")
        assert exc.value.error.message == "[redacted]"


def test_cloud_error_without_error_code_preserves_type_and_message() -> None:
    def handle(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={
                "error_type": "ControlPlaneAuthenticationError",
                "message": "Authentication required",
            },
        )

    with CruxibleCloudClient(URL, api_key="key", transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(CloudApiError) as exc:
            client.get_snapshot("org", "snap")
        assert exc.value.status_code == 401
        assert exc.value.error_code is None
        assert exc.value.error.error_type == "ControlPlaneAuthenticationError"
        assert exc.value.error.message == "Authentication required"
        assert "ControlPlaneAuthenticationError" in str(exc.value)


def test_session_symlink_loose_mode_and_auth_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_client.cloud.sessions import load_sessions, resolve_auth, save_session

    monkeypatch.setenv("CRUXIBLE_CLOUD_API_KEY", "env-key")
    assert resolve_auth(URL, session_token="explicit-tok") == {"X-Cruxible-Session": "explicit-tok"}
    with pytest.raises(ValueError, match="not both"):
        resolve_auth(URL, api_key="k", session_token="t")

    store_dir = tmp_path / "private"
    sessions_file = store_dir / "sessions.json"
    save_session(URL, DeviceSessionGrantResponse.model_validate(GRANT), path=sessions_file)
    sessions_file.chmod(0o644)
    with pytest.raises(ValueError, match="0600"):
        load_sessions(sessions_file)
    sessions_file.chmod(0o600)

    link_path = tmp_path / "private2" / "sessions.json"
    link_path.parent.mkdir(mode=0o700)
    link_path.symlink_to(sessions_file)
    with pytest.raises(ValueError, match="private regular file"):
        load_sessions(link_path)
    with pytest.raises(ValueError, match="private regular file"):
        save_session(URL, DeviceSessionGrantResponse.model_validate(GRANT), path=link_path)


@pytest.mark.parametrize(
    "url", ["http://cloud.test", "http://localhost.example", "http://192.0.2.1"]
)
def test_cloud_requires_tls_away_from_loopback(url: str) -> None:
    with pytest.raises(ValueError, match="HTTPS"):
        CruxibleCloudClient(url)


@pytest.mark.parametrize("url", ["http://localhost:8000", "http://127.0.0.1", "http://[::1]"])
def test_local_cloud_can_use_loopback_http(url: str) -> None:
    with CruxibleCloudClient(url) as client:
        assert client.api_base_url == url
