"""Authoring lowering for governed SourceRegistrations (`sources/<source_id>.json`)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactLifecycle
from cruxible_client.contracts.authoring.models import SourceAuthoringPayload
from cruxible_client.contracts.errors import CasError
from cruxible_client.contracts.sources import (
    SnapshotSourceSpec,
    SourceFormatError,
    SourceObservationMode,
    SourceRegistration,
    parse_source,
    render_source,
    source_digest,
    source_path,
)
from cruxible_core.authoring.lowering import (
    LoweredAuthoring,
    _encoded_members,
    _refuse,
)
from cruxible_core.derived.derived_state import fork_tree
from cruxible_core.indexes.projection import AcceptedProjectionCoordinate
from cruxible_core.runtime.instance import PlaybillInstance


def _same_source_content(candidate: SourceRegistration, previous: SourceRegistration) -> bool:
    return (
        candidate.lifecycle.state == previous.lifecycle.state
        and candidate.observation == previous.observation
        and candidate.spec == previous.spec
        and candidate.media_type == previous.media_type
        and candidate.document_id == previous.document_id
    )


def render_source_member(
    payload: SourceAuthoringPayload,
    *,
    tree: Mapping[str, bytes],
    bodies: Any = None,
) -> tuple[str, bytes, str]:
    """Lower one SourceAuthoringPayload into canonical `sources/<source_id>.json` bytes.

    O(1): reads only this source's existing path in ``tree`` and, for live
    snapshot sources, verifies the snapshot body exists in CAS with matching
    byte length.
    """

    path = source_path(payload.source_id)
    previous_content = tree.get(path)
    previous: SourceRegistration | None = None
    if previous_content is not None:
        try:
            previous = parse_source(previous_content, path=path)
        except SourceFormatError:
            previous = None

    if payload.retire:
        if previous is None:
            _refuse(
                "cruxible.authoring.source_missing",
                "source_id",
                f"Retiring Source {payload.source_id!r} requires its accepted predecessor.",
                repair_kind="replace_input",
                repair_description="Name an accepted Source to retire.",
            )
        if payload.predecessor_digest is not None:
            prev_digest = source_digest(previous).tagged
            if payload.predecessor_digest != prev_digest:
                _refuse(
                    "cruxible.source.predecessor_mismatch",
                    "predecessor_digest",
                    f"Source {payload.source_id!r} has moved since the expected predecessor.",
                    repair_kind="refresh_head",
                    repair_description="Re-read the Source and retry with its current digest.",
                )
        if previous.lifecycle.state == "retired":
            assert previous_content is not None
            return path, previous_content, source_digest(previous).tagged
        retired = previous.model_copy(
            update={
                "lifecycle": ArtifactLifecycle(
                    state="retired", predecessor_digest=source_digest(previous).tagged
                )
            }
        )
        return path, render_source(retired), source_digest(retired).tagged

    assert payload.spec is not None
    if previous is not None and previous.lifecycle.state == "retired":
        _refuse(
            "cruxible.source.revival_refused",
            "source_id",
            f"Retired Source {payload.source_id!r} cannot be revived.",
            repair_kind="replace_input",
            repair_description="Register the source under a new source_id instead.",
        )

    observation: SourceObservationMode = (
        "static" if payload.spec.source_class == "snapshot" else "live"
    )
    previous_digest = None if previous is None else source_digest(previous).tagged
    candidate = SourceRegistration(
        identity=ArtifactIdentity(kind="Source", name=payload.source_id),
        observation=observation,
        spec=payload.spec,
        media_type=payload.media_type,
        document_id=payload.document_id,
        lifecycle=ArtifactLifecycle(predecessor_digest=previous_digest),
    )

    if previous is not None and previous_content is not None:
        if _same_source_content(candidate, previous):
            return path, previous_content, previous_digest or source_digest(previous).tagged
        if payload.predecessor_digest is not None and payload.predecessor_digest != previous_digest:
            _refuse(
                "cruxible.source.predecessor_mismatch",
                "predecessor_digest",
                f"Source {payload.source_id!r} has moved since the expected predecessor.",
                repair_kind="refresh_head",
                repair_description="Re-read the Source and retry with its current digest.",
            )
        if not payload.replace:
            _refuse(
                "cruxible.source.conflict",
                "source_id",
                f"Source {payload.source_id!r} is already registered with a different definition.",
                repair_kind="replace_input",
                repair_description=(
                    f"Pass --replace to update Source {payload.source_id!r}, or choose a "
                    "distinct source_id."
                ),
            )
        if candidate.source_class != previous.source_class:
            _refuse(
                "cruxible.source.class_changed",
                "spec",
                f"Source {payload.source_id!r} cannot change source_class from "
                f"{previous.source_class!r} to {candidate.source_class!r}.",
                repair_kind="replace_input",
                repair_description="Register a new source_id for the other source class.",
            )

    if isinstance(candidate.spec, SnapshotSourceSpec) and bodies is not None:
        try:
            present = bool(bodies.verify(candidate.spec.body_digest))
        except CasError:
            present = False
        if not present:
            _refuse(
                "cruxible.source.snapshot_body_missing",
                "spec.body_digest",
                f"Snapshot body {candidate.spec.body_digest} is not present in CAS.",
                repair_kind="replace_input",
                repair_description=(
                    "Upload the snapshot bytes to CAS before registering the Source."
                ),
            )
        file_identity_fn = getattr(bodies, "file_identity", None)
        if callable(file_identity_fn):
            ident = file_identity_fn(candidate.spec.body_digest)
            if ident is not None and int(ident[2]) != candidate.spec.byte_length:
                _refuse(
                    "cruxible.source.snapshot_length_mismatch",
                    "spec.byte_length",
                    f"Snapshot declares {candidate.spec.byte_length} bytes, but CAS body holds "
                    f"{int(ident[2])} bytes.",
                    repair_kind="replace_input",
                    repair_description=(
                        "Re-read the snapshot file and submit its exact byte length."
                    ),
                )

    return path, render_source(candidate), source_digest(candidate).tagged


def lower_source(
    instance: PlaybillInstance,
    *,
    payload: SourceAuthoringPayload,
    base: AcceptedProjectionCoordinate,
    base_tree: Mapping[str, bytes],
) -> LoweredAuthoring:
    from cruxible_core.compiler.compiler import admits_revision_76

    if not admits_revision_76(base.compiler):
        _refuse(
            "cruxible.authoring.source_requires_compiler_upgrade",
            "source_id",
            "Governed source registrations require compiler revision 76; this instance is "
            "on an earlier revision.",
            repair_kind="upgrade_compiler",
            repair_description="Back up the instance, then run `cruxible compiler upgrade`.",
        )
    path, content, digest = render_source_member(
        payload, tree=base_tree, bodies=instance.body_store()
    )
    candidate_tree = fork_tree(base_tree)
    candidate_tree[path] = content
    changed = () if base_tree.get(path) == content else ((path, content),)
    return LoweredAuthoring(
        proposed_tree=candidate_tree,
        resolved_authoring={
            "artifact_digest": digest,
            "changed_members": _encoded_members(changed),
            "identity": f"Source:{payload.source_id}",
        },
        changed_members=changed,
        idempotent=not changed and base.git_oid == instance.accepted_coordinate().git_oid,
    )


__all__ = ["lower_source", "render_source_member"]
