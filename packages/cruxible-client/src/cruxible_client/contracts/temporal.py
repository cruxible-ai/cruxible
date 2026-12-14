"""Shared UTC datetime helpers."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

ISO_8601_FORMAT_HINT = "expected ISO 8601 datetime or date, e.g. 2026-08-05T14:30:00Z or 2026-08-05"
"""Self-correcting format guidance echoed by every datetime rejection.

A rejection that only says the value was invalid teaches nothing: the caller
resubmits another guess in the same wrong shape. Every datetime validation
surface (HTTP request validation, runtime API argument checks) appends this
hint so one failed call carries both the accepted format and a copyable
example.
"""

_MAX_ECHOED_VALUE_CHARS = 60


def utc_now() -> datetime:
    """Return a timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def ensure_utc(value: datetime) -> datetime:
    """Normalize to timezone-aware UTC. Treat naive datetimes as UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def parse_datetime(value: str | datetime | None) -> datetime | None:
    """Parse datetime-like input and normalize to UTC."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return ensure_utc(value)
    normalized = value.replace("Z", "+00:00")
    return ensure_utc(datetime.fromisoformat(normalized))


def temporal_value_text(value: object) -> str | None:
    """A ``datetime.date`` or ``datetime.datetime`` as a date or datetime field holds it.

    ``YYYY-MM-DD`` for a date; an ISO-8601 instant in UTC for a datetime (a
    naive one reads as UTC). ``None`` for anything else.
    """

    if isinstance(value, datetime):
        return format_datetime(value)
    if isinstance(value, date):
        return value.isoformat()
    return None


def format_datetime(value: datetime | None) -> str | None:
    """Serialize as ISO-8601 UTC using +00:00."""
    if value is None:
        return None
    return ensure_utc(value).isoformat()


def is_expired(value: str | datetime | None, *, now: datetime | None = None) -> bool:
    """Return True if value is before now.

    Invalid strings are treated as not expired to preserve policy-expiry
    compatibility.
    """
    if value is None:
        return False
    try:
        expiry = parse_datetime(value)
    except ValueError:
        return False
    if expiry is None:
        return False
    return expiry < ensure_utc(now or utc_now())


def is_effective(
    *,
    effective_from: str | datetime | None = None,
    effective_until: str | datetime | None = None,
    now: datetime | None = None,
) -> bool:
    """Return True when now is within [effective_from, effective_until)."""
    current = ensure_utc(now or utc_now())
    start = parse_datetime(effective_from)
    end = parse_datetime(effective_until)
    if start is not None and start > current:
        return False
    if end is not None and end <= current:
        return False
    return True


_ISO_8601_DURATION = re.compile(
    r"P(?:(?P<weeks>[0-9]+)W|(?:(?P<days>[0-9]+)D)?"
    r"(?:T(?:(?P<hours>[0-9]+)H)?(?:(?P<minutes>[0-9]+)M)?"
    r"(?:(?P<seconds>[0-9]+)(?:\.(?P<fraction>[0-9]{1,6}))?S)?)?)"
)

ISO_8601_DURATION_HINT = (
    "use a nonnegative ISO-8601 duration with weeks, days, hours, minutes or seconds "
    "(for example P30D, P7D or PT12H)"
)


def parse_iso_duration_microseconds(value: str) -> int:
    """An ISO-8601 duration (``P30D``, ``PT12H``, ``P1W``) in whole microseconds.

    Weeks, days, hours, minutes and seconds (with up to six fractional digits)
    only: months and years have no fixed length. Raises ``ValueError`` naming
    the accepted shape.
    """

    match = _ISO_8601_DURATION.fullmatch(value)
    time_parts = ("hours", "minutes", "seconds")
    if match is None or not any(
        match.group(key) is not None for key in ("weeks", "days", *time_parts)
    ):
        raise ValueError(ISO_8601_DURATION_HINT)
    if "T" in value and not any(match.group(key) is not None for key in time_parts):
        raise ValueError("the ISO-8601 time section must contain a duration component")
    fraction = match.group("fraction") or ""
    return (
        int(match.group("weeks") or 0) * 604_800_000_000
        + int(match.group("days") or 0) * 86_400_000_000
        + int(match.group("hours") or 0) * 3_600_000_000
        + int(match.group("minutes") or 0) * 60_000_000
        + int(match.group("seconds") or 0) * 1_000_000
        + int(fraction.ljust(6, "0") or 0)
    )


