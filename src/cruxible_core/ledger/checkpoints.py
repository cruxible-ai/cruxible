"""Local verified-replay checkpoints: a disposable cache of verification work.

Why this exists
---------------
Reopening an instance replays accepted history from genesis, and every
generation costs a full law re-evaluation, an approval-signature verification,
and a body-availability check. That cost is linear in the length of history, so
at adoption scale a process start would replay thousands of generations before
it could serve anything. A checkpoint lets a reopen re-verify only a bounded
suffix.

What a checkpoint is, and is not
--------------------------------
It is **not** a second authority and **not** a wire record. It never enters the
ledger, the journals, or any frozen format; it is one local file under the
instance's own rebuildable cache root, exactly like a projection build.
Deleting it can only cost time. It can never change the accepted answer, and it
is never accepted as proof by anything outside this instance.

The security argument
---------------------
The requirement is precise: replaying only a suffix must not weaken tamper
detection *for that suffix*, and must not let a checkpoint manufacture an
accepted answer that a genesis-rooted replay would not have produced.

1. Nothing in the file is believed because it is written down. Every value the
   suffix consumes is re-derived on load from bytes the ledger holds, and the
   file's own copies are compared against those derivations. A mismatch in any
   one of them is a typed refusal and a fall back to genesis.

2. The prefix's coordinates are re-derived, not trusted. The commit chain comes
   from `main_history()`. Genesis is the trust-rooted coordinate the descriptor
   already proved. Every accepted change-set record for the whole prefix lives
   in the daemon-signed tree at the checkpoint coordinate -- `changesets/` is
   append-only and replay refuses any generation that modifies a predecessor's
   record -- so each generation's committed manifest root, change-set digest and
   recorded approvals are read out of one signed tree. That is enough to
   recompute the entire `playbill-sroot-v2` chain from the genesis semantic root
   forward, and the `playbill-gen-v1` chain with it. The checkpoint's claimed
   semantic and generation roots are then required to equal the recomputed head
   roots. A forged root does not survive the recomputation.

3. The checkpoint coordinate's own tree is read from the ledger, its semantic
   manifest is rebuilt by hashing those bytes, and that manifest's Merkle root
   is required to equal the root the accepted change-set record at that
   sequence commits to. The manifest trie the suffix carries forward is rebuilt
   from those member digests rather than read out of this file, and its root is
   required to reproduce, so no node the suffix updates in place was ever
   accepted on the file's word. The dependency index is likewise rebuilt from
   the coordinate's own member bytes. So everything the suffix carries is bound
   to a daemon-signed generation, not to this cache.

4. The daemon signature on the checkpoint commit is verified against the
   principal registry reconstructed for its predecessor, so the key that admits
   the first suffix generation comes from replayed registry state.

5. The suffix is then replayed by exactly the code a genesis-rooted replay runs,
   against a window seeded with re-derived state. Suffix tamper detection is
   therefore identical, not merely similar.

What a checkpoint genuinely elides -- and it is only this -- is the *expensive*
per-generation verification of the prefix: the acceptance-law and closure
re-evaluation, the approval signature checks, and the body-availability checks.
Those are the operations a checkpoint exists to skip. An operator who wants them
back deletes the file.
"""

from __future__ import annotations

import os
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextvars import Context
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from cruxible_client.contracts.attestations import approval_digest
from cruxible_client.contracts.canonical import (
    GenerationRoot,
    Manifest,
    SemanticMerkleRoot,
    SemanticRoot,
    Sha256Value,
    canonical_bytes,
    manifest_for_tree,
    semantic_projection,
    typed_digest,
)
from cruxible_client.contracts.content_memo import suspend_artifact_request
from cruxible_client.contracts.errors import CruxibleError, ReplayCheckpointError
from cruxible_client.contracts.merkle import (
    MANIFEST_MERKLE_DOMAINS,
    MerkleManifest,
    build_merkle_manifest,
    verify_merkle_tree,
)
from cruxible_client.contracts.principals import (
    PrincipalRegistrySnapshot,
    principal_registry_from_tree,
)
from cruxible_client.contracts.temporal import format_datetime, utc_now
from cruxible_client.contracts.types import (
    CompilerCoordinate,
    GenerationDescriptor,
    GenesisCoordinate,
    GitObjectFormat,
)
from cruxible_core.claims.closure import build_dependency_index
from cruxible_core.compiler.compiler import merkle_domains_for_generation
from cruxible_core.compiler.upgrades import compiler_after_record
from cruxible_core.indexes.claims.claim_subject_index import build_claim_subject_index
from cruxible_core.ledger.bootstrap import VerifiedGenesis, generation_root
from cruxible_core.ledger.git import GitLedger
from cruxible_core.proposals.proposals import EvaluatedTreeState
from cruxible_core.proposals.settlement import (
    ChangeSetRecord,
    parse_change_set_record,
    semantic_root_for_record,
)
from cruxible_core.storage.preview_fence import is_previewing, refuse_write_while_previewing

