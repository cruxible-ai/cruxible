"""The Line inbox: what a Line sent to intelligence, and an agent's dispositions of it.

A ``post_inbox`` terminal posts the items its run selected, as they are, into an
operational inbox. Posting is inert: it never touches accepted state. Each item
is its payload (open instance data, canonical JSON as posted) inside a core
envelope this module declares: the Line, Procedure, run and node that posted it,
when, the Captures in its dependency closure, the dedupe key, and the agent's
disposition.

Rule of thumb for authors: propose when the automation can state the belief,
post when it cannot.

The dedupe key is the payload digest, the Line and the posting node: the same
payload from the same terminal of the same Line is one item however often it is
seen, whatever evidence each sighting stood on. A terminal that declares a
``dedupe_key`` names the item fields the key reads instead of the whole payload:
the same values in those fields are one item, whose payload is its first
sighting's. Posting it again creates nothing
new: the item counts the sighting and keeps its evidence (the first sighting
and the most recent ones, bounded), and keeps its status and the agent's
decision. Only a new dedupe key -- a changed payload -- is new work, so a Line
re-reading the same file re-opens nothing. Core does not interpret it.

Dispositions are an agent's, never automatic: ``acknowledged``, ``dismissed``
(with a reason) or ``linked`` (to a proposal or a Subject).
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Literal, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

#: Items one page of ``inbox list`` returns when the request names no limit, and the most.
from cruxible_client.contracts._read_limits import (
    INBOX_LIST_DEFAULT_LIMIT,
    INBOX_LIST_MAX_LIMIT,
)
from cruxible_client.contracts._repr import one_line_repr
from cruxible_client.contracts.canonical import (
    CanonicalValue,
    canonical_bytes,
    normalize_canonical,
)
from cruxible_client.contracts.capture_reads import BodyRestricted
from cruxible_client.contracts.placeholders import NotPlaceholder
from cruxible_client.contracts.read_values import (
    GET_SUMMARY_TEXT_MAX_CHARS,
    ShownValue,
    TruncatedText,
    shown_plain,
    summary_value,
)
from cruxible_client.contracts.temporal import ensure_utc

#: The most items one run posts when its ``post_inbox`` terminal declares no ``max_items``,
#: and the most any terminal may declare.
INBOX_RUN_ITEM_CAP_DEFAULT = 100
INBOX_RUN_ITEM_CAP_MAX = 1_000
#: The most canonical bytes one inbox item may hold, and one run may post in all.
#: A post over either bound is refused whole (``inbox_item_over_budget``).
INBOX_ITEM_MAX_BYTES = 65_536
INBOX_RUN_MAX_BYTES = 1_048_576
#: How many of an item's most recent sightings its envelope keeps, beside its first.
INBOX_RECENT_SIGHTINGS = 5
#: Maximum source Capture digests shown inline per sighting in served inbox responses.
INBOX_SIGHTING_CAPTURES_PREVIEW = 5
#: How many of an item's most recent dispositions a whole-item read returns.
INBOX_RECENT_DISPOSITIONS = 10
#: The longest dismissal reason recorded.
INBOX_REASON_MAX_CHARS = 1_000

#: An item id is ``INB-`` and the 64 hex digits of its dedupe key; a selector may
#: name a unique prefix of at least 12 hex digits.
INBOX_ITEM_ID_PATTERN = r"^INB-[0-9a-f]{64}$"
INBOX_ITEM_SELECTOR_PATTERN = r"^INB-[0-9a-f]{12,64}$"
#: A Subject reference (``kind/id``); the same grammar as ``contracts.write.SUBJECT_REF_PATTERN``,
#: restated so this module stays importable from the contracts package root.
INBOX_SUBJECT_REF_PATTERN = (
    r"^[a-z][a-z0-9_]{0,63}(?:\.[a-z][a-z0-9_]{0,63})*/[^\x00-\x1f\x7f]{1,1024}$"
)
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")

InboxItemStatus: TypeAlias = Literal["unread", "acknowledged", "dismissed", "linked"]


class _StrictInboxModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("inbox timestamps must be timezone-aware")
    return ensure_utc(value)


def _digest(value: str) -> str:
    if not _DIGEST.fullmatch(value):
        raise ValueError("expected a tagged lowercase SHA-256 digest")
    return value


def inbox_item_id(dedupe_key: str) -> str:
    """The served item id for one dedupe key."""

    return "INB-" + _digest(dedupe_key).removeprefix("sha256:")


class InboxLinkProposal(_StrictInboxModel):
    """Link an item to the proposal an agent wrote about it."""

    kind: Literal["proposal"] = "proposal"
    proposal_id: str = Field(min_length=1, max_length=256)


class InboxLinkSubject(_StrictInboxModel):
    """Link an item to a Subject (``kind/id``, or ``kind/<alias or key value>``).

    The daemon records the Subject it resolves to, as ``kind/id``.
    """

    kind: Literal["subject"] = "subject"
    subject: str = Field(pattern=INBOX_SUBJECT_REF_PATTERN)


InboxLinkTarget: TypeAlias = Annotated[
    InboxLinkProposal | InboxLinkSubject, Field(discriminator="kind")
]


class InboxAcknowledged(_StrictInboxModel):
    """An agent saw the item and owes it nothing further."""

    tag: Literal["cruxible-inbox-acknowledged-v1"] = "cruxible-inbox-acknowledged-v1"
    disposition: Literal["acknowledged"] = "acknowledged"
    actor_id: str
    decided_at: datetime
    reason: str | None = Field(
        default=None,
        min_length=1,
        max_length=INBOX_REASON_MAX_CHARS,
        exclude_if=lambda value: value is None,
    )

    _time = field_validator("decided_at")(_utc)


class InboxDismissed(_StrictInboxModel):
    """An agent judged the item needs nothing, and said why."""

    tag: Literal["cruxible-inbox-dismissed-v1"] = "cruxible-inbox-dismissed-v1"
    disposition: Literal["dismissed"] = "dismissed"
    actor_id: str
    decided_at: datetime
    reason: str = Field(min_length=1, max_length=INBOX_REASON_MAX_CHARS)

    _time = field_validator("decided_at")(_utc)


class InboxLinked(_StrictInboxModel):
    """An agent recorded where its judgment of the item lives: a proposal or a Subject."""

    tag: Literal["cruxible-inbox-linked-v1"] = "cruxible-inbox-linked-v1"
    disposition: Literal["linked"] = "linked"
    actor_id: str
    decided_at: datetime
    target: InboxLinkTarget

    _time = field_validator("decided_at")(_utc)


InboxDisposition: TypeAlias = Annotated[
    InboxAcknowledged | InboxDismissed | InboxLinked, Field(discriminator="disposition")
]


class InboxSighting(_StrictInboxModel):
    """One run's posting of an item, and the Captures that item's closure reached in it."""

    tag: Literal["cruxible-inbox-sighting-v1"] = "cruxible-inbox-sighting-v1"
    run_id: str
    posted_at: datetime
    source_capture_digests: tuple[str, ...] = ()
    #: Total source Capture digests when truncated on served reads.
    source_capture_count: int = Field(default=0, ge=0, exclude_if=lambda value: value == 0)
    source_captures_truncated: bool = Field(default=False, exclude_if=lambda value: not value)

    _time = field_validator("posted_at")(_utc)

    @field_validator("source_capture_digests")
    @classmethod
    def _captures(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for item in value:
            _digest(item)
        if value != tuple(sorted(set(value))):
            raise ValueError("source Capture digests are sorted and unique")
        return value


def _sighting_order(sighting: InboxSighting) -> tuple[datetime, str]:
    return sighting.posted_at, sighting.run_id


class InboxItemEnvelope(_StrictInboxModel):
    """The core envelope of one inbox item: everything about it except its payload.

    ``occurrences`` counts every run that posted the item. ``first_sighting`` is
    the earliest of them and ``recent_sightings`` the latest
    (``INBOX_RECENT_SIGHTINGS`` at most, newest first), each with the Captures
    its posting stood on. ``disposition`` is the agent's latest decision, kept
    when the item recurs: a recurring item keeps its status, and
    ``recurred_since_disposition`` counts the sightings after that decision.
    """

    tag: Literal["cruxible-inbox-item-envelope-v1"] = "cruxible-inbox-item-envelope-v1"
    item_id: str = Field(pattern=INBOX_ITEM_ID_PATTERN)
    status: InboxItemStatus
    line: str
    procedure: str
    procedure_artifact_digest: str
    node_id: str
    occurrences: int = Field(ge=1)
    first_sighting: InboxSighting
    recent_sightings: tuple[InboxSighting, ...] = Field(
        min_length=1, max_length=INBOX_RECENT_SIGHTINGS
    )
    dedupe_key: str
    payload_digest: str
    payload_bytes: int = Field(ge=0)
    disposition: InboxDisposition | None = None
    disposition_count: int = Field(default=0, ge=0)
    recurred_since_disposition: int = Field(default=0, ge=0)

    _digests = field_validator("procedure_artifact_digest", "dedupe_key", "payload_digest")(_digest)

    @model_validator(mode="after")
    def _sightings(self) -> InboxItemEnvelope:
        recent = self.recent_sightings
        if list(recent) != sorted(recent, key=_sighting_order, reverse=True):
            raise ValueError("recent sightings are newest first")
        if len(recent) > self.occurrences:
            raise ValueError("an item keeps no more sightings than it had")
        if _sighting_order(self.first_sighting) > _sighting_order(recent[-1]):
            raise ValueError("the first sighting precedes every recent one")
        return self

    @property
    def last_sighting(self) -> InboxSighting:
        return self.recent_sightings[0]


class InboxListEntry(_StrictInboxModel):
    """One listed item: its envelope and a bounded preview of its payload.

    ``payload_preview`` follows the summary-read conventions: a long string is a
    ``TruncatedText``, an object a ``ShownObject``. A payload whose canonical JSON
    runs past the summary bound is shown as a ``TruncatedText`` of that JSON
    text. ``inbox get`` returns the whole payload.
    """

    tag: Literal["cruxible-inbox-list-entry-v1"] = "cruxible-inbox-list-entry-v1"
    item: InboxItemEnvelope
    payload_preview: ShownValue
    #: C14: the item stood on Captures of a restricted kind; its payload holds
    #: values extracted from them, so the preview is withheld (None) from a
    #: reader without ``cruxible_body_read_restricted``.
    withheld: BodyRestricted | None = Field(default=None, exclude_if=lambda value: value is None)


class InboxList(_StrictInboxModel):
    """One page of inbox items, most recently posted first."""

    tag: Literal["cruxible-inbox-list-v1"] = "cruxible-inbox-list-v1"
    line_filter: str | None = None
    status_filter: InboxItemStatus | None = None
    entries: tuple[InboxListEntry, ...]
    truncated: bool = False
    next_cursor: str | None = None


class InboxItem(_StrictInboxModel):
    """One inbox item whole: envelope, the payload exactly as posted, and its latest decisions.

    ``recent_dispositions`` holds the latest ``INBOX_RECENT_DISPOSITIONS``,
    newest first; the envelope's ``disposition_count`` says how many there
    were in all, and the inbox journal keeps every one.
    """

    tag: Literal["cruxible-inbox-item-v1"] = "cruxible-inbox-item-v1"
    item: InboxItemEnvelope
    #: None when ``withheld``: values extracted from restricted Captures (C14).
    payload: object
    withheld: BodyRestricted | None = Field(default=None, exclude_if=lambda value: value is None)
    recent_dispositions: tuple[InboxDisposition, ...] = Field(
        default=(), max_length=INBOX_RECENT_DISPOSITIONS
    )

    @field_validator("payload", mode="before")
    @classmethod
    def _payload(cls, value: object) -> CanonicalValue:
        return normalize_canonical(value)

    def __str__(self) -> str:
        """The item as ``cruxible inbox get`` prints it; ``repr()`` is its first line."""

        from cruxible_client.contracts.text_display import inbox_item_lines

        return "\n".join(inbox_item_lines(self))

    __repr__ = one_line_repr


class InboxAckRequest(_StrictInboxModel):
    tag: Literal["cruxible-inbox-ack-request-v1"] = "cruxible-inbox-ack-request-v1"
    reason: Annotated[str, NotPlaceholder] | None = Field(
        default=None, min_length=1, max_length=INBOX_REASON_MAX_CHARS
    )


class InboxDismissRequest(_StrictInboxModel):
    tag: Literal["cruxible-inbox-dismiss-request-v1"] = "cruxible-inbox-dismiss-request-v1"
    reason: Annotated[str, NotPlaceholder] = Field(min_length=1, max_length=INBOX_REASON_MAX_CHARS)


class InboxLinkRequest(_StrictInboxModel):
    tag: Literal["cruxible-inbox-link-request-v1"] = "cruxible-inbox-link-request-v1"
    target: InboxLinkTarget


class InboxDispositionResult(_StrictInboxModel):
    """The item after a disposition. ``recorded`` is false when it repeated the current one."""

    tag: Literal["cruxible-inbox-disposition-result-v1"] = "cruxible-inbox-disposition-result-v1"
    item: InboxItemEnvelope
    recorded: bool

    def __str__(self) -> str:
        """The item's row after the disposition, as the CLI prints it; ``repr()`` too."""

        from cruxible_client.contracts.text_display import inbox_disposition_line

        return inbox_disposition_line(self)

    def __repr__(self) -> str:
        return str(self)