def format_iso_duration_microseconds(microseconds: int) -> str:
    """Whole microseconds as the compact ISO-8601 seconds duration that parses back to them.

    ``120_000_000`` is ``PT120S`` and ``1_500_000`` is ``PT1.5S``: integer
    arithmetic, no trailing fractional zeros, so the text is display only and
    ``parse_iso_duration_microseconds`` returns the same value.
    """

    if microseconds < 0:
        raise ValueError("an ISO-8601 duration is nonnegative")
    seconds, fraction = divmod(microseconds, 1_000_000)
    tail = f".{fraction:06d}".rstrip("0") if fraction else ""
    return f"PT{seconds}{tail}S"


VALIDITY_SPAN_HINT = "give a span such as 36h, 90d, 12w, 1y (365 days) or an ISO-8601 P90D"
_SHORT_SPAN = re.compile(r"^([0-9]{1,9})([hdwy])$", re.IGNORECASE)
_SHORT_SPAN_SECONDS = {"h": 3_600, "d": 86_400, "w": 604_800, "y": 365 * 86_400}


def parse_validity_span(value: str) -> timedelta:
    """A validity span: ``36h``, ``90d``, ``12w``, ``1y`` (365 days) or ``P90D``.

    The one spelling of a relative expiry, shared by ``line grant --expires``
    and a ProcedureMandate's ``expires``. Raises ``ValueError`` for any other
    text and for a span that is not longer than zero.
    """

    text = value.strip()
    short = _SHORT_SPAN.fullmatch(text)
    try:
        if short is not None:
            span = timedelta(seconds=int(short.group(1)) * _SHORT_SPAN_SECONDS[short[2].lower()])
        elif text.startswith("P"):
            span = timedelta(microseconds=parse_iso_duration_microseconds(text))
        else:
            raise ValueError(f"{text!r} is no span; {VALIDITY_SPAN_HINT}")
    except OverflowError:
        raise ValueError(f"{text!r} is longer than any instant can reach") from None
    if span <= timedelta(0):
        raise ValueError(f"{text!r} is no span longer than zero; {VALIDITY_SPAN_HINT}")
    return span


def resolve_mandate_validity_window(
    *,
    intent_time: datetime,
    valid_from: datetime | None = None,
    expires: str | None = None,
    expires_at: datetime | None = None,
) -> tuple[datetime, datetime]:
    """Resolve authored Mandate validity into concrete UTC ``(valid_from, expires_at)``.

    Shared by daemon authoring lowering and SDK grant/resolved-output previews:
    an omitted ``valid_from`` defaults to ``intent_time``, and ``expires`` counts
    its :func:`parse_validity_span` duration from ``valid_from``.
    """

    eff_valid_from = ensure_utc(valid_from if valid_from is not None else intent_time)
    if expires is not None and expires_at is not None:
        raise ValueError("give expires_at or expires, not both")
    if expires is not None:
        span = parse_validity_span(expires)
        try:
            eff_expires_at = eff_valid_from + span
        except OverflowError:
            raise ValueError(f"{expires!r} is longer than any instant can reach") from None
        return eff_valid_from, eff_expires_at
    if expires_at is not None:
        return eff_valid_from, ensure_utc(expires_at)
    raise ValueError("give expires_at (an instant) or expires (a span)")


__all__ = [
    "ISO_8601_DURATION_HINT",
    "ISO_8601_FORMAT_HINT",
    "VALIDITY_SPAN_HINT",
    "ensure_utc",
    "format_datetime",
    "format_iso_duration_microseconds",
    "is_effective",
    "is_expired",
    "parse_datetime",
    "parse_iso_duration_microseconds",
    "parse_validity_span",
    "resolve_mandate_validity_window",
    "temporal_value_text",
    "utc_now",
]
