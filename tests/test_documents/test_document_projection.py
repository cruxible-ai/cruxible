"""PB-C Document compiler facts, protected reads, and provisional coordinates."""

from __future__ import annotations

from pathlib import Path

import pytest

from cruxible_client.contracts.canonical import (
    canonical_bytes,
    canonical_digest,
)
from cruxible_client.contracts.documents import (
    DocumentAuthority,
    DocumentLifecycle,
    DocumentLink,
    DocumentPin,
    DocumentShell,
    render_document,
)
from cruxible_client.contracts.errors import (
    ReseedRequired,
)
from cruxible_client.contracts.types import CompilerCoordinate
from cruxible_core.compiler.assembler import ProjectionAssembler
from cruxible_core.compiler.projection_artifacts import parse_projection_tree
from cruxible_core.documents.projection_documents import (
    DocumentProjectionView,
    document_projection_view,
)
from cruxible_core.indexes.sqlite import bind_projection
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.storage.cas import BodyAccessContext, ContentAddressedBodyStore
from tests.core_support._projection_support import MemoryLedger, accepted_coordinate
from tests.core_support._support import initialize_local

DOCUMENT_PATH = "documents/playbill-design.json"
TIMESTAMP = "2026-08-11T12:30:00.000000Z"


def _store(tmp_path: Path) -> ContentAddressedBodyStore:
    root = tmp_path / "cas"
    root.mkdir()
    return ContentAddressedBodyStore(root)


def _shell(body_digest: str) -> DocumentShell:
    return DocumentShell(
        identity="document:playbill-design",
        document_kind="design",
        title="Cruxible design",
        media_type="text/markdown",
        body_digest=body_digest,
        links=(
            DocumentLink(
                relation="implements",
                target_identity="document:implementation-program",
            ),
        ),
        pins=(
            DocumentPin(
                role="reference",
                target_identity="document:ratified-design",
                target_digest="sha256:" + "88" * 32,
            ),
        ),
        authority=DocumentAuthority(
            required_tier="graph_write",
        ),
        governance_scope=("project:playbill",),
        lifecycle=DocumentLifecycle(revision=1),
    )


def _render(shell: DocumentShell) -> bytes:
    return render_document(shell)


def _fact(view: DocumentProjectionView, schema_id: str) -> object:
    return next(fact.value for fact in view.facts if fact.schema_id == schema_id)


def test_document_compiler_emits_reproducible_facts_and_protected_exact_span(
    tmp_path: Path,
) -> None:
    bodies = _store(tmp_path)
    body = "# Café\n\nExact bytes.\n".encode()
    metadata = bodies.store(body)
    tree = {DOCUMENT_PATH: _render(_shell(metadata.digest))}
    repository = MemoryLedger(tmp_path / "repository", tree)
    publication = tmp_path / "published"
    publication.mkdir()
    accepted = accepted_coordinate(repository)
    assembler = ProjectionAssembler(
        repository,
        accepted=accepted,
        publication_directory=publication,
        bodies=bodies,
    )
    result = assembler.assemble(
        assembler.request(output_staging_directory=publication / ".stage-document")
    )

    with bind_projection(Path(result.manifest_path), expected=accepted) as handle:
        # Typed publications compile Document facts from exact ledger members and
        # managed body metadata; a standalone reader attaches both explicitly.
        handle.attach_sources(repository, bodies=bodies, history=None)
        denied = handle.document(
            "document:playbill-design",
            access=BodyAccessContext(principal_id="reader"),
        )
        allowed = handle.document(
            "document:playbill-design",
            access=BodyAccessContext(principal_id="owner", can_read_body=True),
        )
        assert denied is not None and allowed is not None
        assert denied.coordinate_kind == "canonical"
        assert denied.coordinate == accepted
        assert handle.list_documents(access=BodyAccessContext(principal_id="reader")) == (denied,)
        assert "cruxible.document.source_mapping" not in {fact.schema_id for fact in denied.facts}
        mapping = _fact(allowed, "cruxible.document.source_mapping")
        assert mapping == {
            "spans": [
                {
                    "content_digest": metadata.digest,
                    "end_byte": len(body),
                    "start_byte": 0,
                    "tag": "playbill-content-span-v1",
                }
            ],
            "subject": {
                "artifact_path": DOCUMENT_PATH,
                "selector": {"scheme": "artifact-v1", "value": ""},
                "tag": "playbill-semantic-address-v1",
            },
            "tag": "playbill-source-mapping-v1",
        }
        subject = _fact(allowed, "cruxible.document.subject")
        assert subject["body_digest"] == {"$digest": metadata.digest}  # type: ignore[index]
        assert subject["input_digest"]["$digest"].startswith("sha256:")  # type: ignore[index]
        references = _fact(allowed, "cruxible.document.references")
        assert references["links"][0]["target_identity"] == (  # type: ignore[index]
            "document:implementation-program"
        )

        sqlite_bytes = handle.index_path.read_bytes()
        assert body not in sqlite_bytes
        denied_payload = denied.model_dump(mode="json")
        assert "start_byte" not in str(denied_payload)
        assert "end_byte" not in str(denied_payload)