CHECKPOINT_DIRECTORY: Final = "checkpoints"
CHECKPOINT_FILE: Final = "replay-checkpoint-v3.json"
CHECKPOINT_TAG: Final = "playbill-replay-checkpoint-v3"
_SUPERSEDED_CHECKPOINT_FILES: Final = ("replay-checkpoint-v1.json", "replay-checkpoint-v2.json")
DEFAULT_CHECKPOINT_INTERVAL: Final = 50
# The daemon summarizes an off-stride head after this long without an acceptance.
QUIET_CHECKPOINT_SECONDS: Final = 5.0

_OID_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_PRINCIPAL_PATH_PREFIX: Final = "principals/"


class ReplayCheckpointDigest(Sha256Value):
    """The self-digest of one local checkpoint file.

    Deliberately declared here rather than beside the wire digest kinds: this
    value commits to a local operational cache, never to accepted state, and no
    ledger record, journal record, or exported format may ever carry it.
    """

    kind = "replay checkpoint digest"


class _StrictCheckpointModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ReplayCheckpointBodyV3(_StrictCheckpointModel):
    """Exactly the fields the checkpoint digest commits to.

    No wall-clock value appears here. The file records when it was written
    outside this preimage, so an identical accepted coordinate always produces
    an identical digest.

    The body carries the Merkle manifest root over its members, the one root
    the accepted receipt at that sequence signs. It does not carry the manifest
    trie's nodes: the nodes would have to be recomputed from
    the members to be worth anything, the members are already re-derived from the
    coordinate's own bytes on every load, and rebuilding the trie from them costs
    a hash per path where storing it would cost a node per path on disk and prove
    nothing extra.
    """

    tag: Literal["playbill-replay-checkpoint-v3"] = CHECKPOINT_TAG
    format_version: Literal[3] = 3
    instance_id: str
    git_object_format: GitObjectFormat
    compiler: CompilerCoordinate
    genesis: GenesisCoordinate
    sequence: int
    git_oid: str
    semantic_root: str
    generation_root: str
    parent_generation_root: str
    merkle_root: str
    members: dict[str, str]
    principals: PrincipalRegistrySnapshot

    @field_validator("sequence")
    @classmethod
    def _sequence(cls, value: int) -> int:
        if value < 1:
            raise ValueError("a checkpoint summarizes at least one accepted generation")
        return value

    @field_validator("git_oid")
    @classmethod
    def _git_oid(cls, value: str) -> str:
        if not _OID_RE.fullmatch(value):
            raise ValueError("checkpoint Git OID is malformed")
        return value

    @field_validator("semantic_root")
    @classmethod
    def _semantic_root(cls, value: str) -> str:
        SemanticRoot.from_tagged(value)
        return value

    @field_validator("generation_root", "parent_generation_root")
    @classmethod
    def _generation_root(cls, value: str) -> str:
        GenerationRoot.from_tagged(value)
        return value

    @field_validator("merkle_root")
    @classmethod
    def _merkle_root(cls, value: str) -> str:
        SemanticMerkleRoot.from_tagged(value)
        return value


class ReplayCheckpointFileV3(_StrictCheckpointModel):
    """The on-disk record: one digest-committed body plus non-committed metadata."""

    tag: Literal["playbill-replay-checkpoint-file-v3"] = "playbill-replay-checkpoint-file-v3"
    body: ReplayCheckpointBodyV3
    checkpoint_digest: str
    written_at: str

    @field_validator("checkpoint_digest")
    @classmethod
    def _checkpoint_digest(cls, value: str) -> str:
        ReplayCheckpointDigest.from_tagged(value)
        return value


@dataclass(frozen=True)
class CheckpointGeneration:
    """One prefix generation, re-derived rather than read from the checkpoint."""

    sequence: int
    oid: str
    semantic_root: SemanticRoot
    descriptor: GenerationDescriptor
    generation_root: GenerationRoot
    principals: PrincipalRegistrySnapshot
    record: ChangeSetRecord | None
    compiler: CompilerCoordinate
    record_digest: str | None = None


