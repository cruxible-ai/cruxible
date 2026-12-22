"""Per-API Cloud login state, separate from daemon credentials."""

from __future__ import annotations

import json
import os
import stat
import tempfile
from ipaddress import ip_address
from pathlib import Path

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from .contracts import DeviceSessionGrantResponse


def normalize_api_url(url: str) -> str:
    parsed = httpx.URL(url.strip())
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.host
        or parsed.userinfo
        or parsed.fragment
        or parsed.query
        or "\\" in url
    ):
        raise ValueError("Expected an HTTP(S) API URL without credentials, query or fragment")
    if parsed.scheme == "http" and parsed.host != "localhost":
        try:
            loopback = ip_address(parsed.host).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise ValueError("Use HTTPS for the Cloud API. HTTP is limited to loopback hosts.")
    return str(parsed).rstrip("/")


class CloudSession(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True, extra="forbid")
    session_token: SecretStr
    session_id: str
    expires_at: str
    org_id: str | None = None


class Sessions(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True, extra="forbid")
    default_api_url: str | None = None
    sessions: dict[str, CloudSession] = Field(default_factory=dict)


def _path(path: Path | None) -> Path:
    return (
        path or Path(os.getenv("CRUXIBLE_CLOUD_SESSIONS_PATH", "~/.cruxible/cloud/sessions.json"))
    ).expanduser()


def load_sessions(path: Path | None = None) -> Sessions:
    target = _path(path)
    try:
        fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return Sessions()
    except OSError as exc:
        raise ValueError("Cloud session file must be a private regular file") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077 != 0:
            raise ValueError("Cloud session file must be a private regular file (mode 0600)")
        with os.fdopen(fd, "rb") as f:
            fd = -1
            return Sessions.model_validate_json(f.read())
    finally:
        if fd != -1:
            os.close(fd)


def _write(store: Sessions, path: Path) -> None:
    if path.is_symlink():
        raise ValueError("Cloud session file must not be a symlink")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    parent = path.parent.lstat()
    if (
        not stat.S_ISDIR(parent.st_mode)
        or parent.st_mode & stat.S_ISVTX
        or parent.st_uid != os.geteuid()
    ):
        raise ValueError("Choose a private Cloud session directory")
    if stat.S_IMODE(parent.st_mode) != 0o700:
        if path.parent.resolve() == Path.home().resolve():
            raise ValueError(
                "Store Cloud sessions in a private subdirectory, not directly in the home directory"
            )
        path.parent.chmod(0o700)
    data = store.model_dump()
    for url, item in store.sessions.items():
        data["sessions"][url]["session_token"] = item.session_token.get_secret_value()
    tmp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
            tmp = Path(f.name)
            os.fchmod(f.fileno(), 0o600)
            f.write(json.dumps(data).encode())
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def save_session(
    api_base_url: str,
    grant: DeviceSessionGrantResponse,
    *,
    org_id: str | None = None,
    path: Path | None = None,
) -> CloudSession:
    store = load_sessions(path)
    url = normalize_api_url(api_base_url)
    session = CloudSession(
        session_id=grant.session_id,
        expires_at=grant.expires_at,
        session_token=SecretStr(grant.session_token),
        org_id=org_id,
    )
    store.sessions[url] = session
    store.default_api_url = url
    _write(store, _path(path))
    return session


def remove_session(api_base_url: str, path: Path | None = None) -> None:
    store = load_sessions(path)
    url = normalize_api_url(api_base_url)
    if store.sessions.pop(url, None) is not None:
        if store.default_api_url == url:
            store.default_api_url = next(iter(store.sessions), None)
        _write(store, _path(path))


def resolve_auth(
    api_base_url: str,
    *,
    api_key: str | None = None,
    session_token: str | None = None,
    path: Path | None = None,
) -> dict[str, str]:
    if api_key and session_token:
        raise ValueError("Choose either api_key or session_token, not both")
    if api_key:
        return {"Authorization": f"Bearer {api_key}"}
    if session_token:
        return {"X-Cruxible-Session": session_token}
    env_key = os.getenv("CRUXIBLE_CLOUD_API_KEY")
    if env_key:
        return {"Authorization": f"Bearer {env_key}"}
    token = os.getenv("CRUXIBLE_CLOUD_SESSION_TOKEN")
    if not token:
        session = load_sessions(path).sessions.get(normalize_api_url(api_base_url))
        if session:
            token = session.session_token.get_secret_value()
    if not token:
        raise ValueError("Sign in with cruxible login or provide a Cloud API key")
    return {"X-Cruxible-Session": token}