#: The most characters a compact inbox row's title takes.
INBOX_ROW_TITLE_MAX_CHARS = 80
#: Payload keys a compact row's title is read from, first present wins.
_TITLE_KEYS = ("title", "name", "summary", "subject", "id")


class InboxRow(_StrictInboxModel):
    """One inbox item as a list shows it by default: what it is, and how often seen.

    ``kind`` is the terminal (Procedure node) that posted it; ``title`` a
    one-line reading of its payload (a ``title``, ``name``, ``summary``,
    ``subject`` or ``id`` field, else its fields as ``name=value`` pairs, else
    its canonical JSON), cut to ``INBOX_ROW_TITLE_MAX_CHARS``. ``inbox get`` returns every field.
    """

    tag: Literal["cruxible-inbox-row-v1"] = "cruxible-inbox-row-v1"
    item_id: str = Field(pattern=INBOX_ITEM_ID_PATTERN)
    line: str
    kind: str
    title: str
    status: InboxItemStatus
    seen: int = Field(ge=1)


class InboxRows(_StrictInboxModel):
    """One page of inbox items as compact rows, most recently posted first."""

    tag: Literal["cruxible-inbox-rows-v1"] = "cruxible-inbox-rows-v1"
    line_filter: str | None = None
    status_filter: InboxItemStatus | None = None
    rows: tuple[InboxRow, ...]
    truncated: bool = False
    next_cursor: str | None = None


