"""Atomic local serving pointer for already durable immutable projections."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import shutil
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from cruxible_client.contracts.canonical import (
    GenerationRoot,
    LogicalDigest,
    SemanticRoot,
    Sha256Value,
    canonical_bytes,
)
from cruxible_client.contracts.errors import ProjectionIntegrityError, ProjectionPublicationError
from cruxible_client.contracts.types import CompilerCoordinate, GitObjectFormat
from cruxible_core.indexes.mvcc import (
    commit_mvcc_delta,
    is_mvcc_manifest,
    load_staged_mvcc_delta,
    mvcc_stage_dir_for_manifest,
)
from cruxible_core.indexes.projection import (
    PROJECTION_STORAGE_SCHEMA_VERSION,
    AcceptedProjectionCoordinate,
    AssemblerResult,
    MVCCProjectionPiece,
    ProjectionManifest,
    projection_manifest_name,
)
from cruxible_core.indexes.sqlite import (
    ProjectionHandle,
    bind_projection,
    record_source_built_mvcc,
    retain_serving_head_stamp_locked,
    stamp_ring_guard,
)
from cruxible_core.storage import fsync_directory as _fsync_directory
from cruxible_core.storage.preview_fence import refuse_write_while_previewing

SERVING_MANIFEST_FILE = "serving.json"
_MANIFEST_RE = re.compile(r"^projection-[0-9a-f]{64}\.json$")
_OID_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")


class ServingPointerMoved(ProjectionIntegrityError):
    """The serving pointer is sound but names another coordinate of this instance.

    A settle publishes the next pointer before a process advances its in-memory
    head, so a read that started at the previous head can see it. The pointer
    says nothing about the read's own coordinate; a reader binds that
    coordinate's own immutable manifest instead of refusing.
    """


class ServingCrashHook(Protocol):
    def __call__(self, checkpoint: str) -> None: ...


class ServingManifest(BaseModel):
    """The only local admission pointer; immutable builds alone are not visible."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-serving-manifest-v1"] = "playbill-serving-manifest-v1"
    instance_id: str
    git_object_format: GitObjectFormat
    git_oid: str
    semantic_root: str
    generation_root: str
    compiler_digest: str
    schema_version: int
    projection_manifest_name: str
    projection_manifest_digest: str
    logical_digest: str

    @field_validator("git_oid")
    @classmethod
    def _git_oid(cls, value: str) -> str:
        if not _OID_RE.fullmatch(value):
            raise ValueError("serving Git OID is malformed")
        return value

    @field_validator("semantic_root")
    @classmethod
    def _semantic_root(cls, value: str) -> str:
        SemanticRoot.from_tagged(value)
        return value

    @field_validator("generation_root")
    @classmethod
    def _generation_root(cls, value: str) -> str:
        GenerationRoot.from_tagged(value)
        return value

    @field_validator("compiler_digest", "projection_manifest_digest")
    @classmethod
    def _sha256(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value

    @field_validator("logical_digest")
    @classmethod
    def _logical_digest(cls, value: str) -> str:
        LogicalDigest.from_tagged(value)
        return value

    @field_validator("projection_manifest_name")
    @classmethod
    def _projection_manifest_name(cls, value: str) -> str:
        if not _MANIFEST_RE.fullmatch(value):
            raise ValueError("serving projection manifest name is malformed")
        return value

    @model_validator(mode="after")
    def _oid_format(self) -> "ServingManifest":
        expected = 40 if self.git_object_format == "sha1" else 64
        if len(self.git_oid) != expected:
            raise ValueError("serving Git OID differs from object format")
        if self.schema_version != 1:
            raise ValueError("serving projection schema version is unsupported")
        return self


class ServingManifestV2(BaseModel):
    """Atomic serving pointer for the single WAL temporal MVCC database (schema v2)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-serving-manifest-v2"] = "playbill-serving-manifest-v2"
    instance_id: str
    git_object_format: GitObjectFormat
    git_oid: str
    semantic_root: str
    generation_root: str
    compiler_digest: str
    schema_version: int
    storage_schema_version: int = PROJECTION_STORAGE_SCHEMA_VERSION
    database_name: Literal["projection.sqlite3"] = "projection.sqlite3"
    mvcc_gen: int = Field(ge=0)
    projection_manifest_name: str
    projection_manifest_digest: str
    logical_digest: str

    @field_validator("git_oid")
    @classmethod
    def _git_oid(cls, value: str) -> str:
        if not _OID_RE.fullmatch(value):
            raise ValueError("serving Git OID is malformed")
        return value

    @field_validator("semantic_root")
    @classmethod
    def _semantic_root(cls, value: str) -> str:
        SemanticRoot.from_tagged(value)
        return value

    @field_validator("generation_root")
    @classmethod
    def _generation_root(cls, value: str) -> str:
        GenerationRoot.from_tagged(value)
        return value

    @field_validator("compiler_digest", "projection_manifest_digest")
    @classmethod
    def _sha256(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value

    @field_validator("logical_digest")
    @classmethod
    def _logical_digest(cls, value: str) -> str:
        LogicalDigest.from_tagged(value)
        return value

    @field_validator("projection_manifest_name")
    @classmethod
    def _projection_manifest_name(cls, value: str) -> str:
        if not _MANIFEST_RE.fullmatch(value):
            raise ValueError("serving projection manifest name is malformed")
        return value

    @model_validator(mode="after")
    def _oid_format(self) -> "ServingManifestV2":
        expected = 40 if self.git_object_format == "sha1" else 64
        if len(self.git_oid) != expected:
            raise ValueError("serving Git OID differs from object format")
        if self.schema_version != 1:
            raise ValueError("serving projection schema version is unsupported")
        if self.storage_schema_version != PROJECTION_STORAGE_SCHEMA_VERSION:
            raise ValueError("serving MVCC storage schema version is unsupported")
        return self


AnyServingManifest = ServingManifest | ServingManifestV2


def _file_digest(path: Path) -> str:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return f"sha256:{digest}"


def render_serving_manifest(manifest: AnyServingManifest) -> bytes:
    return canonical_bytes(manifest.model_dump(mode="json")) + b"\n"


def serving_manifest_for(result: AssemblerResult) -> AnyServingManifest:
    manifest_path = Path(result.manifest_path)
    if manifest_path.name != projection_manifest_name(result.manifest):
        raise ProjectionPublicationError("projection result manifest path is inconsistent")
    piece = result.manifest.pieces[0]
    if isinstance(piece, MVCCProjectionPiece):
        return ServingManifestV2(
            instance_id=result.manifest.instance_id,
            git_object_format=result.manifest.git_object_format,
            git_oid=result.manifest.git_oid,
            semantic_root=result.manifest.semantic_root,
            generation_root=result.manifest.generation_root,
            compiler_digest=result.manifest.compiler_digest,
            schema_version=result.manifest.schema_version,
            storage_schema_version=result.manifest.storage_schema_version,
            mvcc_gen=piece.mvcc_gen,
            projection_manifest_name=manifest_path.name,
            projection_manifest_digest=_file_digest(manifest_path),
            logical_digest=result.manifest.logical_digest,
        )
    return ServingManifest(
        instance_id=result.manifest.instance_id,
        git_object_format=result.manifest.git_object_format,
        git_oid=result.manifest.git_oid,
        semantic_root=result.manifest.semantic_root,
        generation_root=result.manifest.generation_root,
        compiler_digest=result.manifest.compiler_digest,
        schema_version=result.manifest.schema_version,
        projection_manifest_name=manifest_path.name,
        projection_manifest_digest=_file_digest(manifest_path),
        logical_digest=result.manifest.logical_digest,
    )


def publish_serving_manifest(
    publication_directory: Path,
    result: AssemblerResult,
    *,
    crash_hook: ServingCrashHook | None = None,
) -> AnyServingManifest:
    """Atomically make one prebuilt projection visible to future admissions."""

    refuse_write_while_previewing("projection serving manifest")
    directory = publication_directory.resolve(strict=True)
    if crash_hook is not None:
        crash_hook("before:serving.publication")
    built_stamp = result.source_authentication_stamp
    first_piece = result.manifest.pieces[0]
    if isinstance(first_piece, MVCCProjectionPiece) and first_piece.stage_digest is not None:
        staged_path = Path(result.manifest_path)
        delta = result.mvcc_staged_delta
        if delta is None:
            delta = load_staged_mvcc_delta(staged_path, result.manifest)
        stage_dir = (
            staged_path.parent
            if staged_path.parent.name.startswith(".stage-mvcc-")
            else mvcc_stage_dir_for_manifest(directory, staged_path.name)
        )
        sealed_manifest, final_manifest_path = commit_mvcc_delta(
            directory,
            delta,
            stage_dir=stage_dir,
            crash_hook=crash_hook,
        )
        accepted_coord = AcceptedProjectionCoordinate(
            instance_id=sealed_manifest.instance_id,
            repository_path=str(directory),
            git_object_format=sealed_manifest.git_object_format,
            git_oid=sealed_manifest.git_oid,
            semantic_root=sealed_manifest.semantic_root,
            generation_root=sealed_manifest.generation_root,
            compiler=CompilerCoordinate(rule_digest=sealed_manifest.compiler_digest),
        )
        built_stamp = record_source_built_mvcc(
            directory, accepted=accepted_coord, manifest=sealed_manifest
        )
        result = result.model_copy(
            update={"manifest": sealed_manifest, "manifest_path": str(final_manifest_path)}
        )
    manifest = serving_manifest_for(result)
    content = render_serving_manifest(manifest)
    temporary = directory / f".serving-{secrets.token_hex(12)}.tmp"
    final = directory / SERVING_MANIFEST_FILE
    # Under the stamp-ring guard, so no stamp write merged against the previous
    # pointer can land after this one and drop the new head's stamp.
    with stamp_ring_guard(directory):
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
        try:
            view = memoryview(content)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise ProjectionPublicationError("serving manifest write made no progress")
                view = view[written:]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.replace(temporary, final)
        _fsync_directory(directory)
        retain_serving_head_stamp_locked(directory, built=built_stamp)
    if crash_hook is not None:
        crash_hook("after:serving.publication")
    return manifest


def load_serving_manifest(publication_directory: Path) -> AnyServingManifest:
    import json

    path = publication_directory / SERVING_MANIFEST_FILE
    if path.is_symlink() or not path.is_file():
        raise ProjectionIntegrityError("canonical serving manifest is absent")
    try:
        content = path.read_bytes()
        raw = json.loads(content)
        tag = raw.get("tag") if isinstance(raw, dict) else None
        manifest: AnyServingManifest
        if tag == "playbill-serving-manifest-v2":
            manifest = ServingManifestV2.model_validate(raw)
        elif tag == "playbill-serving-manifest-v1":
            manifest = ServingManifest.model_validate(raw)
        else:
            raise ValueError("unknown serving manifest tag")
    except Exception as exc:
        raise ProjectionIntegrityError("canonical serving manifest is malformed") from exc
    if render_serving_manifest(manifest) != content:
        raise ProjectionIntegrityError("canonical serving manifest is not canonical")
    return manifest


def is_obsolete_serving_manifest(
    publication_directory: Path,
    *,
    instance_id: str,
    git_object_format: GitObjectFormat,
) -> bool:
    """Return True only for a canonical prior-release serving pointer of this instance.

    A software upgrade across ``PROJECTION_STORAGE_SCHEMA_VERSION`` bumps leaves
    a canonical ``ServingManifestV2`` whose ``storage_schema_version`` is lower
    than the current schema. Corrupt, non-canonical, symlinked, foreign-instance,
    defaulted, coerced, or future-version pointers return False so recovery
    continues to fail closed.
    """
    import json

    path = publication_directory / SERVING_MANIFEST_FILE
    if path.is_symlink() or not path.is_file():
        return False
    try:
        content = path.read_bytes()
        raw = json.loads(content)
    except (OSError, ValueError, RecursionError):
        return False
    if not isinstance(raw, dict):
        return False
    if raw.get("tag") != "playbill-serving-manifest-v2":
        return False
    version = raw.get("storage_schema_version")
    if (
        isinstance(version, bool)
        or not isinstance(version, int)
        or version <= 0
        or version >= PROJECTION_STORAGE_SCHEMA_VERSION
    ):
        return False
    mvcc_gen = raw.get("mvcc_gen")
    schema_version = raw.get("schema_version")
    if isinstance(mvcc_gen, bool) or not isinstance(mvcc_gen, int):
        return False
    if isinstance(schema_version, bool) or not isinstance(schema_version, int):
        return False
    try:
        candidate = ServingManifestV2.model_validate(
            {**raw, "storage_schema_version": PROJECTION_STORAGE_SCHEMA_VERSION}
        )
        dumped = candidate.model_dump(mode="json")
        dumped["storage_schema_version"] = version
        if canonical_bytes(dumped) + b"\n" != content:
            return False
    except Exception:
        return False
    return candidate.instance_id == instance_id and candidate.git_object_format == git_object_format


def _serving_matches_coordinate(
    manifest: AnyServingManifest,
    expected: AcceptedProjectionCoordinate,
) -> bool:
    return (
        manifest.instance_id == expected.instance_id
        and manifest.git_object_format == expected.git_object_format
        and manifest.git_oid == expected.git_oid
        and manifest.semantic_root == expected.semantic_root
        and manifest.generation_root == expected.generation_root
        and manifest.compiler_digest == expected.compiler.rule_digest
        and manifest.schema_version == expected.compiler.schema_version
    )


def bind_current_projection(
    publication_directory: Path,
    *,
    expected: AcceptedProjectionCoordinate,
) -> ProjectionHandle:
    """Admit only through the one coordinate-bound atomic serving pointer."""

    serving = load_serving_manifest(publication_directory)
    if not _serving_matches_coordinate(serving, expected):
        if (
            serving.instance_id == expected.instance_id
            and serving.git_object_format == expected.git_object_format
        ):
            raise ServingPointerMoved("serving manifest differs from accepted coordinate")
        raise ProjectionIntegrityError("serving manifest differs from accepted coordinate")
    projection_path = publication_directory / serving.projection_manifest_name
    if _file_digest(projection_path) != serving.projection_manifest_digest:
        raise ProjectionIntegrityError("serving projection manifest digest mismatch")
    handle = bind_projection(projection_path, expected=expected)
    if handle.manifest.logical_digest != serving.logical_digest:
        handle.close()
        raise ProjectionIntegrityError("serving logical digest differs from immutable manifest")
    if isinstance(serving, ServingManifestV2):
        piece = handle.manifest.pieces[0]
        if (
            not isinstance(piece, MVCCProjectionPiece)
            or piece.stage_digest is not None
            or piece.mvcc_gen != serving.mvcc_gen
        ):
            handle.close()
            raise ProjectionIntegrityError("serving MVCC generation differs from manifest")
    else:
        piece = handle.manifest.pieces[0]
        if isinstance(piece, MVCCProjectionPiece):
            handle.close()
            raise ProjectionIntegrityError("serving v1 manifest cannot bind MVCC projection")
    return handle


def remove_exact_projection_build(
    result: AssemblerResult,
    *,
    expected: ProjectionManifest,
) -> None:
    """Remove one proven losing build without scanning or pruning unrelated state."""

    refuse_write_while_previewing("projection serving manifest")
    if result.manifest != expected:
        raise ProjectionPublicationError("loser cleanup target differs from verified manifest")
    manifest_path = Path(result.manifest_path)
    if manifest_path.name != projection_manifest_name(expected):
        raise ProjectionPublicationError("loser cleanup manifest name is inconsistent")
    if is_mvcc_manifest(expected):
        first = expected.pieces[0]
        if manifest_path.parent.name.startswith(".stage-mvcc-"):
            parent_dir = manifest_path.parent.parent
            shutil.rmtree(manifest_path.parent, ignore_errors=True)
            _fsync_directory(parent_dir)
        else:
            manifest_path.unlink(missing_ok=True)
            if isinstance(first, MVCCProjectionPiece) and first.stage_digest is not None:
                stage_dir = mvcc_stage_dir_for_manifest(manifest_path.parent, manifest_path.name)
                shutil.rmtree(stage_dir, ignore_errors=True)
            _fsync_directory(manifest_path.parent)
        return
    manifest_path.unlink(missing_ok=True)
    for piece in expected.pieces:
        (manifest_path.parent / piece.name).unlink(missing_ok=True)
    _fsync_directory(manifest_path.parent)


__all__ = [
    "SERVING_MANIFEST_FILE",
    "AnyServingManifest",
    "ServingManifest",
    "ServingManifestV2",
    "ServingPointerMoved",
    "bind_current_projection",
    "is_obsolete_serving_manifest",
    "load_serving_manifest",
    "publish_serving_manifest",
    "remove_exact_projection_build",
    "render_serving_manifest",
    "serving_manifest_for",
]