class CheckpointSeed:
    """A verified prefix summary plus the exact window state the suffix resumes from.

    The window is built on first use: a reopen whose checkpoint is already at
    the head replays nothing and never reads the coordinate tree.
    """

    def __init__(
        self,
        prefix: tuple[CheckpointGeneration, ...],
        *,
        window: Callable[[], tuple[dict[str, bytes], EvaluatedTreeState]],
    ) -> None:
        self.prefix = prefix
        self._window = window
        self._built: tuple[dict[str, bytes], EvaluatedTreeState] | None = None

    def _build(self) -> tuple[dict[str, bytes], EvaluatedTreeState]:
        if self._built is None:
            self._built = self._window()
        return self._built

    @property
    def tree(self) -> dict[str, bytes]:
        return self._build()[0]

    @property
    def state(self) -> EvaluatedTreeState:
        return self._build()[1]


class QuietCheckpointWriter:
    """Run the newest deferred checkpoint write once acceptances go quiet.

    Only the latest summary matters: each acceptance replaces the pending one,
    and it runs `quiet_seconds` after the last acceptance, on a daemon thread,
    so it never delays a write. `flush` runs it now and waits for one already
    running (graceful shutdown). A failure is dropped, because a missing
    checkpoint only costs replay time.
    """

    def __init__(self, *, quiet_seconds: float, name: str) -> None:
        self.quiet_seconds = quiet_seconds
        self.name = name
        self._condition = threading.Condition()
        self._pending: Callable[[], None] | None = None
        self._deferred_at = 0.0
        self._thread: threading.Thread | None = None
        self._active = False

    def defer(self, write: Callable[[], None]) -> None:
        with self._condition:
            self._pending = write
            self._deferred_at = time.monotonic()
            if self._thread is None:
                thread = threading.Thread(
                    target=Context().run, args=(self._run,), name=self.name, daemon=True
                )
                try:
                    thread.start()
                except RuntimeError:
                    return
                self._thread = thread
            self._condition.notify_all()

    def flush(self, *, timeout: float = 60.0) -> None:
        with self._condition:
            write, self._pending = self._pending, None
            self._condition.notify_all()
        self._write(write)
        # A summary the worker already took is still the head's, or a no-op.
        with self._condition:
            self._condition.wait_for(lambda: not self._active, timeout=timeout)

    def _run(self) -> None:
        while True:
            with self._condition:
                while self._pending is not None:
                    remaining = self._deferred_at + self.quiet_seconds - time.monotonic()
                    if remaining <= 0:
                        break
                    self._condition.wait(remaining)
                write, self._pending = self._pending, None
                if write is None:
                    self._thread = None
                    return
                self._active = True
            try:
                self._write(write)
            finally:
                with self._condition:
                    self._active = False
                    self._condition.notify_all()

    @staticmethod
    def _write(write: Callable[[], None] | None) -> None:
        if write is None:
            return
        try:
            write()
        except Exception:  # noqa: BLE001 - a checkpoint is a cache, never load bearing
            return


def checkpoint_digest(body: ReplayCheckpointBodyV3) -> ReplayCheckpointDigest:
    return typed_digest(
        ReplayCheckpointDigest,
        CHECKPOINT_TAG,
        {key: value for key, value in body.model_dump(mode="json").items() if key not in {"tag"}},
    )


def render_checkpoint(body: ReplayCheckpointBodyV3, *, written_at: str) -> bytes:
    record = ReplayCheckpointFileV3(
        body=body,
        checkpoint_digest=checkpoint_digest(body).tagged,
        written_at=written_at,
    )
    return canonical_bytes(record.model_dump(mode="json")) + b"\n"