def _leading_members(text: str) -> dict[str, object]:
    """The complete top-level members at the head of a cut object's canonical JSON."""

    import json

    decoder = json.JSONDecoder()
    members: dict[str, object] = {}
    index = 1
    while index < len(text):
        try:
            key, index = decoder.raw_decode(text, index)
            if not isinstance(key, str) or text[index : index + 1] != ":":
                break
            value, index = decoder.raw_decode(text, index + 1)
        except ValueError:
            break
        members[key] = value
        if text[index : index + 1] != ",":
            break
        index += 1
    return members


def _title_scalar(value: object) -> str:
    return value if isinstance(value, str) else canonical_bytes(value).decode("utf-8")


def _row_title(entry: InboxListEntry) -> str:
    if entry.withheld is not None:
        return "(withheld)"
    preview: object = entry.payload_preview
    fields: dict[str, object] | None = None
    if isinstance(preview, TruncatedText):
        # A payload past the summary bound is its cut canonical JSON: an object's
        # leading members still read as fields.
        fields = _leading_members(preview.preview) if preview.preview.startswith("{") else None
        text = preview.preview if not fields else ""
    else:
        plain = shown_plain(preview)
        if isinstance(plain, dict):
            fields = plain
        text = "" if fields else _title_scalar(plain)
    if fields:
        chosen = next((fields[key] for key in _TITLE_KEYS if key in fields), None)
        text = (
            # Without a title field, the fields read as ``name=value`` pairs.
            " ".join(f"{key}={_title_scalar(value)}" for key, value in fields.items())
            if chosen is None
            else _title_scalar(chosen)
        )
    text = " ".join(text.split())
    if len(text) > INBOX_ROW_TITLE_MAX_CHARS:
        text = text[: INBOX_ROW_TITLE_MAX_CHARS - 1] + "…"
    return text


