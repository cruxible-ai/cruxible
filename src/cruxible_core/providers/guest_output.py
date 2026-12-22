"""Bound untrusted wire bytes and structure before invoking the runtime parser."""

from __future__ import annotations

import hashlib
import json
import zlib

from cruxible_client.contracts.isolated_execution import ExecutionResult
from cruxible_core.providers.provider_process_leases import ProviderLocalRuntimeRefused
from cruxible_core.providers.provider_runtime_contract import (
    ProviderRuntimeResultEnvelope,
)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("ambiguous guest object")
    return fields


def _preflight(raw: bytes) -> None:
    # Count separators outside quoted strings. Malformed structure fails here
    # or in the ordinary runtime schema parser, after allocation is bounded.
    depth = items = 0
    quoted = escaped = False
    for char in raw:
        if quoted:
            if escaped:
                escaped = False
            elif char == 92:
                escaped = True
            elif char == 34:
                quoted = False
        elif char == 34:
            quoted = True
        elif char in (91, 123):
            depth += 1
            items += 1
        elif char in (93, 125):
            depth -= 1
        elif char == 44:
            items += 1
        if not 0 <= depth <= 48 or items > 16384:
            raise ValueError
    if quoted or depth:
        raise ValueError


def guest_envelope(
    result: ExecutionResult, *, run_id: str, limit: int, stderr_limit: int
) -> ProviderRuntimeResultEnvelope:
    raw = result.envelope
    limit = min(limit, 16777216)
    if len(raw) > limit or len(result.stderr) > min(65536, stderr_limit):
        raise ProviderLocalRuntimeRefused("budget_output_size", "Remote output exceeded its bound")
    try:
        if "sha256:" + hashlib.sha256(raw).hexdigest() != result.envelope_digest:
            raise ValueError
        if result.encoding == "gzip":
            decoder = zlib.decompressobj(wbits=31)
            raw = decoder.decompress(raw, limit + 1)
            if len(raw) > limit:
                raise ProviderLocalRuntimeRefused(
                    "budget_output_size", "Remote output exceeded its bound"
                )
            if decoder.unused_data or not decoder.eof:
                raise ValueError
        _preflight(raw)
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
        envelope = ProviderRuntimeResultEnvelope.model_validate(document)
        if envelope.run_id != run_id:
            raise ValueError
    except ProviderLocalRuntimeRefused:
        raise
    except Exception:
        raise ProviderLocalRuntimeRefused(
            "provider_protocol_violation", "Invalid isolated result envelope"
        ) from None
    return envelope
