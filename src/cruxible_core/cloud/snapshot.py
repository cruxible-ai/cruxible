"""Portable v1 Cloud worlds. Explicit offline operations only.

The source is read through pinned directory descriptors. All Git, journal,
and CAS writes are confined to disposable state. No serving projection is published.
"""

from __future__ import annotations

import os
import re
import subprocess
import tarfile
import tempfile
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.temporal import format_datetime, parse_datetime, utc_now
from cruxible_client.contracts.types import (
    Descriptor,
    StorageLayout,
    TrustRoot,
    initial_authority_matrix,
)
from cruxible_core.errors import CoreError
from cruxible_core.exhaust.backends import LocalJournalBackend
from cruxible_core.exhaust.producer_receipts import journal_producer_receipt_resolver
from cruxible_core.ledger.bootstrap import verify_genesis
from cruxible_core.ledger.git import GitLedger
from cruxible_core.ledger.recovery import RecoveredGeneration, recover_instance
from cruxible_core.proposals.settlement import parse_change_set_record
from cruxible_core.storage.acceptance import cited_bodies
from cruxible_core.storage.cas import ContentAddressedBodyStore

from . import _git, _journal
from ._archive import (
    INSTANCE,
    MAX_TOTAL,
    Cas,
    File,
    Generation,
    Manifest,
    Segment,
    SnapshotError,
    cas_path,
    digest,
    directory,
    extract,
    pack,
    parse,
    read,
    render,
    require,
)

CUSTODY_NOTICE = (
    "Offline inspection only. Live serving requires out-of-band daemon signing custody."
)


@dataclass(frozen=True)
class VerifiedLocalSnapshot:
    manifest: Manifest
    archive_sha256: str
    manifest_sha256: str
    daemon_public_key: str

    @property
    def instance_id(self) -> str:
        return self.manifest.instance_id


@dataclass(frozen=True)
class PackedSnapshot:
    archive_bytes: bytes = field(repr=False)
    verified: VerifiedLocalSnapshot

    @property
    def archive_sha256(self) -> str:
        return self.verified.archive_sha256


@dataclass(frozen=True)
class UnpackedSnapshot:
    instance_dir: Path
    verified: VerifiedLocalSnapshot
    notice: str = CUSTODY_NOTICE


@contextmanager
def _safe_errors() -> Iterator[None]:
    try:
        yield
    except SnapshotError:
        raise
    except (
        CoreError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
        OverflowError,
        OSError,
        EOFError,
        subprocess.SubprocessError,
        tarfile.TarError,
        zlib.error,
        RecursionError,
    ):
        raise SnapshotError(
            "Invalid or inaccessible world snapshot. Check the source and generation."
        ) from None


class _Bodies(ContentAddressedBodyStore):
    """Populate a scratch store on demand from either confined disk or the archive."""

    def __init__(self, path: Path, files: dict[str, bytes], source: int | None) -> None:
        path.mkdir()
        super().__init__(path)
        self.files = files
        self.source = source
        self.loaded: set[str] = set()
        self.total = sum(map(len, files.values()))

    def fetch(self, key: str) -> bytes:
        name = cas_path(key)
        if name not in self.files and self.source is not None:
            body = read(self.source, name)
            self.total += len(body)
            require(self.total <= MAX_TOTAL)
            self.files[name] = body
        data = self.files[name]
        if key not in self.loaded:
            require(digest(data) == key, "CAS digest mismatch")
            # Replay needs normal landing and envelope lookups, but this private
            # scratch store is discarded even on success. The checked archive
            # bytes above are the source of every read.
            self.store(data, best_effort=True)
            self.loaded.add(key)
        return data

    def read(self, digest: str, *, access: BodyAccessContext) -> bytes:
        require(access.can_read_body)
        return self.fetch(digest)

    def verify(self, digest: str) -> bool:
        self.fetch(digest)
        return True


