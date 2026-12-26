"""Filesystem persistence for immutable proposal and candidate evidence."""

from __future__ import annotations

import bisect
import hashlib
import json
import os
import secrets
import stat
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeVar

if TYPE_CHECKING:
    from cruxible_core.indexes.proposals.proposal_index import ProposalIndex
    from cruxible_core.ledger.git import GitLedger

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from cruxible_client.contracts.attestations import (
    ApprovalSubmission,
    approval_digest,
    approval_statement_bytes,
)
from cruxible_client.contracts.candidates import (
    CandidateRecord,
    render_candidate_record,
)
from cruxible_client.contracts.canonical import (
    CandidateDigest,
    ProposalDigest,
    Sha256Value,
    canonical_bytes,
    canonical_digest,
)
from cruxible_client.contracts.errors import (
    ProposalIntegrityError,
    ProposalNotFoundError,
    ProposalRejectedError,
    ProposalWithdrawnError,
)
from cruxible_client.contracts.file_catalog import FileCompilationManifest
from cruxible_client.contracts.proposal_models import ProposalItemReason, ProposalItemReasonLink
from cruxible_core.authoring.id_prefixes import resolve_id_prefix
from cruxible_core.errors import CoreError
from cruxible_core.proposals.candidate_review_summary import (
    CandidateReviewSummary,
    candidate_review_summary_of,
    parse_candidate_evidence,
    read_candidate_bytes,
    read_candidate_review_summary,
)
from cruxible_core.proposals.proposal_notes import (
    admission_bytes,
    evaluation_bytes,
    proposal_admission_id,
)
from cruxible_core.proposals.proposals import (
    ProposalAdmissionRecord,
    ProposalAdmissionRequest,
    ProposalEvaluationRecord,
    ProposalWithdrawalRecord,
)
from cruxible_core.storage import fsync_directory as _fsync_directory
from cruxible_core.storage.preview_fence import is_previewing, refuse_write_while_previewing

_EvidenceModelT = TypeVar("_EvidenceModelT", bound=BaseModel)

ITEM_REASONS_BUNDLE_TAG = "playbill-proposal-item-reasons-v1"
AUTHORING_ORIGINS_BUNDLE_TAG: Literal["cruxible-proposal-authoring-origins-v1"] = (
    "cruxible-proposal-authoring-origins-v1"
)
AuthoringOriginValue = Literal["explicit", "defaulted", "inferred", "inherited"]


class AuthoringOriginsConflictError(CoreError):
    """Raised when an already-admitted proposal holds different authoring origins."""

    error_code = "cruxible.proposal.authoring_origins_conflict"


class _AuthoringOriginsRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["cruxible-proposal-authoring-origins-v1"] = AUTHORING_ORIGINS_BUNDLE_TAG
    proposal_id: str
    candidate_digest: str
    origins: dict[str, dict[str, AuthoringOriginValue]]


@dataclass(frozen=True)
class _CachedItemReasonBundle:
    stat_key: tuple[int, int, int, int]
    operation: str
    reasons: Mapping[str, dict[str, Any]]
    sorted_keys: tuple[str, ...]


_ITEM_REASON_BUNDLE_CACHE_MAX = 32
_ITEM_REASON_BUNDLE_LOCK = threading.Lock()
_ITEM_REASON_BUNDLE_CACHE: OrderedDict[str, _CachedItemReasonBundle] = OrderedDict()


def _atomic_exclusive_canonical_write(path: Path, payload: bytes) -> None:
    """Write ``payload`` to a private temp file, fsync, and publish atomically via ``os.link``.

    Never creates ``path`` with partial contents, never replaces an existing winner, and
    verifies + fsyncs the winner on identical retry (refusing any conflict).
    """

    parent = path.parent
    tmp_path = parent / f".tmp.{os.getpid()}.{secrets.token_hex(6)}.{path.name}"
    fd: int | None = None
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            if written <= 0:  # pragma: no cover - defensive OS contract
                raise ProposalIntegrityError("proposal evidence write made no progress")
            view = view[written:]
        os.fsync(fd)
        os.close(fd)
        fd = None
        try:
            os.link(tmp_path, path)
        except FileExistsError:
            verify_fd: int | None = None
            try:
                verify_fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                if not stat.S_ISREG(os.fstat(verify_fd).st_mode):
                    raise ProposalIntegrityError("immutable proposal evidence path is occupied")
                with os.fdopen(verify_fd, "rb", closefd=False) as stream:
                    if stream.read() != payload:
                        raise ProposalIntegrityError("immutable proposal evidence path is occupied")
                os.fsync(verify_fd)
            except ProposalIntegrityError:
                raise
            except OSError as exc:
                raise ProposalIntegrityError(
                    "existing proposal evidence could not be persisted"
                ) from exc
            finally:
                if verify_fd is not None:
                    os.close(verify_fd)
    except ProposalIntegrityError:
        raise
    except OSError as exc:
        raise ProposalIntegrityError("proposal evidence could not be persisted") from exc
    finally:
        if fd is not None:
            os.close(fd)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
    _fsync_directory(parent)


def _exclusive_canonical_write(path: Path, payload: bytes, *, durable: bool = True) -> None:
    descriptor: int | None = None
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        view = memoryview(payload)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:  # pragma: no cover - defensive OS contract
                raise ProposalIntegrityError("proposal evidence write made no progress")
            view = view[written:]
        if durable:
            os.fsync(descriptor)
    except FileExistsError:
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ProposalIntegrityError("immutable proposal evidence path is occupied")
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                if stream.read() != payload:
                    raise ProposalIntegrityError("immutable proposal evidence path is occupied")
            # An interrupted writer may have written every byte without reaching
            # its fsync. Retry proves and flushes the same opened inode before
            # derived publication, then flushes the directory below as usual.
            if durable:
                os.fsync(descriptor)
        except OSError as exc:
            raise ProposalIntegrityError(
                "existing proposal evidence could not be persisted"
            ) from exc
    except OSError as exc:
        raise ProposalIntegrityError("proposal evidence could not be persisted") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
    if durable:
        _fsync_directory(path.parent)


@dataclass(frozen=True)
class SettledCandidate:
    """An accepted candidate and its approvals, as the change-set record settled them."""

    candidate: CandidateRecord
    approvals: tuple[ApprovalSubmission, ...]


