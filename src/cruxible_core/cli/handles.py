"""Short handles in human CLI text; ``--full-ids`` and ``--json`` keep every id whole.

Human CLI output names ids by a 12-hex-character handle: a generation by the
first 12 hex of its Git OID, ``CLM-`` / ``RUN-`` / ``RBR-`` / ``AIT-`` /
``CAP-`` / ``INB-`` ids by their prefix and 12 hex (selectors take ``CLM-``,
``RUN-``, ``AIT-``, ``CAP-`` and ``INB-`` handles back; ``RBR-`` is display
only), and a ``sha256:`` digest the caller names (a proposal id, a candidate or
content digest) by its first 12 hex. :func:`human_text` shortens rendered text;
only a command that takes :func:`full_ids_option` shows handles, and it prints
whole ids under ``--full-ids``. JSON output never passes through here.

Kept whole on purpose, because a later command compares or parses them
exactly: any ``sha256:`` digest the caller does not name (a Capture digest, a
qualified ``Capture:sha256:...`` reference), the value after
``--candidate-digest``, ``--capture-digest``, ``--cursor``,
``--since-result-digest``, ``--claim`` and ``--attestation-claim-id``, a
review's ``Candidate:`` line (the pin ``proposal approve --candidate-digest``
compares), a quoted JSON payload (``write - <<< '{...}'``), and hex inside refs
and paths (``refs/proposals/.../intent-<hex>``). Commands that send a Claim id
(``retire``, ``rebind``, ``--based-on``, ``claim attest``, ``prediction``) take
a ``CLM-`` handle back.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from typing import Any, TypeVar

import click

#: Hex characters of an id that human CLI text shows.
HANDLE_HEX = 12

_HANDLES_META = "cruxible.handles"
_FULL_IDS_META = "cruxible.full_ids"

# Spans printed as they are: flag values a command compares exactly, the
# candidate pin, quoted JSON payloads, quoted evidence lines, evidence values
# and rationales, and cited/note section pointers (whose headings follow '#').
_KEEP = re.compile(
    r"(?:--(?:candidate-digest|capture-digest|cursor|since-result-digest"
    r"|attestation-claim-id)[ =]|Candidate: )\S+"
    r"|'[{\[](?:[^']|'\"'\"')*'"
    r"|^  \| [^\n]*"
    r"|^(?:cited|note) [^\n]*"
    r"|^(?:value|rationale): [^\n]*",
    re.MULTILINE,
)
# A whole Git OID (40 hex, or 64 in a sha256 repository) standing alone: not
# inside a ref, path, commit range (A..B), word or qualified reference.
_GIT_OID = re.compile(r"(?<![\w:/.-])(?P<hex>[0-9a-f]{40}(?:[0-9a-f]{24})?)(?![\w/.-])")
_SHA256 = re.compile(r"sha256:[0-9a-f]{64}")
# Prefixed ids longer than their handle.
_PREFIXED = re.compile(
    r"(?<![\w/-])(?P<prefix>CLM|RUN|RBR|AIT|CAP|INB)-(?P<hex>[0-9a-f]{"
    + str(HANDLE_HEX + 1)
    + r",})(?![0-9a-f])"
)

F = TypeVar("F", bound=Callable[..., Any])


def short_digest(digest: str) -> str:
    """``sha256:<hex>`` as its first 12 hex characters; anything else as given."""

    if digest.startswith("sha256:"):
        return digest[7 : 7 + HANDLE_HEX]
    return digest


def _shorten(text: str, named: re.Pattern[str] | None) -> str:
    if named is not None:
        text = named.sub(lambda match: short_digest(match.group()), text)
    text = _GIT_OID.sub(lambda match: match.group("hex")[:HANDLE_HEX], text)
    return _PREFIXED.sub(
        lambda match: f"{match.group('prefix')}-{match.group('hex')[:HANDLE_HEX]}", text
    )


def short_handles(text: str, digests: Iterable[str | None] = ()) -> str:
    """``text`` with Git OIDs, prefixed ids and the named ``digests`` as 12-hex handles."""

    wanted = sorted(
        {digest for digest in digests if isinstance(digest, str) and _SHA256.fullmatch(digest)}
    )
    # A named digest standing alone, not inside a qualified reference or a path.
    named = (
        re.compile(r"(?<![\w:/.-])(?:" + "|".join(map(re.escape, wanted)) + r")(?![0-9a-f])")
        if wanted
        else None
    )
    parts: list[str] = []
    last = 0
    for match in _KEEP.finditer(text):
        parts.append(_shorten(text[last : match.start()], named))
        parts.append(match.group())
        last = match.end()
    parts.append(_shorten(text[last:], named))
    return "".join(parts)


def handles_shown() -> bool:
    """Whether the running command uses compact human-readable IDs."""

    ctx = click.get_current_context(silent=True)
    return bool(ctx is not None and ctx.meta.get(_HANDLES_META) and not full_ids_requested())


def full_ids_requested() -> bool:
    """Request full IDs from the daemon for JSON as well as explicit ``--full-ids``."""

    ctx = click.get_current_context(silent=True)
    return bool(ctx is not None and (ctx.meta.get(_FULL_IDS_META) or ctx.params.get("output_json")))


def human_text(text: str, digests: Iterable[str | None] = ()) -> str:
    """``text`` as human CLI output prints it: handles where the command shows them.

    A command that does not take ``--full-ids`` prints ``text`` unchanged.
    """

    return short_handles(text, digests) if handles_shown() else text


def echo_human(text: str = "", *, digests: Iterable[str | None] = (), **kwargs: Any) -> None:
    """``click.echo`` of :func:`human_text`."""

    click.echo(human_text(text, digests), **kwargs)


def _remember_full_ids(ctx: click.Context, _param: click.Parameter, value: bool) -> bool:
    ctx.meta[_HANDLES_META] = True
    if value:
        ctx.meta[_FULL_IDS_META] = True
    return value


def full_ids_option(function: F) -> F:
    """``--full-ids``: print whole ids and digests instead of 12-hex handles."""

    return click.option(
        "--full-ids",
        is_flag=True,
        expose_value=False,
        callback=_remember_full_ids,
        help="Print whole ids and digests instead of 12-hex handles (--json is always whole).",
    )(function)
