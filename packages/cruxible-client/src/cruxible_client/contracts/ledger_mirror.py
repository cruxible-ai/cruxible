"""The grammar of a ledger mirror URL, and the two refusals it can produce.

Client-side because the descriptor is: `Descriptor.mirror_url` validates
through this function, so a URL that could never be pushed to cannot be written
into an instance in the first place, and every door -- init, `ledger set-mirror`,
a hand-edited descriptor a daemon reopens -- refuses it identically.
"""

from __future__ import annotations

import re
from typing import Final
from urllib.parse import urlsplit

from cruxible_client.contracts.errors import FormatError

MIRROR_URL_MAX_LENGTH: Final = 2048

LEDGER_MIRROR_CREDENTIAL_ENV: Final = "CRUXIBLE_MIRROR_TOKEN"
"""The one place a mirror credential is read from: the daemon's own environment.

Named rather than discovered. It is used as the HTTP Basic password under the
``x-access-token`` username, which is what every hosted Git forge accepts for a
scoped token, and it is never written to configuration of any kind.
"""

# Every host and userinfo class forbids a LEADING dash, not just the whole
# string: `ssh://-oProxyCommand@host/x` puts the dash where the transport reads
# its own arguments, and a check on the string's first character never sees it.
# Git blocks such a hostname itself, so this is defence in depth -- but the
# allowlist promises that a dash never reaches an argument slot, and a promise a
# reader relies on has to be the one the code keeps.
_HTTPS_RE: Final = re.compile(
    r"^https://[A-Za-z0-9._~@][A-Za-z0-9._~@-]*(?::[0-9]{1,5})?(?:/[^\s]*)?$"
)
_SSH_RE: Final = re.compile(
    r"^ssh://(?:[A-Za-z0-9._~+][A-Za-z0-9._~+-]*@)?[A-Za-z0-9._~][A-Za-z0-9._~-]*"
    r"(?::[0-9]{1,5})?(?:/[^\s]*)?$"
)
_SCP_RE: Final = re.compile(
    r"^[A-Za-z0-9._~+][A-Za-z0-9._~+-]*@[A-Za-z0-9._~][A-Za-z0-9._~-]*:[^\s]+$"
)
_FILE_RE: Final = re.compile(r"^file:///[^\s]*$")
_ABSOLUTE_PATH_RE: Final = re.compile(r"^/[^\s:]*$")


class LedgerMirrorUrlInvalid(FormatError):
    """A proposed mirror URL is not a transport this daemon will push to."""

    error_code = "cruxible.ledger.mirror_url_invalid"

    def __init__(self, detail: str) -> None:
        self.repair_commands = ("cruxible ledger set-mirror <url>",)
        super().__init__(f"{self.error_code}: {detail}")


class LedgerMirrorUnset(FormatError):
    """This instance publishes its ledger nowhere, so there is no URL to print."""

    error_code = "cruxible.ledger.mirror_unset"

    def __init__(self) -> None:
        self.repair_commands = ("cruxible ledger set-mirror <url>",)
        super().__init__(
            f"{self.error_code}: this instance has no ledger mirror; set one with "
            "`cruxible ledger set-mirror <url>`"
        )


def validate_mirror_url(
    value: str,
    *,
    allow_local: bool = False,
    allow_legacy_port: bool = False,
) -> str:
    """Refuse anything but a plain, credential-free remote a daemon may push to.

    An allowlist rather than a deny-list, because a Git remote is not merely an
    address: ``ext::`` hands Git a shell command to run, and a leading dash
    reaches ``git push`` as an option rather than a URL. Both are code execution
    in the daemon, reachable by whoever may write operational configuration.
    HTTPS and SSH are allowed by default. Allow the local grammar or pre-0.8.3
    out-of-range HTTPS ports only for reading old descriptors or with a separate
    daemon destination check.

    HTTPS carrying userinfo is refused rather than accepted-and-stripped. A URL
    with a token in it is a secret that has already been written down, and
    ``orient`` prints this string back to anyone who may read the
    instance. Plain HTTP is refused for the same reason: the credential the
    daemon supplies would cross the wire in the clear.
    """

    if value != value.strip() or not value:
        raise LedgerMirrorUrlInvalid("mirror URL must be nonblank and already normalized")
    if len(value) > MIRROR_URL_MAX_LENGTH:
        raise LedgerMirrorUrlInvalid(f"mirror URL exceeds {MIRROR_URL_MAX_LENGTH} characters")
    if any(character.isspace() or ord(character) < 0x20 for character in value):
        raise LedgerMirrorUrlInvalid("mirror URL must not contain whitespace or controls")
    if value.startswith("-"):
        raise LedgerMirrorUrlInvalid("mirror URL must not begin with an option dash")
    if value.startswith("http://"):
        raise LedgerMirrorUrlInvalid(
            "mirror URL must be https or ssh; plain http would send the "
            "daemon's credential in the clear"
        )
    if _HTTPS_RE.fullmatch(value) is not None:
        if "@" in value:
            raise LedgerMirrorUrlInvalid(
                "mirror URL must not embed credentials; the daemon reads its token from "
                f"{LEDGER_MIRROR_CREDENTIAL_ENV}"
            )
        if not allow_legacy_port:
            try:
                urlsplit(value).port
            except ValueError:
                raise LedgerMirrorUrlInvalid("invalid HTTPS mirror port") from None
        return value
    if _SSH_RE.fullmatch(value) is not None or _SCP_RE.fullmatch(value) is not None:
        # Only the USERINFO may not carry a colon. Splitting the whole authority
        # on it would read the port in `ssh://host:22/x` as a password and
        # refuse a remote that carries no credential at all.
        authority = value.removeprefix("ssh://").split("/")[0]
        userinfo, separator, _host = authority.rpartition("@")
        if authority.count("@") > 1 or (separator and ":" in userinfo):
            raise LedgerMirrorUrlInvalid(
                "mirror URL must not embed credentials; SSH authenticates as the daemon itself"
            )
        return value
    if _FILE_RE.fullmatch(value) is not None or _ABSOLUTE_PATH_RE.fullmatch(value) is not None:
        if not allow_local:
            raise LedgerMirrorUrlInvalid(
                "local mirrors are disabled by default; use an HTTPS or SSH remote"
            )
        if ".." in value.split("/"):
            raise LedgerMirrorUrlInvalid("local mirror path must not traverse upwards")
        return value
    raise LedgerMirrorUrlInvalid("mirror URL must be https://, ssh:// or user@host:path")


__all__ = [
    "LEDGER_MIRROR_CREDENTIAL_ENV",
    "MIRROR_URL_MAX_LENGTH",
    "LedgerMirrorUnset",
    "LedgerMirrorUrlInvalid",
    "validate_mirror_url",
]