def _coordinate(gen: RecoveredGeneration) -> Generation:
    return Generation(
        sequence=gen.sequence,
        git_oid=gen.oid,
        semantic_root=gen.semantic_root.tagged,
        generation_root=gen.generation_root.tagged,
    )


def _closure(
    ledger: GitLedger,
    oids: list[str],
    bodies: _Bodies,
    journal: LocalJournalBackend,
    instance_id: str,
) -> set[str]:
    resolver = journal_producer_receipt_resolver(
        journal=journal, instance_id=instance_id, bodies=bodies, full_journal=True
    )

    def entries(run: str, receipt: str) -> str | None:
        resolved = resolver.producer_receipt(receipt, run_id=run)
        require(resolved is not None, "Missing Capture producer receipt")
        manifest = getattr(resolved, "source_read_manifest", None)
        return None if manifest is None else str(manifest.entries_digest)

    found: set[str] = set()
    # Only changed members can add citations. Retain historical ones after retirement.
    for seq, oid in enumerate(oids[1:], 1):
        path = f"changesets/cs-{seq:020d}.json"
        record = parse_change_set_record(ledger.record_at(oid, path) or b"", path=path)
        paths = [member.path for member in record.members]
        require(
            not any(p.startswith("exhaust-promotions/") for p in paths),
            "Stage 1 snapshots cannot replay exhaust promotions",
        )
        found.update(cited_bodies(record, ledger.blobs_at(oid, paths), bodies, entries))
    return found


def _replay(
    work: Path,
    files: dict[str, bytes],
    instance_id: str,
    segments: list[Segment],
    source: int | None = None,
) -> tuple[Manifest, str]:
    trust = parse(TrustRoot, files["trust-root.json"])
    desc = parse(Descriptor, files["instance.json"])
    recovery = any(p.kind == "recovery" for p in trust.principals)
    require(
        desc.instance_id == trust.instance_id == instance_id
        and desc.daemon_public_key == trust.daemon_public_key
        and desc.storage == StorageLayout()
        and desc.authority == initial_authority_matrix()
        and desc.recovery_posture
        == ("recovery-configured" if recovery else "narrowed-no-recovery"),
        "Trust root and instance descriptor disagree",
    )
    ledger = _git.unbundle(work / "ledger.git", desc.git_object_format, files["ledger.bundle"])
    oids = _git.history(ledger.path)
    require(oids[0] == desc.genesis.git_oid)
    genesis = verify_genesis(ledger, oids[0], trust_root=trust)
    require(
        genesis.bootstrap_root.tagged == desc.genesis.bootstrap_root
        and genesis.semantic_root.tagged == desc.genesis.semantic_root
        and genesis.generation_root.tagged == desc.genesis.generation_root
    )
    note = ledger.read_generation_note(oids[0])
    require(note is None or note == render(genesis.descriptor), "Invalid genesis note")
    bodies = _Bodies(work / "cas", files, source)
    runs = work / "exhaust" / "procedure-runs"
    runs.mkdir(parents=True)
    coords = set()
    required = set()
    processed = set()
    require(segments == sorted(segments, key=lambda s: (s.stream, s.partition, s.first_seq)))
    for item in _journal.restore(runs, instance_id, segments, files):
        coord = item.record.accepted_coordinate
        coords.add((coord.git_oid, coord.semantic_root, coord.generation_root))
        key = item.record.payload_digest
        kind = item.record.event_kind
        if (key, kind) not in processed:
            required.add(key)
            required.update(_journal.dependencies(kind, bodies.fetch(key), bodies.fetch))
            processed.add((key, kind))
    journal = LocalJournalBackend(runs)
    required.update(_closure(ledger, oids, bodies, journal, instance_id))
    objects = []
    for key in sorted(required):
        objects.append(Cas(digest=key, path=cas_path(key), length=len(bodies.fetch(key))))
    require(
        {x.path for x in objects} == {p for p in files if p.startswith("cas/")}
        and {s.path for s in segments} == {p for p in files if p.startswith("exhaust/")},
        "Unexpected CAS body or exhaust segment",
    )
    # Close the local read-through before replay. Every law, including a
    # conditional Mandate requesting accepted parent facts, must be able to
    # reproduce using only the exact CAS closure an archive verifier receives.
    bodies.source = None
    from cruxible_core.runtime.instance import PlaybillInstance

    state = recover_instance(
        ledger,
        genesis=genesis,
        instance_id=instance_id,
        object_format=desc.git_object_format,
        compiler=desc.compiler,
        publication_directory=None,
        bodies=bodies,
        query_facts_builder=PlaybillInstance._accepted_query_facts,
        producer_receipt_resolver=journal_producer_receipt_resolver(
            journal=journal, instance_id=instance_id, bodies=bodies, full_journal=True
        ),
    )
    require(
        coords
        <= {(g.oid, g.semantic_root.tagged, g.generation_root.tagged) for g in state.history},
        "Exhaust coordinate outside snapshot history",
    )
    head = state.head
    if head.record is None:
        epoch = int(_git.git(ledger.path, "show", "-s", "--format=%ct", head.oid))
        timestamp = datetime.fromtimestamp(epoch, tz=timezone.utc)
    else:
        parsed = parse_datetime(head.record.candidate.timestamp)
        if parsed is None:
            raise SnapshotError("Missing generation timestamp")
        timestamp = parsed

    def member(name: str) -> File:
        return File(path=name, sha256=digest(files[name]), length=len(files[name]))

    return Manifest(
        instance_id=instance_id,
        git_object_format=desc.git_object_format,
        target_generation=_coordinate(head),
        trust_root=member("trust-root.json"),
        instance_descriptor=member("instance.json"),
        ledger_bundle=member("ledger.bundle"),
        cas_objects=objects,
        exhaust_segments=segments,
        referenced_cas_digests=sorted(required),
        exported_at=format_datetime(timestamp) or "",
    ), head.principals.require_active("daemon").public_key


