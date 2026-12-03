"""Native floor ``changes/INDEX``: newest-first, human-readable, bounded, and incremental."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from cruxible_client.authoring.floor_apply import apply_floor_delta
from cruxible_client.contracts.documents import (
    DocumentAuthority,
    DocumentLifecycle,
    DocumentShell,
    document_path,
    render_document,
)
from cruxible_core.indexes.projection import AcceptedCoordinate
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.floor import floor_index
from cruxible_core.service.floor.floor import service_export_playbill_floor
from cruxible_core.service.floor.floor_content import (
    CHANGES_INDEX_PATH,
    FLOOR_CHANGES_INDEX_LIMIT,
    FLOOR_CHANGES_INDEX_MAX_REFS,
    FLOOR_README,
)
from cruxible_core.service.floor.floor_delta import service_playbill_floor_delta
from cruxible_core.service.floor.floor_index import advance_floor_index, floor_render_from
from tests.core_support._write_support import KIND, seed_write_surface
from tests.test_floor.test_floor_index import (
    WI1,
    WI2,
    WI3,
    _about,
    _cold,
    _set,
    _write,
    accept_edit,
    add_lead_field,
)

_OPAQUE_CLM_RE = re.compile(r"CLM-[0-9a-f]{12,32}")
_OPAQUE_NOTE_RE = re.compile(r"NOTE-[0-9a-f]{12,32}")
_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def _coord(instance: PlaybillInstance, generation: int) -> AcceptedCoordinate:
    with instance.accepted_history_reader() as history:
        oid = history.generation(generation).git_oid
    return AcceptedCoordinate.from_internal(instance.coordinate_for_oid(oid))


def _tree(directory: Path) -> dict[str, bytes]:
    return {
        path.relative_to(directory).as_posix(): path.read_bytes()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def test_changes_index_format_newest_first_human_refs_and_readme(tmp_path: Path) -> None:
    instance, _owner = seed_write_surface(tmp_path)
    _write(instance, _set(WI1, "status", "ready"), _set(WI2, "title", "Two"))
    add_lead_field(instance)
    doc = DocumentShell(
        identity="document:design-note",
        document_kind="design",
        title="Design note",
        media_type="text/markdown",
        body_digest=instance.store_document_body(b"# Design\n\nBody.\n").digest,
        authority=DocumentAuthority(required_tier="graph_write"),
        governance_scope=("project:playbill",),
        lifecycle=DocumentLifecycle(revision=1),
    )
    accept_edit(instance, "add-doc", {document_path("design-note"): render_document(doc)})
    _write(instance, _about(WI1, heading="Summary"))
    _write(instance, {"op": "retire", "target": {"subject": WI1, "field": "status"}})

    files = service_export_playbill_floor(instance)
    assert CHANGES_INDEX_PATH in files
    text = files[CHANGES_INDEX_PATH].decode("utf-8")
    assert _OPAQUE_CLM_RE.search(text) is None, text
    assert _OPAQUE_NOTE_RE.search(text) is None, text
    assert "playbill.foreign-source." not in text

    head = len(instance.accepted_history()) - 1
    header, *rows = text.splitlines()
    assert header == (
        f"# changes INDEX  {head} recent changes  "
        f"columns: gen, timestamp, actor, refs, rationale  changed gen {head}"
    )
    assert len(rows) == head

    parsed = [line.split("\t") for line in rows]
    assert all(len(cells) == 5 for cells in parsed)
    seqs = [int(cells[0].removeprefix("gen ")) for cells in parsed]
    assert seqs == list(range(head, 0, -1))
    assert all(_TIMESTAMP_RE.fullmatch(cells[1]) for cells in parsed)

    by_seq = {int(cells[0].removeprefix("gen ")): cells for cells in parsed}
    # Latest generation retired WI1#status (not in live_sequences, still indexed).
    assert by_seq[head][2] == "owner"
    assert by_seq[head][3] == f"{WI1}#status"
    assert by_seq[head][4] == "The writer checked it."
    # Note link generation resolves to its human section locator (and public contract name).
    assert by_seq[head - 1][3] == (
        "CaptureContract:cruxible.foreign-source.repo.notes, repo.notes#Summary"
    )
    # Document generation resolves to Document:<name>.
    assert by_seq[head - 2][3] == "Document:design-note"
    # ClaimType addition resolves to ClaimType:<predicate>.
    assert by_seq[head - 3][3] == f"ClaimType:{KIND}.lead"
    # Multi-claim write resolves to deduplicated sorted kind/id#field refs.
    assert by_seq[head - 4][3] == f"{WI1}#status, {WI2}#title"

    # README documents changes/INDEX under both sections.
    what_to_grep = FLOOR_README.split("## What to grep", 1)[1].split("## The loop", 1)[0]
    the_loop = FLOOR_README.split("## The loop", 1)[1].split("## Retention", 1)[0]
    assert "`changes/INDEX`" in what_to_grep
    assert ".cruxible/floor/changes/INDEX" in the_loop


def test_changes_index_bounds_refs_per_line_and_generations_window(tmp_path: Path) -> None:
    instance, _owner = seed_write_surface(tmp_path)
    # One bulk generation touching 20 distinct Claim slots -> bounded to 5 + (+15 more).
    bulk = [_set(f"{KIND}/bulk-{index:02d}", "title", f"T{index}") for index in range(20)]
    _write(instance, *bulk)
    bulk_gen = len(instance.accepted_history()) - 1

    # Push history past FLOOR_CHANGES_INDEX_LIMIT so older rows evict cleanly.
    total_writes = FLOOR_CHANGES_INDEX_LIMIT + 6
    for index in range(total_writes):
        _write(instance, _set(WI3, "title", f"Rev {index}"))

    head = len(instance.accepted_history()) - 1
    assert head > FLOOR_CHANGES_INDEX_LIMIT

    # At bulk_gen, the bulk row is present and compact (1 line, 5 refs + (+k more)).
    # Each new Subject adds both its key claim (slug) and title -> 40 distinct slots.
    at_bulk = floor_render_from(instance, advance_floor_index(instance), bulk_gen)
    bulk_lines = at_bulk.files[CHANGES_INDEX_PATH][0].decode("utf-8").splitlines()
    bulk_row = bulk_lines[1].split("\t")
    assert bulk_row[0] == f"gen {bulk_gen}"
    assert bulk_row[3].endswith(f"(+{40 - FLOOR_CHANGES_INDEX_MAX_REFS} more)")
    assert len(bulk_row[3].split(", ")) == FLOOR_CHANGES_INDEX_MAX_REFS
    assert _OPAQUE_CLM_RE.search(bulk_row[3]) is None

    # At head, only the last FLOOR_CHANGES_INDEX_LIMIT generations are listed, newest first.
    at_head = advance_floor_index(instance)
    header, *rows = at_head.files[CHANGES_INDEX_PATH][0].decode("utf-8").splitlines()
    assert f"  {FLOOR_CHANGES_INDEX_LIMIT} recent changes  " in header
    assert len(rows) == FLOOR_CHANGES_INDEX_LIMIT
    seqs = [int(row.split("\t")[0].removeprefix("gen ")) for row in rows]
    assert seqs == list(range(head, head - FLOOR_CHANGES_INDEX_LIMIT, -1))
    assert bulk_gen not in seqs


def test_changes_index_incremental_cost_and_forward_backward_determinism(
    tmp_path: Path, monkeypatch: Any
) -> None:
    (tmp_path / "instance").mkdir()
    instance, _owner = seed_write_surface(tmp_path / "instance")
    for index in range(FLOOR_CHANGES_INDEX_LIMIT + 3):
        _write(instance, _set(WI1 if index % 2 == 0 else WI2, "title", f"V{index}"))
    before = advance_floor_index(instance)

    # A warm 1-generation advance past the window boundary renders ONLY the 1 new row.
    seen_index_seqs: list[list[int]] = []
    real_render = floor_index.render_change_artifacts

    def counting(*args: Any, **kwargs: Any) -> Any:
        seen_index_seqs.append(sorted(kwargs["index_rationales"]))
        return real_render(*args, **kwargs)

    monkeypatch.setattr(floor_index, "render_change_artifacts", counting)
    _write(instance, _set(WI3, "title", "Latest"))
    after = advance_floor_index(instance)
    monkeypatch.undo()

    assert seen_index_seqs == [[after.generation]]
    assert after.generation == before.generation + 1
    assert after.files[CHANGES_INDEX_PATH][1] == after.generation
    assert after.files[CHANGES_INDEX_PATH][0] != before.files[CHANGES_INDEX_PATH][0]

    # Warm, cold, backward-patched, and delta-applied floors agree byte-for-byte.
    head = after.generation
    checkpoints = (0, 1, FLOOR_CHANGES_INDEX_LIMIT, head - 2, head)
    for generation in checkpoints:
        back = floor_render_from(instance, after, generation)
        cold = _cold(instance, generation)
        assert dict(back.files) == dict(cold.files), generation
        assert back.notes_digest == cold.notes_digest, generation
        assert back.manifest_digest == cold.manifest_digest, generation

    # Applying deltas across eviction boundaries matches full floors byte-for-byte.
    full_dir = tmp_path / "full"
    full_delta = service_playbill_floor_delta(
        instance, head=_coord(instance, head), base_generation=None, base_renderer=None
    )
    assert apply_floor_delta(full_dir, full_delta).status == "applied"
    expected_tree = _tree(full_dir)

    for base in (0, 2, FLOOR_CHANGES_INDEX_LIMIT, head - 1):
        delta_dir = tmp_path / f"from-{base}"
        base_full = service_playbill_floor_delta(
            instance, head=_coord(instance, base), base_generation=None, base_renderer=None
        )
        assert apply_floor_delta(delta_dir, base_full).status == "applied"
        delta = service_playbill_floor_delta(
            instance,
            head=_coord(instance, head),
            base_generation=base,
            base_renderer=full_delta.renderer,
        )
        assert delta.kind == "delta"
        assert any(item.path == CHANGES_INDEX_PATH for item in delta.files)
        assert apply_floor_delta(delta_dir, delta).status == "applied"
        assert _tree(delta_dir) == expected_tree, base


def test_changes_index_preserves_internal_spaces_in_note_locators() -> None:
    from types import SimpleNamespace

    from cruxible_core.service.floor.floor_content import change_index_refs

    n1 = SimpleNamespace(source_id="docs", section=("A  B", "Sub\tTitle"))
    n2 = SimpleNamespace(source_id="docs", section=("A B", "Sub Title"))
    rendered = change_index_refs(
        (
            "notes/NOTE-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.json",
            "notes/NOTE-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb.json",
        ),
        claims={},
        notes={
            "notes/NOTE-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.json": n1,  # type: ignore[dict-item]
            "notes/NOTE-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb.json": n2,  # type: ignore[dict-item]
        },
    )
    assert "docs#A  B/Sub Title" in rendered
    assert "docs#A B/Sub Title" in rendered
    assert "\t" not in rendered