def checkpoint_body(
    *,
    instance_id: str,
    object_format: GitObjectFormat,
    compiler: CompilerCoordinate,
    genesis: GenesisCoordinate,
    sequence: int,
    git_oid: str,
    semantic_root: str,
    generation_root: str,
    parent_generation_root: str,
    tree: Mapping[str, bytes],
    members: Mapping[str, str] | None = None,
    merkle: MerkleManifest | None = None,
) -> ReplayCheckpointBodyV3:
    """Summarize one already-verified accepted coordinate.

    Both the member manifest and the principal registry are derived from the
    coordinate's own tree rather than accepted from the caller. A caller holding
    a settlement bundle has the *parent's* registry close at hand and the new
    generation's nowhere in sight, so accepting one would invite a summary that
    disagrees with its own coordinate and is discarded on the next reopen.
    `members` may be supplied only to reuse a manifest the caller already
    computed over this exact tree, and `merkle` only with it: that manifest's
    trie, already built (an accepted bundle carries the one its evaluation
    advanced), whose root is the root a rebuild over `members` gives.
    """

    if merkle is not None and members is None:
        raise ValueError("a supplied member trie needs the member manifest it was built from")
    resolved = members if members is not None else members_for_tree(tree)
    principals = principal_registry_from_tree(tree, semantic_root=semantic_root)
    if merkle is not None:
        merkle_root_tagged = merkle.root.tagged
    else:
        record_compiler = compiler
        if sequence >= 1:
            record_path = f"changesets/cs-{sequence:020d}.json"
            record_raw = tree.get(record_path)
            if record_raw is not None:
                record_compiler = CompilerCoordinate(
                    rule_digest=parse_change_set_record(
                        record_raw, path=record_path
                    ).compiler_digest
                )
        merkle_domains = merkle_domains_for_generation(record_compiler, sequence=sequence)
        merkle_root_tagged = (
            build_merkle_manifest(resolved)
            if merkle_domains == MANIFEST_MERKLE_DOMAINS
            else build_merkle_manifest(resolved, domains=merkle_domains)
        ).root.tagged
    return ReplayCheckpointBodyV3(
        instance_id=instance_id,
        git_object_format=object_format,
        compiler=compiler,
        genesis=genesis,
        sequence=sequence,
        git_oid=git_oid,
        semantic_root=semantic_root,
        generation_root=generation_root,
        parent_generation_root=parent_generation_root,
        merkle_root=merkle_root_tagged,
        members=dict(resolved),
        principals=principals,
    )


def members_for_tree(tree: Mapping[str, bytes]) -> Manifest:
    """Build the semantic member manifest a checkpoint commits to."""

    return manifest_for_tree(semantic_projection(tree))


def checkpoint_path(directory: Path) -> Path:
    return directory / CHECKPOINT_FILE


def _verified_path(directory: Path) -> Path:
    return directory / (CHECKPOINT_FILE + ".verified")


# The verified-checkpoint digests this process trusts, per directory: the one
# on disk when it first looked, plus those it wrote. A record written beside a
# checkpoint replaced while the daemon runs is never honored.
_TRUSTED_CHECKPOINTS: dict[str, set[str]] = {}
_TRUSTED_CHECKPOINTS_LOCK = threading.Lock()


def _recorded_checkpoint_digest(directory: Path) -> str | None:
    path = _verified_path(directory)
    try:
        if path.is_symlink() or not path.is_file():
            return None
        return path.read_text().strip()
    except (OSError, ValueError):
        return None


def _trusted_checkpoints(directory: Path) -> set[str]:
    key = str(directory)
    with _TRUSTED_CHECKPOINTS_LOCK:
        trusted = _TRUSTED_CHECKPOINTS.get(key)
        if trusted is None:
            recorded = _recorded_checkpoint_digest(directory)
            trusted = _TRUSTED_CHECKPOINTS[key] = set() if recorded is None else {recorded}
        return trusted


def _checkpoint_verified(directory: Path, record: ReplayCheckpointFileV3) -> bool:
    """Whether a process already re-derived this exact checkpoint body.

    The record names the body digest it covers; the checkpoint file itself
    self-verifies that digest on load, so a changed body never matches. Only
    the record this process first saw, or one it wrote, is honored.
    """
    return _recorded_checkpoint_digest(
        directory
    ) == record.checkpoint_digest and record.checkpoint_digest in _trusted_checkpoints(directory)


def reset_trusted_checkpoints() -> None:
    """Forget which verified checkpoints this process trusts (as a new process would)."""

    with _TRUSTED_CHECKPOINTS_LOCK:
        _TRUSTED_CHECKPOINTS.clear()


def _record_checkpoint_verified(directory: Path, digest: str) -> None:
    if is_previewing():
        return
    _trusted_checkpoints(directory)
    with _TRUSTED_CHECKPOINTS_LOCK:
        _TRUSTED_CHECKPOINTS[str(directory)].add(digest)
    temporary = directory / f".checkpoint-verified-{secrets.token_hex(12)}.tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(descriptor, digest.encode("ascii") + b"\n")
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.replace(temporary, _verified_path(directory))


def write_checkpoint(
    directory: Path,
    body: ReplayCheckpointBodyV3,
    *,
    written_at: str | None = None,
    verified: bool = False,
) -> Path:
    """Publish one checkpoint atomically, replacing any earlier one in place.

    `written_at` is operator-facing metadata and sits outside the digest
    preimage, so supplying it never changes what the checkpoint commits to; it
    exists so a deterministic builder can produce byte-stable files. `verified`
    is passed only by a writer whose body comes from state it verified itself
    (activation and recovery); it lets the next reopen skip re-deriving it.
    """

    refuse_write_while_previewing("replay checkpoint")
    written_at = written_at if written_at is not None else format_datetime(utc_now())
    if written_at is None:
        raise ReplayCheckpointError("failed to stamp a checkpoint write time")

    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = checkpoint_path(directory)
    if target.is_symlink():
        raise ReplayCheckpointError("checkpoint path may not be a symlink")
    temporary = directory / f".checkpoint-{secrets.token_hex(12)}.tmp"
    content = render_checkpoint(body, written_at=written_at)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    if verified:
        _record_checkpoint_verified(directory, checkpoint_digest(body).tagged)
    directory_descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(directory_descriptor)
    finally:
        os.close(directory_descriptor)
    return target