def pack_local_world_snapshot(
    state_root: Path, instance_id: str, *, at: int | str | None = None, out_path: Path | None = None
) -> PackedSnapshot:
    """Export one signed prefix and self-verify it before publishing any bytes."""
    require(re.fullmatch(INSTANCE, instance_id), "Invalid instance ID")
    with (
        _safe_errors(),
        tempfile.TemporaryDirectory() as tmp,
        directory(None, str(state_root.expanduser())) as root,
    ):
        files = {"trust-root.json": read(root, f"trust/{instance_id}.json")}
        with directory(root, f"instances/{instance_id}") as inst:
            files["instance.json"] = read(inst, "instance.json")
            desc = parse(Descriptor, files["instance.json"])
            fmt = desc.git_object_format
            ledger = _git.source(inst, Path(tmp) / "source.git", fmt)
            oids = _git.select(ledger, at, desc.genesis)
            files["ledger.bundle"] = _git.bundle(ledger, oids, fmt)
            segments = _journal.export(inst, instance_id, set(oids), files)
            manifest, key = _replay(Path(tmp), files, instance_id, segments, inst)
            target = manifest.target_generation
            if isinstance(at, str) and at.startswith("sha256:"):
                require(at in (target.semantic_root, target.generation_root))
            files["manifest.json"] = render(manifest)
            # Keep the verified inventory independent of the writer. The values
            # are immutable bytes. Strictly re-read the emitted archive before
            # publishing and require identity of every name and every byte.
            data = pack(files.copy())
        emitted = extract(data)
        require(emitted == files, "Packed snapshot differs from verified members")
        parsed = _manifest(emitted)
        require(parsed == manifest, "Packed snapshot manifest does not reproduce")
        verified = VerifiedLocalSnapshot(
            parsed, digest(data), digest(emitted["manifest.json"]), key
        )
    if out_path is not None:
        with out_path.open("xb") as output:
            output.write(data)
    return PackedSnapshot(data, verified)


