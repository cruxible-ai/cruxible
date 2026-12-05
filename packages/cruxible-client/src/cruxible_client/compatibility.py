"""One client/daemon compatibility law.

The credential-free ``/version`` probe reports the daemon's package version and
its authoring contract snapshot digest. The law:

- same digest: every call proceeds;
- different digest, same ``major.minor`` release series (a 0.5.0 client and a
  0.5.1 daemon): reads proceed, and the transport refuses every write with
  :class:`IncompatibleDaemonVersion` before sending it;
- different series, or no digest reported: the probe refuses outright.

Patch releases keep the read wire compatible; the authoring snapshot pins what
a write may send, so only writes need it to match.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from cruxible_client import __version__
from cruxible_client.contracts.authoring.snapshot_digest import (
    AUTHORING_SDK_CONTRACT_SNAPSHOT_DIGEST,
)

if TYPE_CHECKING:
    from cruxible_client.authoring.sdk_types import IncompatibleDaemonVersion


class _VersionProbe(Protocol):
    def _version_info(self) -> tuple[str, str | None]: ...


#: Development escape hatch: set to 1 to talk to a daemon whose contract differs.
SKIP_VERSION_CHECK_ENV = "CRUXIBLE_SKIP_VERSION_CHECK"
#: Non-secret `/version` probe payload forwarded once from `cruxible python` to its child.
PROBED_VERSION_ENV = "_CRUXIBLE_PROBED_VERSION"

_SERIES = re.compile(r"^(\d+)\.(\d+)(?:\D|$)")


def _release_series(version: str) -> tuple[int, int] | None:
    match = _SERIES.match(version.strip())
    return None if match is None else (int(match.group(1)), int(match.group(2)))


def parse_version_payload(payload: Mapping[str, Any]) -> tuple[str, str | None] | None:
    """Extract ``(version, sdk_contract_snapshot_digest)`` from a ``/version`` JSON body."""

    version = payload.get("version")
    if not isinstance(version, str):
        return None
    snapshot_digest = payload.get("sdk_contract_snapshot_digest")
    return version, snapshot_digest if isinstance(snapshot_digest, str) else None


def _normalize_transport_label(label: str | None) -> str | None:
    if not label:
        return None
    if label.startswith("unix:"):
        raw_path = label.removeprefix("unix:")
        try:
            return "unix:" + str(Path(raw_path).expanduser().resolve(strict=False))
        except (OSError, RuntimeError):
            return label
    return label.rstrip("/")


def format_transport_label(
    *, server_url: str | None = None, server_socket: str | None = None
) -> str | None:
    """Canonical transport identifier matching ``_daemon_label(client)``."""

    if server_socket:
        return _normalize_transport_label(f"unix:{server_socket}")
    if server_url:
        return _normalize_transport_label(server_url)
    return None


def encode_probed_version_env(
    payload: Mapping[str, Any],
    *,
    server_url: str | None = None,
    server_socket: str | None = None,
) -> str | None:
    """Encode a non-secret ``/version`` probe for one-shot reuse by a child SDK process."""

    parsed = parse_version_payload(payload)
    transport = format_transport_label(server_url=server_url, server_socket=server_socket)
    if parsed is None or transport is None:
        return None
    version, digest = parsed
    return json.dumps(
        {
            "transport": transport,
            "version": version,
            "sdk_contract_snapshot_digest": digest,
        },
        separators=(",", ":"),
    )


def _consume_probed_version_env(client: object) -> tuple[str, str | None] | None:
    raw = os.environ.get(PROBED_VERSION_ENV)
    if not raw:
        return None
    client_label = _normalize_transport_label(_daemon_label(client))
    if client_label is None:
        return None
    try:
        decoded = json.loads(raw)
    except ValueError:
        os.environ.pop(PROBED_VERSION_ENV, None)
        return None
    if not isinstance(decoded, dict):
        os.environ.pop(PROBED_VERSION_ENV, None)
        return None
    env_label = _normalize_transport_label(
        decoded.get("transport") if isinstance(decoded.get("transport"), str) else None
    )
    if env_label != client_label:
        return None
    os.environ.pop(PROBED_VERSION_ENV, None)
    return parse_version_payload(decoded)


def check_daemon_compatibility(
    client: _VersionProbe,
    *,
    version_payload: Mapping[str, Any] | None = None,
    version_info: tuple[str, str | None] | None = None,
) -> None:
    """Probe ``/version`` once and apply the compatibility law.

    When the caller (such as CLI daemon discovery or ``cruxible python``)
    already received a ``200`` JSON payload from ``GET /version`` on this same
    transport, passing ``version_payload`` (or ``version_info``) avoids a
    duplicate identical ``GET /version`` request.

    Refuses when the daemon is in another ``major.minor`` series or reports no
    authoring digest. Within one series a differing digest is recorded on the
    client, whose transport then refuses writes (never reads) before sending
    them. ``CRUXIBLE_SKIP_VERSION_CHECK=1`` skips it (development only).
    """

    if os.environ.get(SKIP_VERSION_CHECK_ENV, "").strip().lower() in {"1", "true", "yes", "on"}:
        return
    resolved = version_info
    if resolved is None and version_payload is not None:
        resolved = parse_version_payload(version_payload)
    if resolved is None:
        resolved = _consume_probed_version_env(client)
    daemon_version, daemon_digest = resolved if resolved is not None else client._version_info()
    expected = AUTHORING_SDK_CONTRACT_SNAPSHOT_DIGEST
    if daemon_digest == expected:
        _record_write_refusal(client, None)
        return
    series = _release_series(__version__)
    reads_compatible = (
        daemon_digest is not None
        and series is not None
        and series == _release_series(daemon_version)
    )
    from cruxible_client.authoring.sdk_types import IncompatibleDaemonVersion

    refusal = IncompatibleDaemonVersion(
        client_version=__version__,
        daemon_version=daemon_version,
        expected_snapshot_digest=expected,
        actual_snapshot_digest=daemon_digest if daemon_digest is not None else "missing",
        daemon_label=_daemon_label(client),
        reads_compatible=reads_compatible,
    )
    if not reads_compatible:
        raise refusal
    _record_write_refusal(client, refusal)


def require_authoring_compatibility(client: object) -> None:
    """Raise the recorded write refusal, for a caller about to act locally first.

    The transport already refuses each write before sending it; a command that
    generates keys or writes files before its first write calls this so a
    refused write leaves nothing behind.
    """

    refusal = getattr(getattr(client, "_client", None), "write_refusal", None)
    if refusal is None:
        return
    from cruxible_client.authoring.sdk_types import IncompatibleDaemonVersion

    if isinstance(refusal, IncompatibleDaemonVersion):
        raise refusal


def _record_write_refusal(client: object, refusal: IncompatibleDaemonVersion | None) -> None:
    transport = getattr(client, "_client", None)
    if transport is not None and hasattr(transport, "write_refusal"):
        transport.write_refusal = refusal


def _daemon_label(client: object) -> str | None:
    """Where the daemon is (``unix:<socket>`` or its URL), when the client knows."""

    target = getattr(getattr(client, "_client", None), "_target", None)
    return target if isinstance(target, str) else None


__all__ = [
    "PROBED_VERSION_ENV",
    "SKIP_VERSION_CHECK_ENV",
    "check_daemon_compatibility",
    "encode_probed_version_env",
    "format_transport_label",
    "parse_version_payload",
    "require_authoring_compatibility",
]