def discard_checkpoint(directory: Path) -> None:
    """Remove a checkpoint that failed verification; recovery falls back to genesis."""

    refuse_write_while_previewing("replay checkpoint")
    target = checkpoint_path(directory)
    if target.is_symlink() or target.is_file():
        target.unlink(missing_ok=True)
    _verified_path(directory).unlink(missing_ok=True)


def _discard_superseded_checkpoints(directory: Path) -> None:
    """Delete cache files written in a checkpoint format this build no longer reads.

    A checkpoint is a local cache of verification work and never evidence, so a
    file in a superseded format is not refused, translated, or kept for a reader
    that might understand it -- there is none. It is deleted, and the reopen it
    would have shortened replays from genesis instead.

    Only names this build knows to be *superseded* are swept, never every
    checkpoint-shaped name: a directory shared with a newer build must not have
    its cache deleted by an older one on every load. Sweeping is advisory, so a
    file that cannot be removed is left where it is rather than turning a read
    into a failure.
    """

    if is_previewing():
        return
    current = checkpoint_path(directory)
    for name in _SUPERSEDED_CHECKPOINT_FILES:
        path = directory / name
        if path == current or path.is_symlink() or not path.is_file():
            continue
        try:
            path.unlink()
        except OSError:
            continue


def load_checkpoint_file(directory: Path) -> ReplayCheckpointFileV3 | None:
    """Read and self-verify one checkpoint file, or report its absence."""

    if directory.is_dir():
        _discard_superseded_checkpoints(directory)
    target = checkpoint_path(directory)
    if target.is_symlink():
        raise ReplayCheckpointError("checkpoint file may not be a symlink")
    if not target.is_file():
        return None
    raw = target.read_bytes()
    try:
        record = ReplayCheckpointFileV3.model_validate_json(raw)
    except (ValidationError, ValueError) as exc:
        raise ReplayCheckpointError("checkpoint file is malformed") from exc
    if canonical_bytes(record.model_dump(mode="json")) + b"\n" != raw:
        raise ReplayCheckpointError("checkpoint file is not canonical")
    if checkpoint_digest(record.body).tagged != record.checkpoint_digest:
        raise ReplayCheckpointError("checkpoint digest does not reproduce from its body")
    return record


_CHECKPOINT_RECORD_BATCH: Final = 16


def _iter_prefix_records(
    tree: Mapping[str, bytes],
    *,
    sequence: int,
) -> Iterator[ChangeSetRecord]:
    """Stream every accepted change-set record of the prefix from one signed tree.

    `changesets/` is append-only in accepted history -- replay refuses any
    generation that rewrites a predecessor's record -- so the tree at the
    checkpoint coordinate carries the exact record each earlier generation
    settled, under the same daemon signature.
    """

    for index in range(1, sequence + 1):
        path = f"changesets/cs-{index:020d}.json"
        if path not in tree:
            raise ReplayCheckpointError(
                f"checkpoint coordinate is missing an accepted change-set record: {path}"
            )
    present_count = sum(1 for path in tree if path.startswith("changesets/"))
    if present_count != sequence:
        raise ReplayCheckpointError(
            "checkpoint coordinate carries change-set records outside its own history"
        )
    for index in range(1, sequence + 1):
        path = f"changesets/cs-{index:020d}.json"
        record = parse_change_set_record(tree[path], path=path)
        if record.sequence != index:
            raise ReplayCheckpointError("accepted change-set record sequence differs from its path")
        yield record