def _manifest(files: dict[str, bytes]) -> Manifest:
    manifest = parse(Manifest, files["manifest.json"])
    require(parse_datetime(manifest.exported_at) is not None, "Invalid snapshot exported_at")
    return manifest


def verify_world_snapshot_archive(
    archive_bytes: bytes,
    *,
    expected_sha256: str | None = None,
    expected_trust_root: TrustRoot | None = None,
) -> VerifiedLocalSnapshot:
    """Replay signed history after checking any independent archive or genesis pins."""
    actual = digest(archive_bytes)
    require(expected_sha256 is None or actual == expected_sha256, "Snapshot SHA-256 mismatch")
    with _safe_errors(), tempfile.TemporaryDirectory() as tmp:
        files = extract(archive_bytes)
        if expected_trust_root is not None:
            require(
                files["trust-root.json"] == render(expected_trust_root),
                "Snapshot trust root does not match the supplied trust root",
            )
        manifest = _manifest(files)
        reproduced, key = _replay(Path(tmp), files, manifest.instance_id, manifest.exhaust_segments)
        require(
            reproduced.model_copy(update={"exported_at": manifest.exported_at}) == manifest,
            "Snapshot manifest does not reproduce",
        )
        return VerifiedLocalSnapshot(manifest, actual, digest(files["manifest.json"]), key)


def unpack_world_snapshot(
    archive_bytes: bytes, dest_root: Path, *, expected_sha256: str | None = None
) -> UnpackedSnapshot:
    """Publish verified offline state with public signer material only."""
    dest_root = dest_root.expanduser()
    verified = verify_world_snapshot_archive(archive_bytes, expected_sha256=expected_sha256)
    require(
        not dest_root.is_symlink()
        and (not dest_root.exists() or (dest_root.is_dir() and not any(dest_root.iterdir()))),
        "Destination must be empty",
    )
    manifest = verified.manifest
    files = extract(archive_bytes)
    dest_root.parent.mkdir(parents=True, exist_ok=True)
    relative = Path("instances") / verified.instance_id
    with _safe_errors(), tempfile.TemporaryDirectory(dir=dest_root.parent) as staging:
        root = Path(staging)
        inst = root / relative
        inst.mkdir(parents=True)
        (root / "trust").mkdir()
        (root / "trust" / f"{verified.instance_id}.json").write_bytes(files["trust-root.json"])
        (inst / "instance.json").write_bytes(files["instance.json"])
        _git.unbundle(inst / "ledger.git", manifest.git_object_format, files["ledger.bundle"])
        (inst / "cas" / "sha256").mkdir(parents=True)
        for obj in manifest.cas_objects:
            path = inst / obj.path
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(files[obj.path])
        runs = inst / "exhaust" / "procedure-runs"
        runs.mkdir(parents=True)
        for _ in _journal.restore(runs, verified.instance_id, manifest.exhaust_segments, files):
            pass
        pub = Ed25519PublicKey.from_public_bytes(bytes.fromhex(verified.daemon_public_key))
        ssh = pub.public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH) + b"\n"
        creds = inst / "credentials"
        creds.mkdir(mode=0o700)
        (creds / "allowed_signers").write_bytes(b"daemon " + ssh)
        (creds / "daemon_ed25519.pub").write_bytes(ssh)
        receipt = dict(
            tag="cruxible-world-snapshot-import-receipt-v1",
            instance_id=verified.instance_id,
            archive_format=manifest.archive_format,
            archive_sha256=verified.archive_sha256,
            manifest_sha256=verified.manifest_sha256,
            git_object_format=manifest.git_object_format,
            target_generation=manifest.target_generation.model_dump(mode="json"),
            cas_object_count=len(manifest.cas_objects),
            exhaust_segment_count=len(manifest.exhaust_segments),
            imported_at=format_datetime(utc_now()),
        )
        (inst / "snapshot-import-receipt.json").write_bytes(canonical_bytes(receipt) + b"\n")
        os.replace(root, dest_root)
    return UnpackedSnapshot(dest_root / relative, verified)
