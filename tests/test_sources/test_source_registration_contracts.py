"""Slice 1 tests: governed SourceRegistration contracts, compiler rev 76, projection, and reads."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from pydantic import ValidationError
from tests.core_support._write_support import seed_write_surface

from cruxible_client.authoring.files import default_catalog_name
from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactLifecycle
from cruxible_client.contracts.authoring.inputs import (
    ChangeSetInput,
    SourceInput,
    lower_authoring_input,
)
from cruxible_client.contracts.authoring_landing import AuthoringLanded, AuthoringRefused
from cruxible_client.contracts.get_reads import GetRequest, GetSourceCard
from cruxible_client.contracts.proposal_summary import ReviewSourceDefinition
from cruxible_client.contracts.sources import (
    SOURCE_ARTIFACT_FORMAT,
    AcceptedSource,
    RemoteSourceSpec,
    SnapshotSourceSpec,
    SourceRegistration,
    WorkspaceSourceSpec,
    default_snapshot_source_id,
    default_workspace_source_id,
    evaluate_source_law,
    parse_source,
    render_source,
    source_digest,
    source_path,
)
from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
from cruxible_core.compiler.compiler import (
    COMPILER_REVISION_73,
    COMPILER_REVISION_74,
    COMPILER_REVISION_75,
    COMPILER_REVISION_76,
    CURRENT_COMPILER,
    CURRENT_COMPILER_REVISION,
    admits_revision_74,
    admits_revision_75,
    admits_revision_76,
    admits_revision_77,
)
from cruxible_core.compiler.upgrades import supported_upgrade_targets, upgrade_law
from cruxible_core.proposals.proposals import AuthenticatedActor
from cruxible_core.service.authoring.landing import land_proposal
from cruxible_core.service.discovery.get import service_playbill_get
from cruxible_core.service.discovery.source_reads import (
    list_registered_sources,
    workspace_source_by_locator,
)
from cruxible_core.service.proposals.review_view import _detail
from cruxible_core.storage.cas import BodyAccessContext


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def test_source_registration_validation_and_canonical_roundtrip() -> None:
    ws = SourceRegistration(
        identity=ArtifactIdentity(kind="Source", name="doc-readme.md"),
        observation="live",
        spec=WorkspaceSourceSpec(root="default", path="docs/README.md"),
        media_type="text/markdown",
        document_id="readme",
    )
    rendered = render_source(ws)
    assert parse_source(rendered, path=source_path("doc-readme.md")) == ws
    assert ws.artifact_format == SOURCE_ARTIFACT_FORMAT
    assert ws.source_class == "workspace"
    assert ws.source_id == "doc-readme.md"

    remote = SourceRegistration(
        identity=ArtifactIdentity(kind="Source", name="gh-issues"),
        observation="live",
        spec=RemoteSourceSpec(
            uri="https://api.github.com/repos/org/repo/issues", provider="github"
        ),
        media_type="application/json",
    )
    assert parse_source(render_source(remote), path=source_path("gh-issues")) == remote

    payload = b"binding ruling text"
    snap = SourceRegistration(
        identity=ArtifactIdentity(kind="Source", name="ruling-2026"),
        observation="static",
        spec=SnapshotSourceSpec(
            body_digest=_sha256(payload), byte_length=len(payload), label="ruling.md"
        ),
        media_type="text/markdown",
    )
    assert parse_source(render_source(snap), path=source_path("ruling-2026")) == snap

    # Reject host paths, protected dirs, credentials, observation mismatch, invalid document_id
    for bad_path in (
        "/var/data/ruling.md",
        "../outside.md",
        ".git/config",
        ".cruxible/files.yaml",
        "a\\b",
    ):
        with pytest.raises(ValidationError):
            WorkspaceSourceSpec(path=bad_path)
    for bad_uri in (
        "file:///etc/passwd",
        "https://user:pass@example.com/feed",
        "https://example.com/feed?api_key=secret",
        "https://example.com/feed?access_token=abc",
    ):
        with pytest.raises(ValidationError):
            RemoteSourceSpec(uri=bad_uri)
    for bad_label in ("/var/data/ruling.md", "sub/ruling.md", "../ruling.md", "a\\b.md"):
        with pytest.raises(ValidationError):
            SnapshotSourceSpec(
                body_digest=_sha256(payload), byte_length=len(payload), label=bad_label
            )
    with pytest.raises(ValidationError):
        SourceRegistration(
            identity=ArtifactIdentity(kind="Source", name="bad-obs"),
            observation="live",
            spec=SnapshotSourceSpec(body_digest=_sha256(payload), byte_length=len(payload)),
        )
    with pytest.raises(ValidationError):
        SourceRegistration(
            identity=ArtifactIdentity(kind="Source", name="bad-doc"),
            observation="static",
            spec=SnapshotSourceSpec(body_digest=_sha256(payload), byte_length=len(payload)),
            document_id="notes",
        )


def test_deterministic_source_ids(tmp_path: Path) -> None:
    target = tmp_path / "docs" / "guide.md"
    target.parent.mkdir(parents=True)
    target.write_text("hi", encoding="utf-8")
    assert default_workspace_source_id("docs/guide.md") == default_catalog_name(tmp_path, target)
    assert default_workspace_source_id(
        "docs/guide.md", root="other"
    ) != default_workspace_source_id("docs/guide.md", root="default")
    assert default_workspace_source_id("docs/guide.md", root="other").startswith("doc-other-")

    digest = _sha256(b"external ruling")
    sid = default_snapshot_source_id("/var/spool/feeds/Ruling #1.md", body_digest=digest)
    assert "tmp" not in sid and "secret-dir" not in sid and "feeds" not in sid
    assert sid.startswith("snap-ruling-1-")
    assert sid.endswith(digest.removeprefix("sha256:")[:12])
    assert sid == default_snapshot_source_id("/other/host/Ruling #1.md", body_digest=digest)


def test_compiler_rev_76_and_upgrade_edges() -> None:
    assert CURRENT_COMPILER_REVISION == "pipeline-code-staging"
    assert not admits_revision_74(COMPILER_REVISION_73)
    assert admits_revision_75(COMPILER_REVISION_75)
    assert admits_revision_75(COMPILER_REVISION_76)
    assert admits_revision_75(CURRENT_COMPILER)
    assert not admits_revision_76(COMPILER_REVISION_73)
    assert not admits_revision_76(COMPILER_REVISION_74)
    assert not admits_revision_76(COMPILER_REVISION_75)
    assert admits_revision_76(COMPILER_REVISION_76)
    assert admits_revision_76(CURRENT_COMPILER)
    assert not admits_revision_77(COMPILER_REVISION_73)
    assert not admits_revision_77(COMPILER_REVISION_74)
    assert not admits_revision_77(COMPILER_REVISION_75)
    assert not admits_revision_77(COMPILER_REVISION_76)
    assert admits_revision_77(CURRENT_COMPILER)
    for src in (
        COMPILER_REVISION_73,
        COMPILER_REVISION_74,
        COMPILER_REVISION_75,
        COMPILER_REVISION_76,
    ):
        assert upgrade_law(src, CURRENT_COMPILER) is not None
        assert CURRENT_COMPILER.rule_digest in supported_upgrade_targets(src)


def test_evaluate_source_law_rules() -> None:
    payload = b"hello snapshot"
    digest = _sha256(payload)
    snap = SourceRegistration(
        identity=ArtifactIdentity(kind="Source", name="snap-one"),
        observation="static",
        spec=SnapshotSourceSpec(body_digest=digest, byte_length=len(payload), label="note.txt"),
    )
    path = source_path("snap-one")
    assert (
        evaluate_source_law(snap, path=path, predecessor=None, snapshot_body_present=False)
        .diagnostics[0]
        .code
        == "cruxible.source.snapshot_body_missing"
    )
    assert (
        evaluate_source_law(
            snap,
            path=path,
            predecessor=None,
            snapshot_body_present=True,
            snapshot_actual_byte_length=len(payload) + 1,
        )
        .diagnostics[0]
        .code
        == "cruxible.source.snapshot_length_mismatch"
    )
    ok = evaluate_source_law(
        snap,
        path=path,
        predecessor=None,
        snapshot_body_present=True,
        snapshot_actual_byte_length=len(payload),
    )
    assert ok.verdict == "accepted" and ok.artifact_digest == source_digest(snap).tagged

    pred = AcceptedSource(path=path, source=snap, artifact_digest=source_digest(snap).tagged)
    cross_class = SourceRegistration(
        identity=ArtifactIdentity(kind="Source", name="snap-one"),
        observation="live",
        spec=WorkspaceSourceSpec(path="a.txt"),
        lifecycle=ArtifactLifecycle(predecessor_digest=pred.artifact_digest),
    )
    assert evaluate_source_law(cross_class, path=path, predecessor=pred).diagnostics[0].code == (
        "cruxible.source.class_changed"
    )


def test_source_registration_end_to_end_authoring_projection_and_get(tmp_path: Path) -> None:
    instance, _keys = seed_write_surface(tmp_path, self_approval=True)
    actor = AuthenticatedActor(actor_id="owner")
    coordinator = AuthoringIntentCoordinator.for_instance(instance)
    access = BodyAccessContext(principal_id="owner", can_read_body=True)

    from types import SimpleNamespace

    def _submit(authoring_input: ChangeSetInput | SourceInput) -> SimpleNamespace:
        intent = coordinator.create_input(
            actor=actor,
            input=authoring_input,
            canonical_timestamp="2026-12-02T12:00:00.000000Z",
        ).intent
        submitted = coordinator.submit(actor=actor, intent_id=intent.intent_id)
        if submitted.status.state == "preflight_refused":
            return SimpleNamespace(
                intent=submitted.intent.model_dump(mode="json"),
                status=submitted.status,
                outcome=AuthoringRefused(
                    message="refused",
                    next="cruxible write",
                    next_repair=None,
                ),
            )
        if submitted.status.state == "accepted":
            assert submitted.status.accepted_generation is not None
            return SimpleNamespace(
                intent=submitted.intent.model_dump(mode="json"),
                status=submitted.status,
                outcome=AuthoringLanded(
                    proposal_id=submitted.status.proposal_id,
                    accepted_coordinate=submitted.status.accepted_generation,
                    unchanged=submitted.status.proposal_id is None,
                ),
            )
        assert submitted.status.proposal_id is not None, submitted
        _receipt, outcome = land_proposal(
            instance, proposal_id=submitted.status.proposal_id, actor_id=actor.actor_id
        )
        return SimpleNamespace(
            intent=submitted.intent.model_dump(mode="json"),
            status=submitted.status,
            outcome=outcome,
        )

    snap_bytes = b"External ruling: policy X applies immediately.\n"
    stored = instance.body_store().store(snap_bytes)

    ws_input = SourceInput(
        kind="source",
        source_id="doc-src-app.py",
        spec=WorkspaceSourceSpec(root="default", path="src/app.py"),
        media_type="text/x-python",
    )
    remote_input = SourceInput(
        kind="source",
        source_id="kev-feed",
        spec=RemoteSourceSpec(uri="https://example.com/kev.json", provider="web"),
        media_type="application/json",
    )
    snap_input = SourceInput(
        kind="source",
        source_id="ruling-external",
        spec=SnapshotSourceSpec(
            body_digest=stored.digest,
            byte_length=len(snap_bytes),
            label="ruling.md",
        ),
        media_type="text/markdown",
    )

    submit = _submit(
        ChangeSetInput(kind="change_set", members=(ws_input, remote_input, snap_input))
    )
    assert isinstance(submit.outcome, AuthoringLanded)

    coord = instance.accepted_coordinate()
    items, cursor = list_registered_sources(instance, coord)
    assert cursor is None
    assert [src.source_id for src, _ in items] == ["doc-src-app.py", "kev-feed", "ruling-external"]

    found_ws = workspace_source_by_locator(instance, coord, root="default", path="src/app.py")
    assert found_ws is not None and found_ws[0].source_id == "doc-src-app.py"

    # Get card + proof + history
    card_res = service_playbill_get(
        instance, request=GetRequest(ref="Source:ruling-external"), access=access
    )
    assert card_res.kind == "source"
    assert isinstance(card_res.card, GetSourceCard)
    assert card_res.card.source_class == "snapshot"
    assert card_res.card.observation == "static"
    assert card_res.card.body_digest == stored.digest
    assert card_res.card.byte_length == len(snap_bytes)
    assert card_res.card.label == "ruling.md"

    proof_res = service_playbill_get(
        instance,
        request=GetRequest(ref="Source:ruling-external", detail="proof"),
        access=access,
    )
    assert proof_res.proof is not None and proof_res.proof["path"] == "sources/ruling-external.json"

    # Idempotent re-registration collapses cleanly
    idem = _submit(ws_input)
    assert isinstance(idem.outcome, AuthoringLanded)
    assert idem.outcome.unchanged is True

    # Conflicting remap without replace=True refuses
    conflict = _submit(
        SourceInput(
            kind="source",
            source_id="doc-src-app.py",
            spec=WorkspaceSourceSpec(root="default", path="src/other.py"),
        )
    )
    assert isinstance(conflict.outcome, AuthoringRefused)
    assert conflict.status.state == "preflight_refused"
    conflict_view = coordinator.preflight(actor=actor, intent_id=conflict.intent["intent_id"])
    assert conflict_view.frontier.diagnostics[0].code == "cruxible.source.conflict"

    # Explicit replace=True updates snapshot cleanly
    new_bytes = b"External ruling v2: policy Y replaces X.\n"
    stored2 = instance.body_store().store(new_bytes)
    upd = _submit(
        SourceInput(
            kind="source",
            source_id="ruling-external",
            spec=SnapshotSourceSpec(
                body_digest=stored2.digest,
                byte_length=len(new_bytes),
                label="ruling-v2.md",
            ),
            media_type="text/markdown",
            replace=True,
        )
    )
    assert isinstance(upd.outcome, AuthoringLanded)
    card2 = service_playbill_get(
        instance, request=GetRequest(ref="Source:ruling-external"), access=access
    ).card
    assert isinstance(card2, GetSourceCard)
    assert card2.body_digest == stored2.digest
    assert card2.label == "ruling-v2.md"

    # Retire and verify revival refuses
    ret = _submit(SourceInput(kind="source", source_id="kev-feed", retire=True))
    assert isinstance(ret.outcome, AuthoringLanded)
    revived = _submit(remote_input)
    assert isinstance(revived.outcome, AuthoringRefused)
    assert revived.status.state == "preflight_refused"
    revived_view = coordinator.preflight(actor=actor, intent_id=revived.intent["intent_id"])
    assert revived_view.frontier.diagnostics[0].code == "cruxible.source.revival_refused"

    # Review card detail renders cleanly
    raw_ws = parse_source(
        instance.immutable_tree_at(instance.accepted_coordinate().git_oid)[
            "sources/doc-src-app.py.json"
        ]
    )
    review_detail = _detail("source", raw_ws.model_dump(mode="json"))
    assert isinstance(review_detail, ReviewSourceDefinition)
    assert review_detail.locator == "src/app.py"
    assert review_detail.source_class == "workspace"
    assert lower_authoring_input(ws_input).tag == "cruxible-source-authoring-payload-v1"