def _iter_prefix_records_at(
    ledger: GitLedger, *, oid: str, sequence: int
) -> Iterator[ChangeSetRecord]:
    """Stream the coordinate's change-set records in small blob batches."""

    names = ledger.tree_child_names(oid, "changesets") if sequence else ()
    paths = tuple(f"changesets/cs-{index:020d}.json" for index in range(1, sequence + 1))
    if sorted(names) != sorted(path.rpartition("/")[2] for path in paths):
        raise ReplayCheckpointError(
            "checkpoint coordinate carries change-set records outside its own history"
        )
    selected = ledger.blob_entries_at(oid, paths)
    entries_by_path = {entry.path: entry.oid for entry in selected}
    for path in paths:
        if path not in entries_by_path:
            raise ReplayCheckpointError(
                f"checkpoint coordinate is missing an accepted change-set record: {path}"
            )
    for start in range(0, sequence, _CHECKPOINT_RECORD_BATCH):
        chunk = paths[start : start + _CHECKPOINT_RECORD_BATCH]
        blobs = ledger.read_blobs(tuple(entries_by_path[path] for path in chunk))
        for offset, path in enumerate(chunk):
            index = start + offset + 1
            record = parse_change_set_record(blobs[entries_by_path[path]], path=path)
            if record.sequence != index:
                raise ReplayCheckpointError(
                    "accepted change-set record sequence differs from its path"
                )
            yield record


def _principals_at(
    ledger: GitLedger,
    *,
    oid: str,
    semantic_root: str,
) -> PrincipalRegistrySnapshot:
    """Read only the principal members of one exact generation."""

    entries = tuple(
        entry for entry in ledger.list_tree(oid) if entry.path.startswith(_PRINCIPAL_PATH_PREFIX)
    )
    blobs = ledger.read_blobs(tuple(entry.oid for entry in entries))
    return principal_registry_from_tree(
        {entry.path: blobs[entry.oid] for entry in entries},
        semantic_root=semantic_root,
    )


def _rederive_prefix(
    ledger: GitLedger,
    *,
    genesis: VerifiedGenesis,
    history: tuple[str, ...],
    records: Iterator[ChangeSetRecord],
    sequence: int,
    head_principals: Callable[[str], PrincipalRegistrySnapshot],
    compiler: CompilerCoordinate,
) -> tuple[CheckpointGeneration, ...]:
    """Rebuild the whole prefix coordinate chain from the verified genesis forward.

    Only the head generation retains its parsed ChangeSetRecord; every earlier
    generation keeps only its verified changeset digest so startup memory stays
    bounded regardless of history length.
    """

    genesis_principals = principal_registry_from_tree(
        genesis.tree,
        semantic_root=genesis.semantic_root.tagged,
    )
    prefix: list[CheckpointGeneration] = [
        CheckpointGeneration(
            sequence=0,
            oid=genesis.oid,
            semantic_root=genesis.semantic_root,
            descriptor=genesis.descriptor,
            generation_root=genesis.generation_root,
            principals=genesis_principals,
            record=None,
            compiler=compiler,
            record_digest=None,
        )
    ]
    principals = genesis_principals.principals
    with suspend_artifact_request():
        for index, record in enumerate(records, start=1):
            parent = prefix[-1]
            if record.compiler_digest != parent.compiler.rule_digest:
                raise ReplayCheckpointError("checkpoint prefix compiler boundary differs")
            oid = history[index]
            # Spelled as replay spells it, list and not set: a duplicated approval
            # digest must raise here exactly as it would there, never fold away.
            approvals = tuple(
                sorted(
                    approval_digest(submission.attestation).tagged
                    for submission in record.approvals
                )
            )
            semantic_root = semantic_root_for_record(
                record,
                approval_digests=approvals,
                parent_semantic_root=parent.semantic_root.tagged,
            )
            descriptor = GenerationDescriptor(
                semantic_root=semantic_root.value,
                git_oid=oid,
                parent_generation_root=parent.generation_root.value,
            )
            if any(path.startswith(_PRINCIPAL_PATH_PREFIX) for path in record.candidate.scope):
                if "principals/daemon.json" in record.candidate.scope:
                    parent_daemon = parent.principals.require_active("daemon")
                    if not ledger.verify_commit_with_public_key(
                        oid,
                        principal_id="daemon",
                        public_key_hex=parent_daemon.public_key,
                    ):
                        raise ReplayCheckpointError(
                            "checkpoint prefix daemon rotation signature does not verify"
                        )
                # Registry transitions are rare and each one is read from exactly the
                # generation that made it, so the timeline never drifts.
                snapshot = _principals_at(ledger, oid=oid, semantic_root=semantic_root.tagged)
                principals = snapshot.principals
            else:
                snapshot = PrincipalRegistrySnapshot(
                    semantic_root=semantic_root.tagged,
                    principals=principals,
                )
            prefix.append(
                CheckpointGeneration(
                    sequence=index,
                    oid=oid,
                    semantic_root=semantic_root,
                    descriptor=descriptor,
                    generation_root=generation_root(descriptor),
                    principals=snapshot,
                    record=record if index == sequence else None,
                    compiler=compiler_after_record(record),
                    record_digest=record.changeset_digest,
                )
            )
    if len(prefix) != sequence + 1:
        raise ReplayCheckpointError("checkpoint coordinate is missing accepted change-set records")
    head = prefix[-1]
    head_registry = head_principals(head.semantic_root.tagged)
    if head_registry != head.principals:
        raise ReplayCheckpointError(
            "re-derived principal registry differs from the checkpoint coordinate tree"
        )
    return tuple(prefix)


