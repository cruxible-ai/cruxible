"""Conversion between framed local exhaust and portable canonical v1 segments."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable, Iterator
from pathlib import Path

from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_core.exhaust.backends import parse_journal_frame
from cruxible_core.exhaust.records import (
    JournalRangeV1,
    JournalStreamIdentityV1,
    journal_genesis_digest,
    journal_stream_directory_key,
    verify_journal_range,
)
from cruxible_core.exhaust.records import (
    StoredProcedureJournalRecordV1 as Stored,
)

from ._archive import HEX, MAX_TOTAL, Segment, digest, directory, read, require


def _identity(stream: JournalStreamIdentityV1, partition: str) -> bytes:
    return canonical_bytes(
        dict(
            tag="playbill-local-journal-partition-v1",
            stream=stream.model_dump(mode="json"),
            partition_id=partition,
        )
    )


def _dirs(stream: JournalStreamIdentityV1, partition: str) -> tuple[str, str]:
    return journal_stream_directory_key(stream), hashlib.sha256(partition.encode()).hexdigest()


def _segment(records: list[Stored], previous: str) -> tuple[Segment, bytes]:
    first = records[0].record
    span = JournalRangeV1(
        stream=first.stream,
        partition_id=first.partition_id,
        first_sequence=first.sequence,
        last_sequence=records[-1].record.sequence,
        expected_previous_digest=previous,
        expected_head_digest=records[-1].record_digest,
    )
    verify_journal_range(span, tuple(records))
    header = span.model_dump(mode="json", exclude={"tag"})
    header.update(format_tag="cruxible-exhaust-journal-segment-v1", record_count=len(records))
    data = (
        canonical_bytes(header)
        + b"\n"
        + b"".join(canonical_bytes(r.model_dump(mode="json")) + b"\n" for r in records)
    )
    stream, partition = _dirs(first.stream, first.partition_id)
    filename = f"{span.first_sequence}-{span.last_sequence}.seg"
    path = f"exhaust/procedure-runs/{stream}/{partition}/{filename}"
    return Segment(
        stream=stream,
        partition=partition,
        path=path,
        first_seq=span.first_sequence,
        last_seq=span.last_sequence,
        head_digest=span.expected_head_digest,
        sha256=digest(data),
        length=len(data),
    ), data


def _logs(root: int) -> Iterator[tuple[str, str, bytes, bytes]]:
    with directory(root, "exhaust/procedure-runs/streams") as streams:
        for stream in sorted(os.listdir(streams)):
            require(re.fullmatch(HEX, stream))
            with directory(streams, stream) as parts:
                for part in sorted(os.listdir(parts)):
                    require(re.fullmatch(HEX, part))
                    with directory(parts, part) as fd:
                        if "records.log" in os.listdir(fd):
                            yield stream, part, read(fd, "identity.json"), read(fd, "records.log")


def export(
    root: int, instance_id: str, allowed: set[str], files: dict[str, bytes]
) -> list[Segment]:
    try:
        with directory(root, "exhaust/procedure-runs/streams"):
            pass
    except FileNotFoundError:
        return []
    entries = []
    total = 0
    for s, p, identity, raw in _logs(root):
        obj = json.loads(identity)
        stream = JournalStreamIdentityV1.model_validate(obj["stream"])
        partition = obj["partition_id"]
        require(
            stream.instance_id == instance_id
            and _dirs(stream, partition) == (s, p)
            and _identity(stream, partition) == identity
        )
        records = []
        pos = 0
        while pos < len(raw):
            size = int.from_bytes(raw[pos : pos + 8], "big")
            pos += 8
            require(0 < size <= 16 * 1024**2 and pos + size <= len(raw))
            record = parse_journal_frame(raw[pos : pos + size])
            pos += size
            if record.record.accepted_coordinate.git_oid not in allowed:
                break
            records.append(record)
        if records:
            require(
                records[0].record.stream == stream
                and records[0].record.partition_id == partition
                and records[0].record.sequence == 1
            )
            entry, data = _segment(records, journal_genesis_digest(stream, partition))
            total += len(data)
            require(total <= MAX_TOTAL)
            files[entry.path] = data
            entries.append(entry)
    return entries


def restore(
    root: Path, instance_id: str, entries: list[Segment], files: dict[str, bytes]
) -> Iterator[Stored]:
    heads: dict[tuple[str, str], tuple[int, str]] = {}
    for entry in entries:
        raw = files[entry.path]
        lines = raw.split(b"\n")
        require(len(lines) >= 3 and lines[-1] == b"")
        records = [parse_journal_frame(line) for line in lines[1:-1]]
        first = records[0].record
        key = _dirs(first.stream, first.partition_id)
        seq, previous = heads.get(
            key, (0, journal_genesis_digest(first.stream, first.partition_id))
        )
        require(
            first.stream.instance_id == instance_id
            and entry.first_seq == seq + 1
            and _segment(records, previous) == (entry, raw),
            "Invalid snapshot exhaust segment",
        )
        heads[key] = (entry.last_seq, entry.head_digest)
        dest = root / "streams" / key[0] / key[1]
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "identity.json").write_bytes(_identity(first.stream, first.partition_id))
        with (dest / "records.log").open("ab") as log:
            for line in lines[1:-1]:
                require(len(line) <= 16 * 1024**2)
                log.write(len(line).to_bytes(8, "big") + line)
        yield from records


def dependencies(kind: str, raw: bytes, fetch: Callable[[str], bytes]) -> set[str]:
    """Nested CAS addresses in split journal payloads, excluding semantic digests."""
    try:
        outer = json.loads(raw)
    except (ValueError, UnicodeError):
        return set()
    if not isinstance(outer, dict):
        return set()
    payload = (
        outer.get("payload")
        if outer.get("tag") == "playbill-procedure-journal-payload-v1"
        else outer
    )
    if not isinstance(payload, dict):
        return set()
    found = set()

    def add(value: object) -> None:
        if isinstance(value, str) and re.fullmatch("sha256:" + HEX, value):
            found.add(value)

    tag = payload.get("tag")
    if tag in (
        "playbill-procedure-admission-bound-payload-v11",
        "playbill-procedure-admission-bound-payload-v12",
    ):
        add(payload.get("static_commitments_digest"))
        if tag.endswith("v12"):
            add(payload.get("line_commitments_digest"))
    if kind == "source_request_derived":
        add(payload.get("request_body_digest"))
    if kind == "terminal_egress":
        for name in ("capture_digests_digest", "children_digest", "evidence_digest"):
            add(payload.get(name))
        for parent, field in (
            ("request", "items_digest"),
            ("prepared", "items_digest"),
            ("receipt", "children_digest"),
        ):
            sub = payload.get(parent)
            if isinstance(sub, dict):
                add(sub.get(field))
    if kind == "attempt_finalized":
        for group in payload.get("source_capture_association_groups", []):
            add(group.get("members_digest"))
    if kind == "source_read" and isinstance(payload.get("manifest"), dict):
        add(payload["manifest"].get("entries_digest"))
    if kind == "source_acquisition" and tag == "playbill-procedure-source-acquisition-v2":
        page = payload.get("members_digest")
        seen: set[str] = set()
        while page:
            require(page not in seen and len(seen) < 10000)
            seen.add(page)
            add(page)
            obj = json.loads(fetch(page))
            require(obj["tag"] == "playbill-acquired-member-chunks-v1")
            for chunk in obj["chunks"]:
                add(chunk)
            page = obj.get("next")
    return found