def compact_inbox_list(page: InboxList) -> InboxRows:
    """A listing as compact rows: id, Line, kind, title, status and seen count."""

    return InboxRows(
        line_filter=page.line_filter,
        status_filter=page.status_filter,
        rows=tuple(
            InboxRow(
                item_id=entry.item.item_id,
                line=entry.item.line,
                kind=entry.item.node_id,
                title=_row_title(entry),
                status=entry.item.status,
                seen=entry.item.occurrences,
            )
            for entry in page.entries
        ),
        truncated=page.truncated,
        next_cursor=page.next_cursor,
    )


def inbox_payload_preview(payload: CanonicalValue) -> ShownValue:
    """A payload as a list shows it: bounded, never mistakable for the payload.

    Within the summary bound the payload is shown the way a summary shows any
    value (an object wrapped whole). Past it, the payload's canonical JSON text
    is cut to a ``TruncatedText``.
    """

    text = canonical_bytes(payload).decode("utf-8")
    if len(text) > GET_SUMMARY_TEXT_MAX_CHARS:
        return TruncatedText(
            truncated=True, preview=text[:GET_SUMMARY_TEXT_MAX_CHARS], length=len(text)
        )
    return summary_value(payload)


__all__ = [
    "INBOX_ITEM_ID_PATTERN",
    "INBOX_ROW_TITLE_MAX_CHARS",
    "InboxRow",
    "InboxRows",
    "compact_inbox_list",
    "INBOX_ITEM_MAX_BYTES",
    "INBOX_RUN_MAX_BYTES",
    "INBOX_ITEM_SELECTOR_PATTERN",
    "INBOX_LIST_DEFAULT_LIMIT",
    "INBOX_LIST_MAX_LIMIT",
    "INBOX_REASON_MAX_CHARS",
    "INBOX_RECENT_DISPOSITIONS",
    "INBOX_RECENT_SIGHTINGS",
    "INBOX_SIGHTING_CAPTURES_PREVIEW",
    "INBOX_RUN_ITEM_CAP_DEFAULT",
    "INBOX_RUN_ITEM_CAP_MAX",
    "INBOX_SUBJECT_REF_PATTERN",
    "InboxAcknowledged",
    "InboxAckRequest",
    "InboxDismissRequest",
    "InboxDismissed",
    "InboxDisposition",
    "InboxDispositionResult",
    "InboxItem",
    "InboxItemEnvelope",
    "InboxItemStatus",
    "InboxLinkProposal",
    "InboxLinkRequest",
    "InboxLinkSubject",
    "InboxLinkTarget",
    "InboxLinked",
    "InboxList",
    "InboxListEntry",
    "InboxSighting",
    "inbox_item_id",
    "inbox_payload_preview",
]
