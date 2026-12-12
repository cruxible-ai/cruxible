"""Instrumented Python reference assembler and crash-safe immutable MVCC publication."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Final, Protocol, TypeVar

from cruxible_client.contracts.errors import (
    PrincipalIntegrityError,
    ProjectionCoordinateError,
    ProjectionPublicationError,
)
from cruxible_client.contracts.principals import parse_principal_record
from cruxible_core.compiler.compiler import require_installed_compiler
from cruxible_core.compiler.projection_artifacts import ParsedProjectionTree, parse_projection_tree
from cruxible_core.compiler.projection_tree import read_registered_tree
from cruxible_core.indexes.mvcc import initialize_mvcc_database
from cruxible_core.indexes.projection import (
    AcceptedCoordinate,
    AcceptedProjectionCoordinate,
    AssemblerRequest,
    AssemblerResult,
    BuildInstrumentation,
    CandidateGenerationProjectionCoordinate,
    ProjectionBuildInputGuard,
)
from cruxible_core.indexes.sqlite import record_source_built_mvcc
from cruxible_core.ledger.protocols import LedgerRepositoryProtocol
from cruxible_core.storage.cas import BodyProjectionProtocol

try:  # `resource` is absent on Windows; instrumentation is optional there.
    import resource as _resource
except ImportError:  # pragma: no cover - platform-specific
    _resource = None  # type: ignore[assignment]

PROJECTION_PREBUILD: Final = "projection.prebuild"
PROJECTION_PIECE_FILE_FSYNC: Final = "projection.piece_file_fsync"
PROJECTION_PIECE_DIRECTORY_FSYNC: Final = "projection.piece_directory_fsync"
PROJECTION_MANIFEST_WRITE: Final = "projection.manifest_write"
PROJECTION_MANIFEST_PUBLICATION: Final = "projection.manifest_publication"

PYTHON_REFERENCE_ASSEMBLER: Final = "python-reference"

PROJECTION_CRASH_POINTS: Final = (
    PROJECTION_PREBUILD,
    PROJECTION_PIECE_FILE_FSYNC,
    PROJECTION_PIECE_DIRECTORY_FSYNC,
    PROJECTION_MANIFEST_WRITE,
    PROJECTION_MANIFEST_PUBLICATION,
)

_PHASES: Final = (
    "git_traversal",
    "parse_normalize",
    "sort",
    "sqlite_load",
    "logical_export_digest",
    "fsync",
    "publication",
)

T = TypeVar("T")


class ProjectionCrashHook(Protocol):
    def __call__(self, checkpoint: str) -> None: ...


def _timed(timings: dict[str, int], phase: str, operation: Callable[[], T]) -> T:
    started = time.perf_counter_ns()
    try:
        return operation()
    finally:
        timings[phase] += time.perf_counter_ns() - started


def _high_water_memory_bytes() -> int | None:
    if _resource is None:
        return None
    try:
        maximum = _resource.getrusage(_resource.RUSAGE_SELF).ru_maxrss
    except (OSError, ValueError):  # pragma: no cover - platform-specific
        return None
    # Darwin reports bytes; Linux and the other supported Unix targets report KiB.
    return int(maximum if sys.platform == "darwin" else maximum * 1024)


class ProjectionAssembler:
    """Compile one previously verified ledger coordinate into an immutable build."""

    def __init__(
        self,
        repository: LedgerRepositoryProtocol,
        *,
        accepted: AcceptedProjectionCoordinate | CandidateGenerationProjectionCoordinate,
        publication_directory: Path,
        bodies: BodyProjectionProtocol | None = None,
        accepted_coordinates_by_sequence: Mapping[int, AcceptedCoordinate] | None = None,
        resolve_claim_digest: Callable[[str], tuple[str, ...]] | None = None,
        max_database_bytes: int | None = None,
        on_stage_progress: Callable[[str, int], None] | None = None,
        input_guard: ProjectionBuildInputGuard | None = None,
    ) -> None:
        if publication_directory.is_symlink() or not publication_directory.is_dir():
            raise ProjectionPublicationError(
                "projection publication directory must be an existing regular directory"
            )
        require_installed_compiler(accepted.compiler)
        self._repository = repository
        self.accepted = accepted
        self.publication_directory = publication_directory.resolve(strict=True)
        self.bodies = bodies
        self.accepted_coordinates_by_sequence = dict(accepted_coordinates_by_sequence or {})
        self.resolve_claim_digest = resolve_claim_digest
        self.max_database_bytes = max_database_bytes
        self.on_stage_progress = on_stage_progress
        self.input_guard = input_guard

    def request(self, *, output_staging_directory: Path) -> AssemblerRequest:
        """Create the exact serializable request for this verified coordinate."""

        return AssemblerRequest(
            instance_id=self.accepted.instance_id,
            repository_path=self.accepted.repository_path,
            git_object_format=self.accepted.git_object_format,
            git_oid=self.accepted.git_oid,
            semantic_root=self.accepted.semantic_root,
            generation_root=self.accepted.generation_root,
            compiler_digest=self.accepted.compiler.rule_digest,
            schema_version=self.accepted.compiler.schema_version,
            output_staging_directory=str(output_staging_directory),
        )

    def _verify_request(self, request: AssemblerRequest) -> Path:
        expected_fields = {
            "instance_id": self.accepted.instance_id,
            "repository_path": self.accepted.repository_path,
            "git_object_format": self.accepted.git_object_format,
            "git_oid": self.accepted.git_oid,
            "semantic_root": self.accepted.semantic_root,
            "generation_root": self.accepted.generation_root,
            "compiler_digest": self.accepted.compiler.rule_digest,
            "schema_version": self.accepted.compiler.schema_version,
        }
        actual_fields = {
            "instance_id": request.instance_id,
            "repository_path": request.repository_path,
            "git_object_format": request.git_object_format,
            "git_oid": request.git_oid,
            "semantic_root": request.semantic_root,
            "generation_root": request.generation_root,
            "compiler_digest": request.compiler_digest,
            "schema_version": request.schema_version,
        }
        mismatches = [
            name for name in expected_fields if expected_fields[name] != actual_fields[name]
        ]
        if mismatches:
            raise ProjectionCoordinateError(
                "assembler request differs from the verified coordinate: " + ", ".join(mismatches)
            )
        repository_path = Path(self._repository.path).resolve(strict=True)
        if repository_path != Path(request.repository_path).resolve(strict=True):
            raise ProjectionCoordinateError(
                "repository object differs from request repository_path"
            )
        staging = Path(request.output_staging_directory)
        if staging.parent.resolve(strict=True) != self.publication_directory:
            raise ProjectionPublicationError(
                "output staging directory must be a direct child of publication_directory"
            )
        if not staging.name.startswith(".stage-") or staging.name in {".stage-", ".", ".."}:
            raise ProjectionPublicationError("output staging directory needs a .stage-* name")
        if staging.exists() or staging.is_symlink():
            raise ProjectionPublicationError("output staging directory must not already exist")
        if self._repository.object_format() != request.git_object_format:
            raise ProjectionCoordinateError("repository object format differs from request")
        if isinstance(self.accepted, AcceptedProjectionCoordinate):
            main = self._repository.read_main()
            if main != request.git_oid:
                # Historical builds require exact coordinates supplied by
                # verified replay, including the currently accepted tip. Merely
                # finding a signed Git commit is not acceptance evidence.
                history = self.accepted_coordinates_by_sequence.values()
                selected = AcceptedCoordinate.from_internal(self.accepted)
                if selected not in history or not any(row.git_oid == main for row in history):
                    raise ProjectionCoordinateError(
                        "historical projection requires replay-verified coordinates through main"
                    )
        else:
            if self._repository.read_main() != self.accepted.base_git_oid:
                raise ProjectionCoordinateError(
                    "candidate projection base moved before durable prebuild"
                )
            if self._repository.parent_of(request.git_oid) != self.accepted.base_git_oid:
                raise ProjectionCoordinateError(
                    "candidate generation parent differs from its verified base"
                )
        if not self._verify_generation_commit(request.git_oid):
            raise ProjectionCoordinateError("requested generation commit signature does not verify")
        return staging

    def _verify_generation_commit(self, oid: str) -> bool:
        """Verify ``oid`` against the exact daemon key active in its parent generation."""

        verify_with_key = getattr(self._repository, "verify_commit_with_public_key", None)
        blobs_at = getattr(self._repository, "blobs_at", None)
        if callable(verify_with_key) and callable(blobs_at):
            parent_oid = self._repository.parent_of(oid)
            signer_tree_oid = parent_oid if parent_oid is not None else oid
            raw = blobs_at(signer_tree_oid, ("principals/daemon.json",)).get(
                "principals/daemon.json"
            )
            if raw is None:
                return False
            try:
                daemon = parse_principal_record(raw, path="principals/daemon.json")
            except PrincipalIntegrityError:
                return False
            if daemon.kind != "daemon" or daemon.status != "active":
                return False
            return bool(
                verify_with_key(
                    oid,
                    principal_id="daemon",
                    public_key_hex=daemon.public_key,
                )
            )
        return self._repository.verify_commit(oid)

    def _sequence_for_request(self, request: AssemblerRequest) -> int:
        for seq, coord in self.accepted_coordinates_by_sequence.items():
            if (
                coord.git_oid == request.git_oid
                and coord.semantic_root == request.semantic_root
                and coord.generation_root == request.generation_root
                and coord.compiler_digest == request.compiler_digest
            ):
                return seq
        return 0

    def assemble(
        self,
        request: AssemblerRequest,
        *,
        crash_hook: ProjectionCrashHook | None = None,
    ) -> AssemblerResult:
        """Build, verify, and publish directly into ``projection.sqlite3`` (MVCC)."""

        # This comparison is deliberately complete and precedes list_tree/read_blob.
        staging = self._verify_request(request)
        timings = {phase: 0 for phase in _PHASES}
        blobs = _timed(
            timings,
            "git_traversal",
            lambda: read_registered_tree(
                self._repository,
                request.git_oid,
                limits=request.limits,
            ),
        )
        blob_map = {blob.path: blob.content for blob in blobs}
        if self.on_stage_progress is not None:
            self.on_stage_progress(
                "tree_loaded", sum(len(content) for content in blob_map.values())
            )
        parsed = _timed(
            timings,
            "parse_normalize",
            lambda: parse_projection_tree(
                blob_map,
                bodies=self.bodies,
                coordinate=request,
                accepted_coordinates_by_sequence=self.accepted_coordinates_by_sequence,
                input_guard=self.input_guard,
            ),
        )
        parsed = _timed(timings, "sort", lambda: _sorted_projection_tree(parsed))
        resolver = self.resolve_claim_digest
        if resolver is None:
            from cruxible_core.indexes.typed_sqlite import cold_claim_digest_resolver

            resolver = cold_claim_digest_resolver(
                blob_map,
                repository=self._repository,
                head_oid=request.git_oid,
                coordinates=self.accepted_coordinates_by_sequence,
            )

        progress_cb = (
            (lambda size: self.on_stage_progress("sqlite_loading", size))
            if self.on_stage_progress is not None
            else None
        )
        memory_progress_cb = (
            (lambda size: self.on_stage_progress("sqlite_memory", size))
            if self.on_stage_progress is not None
            else None
        )
        loaded_cb = (
            (lambda size: self.on_stage_progress("sqlite_loaded", size))
            if self.on_stage_progress is not None
            else None
        )
        manifest, final_manifest = initialize_mvcc_database(
            self.publication_directory,
            request=request,
            parsed=parsed,
            sources=blob_map,
            repository=self._repository,
            sequence=self._sequence_for_request(request),
            assembler_implementation=PYTHON_REFERENCE_ASSEMBLER,
            bodies=self.bodies,
            resolve_digest=resolver,
            staging_directory=staging,
            max_database_bytes=self.max_database_bytes,
            progress_check=progress_cb,
            memory_progress_check=memory_progress_cb,
            on_sqlite_loaded=loaded_cb,
            input_guard=self.input_guard,
            crash_hook=crash_hook,
            timings=timings,
        )
        stamp = record_source_built_mvcc(
            self.publication_directory,
            accepted=self.accepted,
            manifest=manifest,
            inventory=(len(blob_map), sum(len(content) for content in blob_map.values())),
        )
        return AssemblerResult(
            manifest_path=str(final_manifest),
            manifest=manifest,
            git_oid=request.git_oid,
            semantic_root=request.semantic_root,
            generation_root=request.generation_root,
            logical_digest=manifest.logical_digest,
            row_counts=manifest.row_counts,
            instrumentation=BuildInstrumentation(
                phase_nanoseconds=timings,
                high_water_memory_bytes=_high_water_memory_bytes(),
            ),
        ).with_source_authentication_stamp(stamp)


def _sorted_projection_tree(parsed: ParsedProjectionTree) -> ParsedProjectionTree:
    """Make the sort phase explicit in the reference assembler profile."""

    return ParsedProjectionTree(
        envelopes=tuple(sorted(parsed.envelopes, key=lambda row: row.identity.encode("utf-8"))),
        pins=tuple(
            sorted(
                parsed.pins,
                key=lambda row: (
                    row.source_identity.encode("utf-8"),
                    row.target_identity.encode("utf-8"),
                ),
            )
        ),
        retired_identities=tuple(
            sorted(parsed.retired_identities, key=lambda value: value.encode("utf-8"))
        ),
        semantic_facts=tuple(
            sorted(
                parsed.semantic_facts,
                key=lambda fact: (
                    fact.schema_id.encode("utf-8"),
                    fact.schema_version,
                    fact.subject_identity.encode("utf-8"),
                    fact.fact_key.encode("utf-8"),
                ),
            )
        ),
    )


__all__ = [
    "PROJECTION_CRASH_POINTS",
    "PROJECTION_MANIFEST_PUBLICATION",
    "PROJECTION_MANIFEST_WRITE",
    "PROJECTION_PIECE_DIRECTORY_FSYNC",
    "PROJECTION_PIECE_FILE_FSYNC",
    "PROJECTION_PREBUILD",
    "PYTHON_REFERENCE_ASSEMBLER",
    "ProjectionAssembler",
    "ProjectionCrashHook",
]