def verify_checkpoint(
    ledger: GitLedger,
    record: ReplayCheckpointFileV3,
    *,
    genesis: VerifiedGenesis,
    instance_id: str,
    object_format: GitObjectFormat,
    compiler: CompilerCoordinate,
    genesis_coordinate: GenesisCoordinate,
    verified: bool = False,
) -> CheckpointSeed:
    """Re-derive the checkpointed prefix from the ledger, or refuse it.

    `verified` means an earlier process re-derived this exact body from its
    coordinate tree. The prefix coordinate chain, principals, signature and
    note are still re-derived here; only the whole-tree manifest check is
    skipped, and the window state is built from the tree on demand.
    """

    body = record.body
    if body.instance_id != instance_id:
        raise ReplayCheckpointError("checkpoint instance identity differs from this instance")
    if body.git_object_format != object_format:
        raise ReplayCheckpointError("checkpoint Git object format differs from this ledger")
    if body.genesis != genesis_coordinate:
        raise ReplayCheckpointError("checkpoint genesis coordinate differs from this instance")

    history = ledger.main_history()
    if not history or history[0] != genesis.oid:
        raise ReplayCheckpointError("main history is not rooted at verified genesis")
    if body.sequence >= len(history):
        raise ReplayCheckpointError("checkpoint sequence is beyond accepted main history")
    if history[body.sequence] != body.git_oid:
        raise ReplayCheckpointError(
            "checkpoint coordinate is not the accepted generation at its sequence"
        )

    if verified:
        prefix = _rederive_prefix(
            ledger,
            genesis=genesis,
            history=history,
            records=_iter_prefix_records_at(ledger, oid=body.git_oid, sequence=body.sequence),
            sequence=body.sequence,
            head_principals=lambda root: _principals_at(
                ledger, oid=body.git_oid, semantic_root=root
            ),
            compiler=compiler,
        )
        _require_prefix_matches(ledger, body, prefix)
        resolved_head = prefix[-1].record
        if resolved_head is None:
            raise ReplayCheckpointError("checkpoint coordinate head record is missing")
        head_compiler_digest = resolved_head.compiler_digest
        head_manifest_root = resolved_head.candidate.candidate_manifest_root

        def window() -> tuple[dict[str, bytes], EvaluatedTreeState]:
            tree = ledger.read_tree(body.git_oid)
            projected = semantic_projection(tree)
            members = manifest_for_tree(projected)
            if members != body.members:
                raise ReplayCheckpointError(
                    "checkpoint member manifest differs from its coordinate tree"
                )
            record_domains = merkle_domains_for_generation(
                CompilerCoordinate(rule_digest=head_compiler_digest),
                sequence=body.sequence,
            )
            merkle = verify_merkle_tree(
                members, claimed_root=body.merkle_root, domains=record_domains
            )
            if merkle.root.tagged != head_manifest_root:
                raise ReplayCheckpointError(
                    "checkpoint coordinate tree differs from the manifest root its change set "
                    "accepted"
                )
            return tree, EvaluatedTreeState(
                members=members,
                merkle=merkle,
                dependencies=build_dependency_index(projected, by_name=True),
                claim_subjects=build_claim_subject_index(projected),
            )

        return CheckpointSeed(prefix, window=window)

    tree = ledger.read_tree(body.git_oid)
    projected = semantic_projection(tree)
    members = manifest_for_tree(projected)
    prefix = _rederive_prefix(
        ledger,
        genesis=genesis,
        history=history,
        records=_iter_prefix_records(tree, sequence=body.sequence),
        sequence=body.sequence,
        head_principals=lambda root: principal_registry_from_tree(tree, semantic_root=root),
        compiler=compiler,
    )
    head_record = prefix[-1].record
    assert head_record is not None
    # The trie is rebuilt from the re-derived members and its root is required to
    # reproduce, so the warm cache the suffix updates in place is proven at the
    # cold start rather than trusted from the file.
    record_domains = merkle_domains_for_generation(
        CompilerCoordinate(rule_digest=head_record.compiler_digest),
        sequence=body.sequence,
    )
    try:
        merkle = verify_merkle_tree(
            members,
            claimed_root=body.merkle_root,
            domains=record_domains,
        )
    except CruxibleError as exc:
        raise ReplayCheckpointError(
            "checkpoint merkle manifest root does not reproduce from its coordinate tree"
        ) from exc
    if merkle.root.tagged != head_record.candidate.candidate_manifest_root:
        raise ReplayCheckpointError(
            "checkpoint coordinate tree differs from the manifest root its change set accepted"
        )
    if members != body.members:
        raise ReplayCheckpointError("checkpoint member manifest differs from its coordinate tree")
    _require_prefix_matches(ledger, body, prefix)

    def verified_window() -> tuple[dict[str, bytes], EvaluatedTreeState]:
        return tree, EvaluatedTreeState(
            members=members,
            merkle=merkle,
            # Rebuilt from the coordinate's own member bytes. A checkpoint elides
            # the prefix's law evaluation, never the state the suffix reads.
            dependencies=build_dependency_index(projected, by_name=True),
            claim_subjects=build_claim_subject_index(projected),
        )

    return CheckpointSeed(prefix, window=verified_window)