def test_whole_document_subject_survives_line_movement_while_byte_span_changes(
    tmp_path: Path,
) -> None:
    bodies = _store(tmp_path)
    views: list[DocumentProjectionView] = []
    for index, content in enumerate(("# Café\n", "\n\n# Café\n")):
        metadata = bodies.store(content.encode())
        tree = {DOCUMENT_PATH: _render(_shell(metadata.digest))}
        repository = MemoryLedger(tmp_path / f"repository-{index}", tree)
        coordinate = accepted_coordinate(repository)
        parsed = parse_projection_tree(tree, bodies=bodies)
        envelope = next(
            row
            for row in parsed.envelopes
            if row.kind == "document" and row.identity == "document:playbill-design"
        )
        facts = tuple(
            fact for fact in parsed.semantic_facts if fact.subject_identity == envelope.identity
        )
        view = document_projection_view(
            envelope,
            facts,
            coordinate=coordinate,
            access=BodyAccessContext(
                principal_id=f"reader-{index}",
                can_read_body=True,
            ),
        )
        views.append(view)

    first_subject = _fact(views[0], "cruxible.document.subject")["address"]  # type: ignore[index]
    second_subject = _fact(views[1], "cruxible.document.subject")["address"]  # type: ignore[index]
    assert first_subject == second_subject
    first_mapping = _fact(views[0], "cruxible.document.source_mapping")
    second_mapping = _fact(views[1], "cruxible.document.source_mapping")
    assert first_mapping != second_mapping
    assert first_mapping["spans"][0]["end_byte"] == len("# Café\n".encode())  # type: ignore[index]
    assert second_mapping["spans"][0]["end_byte"] == len("\n\n# Café\n".encode())  # type: ignore[index]


#: The coordinate an earlier, unshipped build recorded (PB-B).
_EARLIER_COMPILER = CompilerCoordinate(
    rule_digest="sha256:"
    + canonical_digest(
        "playbill-compiler-v1", {"implementation": "python-reference", "schema_version": 1}
    )
)


def test_a_projection_under_an_earlier_compiler_refuses(tmp_path: Path) -> None:
    repository = MemoryLedger(tmp_path / "repository", {})
    publication = tmp_path / "published"
    publication.mkdir()
    with pytest.raises(ReseedRequired):
        ProjectionAssembler(
            repository,
            accepted=accepted_coordinate(repository).model_copy(
                update={"compiler": _EARLIER_COMPILER}
            ),
            publication_directory=publication,
            bodies=_store(tmp_path),
        )


def test_an_earlier_descriptor_coordinate_refuses_to_reopen(tmp_path: Path) -> None:
    instance, _owner = initialize_local(tmp_path)
    descriptor = instance.descriptor.model_copy(update={"compiler": _EARLIER_COMPILER})
    descriptor_path = instance.root / "instance.json"
    descriptor_path.write_bytes(canonical_bytes(descriptor.model_dump(mode="json")) + b"\n")

    with pytest.raises(ReseedRequired) as refused:
        PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    assert refused.value.compiler_digest == _EARLIER_COMPILER.rule_digest