# Where a retired accepted candidate's settlement is found: candidates/<hex>.settled.
SETTLED_CANDIDATE_SUFFIX = ".settled"


class SettledCandidateLocator(BaseModel):
    """Names the accepted generation whose change-set record holds a retired candidate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-settled-candidate-v1"] = "playbill-settled-candidate-v1"
    candidate_digest: str
    sequence: int = Field(ge=0)
    git_oid: str
    changeset_digest: str


ClosedCandidateOutcome = Literal["withdrawn", "rejected", "superseded"]


class ClosedCandidateLocator(BaseModel):
    """Compact locator left when a withdrawn, rejected, or superseded candidate is retired."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-closed-candidate-v1"] = "playbill-closed-candidate-v1"
    candidate_digest: str
    proposal_id: str
    outcome: ClosedCandidateOutcome
    parent_semantic_root: str


class ProposalEvidenceStore:
    """Immutable out-of-band proposal/candidate evidence; never accepted authority.

    An accepted proposal's candidate and approvals are redundant with its
    change-set record, which carries every candidate field and the approvals
    settlement verified. Once retired (``retire_settled_candidate``) the files
    are gone and ``settled`` answers from the record instead, for every reader.
    """

    def __init__(
        self,
        root: Path,
        *,
        index: ProposalIndex | None = None,
        transport: GitLedger | None = None,
        settled: Callable[[str], SettledCandidate | None] | None = None,
        settled_summary: Callable[[str], CandidateReviewSummary | None] | None = None,
    ) -> None:
        if root.is_symlink() or not root.is_dir():
            raise ProposalIntegrityError("proposal evidence root must be an existing directory")
        self.root = root.resolve(strict=True)
        self.index = index
        if index is not None:
            index.bind_source_root(self.root)
        self.transport = transport
        self.settled = settled
        self.settled_summary = settled_summary
        self._pending_records: dict[str, dict[str, Path]] | None = None
        self.proposals = self._directory("proposals")
        self.evaluations = self._directory("evaluations")
        self.candidates = self._directory("candidates")
        self.approvals = self._directory("approvals")
        self.source_compilations = self._directory("source-compilations")
        self.withdrawals = self._directory("withdrawals")
        self.item_reasons = self._directory("item-reasons")
        self.item_reason_links = self._directory("item-reason-links")
        self.authoring_origins = self._directory("authoring-origins")

    def _directory(self, name: str) -> Path:
        path = self.root / name
        if is_previewing():
            # A preview reads, and writes nothing (R12): a directory no record
            # has been written to yet holds nothing to read, so it is not made.
            if path.is_symlink() or (path.exists() and not path.is_dir()):
                raise ProposalIntegrityError("proposal evidence directory is not trustworthy")
            return path.resolve(strict=False)
        path.mkdir(mode=0o700, exist_ok=True)
        if path.is_symlink() or not path.is_dir():
            raise ProposalIntegrityError("proposal evidence directory is not trustworthy")
        if stat.S_IMODE(path.stat().st_mode) != 0o700:
            os.chmod(path, 0o700)
        return path.resolve(strict=True)

    @contextmanager
    def publication(self) -> Iterator[None]:
        """Publish existing source writes as one admission-last locator update."""
        if self.index is None or self._pending_records is not None:
            yield
        else:
            with self.index.publication(self):
                yield

    def _write_record(self, kind: str, identity: str, path: Path, payload: bytes) -> None:
        with self.publication():
            if self.index is not None and kind == "evaluation":
                # A second digest-named evaluation is a duplicate, even if the
                # caller has not yet reached its admission write.
                connection = self.index._connection
                assert connection is not None
                old = connection.execute(
                    "SELECT evaluation_path FROM proposals WHERE proposal_id=?", (identity,)
                ).fetchone()
                located = self.root / old[0] if old and old[0] else None
                if located is not None and located != path:
                    raise ProposalIntegrityError("proposal evidence contains multiple evaluations")
            _exclusive_canonical_write(path, payload)
            if self._pending_records is not None:
                self._pending_records.setdefault(kind, {})[identity] = path

    def write_admission(self, record: ProposalAdmissionRecord) -> Path:
        path = self.proposals / f"{record.proposal_id.removeprefix('sha256:')}.json"
        self._write_record("admission", record.proposal_id, path, admission_bytes(record))
        return path

    def write_evaluation(self, record: ProposalEvaluationRecord) -> Path:
        digest = canonical_digest(
            "playbill-proposal-evaluation-v1",
            {key: value for key, value in record.model_dump(mode="json").items() if key != "tag"},
        )
        path = self.evaluations / f"{digest}.json"
        self._write_record("evaluation", record.proposal_id, path, evaluation_bytes(record))
        return path

    def write_candidate(self, record: CandidateRecord) -> Path:
        name = record.candidate_digest.removeprefix("sha256:")
        path = self.candidates / f"{name}.json"
        self._write_record(
            "candidate", record.candidate_digest, path, render_candidate_record(record)
        )
        # If an identical candidate digest was previously retired as closed
        # (withdrawn/rejected/superseded), clear its closed locator now that an
        # active proposal restores the full candidate bytes.
        locator_path = self.candidates / f"{name}{SETTLED_CANDIDATE_SUFFIX}"
        if locator_path.is_file() and not locator_path.is_symlink():
            if self._locator_tag(locator_path) == "playbill-closed-candidate-v1":
                with self.publication():
                    locator_path.unlink(missing_ok=True)
                    _fsync_directory(self.candidates)
                    if self._pending_records is not None:
                        self._pending_records.setdefault("candidate", {})[
                            record.candidate_digest
                        ] = path
        return path

    def write_withdrawal(self, record: ProposalWithdrawalRecord) -> Path:
        """Persist one terminal withdrawal beside the admission it retires.

        Immutable like every other record here: the exclusive write makes a
        second withdrawal of the same proposal either a no-op, when the bytes
        are identical, or a refusal, so a withdrawal's reason cannot be rewritten
        after the fact.
        """

        path = self.withdrawals / f"{record.proposal_id.removeprefix('sha256:')}.json"
        self._write_record(
            "withdrawal",
            record.proposal_id,
            path,
            canonical_bytes(record.model_dump(mode="json")) + b"\n",
        )
        return path

    def read_withdrawal(self, proposal_id: str) -> ProposalWithdrawalRecord | None:
        """Return this proposal's withdrawal, or None when it has not been withdrawn."""

        ProposalDigest.from_tagged(proposal_id)
        if self.index is not None:
            row = self.index.locate(self, proposal_id)
            if row["withdrawal_path"] is None:
                return None
            return self._read_located(row, "withdrawal", ProposalWithdrawalRecord)
        path = self.withdrawals / f"{proposal_id.removeprefix('sha256:')}.json"
        if not path.exists():
            return None
        record = self._read_model(path, ProposalWithdrawalRecord, label="proposal withdrawal")
        if record.proposal_id != proposal_id:
            raise ProposalIntegrityError("withdrawal evidence names another proposal")
        return record

    def refuse_closed(self, proposal_id: str) -> None:
        """Refuse a settlement door asked to settle a withdrawn or rejected proposal.

        Every door that would settle a proposal calls this: approval,
        activation, and readmission. Without it a withdrawal or rejection is a
        note in the inventory rather than a terminal transition -- the proposal
        could be approved and activated, and the list would then report it
        `accepted`, which is the outcome the record says will never happen.
        """

        record = self.read_withdrawal(proposal_id)
        if record is None:
            return
        if record.kind == "rejected":
            raise ProposalRejectedError(
                record.proposal_id,
                actor_id=record.actor_id,
                reason=record.reason,
                rejected_at=record.withdrawn_at,
            )
        raise ProposalWithdrawnError(
            record.proposal_id,
            actor_id=record.actor_id,
            reason=record.reason,
            withdrawn_at=record.withdrawn_at,
            superseded_by=record.superseded_by,
        )

    # -- Procedure item reasons ---------------------------------------------------

    def _item_reason_directory(self, operation: str) -> Path:
        return self.item_reasons / hashlib.sha256(operation.encode("utf-8")).hexdigest()

    def _item_reason_file(self, operation: str) -> Path:
        return self.item_reasons / (hashlib.sha256(operation.encode("utf-8")).hexdigest() + ".json")

    @staticmethod
    def _item_reason_name(path: str) -> str:
        return hashlib.sha256(path.encode("utf-8")).hexdigest() + ".json"

    @staticmethod
    def _item_reason_key(path: str) -> str:
        return hashlib.sha256(path.encode("utf-8")).hexdigest()

    def _read_legacy_item_reasons(self, operation: str) -> dict[str, dict[str, Any]] | None:
        """Load all validated members from a legacy per-member directory, or None when absent."""

        directory = self._item_reason_directory(operation)
        if not directory.exists() and not directory.is_symlink():
            return None
        if directory.is_symlink() or not directory.is_dir():
            raise ProposalIntegrityError("legacy proposal item reason directory is not trustworthy")
        legacy: dict[str, dict[str, Any]] = {}
        for entry in sorted(directory.iterdir(), key=lambda item: item.name):
            if not entry.name.endswith(".json"):
                continue
            record = self._read_model(entry, ProposalItemReason, label="proposal item reason")
            expected_name = self._item_reason_name(record.path)
            if record.operation != operation or entry.name != expected_name:
                raise ProposalIntegrityError("proposal item reason names another member")
            legacy[self._item_reason_key(record.path)] = record.model_dump(mode="json")
        return legacy

    def write_item_reasons(self, records: tuple[ProposalItemReason, ...]) -> None:
        """Persist each operation's item reasons in one canonical JSON bundle per operation.

        Immutable like every record here and idempotent: written to a private temp file,
        fsynced, and published atomically via ``os.link`` without replacing an existing
        winner (identical retry verifies and succeeds, conflicting retry refuses). When a
        legacy per-member directory exists for an operation from a pre-upgrade run, retried
        members are verified against it and the complete legacy set is preserved before
        publishing so legacy reasons are never shadowed or altered.
        """

        by_operation: dict[str, dict[str, dict[str, Any]]] = {}
        for record in records:
            reasons = by_operation.setdefault(record.operation, {})
            key = self._item_reason_key(record.path)
            encoded = record.model_dump(mode="json")
            if key in reasons and reasons[key] != encoded:
                raise ProposalIntegrityError("proposal item reason conflicts for same member path")
            reasons[key] = encoded
        for operation, reasons in sorted(by_operation.items()):
            merged = dict(reasons)
            legacy = self._read_legacy_item_reasons(operation)
            if legacy is not None:
                for key, encoded in merged.items():
                    if key in legacy and legacy[key] != encoded:
                        raise ProposalIntegrityError(
                            "proposal item reason conflicts with existing legacy record"
                        )
                merged = {**legacy, **merged}
            bundle = {
                "tag": ITEM_REASONS_BUNDLE_TAG,
                "operation": operation,
                "reasons": merged,
            }
            _atomic_exclusive_canonical_write(
                self._item_reason_file(operation),
                canonical_bytes(bundle) + b"\n",
            )

    def _read_item_reason_bundle(self, operation: str) -> _CachedItemReasonBundle | None:
        """Read one coalesced per-operation item-reason bundle, or None when absent."""

        path = self._item_reason_file(operation)
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ProposalIntegrityError("proposal item reason bundle is invalid") from exc
        if not stat.S_ISREG(st.st_mode):
            raise ProposalIntegrityError("proposal item reason bundle is not trustworthy")
        stat_key = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
        cache_key = str(path)
        with _ITEM_REASON_BUNDLE_LOCK:
            cached = _ITEM_REASON_BUNDLE_CACHE.get(cache_key)
            if cached is not None and cached.stat_key == stat_key and cached.operation == operation:
                _ITEM_REASON_BUNDLE_CACHE.move_to_end(cache_key)
                return cached
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                fst = os.fstat(descriptor)
                if not stat.S_ISREG(fst.st_mode):
                    raise ProposalIntegrityError("proposal item reason bundle is not trustworthy")
                opened_stat_key = (fst.st_dev, fst.st_ino, fst.st_size, fst.st_mtime_ns)
                with os.fdopen(descriptor, "rb", closefd=False) as stream:
                    raw = stream.read()
            finally:
                os.close(descriptor)
            decoded = json.loads(raw.decode("utf-8"))
        except ProposalIntegrityError:
            raise
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProposalIntegrityError("proposal item reason bundle is invalid") from exc
        if (
            not isinstance(decoded, dict)
            or decoded.get("tag") != ITEM_REASONS_BUNDLE_TAG
            or decoded.get("operation") != operation
        ):
            raise ProposalIntegrityError("proposal item reason bundle has invalid structure")
        reasons = decoded.get("reasons")
        if not isinstance(reasons, dict) or not all(
            isinstance(key, str) and isinstance(val, dict) for key, val in reasons.items()
        ):
            raise ProposalIntegrityError("proposal item reason bundle has invalid structure")
        normalized = {key: val for key, val in reasons.items()}
        entry = _CachedItemReasonBundle(
            stat_key=opened_stat_key,
            operation=operation,
            reasons=normalized,
            sorted_keys=tuple(sorted(normalized.keys())),
        )
        with _ITEM_REASON_BUNDLE_LOCK:
            _ITEM_REASON_BUNDLE_CACHE[cache_key] = entry
            _ITEM_REASON_BUNDLE_CACHE.move_to_end(cache_key)
            while len(_ITEM_REASON_BUNDLE_CACHE) > _ITEM_REASON_BUNDLE_CACHE_MAX:
                _ITEM_REASON_BUNDLE_CACHE.popitem(last=False)
        return entry

    def _parse_bundled_item_reason(
        self, operation: str, key: str, raw: object
    ) -> ProposalItemReason:
        try:
            record = ProposalItemReason.model_validate(raw)
        except ValidationError as exc:
            raise ProposalIntegrityError("proposal item reason is invalid") from exc
        if record.operation != operation or self._item_reason_key(record.path) != key:
            raise ProposalIntegrityError("proposal item reason names another member")
        return record

    def read_item_reason(self, operation: str, path: str) -> ProposalItemReason | None:
        """The reason recorded for one member of one Procedure operation.

        Reads the coalesced per-operation JSON bundle when present and remains
        backward-compatible with legacy per-member directories from older runs.
        """

        bundle = self._read_item_reason_bundle(operation)
        if bundle is not None:
            key = self._item_reason_key(path)
            raw = bundle.reasons.get(key)
            if raw is None:
                return None
            record = self._parse_bundled_item_reason(operation, key, raw)
            if record.path != path:
                raise ProposalIntegrityError("proposal item reason names another member")
            return record
        file = self._item_reason_directory(operation) / self._item_reason_name(path)
        if not file.exists():
            return None
        record = self._read_model(file, ProposalItemReason, label="proposal item reason")
        if record.operation != operation or record.path != path:
            raise ProposalIntegrityError("proposal item reason names another member")
        return record

    def read_item_reasons(
        self, operation: str, paths: Sequence[str]
    ) -> dict[str, ProposalItemReason]:
        """Bulk-load reasons for ``paths`` from one operation with a single bundle read."""

        unique_paths = list(dict.fromkeys(paths))
        if not unique_paths:
            return {}
        bundle = self._read_item_reason_bundle(operation)
        found: dict[str, ProposalItemReason] = {}
        if bundle is not None:
            for path in unique_paths:
                key = self._item_reason_key(path)
                raw = bundle.reasons.get(key)
                if raw is None:
                    continue
                record = self._parse_bundled_item_reason(operation, key, raw)
                if record.path != path:
                    raise ProposalIntegrityError("proposal item reason names another member")
                found[path] = record
            return found
        directory = self._item_reason_directory(operation)
        if not directory.is_dir():
            return {}
        for path in unique_paths:
            file = directory / self._item_reason_name(path)
            if not file.exists():
                continue
            record = self._read_model(file, ProposalItemReason, label="proposal item reason")
            if record.operation != operation or record.path != path:
                raise ProposalIntegrityError("proposal item reason names another member")
            found[path] = record
        return found

    def write_item_reason_link(self, proposal_id: str, operation: str) -> None:
        """Associate one admitted proposal with the operation whose reasons it carries.

        Immutable and idempotent: the same association again is a no-op, a
        different operation for the same proposal refuses.
        """

        ProposalDigest.from_tagged(proposal_id)
        record = ProposalItemReasonLink(proposal_id=proposal_id, operation=operation)
        _exclusive_canonical_write(
            self.item_reason_links / f"{proposal_id.removeprefix('sha256:')}.json",
            canonical_bytes(record.model_dump(mode="json")) + b"\n",
        )
        _fsync_directory(self.item_reason_links)

    def item_reason_operation(self, admission: ProposalAdmissionRecord) -> str | None:
        """The operation whose item reasons this exact admission carries, if any.

        Read through the admission's own link (a readmission's source
        admission's), never through its ref: refs are reusable author slots.
        """

        current = admission
        seen = {current.proposal_id}
        while current.readmits is not None:
            source = current.readmits.source_proposal_id
            if source in seen:
                raise ProposalIntegrityError("proposal readmission links form a cycle")
            seen.add(source)
            current = self.read_admission(source)
        path = self.item_reason_links / f"{current.proposal_id.removeprefix('sha256:')}.json"
        if not path.exists():
            return None
        link = self._read_model(path, ProposalItemReasonLink, label="proposal item reason link")
        if link.proposal_id != current.proposal_id:
            raise ProposalIntegrityError("proposal item reason link names another proposal")
        # Only an admission the operation's own terminal submitted carries it.
        if current.procedure_operation != link.operation:
            return None
        return link.operation

    def has_authoring_origins(self, proposal_id: str) -> bool:
        """Return whether an immutable authoring-origins file exists for ``proposal_id``."""
        ProposalDigest.from_tagged(proposal_id)
        path = self.authoring_origins / f"{proposal_id.removeprefix('sha256:')}.json"
        return path.exists()

    def write_authoring_origins(
        self,
        proposal_id: str,
        candidate_digest_value: str,
        origins: Mapping[str, Mapping[str, AuthoringOriginValue]],
    ) -> Path | None:
        """Persist candidate-bound per-member authoring origins for one admitted proposal.

        Idempotent retries with identical canonical bytes succeed without rewriting;
        conflicting bytes raise :class:`AuthoringOriginsConflictError` without
        mutating the immutable file on disk.
        """

        refuse_write_while_previewing("proposal_evidence.write_authoring_origins")
        if not origins:
            return None
        ProposalDigest.from_tagged(proposal_id)
        CandidateDigest.from_tagged(candidate_digest_value)
        normalized = {
            path: {k: v for k, v in sorted(fields.items(), key=lambda kv: kv[0].encode("utf-8"))}
            for path, fields in sorted(origins.items(), key=lambda kv: kv[0].encode("utf-8"))
            if fields
        }
        if not normalized:
            return None
        record = _AuthoringOriginsRecord(
            proposal_id=proposal_id,
            candidate_digest=candidate_digest_value,
            origins=normalized,
        )
        path = self.authoring_origins / f"{proposal_id.removeprefix('sha256:')}.json"
        payload = canonical_bytes(record.model_dump(mode="json")) + b"\n"
        try:
            _atomic_exclusive_canonical_write(path, payload)
        except ProposalIntegrityError as exc:
            if path.exists() and path.is_file():
                try:
                    existing_bytes = path.read_bytes()
                except OSError:
                    raise exc
                if existing_bytes != payload:
                    raise AuthoringOriginsConflictError(
                        f"proposal {proposal_id} already holds different authoring origins"
                    ) from exc
            raise
        return path

    def read_authoring_origins(
        self,
        proposal_id: str,
        candidate_digest_value: str,
        *,
        admission: ProposalAdmissionRecord | None = None,
    ) -> dict[str, dict[str, AuthoringOriginValue]]:
        """Read candidate-bound authoring origins, verifying candidate_digest."""

        ProposalDigest.from_tagged(proposal_id)
        CandidateDigest.from_tagged(candidate_digest_value)
        current_id = proposal_id
        current_admission = admission
        seen: set[str] = {current_id}
        while True:
            path = self.authoring_origins / f"{current_id.removeprefix('sha256:')}.json"
            if path.exists():
                record = self._read_model(
                    path, _AuthoringOriginsRecord, label="proposal authoring origins"
                )
                if record.proposal_id != current_id:
                    raise ProposalIntegrityError(
                        "proposal authoring origins evidence names another proposal"
                    )
                if record.candidate_digest != candidate_digest_value:
                    return {}
                return {k: dict(v) for k, v in record.origins.items()}
            if current_admission is None or current_admission.readmits is None:
                return {}
            source_id = current_admission.readmits.source_proposal_id
            if source_id in seen:
                raise ProposalIntegrityError("proposal readmission links form a cycle")
            seen.add(source_id)
            current_id = source_id
            try:
                current_admission = self.read_admission(source_id)
            except (ProposalIntegrityError, ProposalNotFoundError):
                return {}

    def item_reason_page(
        self, operation: str, *, after: str | None, limit: int
    ) -> tuple[tuple[ProposalItemReason, ...], int, str | None]:
        """One page of an operation's item reasons; the total; the next cursor.

        Pages follow the records' stable key order (the SHA-256 digest of each
        member's path), and the cursor is the last record's key. Supports both
        coalesced per-operation bundles and legacy per-member directories.
        """

        bundle = self._read_item_reason_bundle(operation)
        if bundle is not None:
            keys = bundle.sorted_keys
            start = 0 if after is None else bisect.bisect_right(keys, after)
            page_keys = keys[start : start + limit]
            page = tuple(
                self._parse_bundled_item_reason(operation, key, bundle.reasons[key])
                for key in page_keys
            )
            cursor = page_keys[-1] if start + limit < len(keys) else None
            return page, len(keys), cursor
        directory = self._item_reason_directory(operation)
        if not directory.is_dir():
            return (), 0, None
        names = sorted(item.name for item in directory.iterdir() if item.name.endswith(".json"))
        remaining = names if after is None else [name for name in names if name[:-5] > after]
        page_names = remaining[:limit]
        page = tuple(
            self._read_model(directory / name, ProposalItemReason, label="proposal item reason")
            for name in page_names
        )
        cursor = page_names[-1][:-5] if len(remaining) > limit else None
        return page, len(names), cursor

    def write_source_compilation(self, manifest: FileCompilationManifest) -> Path:
        """Persist a path-free immutable compile receipt beside proposal exhaust."""

        path = self.source_compilations / (
            f"{manifest.compilation_digest.removeprefix('sha256:')}.json"
        )
        _exclusive_canonical_write(
            path,
            canonical_bytes(manifest.model_dump(mode="json")) + b"\n",
        )
        return path

    def read_source_compilation(self, compilation_digest: str) -> FileCompilationManifest:
        Sha256Value.from_tagged(compilation_digest)
        path = self.source_compilations / f"{compilation_digest.removeprefix('sha256:')}.json"
        return self._read_model(
            path,
            FileCompilationManifest,
            label="source compilation",
        )

    def resolve_proposal_id(self, proposal_id: str) -> str:
        """Accept a unique sha256: prefix where a full proposal id is expected."""

        if self.index is not None:
            if len(proposal_id) == 71:
                # A malformed full-length id is returned unchanged, so the
                # caller's own typed refusal names it rather than a ValueError.
                return proposal_id
            ids = tuple(
                row["proposal_id"]
                for row in self.index.rows(
                    self, "proposal_id>=? AND proposal_id<?", (proposal_id, proposal_id + "\uffff")
                )
            )
        else:
            ids = tuple(f"sha256:{path.stem}" for path in self.proposals.glob("*.json"))
        return resolve_id_prefix(
            proposal_id,
            ids,
            marker="sha256:",
            label="proposal",
        )

    def read_admission(self, proposal_id: str) -> ProposalAdmissionRecord:
        """Read one canonical immutable admission by its public proposal ID."""

        selector = proposal_id
        proposal_id = self.resolve_proposal_id(proposal_id)
        try:
            ProposalDigest.from_tagged(proposal_id)
        except ValueError as exc:
            raise ProposalNotFoundError(selector) from exc
        if self.index is not None:
            rows = self.index.rows(self, "proposal_id=?", (proposal_id,))
            if not rows:
                raise ProposalNotFoundError(selector)
            return self._read_located(
                rows[0],
                "admission",
                ProposalAdmissionRecord,
                render=admission_bytes,
            )
        path = self.proposals / f"{proposal_id.removeprefix('sha256:')}.json"
        if not path.exists():
            raise ProposalNotFoundError(selector)
        record = self._read_model(
            path,
            ProposalAdmissionRecord,
            label="proposal admission",
            render=admission_bytes,
        )
        if record.proposal_id != proposal_id:
            raise ProposalIntegrityError("proposal admission lookup names another admission")
        return record

    def admissions_at_target(self, target_ref: str) -> tuple[ProposalAdmissionRecord, ...]:
        """The admissions submitted under one exact target ref, through its locator.

        A dedupe by target ref reads these, never every admission retained.
        """

        if self.index is not None:
            return tuple(
                self._read_located(
                    row, "admission", ProposalAdmissionRecord, render=admission_bytes
                )
                for row in self.index.rows(
                    self, "target_ref=? AND admission_path IS NOT NULL", (target_ref,)
                )
            )
        return tuple(item for item in self.list_admissions() if item.target_ref == target_ref)

    def list_admissions(self) -> tuple[ProposalAdmissionRecord, ...]:
        """List canonical admissions in stable evidence-filename order."""

        if self.index is not None:
            return tuple(
                self._read_located(
                    row, "admission", ProposalAdmissionRecord, render=admission_bytes
                )
                for row in self.index.rows(self, "admission_path IS NOT NULL")
            )
        return tuple(
            self._read_model(
                path,
                ProposalAdmissionRecord,
                label="proposal admission",
                render=admission_bytes,
            )
            for path in sorted(self.proposals.glob("*.json"), key=lambda item: item.name)
        )

    def read_evaluation(self, proposal_id: str) -> ProposalEvaluationRecord:
        """Resolve the sole canonical evaluation recorded for one admission."""

        ProposalDigest.from_tagged(proposal_id)
        if self.index is not None:
            row = self.index.locate(self, proposal_id)
            if row["evaluation_path"] is None:
                raise ProposalIntegrityError(
                    "proposal evidence must contain exactly one evaluation for the admission"
                )
            return self._read_located(row, "evaluation", ProposalEvaluationRecord)
        # Explicit cold/recovery operation for an unbound source store.
        matches: list[ProposalEvaluationRecord] = []
        for path in sorted(self.evaluations.glob("*.json"), key=lambda item: item.name):
            record = self._read_model(path, ProposalEvaluationRecord, label="proposal evaluation")
            if record.proposal_id == proposal_id:
                matches.append(record)
        if len(matches) != 1:
            raise ProposalIntegrityError(
                "proposal evidence must contain exactly one evaluation for the admission"
            )
        return matches[0]

    def list_evaluations(self) -> tuple[ProposalEvaluationRecord, ...]:
        """List canonical evaluations in stable evidence-filename order."""

        if self.index is not None:
            return tuple(
                self._read_located(row, "evaluation", ProposalEvaluationRecord)
                for row in self.index.rows(self, "evaluation_path IS NOT NULL")
            )
        return tuple(
            self._read_model(path, ProposalEvaluationRecord, label="proposal evaluation")
            for path in sorted(self.evaluations.glob("*.json"), key=lambda item: item.name)
        )

    def read_candidate(self, candidate_digest_value: str) -> CandidateRecord:
        """Read one canonical validated candidate by its frozen C_s digest.

        A retired accepted candidate is rebuilt from its change-set record.
        A retired closed (withdrawn, rejected, or superseded) candidate raises
        its typed closing refusal via ``refuse_closed()``.
        """

        raw = read_candidate_bytes(self.candidates, candidate_digest_value, missing_ok=True)
        if raw is None:
            settled = None if self.settled is None else self.settled(candidate_digest_value)
            if settled is not None:
                return settled.candidate
            closed = self.read_closed_locator(candidate_digest_value)
            if closed is not None:
                self.refuse_closed(closed.proposal_id)
                raise ProposalIntegrityError(
                    "retired closed candidate locator has no matching withdrawal record"
                )
            raise ProposalIntegrityError(
                "validated candidate evidence is missing or not a regular file"
            )
        return parse_candidate_evidence(raw, expected_digest=candidate_digest_value)

    def read_candidate_review_summary_if_present(
        self, candidate_digest_value: str
    ) -> CandidateReviewSummary | None:
        """Read immutable prose/parent metadata; absent interrupted writes stay absent.

        A retired accepted candidate's metadata comes from its change-set record;
        a retired closed (withdrawn/rejected/superseded) candidate's parent root
        comes from its compact closed locator.
        """

        summary = read_candidate_review_summary(self.candidates, candidate_digest_value)
        if summary is not None:
            return summary
        closed = self.read_closed_locator(candidate_digest_value)
        if closed is not None:
            return CandidateReviewSummary(
                parent_semantic_root=closed.parent_semantic_root,
                summary=f"{closed.outcome} proposal",
                member_roll="",
            )
        if self.settled_summary is not None:
            return self.settled_summary(candidate_digest_value)
        if self.settled is None:
            return None
        settled = self.settled(candidate_digest_value)
        return None if settled is None else candidate_review_summary_of(settled.candidate)

    @staticmethod
    def _locator_tag(path: Path) -> str | None:
        try:
            decoded = json.loads(path.read_bytes())
        except (OSError, ValueError):
            return None
        tag = decoded.get("tag") if isinstance(decoded, dict) else None
        return tag if isinstance(tag, str) else None

    def read_settled_locator(self, candidate_digest_value: str) -> SettledCandidateLocator | None:
        """The locator a retirement left for an accepted candidate, if it was retired."""

        CandidateDigest.from_tagged(candidate_digest_value)
        path = self.candidates / (
            candidate_digest_value.removeprefix("sha256:") + SETTLED_CANDIDATE_SUFFIX
        )
        if not path.exists() and not path.is_symlink():
            return None
        if not path.is_symlink() and self._locator_tag(path) == "playbill-closed-candidate-v1":
            return None
        locator = self._read_model(path, SettledCandidateLocator, label="settled candidate")
        if locator.candidate_digest != candidate_digest_value:
            raise ProposalIntegrityError("settled candidate locator names another candidate")
        return locator

    def read_closed_locator(self, candidate_digest_value: str) -> ClosedCandidateLocator | None:
        """The compact locator left for a withdrawn, rejected, or superseded candidate."""

        CandidateDigest.from_tagged(candidate_digest_value)
        name = candidate_digest_value.removeprefix("sha256:")
        path = self.candidates / (name + SETTLED_CANDIDATE_SUFFIX)
        if not path.exists() and not path.is_symlink():
            return None
        if (self.candidates / f"{name}.json").exists():
            return None
        if not path.is_symlink() and self._locator_tag(path) == "playbill-settled-candidate-v1":
            return None
        locator = self._read_model(path, ClosedCandidateLocator, label="closed candidate")
        if locator.candidate_digest != candidate_digest_value:
            raise ProposalIntegrityError("closed candidate locator names another candidate")
        return locator

    def retire_settled_candidate(
        self,
        locator: SettledCandidateLocator | ClosedCandidateLocator,
        settled: SettledCandidate | None = None,
    ) -> tuple[bool, bool]:
        """Replace a terminal candidate's file with its compact ``.settled`` locator.

        For accepted candidates (``SettledCandidateLocator``), deletes the
        candidate file and its approvals that the change-set record also holds.
        The locator is written first, so every reader finds the record before
        the file goes. The candidate file goes only if its bytes are exactly
        the candidate the record rebuilds; the approvals only if they are
        exactly the approvals the record settled, so an approval submitted
        after acceptance (or unused by a mandate) is never deleted.

        For closed proposals (``ClosedCandidateLocator``: withdrawn, rejected,
        or superseded with no open or accepted proposal sharing the digest),
        writes the compact locator first and removes only the candidate JSON
        file (preserving any recorded withdrawals, refusal claims, and approvals).

        Returns (candidate removed, approvals removed). One index publication
        rereads the rows that name the candidate.
        """

        refuse_write_while_previewing("proposal evidence retention")
        digest = locator.candidate_digest
        CandidateDigest.from_tagged(digest)
        name = digest.removeprefix("sha256:")
        path = self.candidates / f"{name}.json"
        locator_path = self.candidates / f"{name}{SETTLED_CANDIDATE_SUFFIX}"

        if isinstance(locator, ClosedCandidateLocator):
            ProposalDigest.from_tagged(locator.proposal_id)
            with self.publication():
                if locator_path.exists() or locator_path.is_symlink():
                    if self._locator_tag(locator_path) == "playbill-settled-candidate-v1":
                        return False, False
                raw = read_candidate_bytes(self.candidates, digest, missing_ok=True)
                if raw is None:
                    return False, False
                parsed = parse_candidate_evidence(raw, expected_digest=digest)
                if parsed.candidate.parent_semantic_root != locator.parent_semantic_root:
                    raise ProposalIntegrityError(
                        "closed candidate locator differs from candidate parent semantic root"
                    )
                if not locator_path.exists():
                    _exclusive_canonical_write(
                        locator_path, canonical_bytes(locator.model_dump(mode="json")) + b"\n"
                    )
                path.unlink()
                _fsync_directory(self.candidates)
                if self._pending_records is not None:
                    self._pending_records.setdefault("candidate", {})[digest] = path
            return True, False

        if settled is None:
            raise ProposalIntegrityError(
                "retiring an accepted candidate requires its settled change-set record"
            )
        if settled.candidate.candidate_digest != digest:
            raise ProposalIntegrityError("settled candidate differs from its locator")
        approvals = self.approvals / name
        with self.publication():
            if (
                locator_path.is_file()
                and not locator_path.is_symlink()
                and self._locator_tag(locator_path) == "playbill-closed-candidate-v1"
            ):
                locator_path.unlink()
                _fsync_directory(self.candidates)
            if not locator_path.exists():
                _exclusive_canonical_write(
                    locator_path, canonical_bytes(locator.model_dump(mode="json")) + b"\n"
                )
            candidate_removed = False
            raw = read_candidate_bytes(self.candidates, digest, missing_ok=True)
            if raw is not None and raw == render_candidate_record(settled.candidate):
                path.unlink()
                _fsync_directory(self.candidates)
                candidate_removed = True
            approvals_removed = False
            if approvals.is_dir() and not approvals.is_symlink():
                files = {
                    item.name: item.read_bytes()
                    for item in approvals.iterdir()
                    if item.is_file() and not item.is_symlink()
                }
                settled_files = {
                    f"{submission.attestation.signer_id}.json": canonical_bytes(
                        submission.model_dump(mode="json")
                    )
                    + b"\n"
                    for submission in settled.approvals
                }
                if files == settled_files and len(files) == len(tuple(approvals.iterdir())):
                    for item in files:
                        (approvals / item).unlink()
                    approvals.rmdir()
                    _fsync_directory(self.approvals)
                    approvals_removed = True
            if self._pending_records is not None and (candidate_removed or approvals_removed):
                self._pending_records.setdefault("candidate", {})[digest] = path
        return candidate_removed, approvals_removed

    def has_approval_file(self, candidate_digest: str, signer_id: str) -> bool:
        return (
            self.approvals / candidate_digest.removeprefix("sha256:") / f"{signer_id}.json"
        ).exists()

    def write_approval(
        self,
        candidate_digest_value: str,
        submission: ApprovalSubmission,
    ) -> Path:
        """Persist one public approval per candidate/signer; never private material."""

        CandidateDigest.from_tagged(candidate_digest_value)
        if submission.attestation.payload_digest != candidate_digest_value:
            raise ProposalIntegrityError("approval payload differs from evidence candidate")
        candidate_directory = self.approvals / candidate_digest_value.removeprefix("sha256:")
        candidate_directory.mkdir(mode=0o700, exist_ok=True)
        if candidate_directory.is_symlink() or not candidate_directory.is_dir():
            raise ProposalIntegrityError("approval evidence directory is not trustworthy")
        os.chmod(candidate_directory, 0o700)
        path = candidate_directory / f"{submission.attestation.signer_id}.json"
        _exclusive_canonical_write(
            path,
            canonical_bytes(submission.model_dump(mode="json")) + b"\n",
        )
        return path

    def read_approvals(self, candidate_digest_value: str) -> tuple[ApprovalSubmission, ...]:
        """Return canonical public approvals in the verifier's required signer order.

        A retired accepted candidate's approvals are the ones its record
        settled together with any submitted after it (still files): every
        signer appears once, and a file that disagrees with the record's
        approval by the same signer refuses the read.
        """

        CandidateDigest.from_tagged(candidate_digest_value)
        candidate_directory = self.approvals / candidate_digest_value.removeprefix("sha256:")
        files: tuple[ApprovalSubmission, ...] = ()
        if candidate_directory.exists() or candidate_directory.is_symlink():
            files = self._read_approval_files(candidate_directory, candidate_digest_value)
        settled = None if self.settled is None else self.settled(candidate_digest_value)
        if settled is None:
            return files
        merged = {item.attestation.signer_id: item for item in settled.approvals}
        for item in files:
            held = merged.get(item.attestation.signer_id)
            if held is not None and canonical_bytes(
                held.model_dump(mode="json")
            ) != canonical_bytes(item.model_dump(mode="json")):
                raise ProposalIntegrityError(
                    "an approval file differs from the settled record's approval by its signer"
                )
            merged[item.attestation.signer_id] = item
        return tuple(merged[key] for key in sorted(merged, key=lambda value: value.encode("utf-8")))

    def _read_approval_files(
        self, candidate_directory: Path, candidate_digest_value: str
    ) -> tuple[ApprovalSubmission, ...]:
        if candidate_directory.is_symlink() or not candidate_directory.is_dir():
            raise ProposalIntegrityError("approval evidence directory is not trustworthy")
        # New signers may arrive while this read runs. Pair each submission with
        # the exact path read, rather than enumerating a newer directory for checks.
        paths = tuple(sorted(candidate_directory.glob("*.json"), key=lambda item: item.name))
        submissions = tuple(
            self._read_model(path, ApprovalSubmission, label="approval submission")
            for path in paths
        )
        signer_ids = tuple(item.attestation.signer_id for item in submissions)
        if signer_ids != tuple(sorted(set(signer_ids), key=lambda value: value.encode("utf-8"))):
            raise ProposalIntegrityError("approval evidence is not uniquely signer-ordered")
        for path, submission in zip(paths, submissions, strict=True):
            if path.name != f"{submission.attestation.signer_id}.json":
                raise ProposalIntegrityError("approval evidence filename differs from signer")
            if submission.attestation.payload_digest != candidate_digest_value:
                raise ProposalIntegrityError("approval evidence names another candidate")
            approval_statement_bytes(submission.attestation)
            approval_digest(submission.attestation)
        return submissions

    def _read_located(
        self,
        row: dict[str, Any],
        kind: str,
        model: type[_EvidenceModelT],
        *,
        render: Callable[[Any], bytes] | None = None,
    ) -> _EvidenceModelT:
        from cruxible_core.indexes.proposals.proposal_index import file_digest

        if row[kind + "_path"] is None:
            raise ProposalIntegrityError(f"proposal {kind} evidence is missing")
        relative = Path(row[kind + "_path"])
        if relative.is_absolute() or ".." in relative.parts or len(relative.parts) != 2:
            raise ProposalIntegrityError("proposal locator path escapes source directory")
        raw = self.read_record_bytes(self.root / relative)
        if file_digest(raw) != row[kind + "_digest"]:
            raise ProposalIntegrityError("proposal located evidence digest differs")
        record = self.parse_model_bytes(raw, model, label="proposal " + kind, render=render)
        if getattr(record, "proposal_id", None) != row["proposal_id"]:
            raise ProposalIntegrityError("proposal located evidence names another admission")
        return record

    @staticmethod
    def read_record_bytes(path: Path) -> bytes:
        directory_fd = file_fd = None
        try:
            directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            file_fd = os.open(
                path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd
            )
            if not stat.S_ISREG(os.fstat(file_fd).st_mode):
                raise ProposalIntegrityError("proposal evidence is not a regular file")
            with os.fdopen(file_fd, "rb") as stream:
                file_fd = None
                return stream.read()
        except OSError as exc:
            raise ProposalIntegrityError("proposal evidence is missing or unavailable") from exc
        finally:
            if file_fd is not None:
                os.close(file_fd)
            if directory_fd is not None:
                os.close(directory_fd)

    @staticmethod
    def _read_model(
        path: Path,
        model: type[_EvidenceModelT],
        *,
        label: str,
        render: Callable[[Any], bytes] | None = None,
    ) -> _EvidenceModelT:
        """Read one stored record and prove its bytes are the canonical ones.

        `render` is the writer this record was persisted through, for the one
        model whose persisted shape is narrower than its own dump. Verifying
        against the plain dump there would refuse every admission the store
        holds the moment a field with a default is added to its limits.
        """

        raw = ProposalEvidenceStore.read_record_bytes(path)
        return ProposalEvidenceStore.parse_model_bytes(raw, model, label=label, render=render)

    @staticmethod
    def parse_model_bytes(
        raw: bytes,
        model: type[_EvidenceModelT],
        *,
        label: str,
        render: Callable[[Any], bytes] | None = None,
    ) -> _EvidenceModelT:
        """Apply the ordinary evidence validation to already read bytes."""
        try:
            value = model.model_validate_json(raw)
        except (ValidationError, ValueError) as exc:
            raise ProposalIntegrityError(f"{label} evidence is malformed") from exc
        expected = (
            canonical_bytes(value.model_dump(mode="json")) + b"\n"
            if render is None
            else render(value)
        )
        if expected != raw:
            raise ProposalIntegrityError(f"{label} evidence is not canonical")
        if isinstance(value, ProposalAdmissionRecord):
            expected_id = proposal_admission_id(
                actor_id=value.actor_id,
                request=ProposalAdmissionRequest(
                    target_ref=value.target_ref,
                    proposed_base_oid=value.proposed_base_oid,
                    source_compilation_digest=value.source_compilation_digest,
                    claim_type_expansions=value.claim_type_expansions,
                    rationale=value.rationale,
                    kit_transition=value.kit_transition,
                ),
                candidate_commit_oid=value.candidate_commit_oid,
                candidate_tree_oid=value.candidate_tree_oid,
                admitted_at=value.admitted_at,
                limits=value.limits,
                originating_line=value.originating_line,
            )
            if value.proposal_id != expected_id:
                raise ProposalIntegrityError("proposal admission does not reproduce its identity")
        return value


__all__ = ["ProposalEvidenceStore"]