def _require_prefix_matches(
    ledger: GitLedger,
    body: ReplayCheckpointBodyV3,
    prefix: tuple[CheckpointGeneration, ...],
) -> None:
    head = prefix[-1]
    if body.compiler != head.compiler:
        raise ReplayCheckpointError("checkpoint compiler coordinate differs from accepted history")
    if head.semantic_root.tagged != body.semantic_root:
        raise ReplayCheckpointError("re-derived semantic root differs from the checkpoint")
    if head.generation_root.tagged != body.generation_root:
        raise ReplayCheckpointError("re-derived generation root differs from the checkpoint")
    if prefix[-2].generation_root.tagged != body.parent_generation_root:
        raise ReplayCheckpointError("re-derived parent generation root differs from the checkpoint")
    if body.principals != head.principals:
        raise ReplayCheckpointError("checkpoint principal registry differs from its coordinate")

    daemon = prefix[-2].principals.require_active("daemon")
    if not ledger.verify_commit_with_public_key(
        head.oid,
        principal_id="daemon",
        public_key_hex=daemon.public_key,
    ):
        raise ReplayCheckpointError("checkpoint generation daemon signature does not verify")
    note = ledger.read_generation_note(head.oid)
    if note is not None:
        expected = canonical_bytes(head.descriptor.model_dump(mode="json")) + b"\n"
        if note != expected:
            raise ReplayCheckpointError(
                "ledger generation note differs from the re-derived checkpoint descriptor"
            )


def load_verified_checkpoint(
    ledger: GitLedger,
    directory: Path | None,
    *,
    genesis: VerifiedGenesis,
    instance_id: str,
    object_format: GitObjectFormat,
    compiler: CompilerCoordinate,
    genesis_coordinate: GenesisCoordinate,
) -> CheckpointSeed | None:
    """Return a verified seed, or `None` after discarding an unusable checkpoint.

    A checkpoint that fails any check is never partially believed: it is deleted
    and the caller performs an ordinary genesis-rooted replay. The refusal net is
    deliberately wide -- a corrupt cache must never be able to crash a reopen
    that would otherwise have succeeded from genesis.
    """

    if directory is None:
        return None
    try:
        record = load_checkpoint_file(directory)
        if record is None:
            return None
        verified = _checkpoint_verified(directory, record)
        seed = verify_checkpoint(
            ledger,
            record,
            genesis=genesis,
            instance_id=instance_id,
            object_format=object_format,
            compiler=compiler,
            genesis_coordinate=genesis_coordinate,
            verified=verified,
        )
        if not verified:
            _record_checkpoint_verified(directory, record.checkpoint_digest)
        return seed
    except (CruxibleError, OSError, ValueError):
        discard_checkpoint(directory)
        return None


__all__ = [
    "CHECKPOINT_DIRECTORY",
    "CHECKPOINT_FILE",
    "CHECKPOINT_TAG",
    "DEFAULT_CHECKPOINT_INTERVAL",
    "QUIET_CHECKPOINT_SECONDS",
    "CheckpointGeneration",
    "CheckpointSeed",
    "QuietCheckpointWriter",
    "ReplayCheckpointBodyV3",
    "ReplayCheckpointDigest",
    "ReplayCheckpointFileV3",
    "checkpoint_body",
    "checkpoint_digest",
    "checkpoint_path",
    "members_for_tree",
    "discard_checkpoint",
    "load_checkpoint_file",
    "load_verified_checkpoint",
    "render_checkpoint",
    "verify_checkpoint",
    "write_checkpoint",
]
