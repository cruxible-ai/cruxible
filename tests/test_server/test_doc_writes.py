"""Document edits and section citations through a real HTTP application fixture."""

import base64
from datetime import UTC, datetime

import pytest

from cruxible_client.authoring.files import add_catalog_entry
from cruxible_client.authoring.page_writes import PageWriteError
from cruxible_client.authoring.sdk_types import Duration
from cruxible_client.contracts.errors import WriteRefusalError
from cruxible_client.contracts.write import (
    AppendSection,
    CreateChange,
    CreatedSubject,
    ReplaceSection,
    SectionEvidence,
    SetChange,
    WriteRequest,
)
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from tests.core_support._write_support import KIND, cited_captures
from tests.test_server.test_playbill_sdk_write import _sdk
from tests.test_server.test_playbill_write_routes import _seed
from tests.test_service.test_write_verbs import _move_to_v7


def _context(playbill_http, tmp_path):
    client, instance_id, _ = playbill_http
    _seed(client, instance_id)
    cx = _sdk(client, instance_id, tmp_path)
    cx._clock = lambda: datetime.now(UTC)
    return cx, get_playbill_manager().get(instance_id), tmp_path / "sdk-workspace"


class _DocBatch:
    def __init__(self, cx, *, field="status", value="ready"):
        self._cx = cx
        self._field = field
        self._value = value

    def write(self, **kwargs):
        return self._cx._write(  # noqa: SLF001
            WriteRequest(
                because="Recorded the rationale",
                docs=(
                    AppendSection(
                        file="notes.md",
                        text="# Decision\nThe checks passed.\n\n",
                    ),
                ),
                changes=(
                    SetChange(
                        subject=f"{KIND}/wi-1",
                        field=self._field,
                        value=self._value,
                        evidence=SectionEvidence(file="notes.md", section=("Decision",)),
                    ),
                ),
                surface="sdk",
                full_coordinate=True,
                **kwargs,
            )
        )


def _batch(cx, *, field="status", value="ready"):
    return _DocBatch(cx, field=field, value=value)


def test_sdk_create_catalog_citation_retry_and_hand_edit_drift(playbill_http, tmp_path):
    cx, instance, workspace = _context(playbill_http, tmp_path)
    result = _batch(cx).write()
    assert result.status == "accepted" and result.docs[0].written, result
    assert result.hint is None
    assert result.changes[0].verdict == "supported"
    # Located own words are one Capture: the own words, sourced at their file.
    assert len(cited_captures(instance, result.changes[0].claim)) == 1
    assert cx.file("notes.md").section("Decision").observation().selector.section.path == (
        "Decision",
    )
    retried = _batch(cx).write()
    assert retried.coordinate == result.coordinate
    assert (workspace / "notes.md").read_text().count("# Decision") == 1
    assert not (workspace / ".cruxible/files.yaml").exists()
    listed = cx.sources.list(source_class="workspace")
    assert [item.source.source_id for item in listed.items] == ["doc-notes.md"]
    (workspace / "notes.md").write_text("# Decision\nThe basis was edited by hand.\n")
    page = cx.next(expiring_within=Duration.days(count=1))
    assert any(item.reason == "citation_drifted" for item in page.items), page.items


def test_replace_cas_dry_run_docs_only_and_document_followup(playbill_http, tmp_path):
    cx, _, workspace = _context(playbill_http, tmp_path)
    before = cx.coordinate
    preview = cx._write(  # noqa: SLF001
        WriteRequest(
            because="Prose only",
            docs=(AppendSection(file="notes.md", text="# Decision\nold"),),
            dry_run=True,
            surface="sdk",
            full_coordinate=True,
        )
    )
    assert preview.status == "would_accept" and not (workspace / "notes.md").exists()
    created = cx._write(  # noqa: SLF001
        WriteRequest(
            because="Prose only",
            docs=(AppendSection(file="notes.md", text="# Decision\nold"),),
            surface="sdk",
            full_coordinate=True,
        )
    )
    assert not created.changes and cx.coordinate != before
    assert not (workspace / ".cruxible/files.yaml").exists()
    assert [item.source.source_id for item in cx.sources.list().items] == ["doc-notes.md"]
    after_register = cx.coordinate
    from cruxible_client.contracts.write import DOCS_ONLY_HINT

    assert created.hint == DOCS_ONLY_HINT
    assert preview.hint == DOCS_ONLY_HINT
    digest = created.docs[0].after_digest
    replaced = cx._write(  # noqa: SLF001
        WriteRequest(
            because="Revise prose",
            docs=(
                ReplaceSection(
                    file="notes.md",
                    section=("Decision",),
                    text="# Decision\nnew",
                    expect=digest,
                ),
            ),
            surface="sdk",
            full_coordinate=True,
        )
    )
    # Already registered in the ledger: prose-only replacement needs no new generation.
    assert replaced.proposal is None and cx.coordinate == after_register
    # The appended section ended with a blank line; its replacement keeps it.
    assert replaced.docs[0].written
    assert (workspace / "notes.md").read_text() == "# Decision\nnew\n\n"
    # Walkthrough W12: a replaced section may be cited, so the write claims nothing.
    assert replaced.hint is None
    source = created.docs[0].source_id
    history = cx.get(f"file:{source}", detail="history").value
    assert history.revisions[0].digest == digest
    # Each revision's next step is the SDK's own call (gapb-11).
    assert history.revisions[0].next == (f'cx.get("file:{source}@1", detail="body")',)
    client, instance_id, _ = playbill_http
    assert (
        history.revisions[0].actor == client.get(f"/api/v1/{instance_id}/whoami").json()["actor_id"]
    )
    retained = cx.get(f"file:{source}@1", detail="body").value
    assert base64.b64decode(retained.content_base64) == b"# Decision\nold\n\n"

    with pytest.raises(WriteRefusalError) as caught:
        cx._write(  # noqa: SLF001
            WriteRequest(
                because="Stale",
                docs=(
                    ReplaceSection(
                        file="notes.md",
                        section=("Decision",),
                        text="# Decision\nthird",
                        expect=digest,
                    ),
                ),
                surface="sdk",
                full_coordinate=True,
            )
        )
    assert caught.value.error_code == "cruxible.doc.section_changed" and caught.value.repair_line
    add_catalog_entry(
        workspace,
        name=created.docs[0].source_id,
        path=workspace / "notes.md",
        replace=True,
        fields={
            "document_id": "notes",
            "document_kind": "report",
            "title": "Notes",
            "media_type": "text/markdown",
            "governance_scope": ["project"],
        },
    )
    documented = cx._write(  # noqa: SLF001
        WriteRequest(
            because="Document edit",
            docs=(
                ReplaceSection(
                    file="notes.md",
                    section=("Decision",),
                    text="# Decision\nfinal",
                ),
            ),
            surface="sdk",
            full_coordinate=True,
        )
    )
    assert documented.docs[0].written and "files propose" in documented.docs[0].next
    assert "--file doc-notes.md" in documented.docs[0].next


def test_captured_only_and_projection_paths_refuse_without_writing(playbill_http, tmp_path):
    cx, instance, workspace = _context(playbill_http, tmp_path)
    _move_to_v7(instance, "measured", actor_id="operator", evidence_requirement="captured")
    with pytest.raises(WriteRefusalError) as caught:
        _batch(cx, field="measured", value=7).write()
    assert caught.value.error_code == "cruxible.write.evidence_required"
    assert not (workspace / "notes.md").exists()
    with pytest.raises(WriteRefusalError, match="protected_path"):
        cx._write(  # noqa: SLF001
            WriteRequest(
                because="Forbidden",
                docs=(AppendSection(file=".cruxible/floor/notes.md", text="# A"),),
                surface="sdk",
                full_coordinate=True,
            )
        )
    (workspace / "notes.md").write_text(
        "# Decision\n<!-- cruxible:block:summary:ref:aaaaaaaaaaaa -->\n"
        "## Protected\nbody\n<!-- /cruxible:block:summary -->\n"
    )
    with pytest.raises(WriteRefusalError, match="projection_edit"):
        cx._write(  # noqa: SLF001
            WriteRequest(
                because="Forbidden",
                docs=(
                    ReplaceSection(
                        file="notes.md",
                        section=("Decision", "Protected"),
                        text="## Protected\nnew",
                    ),
                ),
                surface="sdk",
                full_coordinate=True,
            )
        )


def test_awaiting_approval_still_writes_file(playbill_http, tmp_path):
    cx, _, workspace = _context(playbill_http, tmp_path)
    result = _batch(cx).write(accept="never")
    assert result.status == "awaiting_approval", result
    assert result.docs[0].written and (workspace / "notes.md").exists()


def test_retry_after_admission_before_file_write_keeps_the_same_claim(
    playbill_http, tmp_path, monkeypatch
):
    cx, _, workspace = _context(playbill_http, tmp_path)

    def conflict(*args, **kwargs):
        raise PageWriteError("simulated post-admission conflict")

    with monkeypatch.context() as patch:
        patch.setattr("cruxible_client.authoring.doc_writes.replace_page_file", conflict)
        first = _batch(cx).write()
    assert first.status == "accepted" and not first.docs[0].written
    assert first.docs[0].refusal.repair and not (workspace / "notes.md").exists()
    second = _batch(cx).write()
    assert second.coordinate == first.coordinate
    assert second.changes[0].claim == first.changes[0].claim
    assert second.docs[0].written and (workspace / "notes.md").exists()


@pytest.mark.parametrize("lane", ["tx_update", "tx_new", "direct"])
def test_typed_set_carries_new_section_and_catalogues_after_admission(
    playbill_http, tmp_path, lane
):
    cx, instance, workspace = _context(playbill_http, tmp_path)
    evidence = cx.section("decisions.md", ("Decision",), text="# Decision\nThe checks passed.")
    assert not (workspace / "decisions.md").exists()
    if lane == "tx_update":
        with cx.tx(because="Ready") as tx:
            tx.update_raw(KIND, "wi-1", status="ready", cite=evidence)
        assert tx.receipt is not None and tx.receipt.outcome is not None
        result = tx.receipt.outcome
    elif lane == "tx_new":
        with cx.tx(because="Ready") as tx:
            tx.put_raw(KIND, "new-doc-item", status="ready", cite=evidence)
        assert tx.receipt is not None and tx.receipt.outcome is not None
        result = tx.receipt.outcome
        assert result.subjects_added
    else:
        result = cx.set(f"{KIND}/wi-1", "status", "ready", evidence=evidence, because="Ready")
    assert result.status == "accepted" and result.docs[0].written, result
    claim = next(change for change in result.changes if change.op == "set")
    assert claim.verdict == "supported"
    assert len(cited_captures(instance, claim.claim)) == 1
    assert (workspace / "decisions.md").read_text() == "# Decision\nThe checks passed.\n\n"
    assert not (workspace / ".cruxible/files.yaml").exists()
    assert [item.source.source_id for item in cx.sources.list().items] == ["doc-decisions.md"]


def test_typed_section_names_its_heading_once_and_leaves_a_blank_line(playbill_http, tmp_path):
    """F32: heading= builds the heading line, path and depth; appends stay separated."""

    cx, instance, workspace = _context(playbill_http, tmp_path)
    top = cx.section("notes.md", heading="Notes", body="Why items moved.")
    assert cx.set(f"{KIND}/wi-1", "title", "One", evidence=top, because="Titled").docs
    first = cx.section("notes.md", heading="wi-1", under=("Notes",), body="The checks passed.")
    assert first.citation.section == ("Notes", "wi-1")
    ready = cx.set(f"{KIND}/wi-1", "status", "ready", evidence=first, because="Ready")
    second = cx.section("notes.md", heading="wi-2", under=("Notes",), body="Waiting on review.\n")
    blocked = cx.set(f"{KIND}/wi-2", "status", "blocked", evidence=second, because="Blocked")
    for outcome in (ready, blocked):
        assert outcome.status == "accepted" and outcome.docs[0].written, outcome
        assert outcome.changes[0].verdict == "supported"
    assert (workspace / "notes.md").read_text() == (
        "# Notes\n\nWhy items moved.\n\n"
        "## wi-1\n\nThe checks passed.\n\n"
        "## wi-2\n\nWaiting on review.\n\n"
    )
    # The first item's section kept its bytes when the second was appended after it.
    page = cx.next(expiring_within=Duration.days(count=1))
    assert not any(item.reason == "citation_drifted" for item in page.items), page.items
    replaced = cx.set(
        f"{KIND}/wi-2",
        "status",
        "ready",
        because="Reviewed",
        evidence=cx.section(
            "notes.md", heading="wi-2", under=("Notes",), body="Reviewed.", replace=True
        ),
    )
    assert replaced.docs[0].written
    assert (workspace / "notes.md").read_text().endswith("## wi-2\n\nReviewed.\n\n")
    with pytest.raises(TypeError):
        cx.section("notes.md", ("Notes", "x"), heading="x", body="both forms")


def test_sdk_catalogues_an_existing_file_and_cites_it(playbill_http, tmp_path):
    """F23: a file catalogued from the SDK is cited under its name."""

    cx, _, workspace = _context(playbill_http, tmp_path)
    (workspace / "notes").mkdir()
    (workspace / "notes" / "roadmap.md").write_text("# Roadmap\n\n## wi-1\n\nReady.\n")
    edit = cx.files.add("roadmap-notes", "notes/roadmap.md")
    assert (edit.status, edit.entry.locator) == ("added", "notes/roadmap.md")
    result = cx.set(
        f"{KIND}/wi-1",
        "status",
        "ready",
        because="Ready",
        evidence=SectionEvidence(file="notes/roadmap.md", section=("Roadmap", "wi-1")),
    )
    # Cited as file evidence of the catalogued source (its policy decides the verdict).
    assert result.status == "accepted" and result.changes[0].claim, result
    assert result.catalogued == ()


def test_a_write_catalogues_the_workspace_file_it_cites(playbill_http, tmp_path):
    """Walkthrough S14: citing an uncatalogued workspace file catalogues it, as files add would."""

    from cruxible_client.contracts.write import CataloguedFile, FileEvidence

    cx, _, workspace = _context(playbill_http, tmp_path)
    (workspace / "app").mkdir()
    (workspace / "app" / "forms.py").write_text("def handler(request):\n    return None\n")
    catalog = workspace / ".cruxible/files.yaml"

    def cite(anchor="def handler", path="app/forms.py", **kwargs):
        with cx.tx(because="Read the handler", **kwargs) as tx:
            tx.update_raw(KIND, "wi-1", status="ready", cite=FileEvidence(file=f"{path}#{anchor}"))
        assert tx.receipt is not None and tx.receipt.outcome is not None
        return tx.receipt.outcome

    # A dry run says what it would catalogue and writes nothing.
    preview = cite(dry_run=True)
    assert preview.catalogued == (
        CataloguedFile(file="app/forms.py", name="doc-app-forms.py", written=False),
    )
    assert not catalog.exists()
    assert "would catalogue app/forms.py (as doc-app-forms.py)" in str(preview)
    landed = cite()
    assert landed.status == "accepted", landed
    assert landed.catalogued == (
        CataloguedFile(file="app/forms.py", name="doc-app-forms.py", written=True),
    )
    # Governed ledger is sole authority: writes never create or mutate .cruxible/files.yaml.
    assert not catalog.exists()
    registered = {item.source.source_id: item.source for item in cx.sources.list().items}
    assert "doc-app-forms.py" in registered
    assert registered["doc-app-forms.py"].spec.path == "app/forms.py"  # type: ignore[union-attr]
    # Registered now: a later citation names nothing new.
    assert cite(anchor="return None").catalogued == ()
    # The one-change verb goes through the same workspace write.
    (workspace / "app" / "views.py").write_text("def index(request):\n    return None\n")
    single = cx.set(
        f"{KIND}/wi-2",
        "status",
        "ready",
        because="Read the view",
        evidence=FileEvidence(file="app/views.py#def index"),
    )
    assert single.catalogued == (
        CataloguedFile(file="app/views.py", name="doc-app-views.py", written=True),
    )

    # Still refused, each with its repair: a missing file, a path outside the
    # workspace, an anchor that is not found exactly once.
    for path, anchor, code in (
        ("app/gone.py", "x", "cruxible.doc.file_missing"),
        ("../outside.py", "x", "cruxible.doc.path_outside_workspace"),
        ("app/forms.py", "e", "cruxible.doc.anchor_not_unique"),
        ("app/forms.py", "absent text", "cruxible.doc.anchor_not_found"),
    ):
        with pytest.raises(WriteRefusalError) as caught:
            cite(anchor=anchor, path=path)
        assert caught.value.error_code == code, (path, anchor)
        assert caught.value.repair_line, (path, anchor)

    # A quoted code line keeps its indentation: an equal line at another depth
    # does not make it a duplicate.
    (workspace / "app" / "nested.py").write_text(
        "def check(x):\n    if x:\n        return None\n    return None\n"
    )
    nested = cite(anchor="        return None", path="app/nested.py")
    assert nested.status == "accepted", nested
    with pytest.raises(WriteRefusalError) as caught:
        cite(anchor="return None", path="app/nested.py")
    assert caught.value.error_code == "cruxible.doc.anchor_not_unique"


def _own_words_size(cx, claim_id):
    """The byte size of the own-words Capture an accepted Claim cites."""

    evidence = cx.get(claim_id, detail="evidence").value
    (own,) = (item for item in evidence.captures if item.origin == "self_source")
    return cx.get(own.capture, detail="summary").value.size


def test_define_and_add_carry_evidence_like_set(playbill_http, tmp_path):
    """F33: the key Claims and added values rest on the section, not on ``because``."""

    cx, _, workspace = _context(playbill_http, tmp_path)
    because = "Loaded."
    note = cx.section("notes.md", heading="wi-f33", body="Why this item exists, at length.")
    outcome = cx._write(  # noqa: SLF001
        WriteRequest(
            because=because,
            docs=(note.operation,),
            changes=(
                CreateChange(
                    label="c1",
                    subject_kind=KIND,
                    key="wi-f33",
                    evidence=note.citation,
                ),
                SetChange(
                    subject=CreatedSubject(created="c1"),
                    field="title",
                    value="F33",
                    evidence=note.citation,
                ),
                {
                    "op": "add",
                    "subject": {"created": "c1"},
                    "field": "governs",
                    "value": f"{KIND}/wi-1",
                    "evidence": note.citation,
                },
            ),
            surface="sdk",
            full_coordinate=True,
        )
    )
    assert outcome.status == "accepted" and len(outcome.docs) == 1, outcome
    section = (workspace / "notes.md").read_bytes()
    assert section == b"# wi-f33\n\nWhy this item exists, at length.\n\n"
    item = cx.get(f"{KIND}/wi-f33")
    for field in ("slug", "title", "governs"):
        (view,) = item.claims(f"{KIND}.{field}")
        assert _own_words_size(cx, view.claim_id) == len(section), field

    # Located own words: one Capture per Claim, and the section's backlinks list
    # the key Claim beside the added value (a create passes the location too).
    from cruxible_client.contracts.claim_handles import short_claim_id

    claims = set()
    for field in ("slug", "title", "governs"):
        (view,) = item.claims(f"{KIND}.{field}")
        (own,) = cx.get(view.claim_id, detail="evidence").value.captures
        assert (own.origin, own.source) == ("self_source", "doc-notes.md"), (field, own)
        claims.add(short_claim_id(view.claim_id.removeprefix("Claim:")))
    linked = {link.source for link in cx.backlinks(file="notes.md", section=("wi-f33",)).links}
    assert linked == claims, linked

    # Without evidence the key Claim rests on the write's because, as before.
    with cx.tx(because=because) as bare_tx:
        bare_tx.put_raw(KIND, "wi-f33-bare")
    assert bare_tx.receipt is not None and bare_tx.receipt.status == "accepted"
    (key,) = cx.get(f"{KIND}/wi-f33-bare").claims(f"{KIND}.slug")
    assert _own_words_size(cx, key.claim_id) == len(because)

    # An existing section (the write above catalogued its file) is a working selection.
    cited = cx._write(  # noqa: SLF001
        WriteRequest(
            because=because,
            changes=(
                CreateChange(
                    label="cited",
                    subject_kind=KIND,
                    key="wi-f33-cited",
                    evidence=SectionEvidence(file="notes.md", section=("wi-f33",)),
                ),
            ),
            surface="sdk",
            full_coordinate=True,
        )
    )
    assert cited.status == "accepted", cited
    (key,) = cx.get(f"{KIND}/wi-f33-cited").claims(f"{KIND}.slug")
    captures = cx.get(key.claim_id, detail="evidence").value.captures
    assert [item.source for item in captures] == ["doc-notes.md"]
    # Contract evidence finds a Capture by its Subject, which a new one is not yet.
    from cruxible_client.contracts.write import ContractEvidence

    with pytest.raises(WriteRefusalError) as refused:
        cx._write(  # noqa: SLF001
            WriteRequest(
                because=because,
                changes=(
                    CreateChange(
                        label="c2",
                        subject_kind=KIND,
                        key="wi-f33-contract",
                        evidence=ContractEvidence(contract="repo.reports"),
                    ),
                ),
                surface="sdk",
                full_coordinate=True,
            )
        )
    assert refused.value.error_code == "cruxible.write.create_contract_evidence"


def test_typed_carried_replace_and_stale_expect(playbill_http, tmp_path):
    cx, _, workspace = _context(playbill_http, tmp_path)
    first = cx.set(
        f"{KIND}/wi-1",
        "status",
        "ready",
        because="Ready",
        evidence=cx.section("notes.md", ("Decision",), text="# Decision\nReady"),
    )
    digest = first.docs[0].after_digest
    second = cx.set(
        f"{KIND}/wi-1",
        "status",
        "done",
        because="Done",
        evidence=cx.section(
            "notes.md", ("Decision",), text="# Decision\nDone", replace=True, expect=digest
        ),
    )
    assert second.docs[0].written
    assert second.changes[0].revises == first.changes[0].claim
    with pytest.raises(WriteRefusalError, match="section_changed"):
        cx.set(
            f"{KIND}/wi-1",
            "status",
            "blocked",
            because="Stale",
            evidence=cx.section(
                "notes.md", ("Decision",), text="# Decision\nBlocked", replace=True, expect=digest
            ),
        )
    assert (workspace / "notes.md").read_text() == "# Decision\nDone\n\n"


def test_typed_carried_section_reports_post_admission_cas_conflict(
    playbill_http, tmp_path, monkeypatch
):
    cx, _, workspace = _context(playbill_http, tmp_path)
    cx.set(
        f"{KIND}/wi-1",
        "status",
        "ready",
        because="Ready",
        evidence=cx.section("notes.md", ("Decision",), text="# Decision\nReady"),
    )
    original = cx._client.write

    def submit(instance_id, *, request):
        result = original(instance_id, request=request)
        (workspace / "notes.md").write_text("# Decision\nConcurrent edit\n")
        return result

    monkeypatch.setattr(cx._client, "write", submit)
    result = cx.set(
        f"{KIND}/wi-1",
        "status",
        "done",
        because="Done",
        evidence=cx.section("notes.md", ("Decision",), text="# Decision\nDone", replace=True),
    )
    assert result.status == "accepted" and not result.docs[0].written
    assert result.docs[0].refusal.code == "cruxible.doc.doc_write_conflict"
    assert (workspace / "notes.md").read_text() == "# Decision\nConcurrent edit\n"


def test_typed_shared_section_evidence_authors_one_operation(playbill_http, tmp_path):
    cx, _, _ = _context(playbill_http, tmp_path)
    evidence = cx.section("notes.md", ("Decision",), text="# Decision\nBoth are ready")
    with cx.tx(because="Ready together") as tx:
        tx.update_raw(KIND, "wi-1", status="ready", cite=evidence)
        tx.update_raw(KIND, "wi-2", status="ready", cite=evidence)
    assert tx.receipt is not None and tx.receipt.outcome is not None
    result = tx.receipt.outcome
    assert result.status == "accepted" and len(result.docs) == 1


def test_http_refuses_previous_bytes_that_do_not_match_before_digest(playbill_http, tmp_path):
    from tests.test_service.test_doc_writes import _replacement_observation

    client, instance_id, _ = playbill_http
    _seed(client, instance_id)
    edit = _replacement_observation().model_dump(mode="json")
    edit["before_content_base64"] = base64.b64encode(b"forged previous text").decode()
    result = client.post(
        f"/api/v1/{instance_id}/write",
        json={
            "because": "Invalid previous bytes",
            "docs": [edit],
        },
    )
    assert result.status_code == 422
    assert "previous subtree digest does not reproduce" in result.text
    history = client.post(
        f"/api/v1/{instance_id}/get",
        json={
            "ref": "file:repo.notes",
            "detail": "history",
        },
    )
    assert history.status_code == 200
    assert history.json()["history"]["revisions"] == []


def test_http_file_history_refuses_a_historical_coordinate(playbill_http, tmp_path):
    _, instance, _ = _context(playbill_http, tmp_path)
    old = instance.accepted_coordinate().git_oid
    _move_to_v7(instance, "measured", actor_id="operator", evidence_requirement="captured")
    client, instance_id, _ = playbill_http
    result = client.post(
        f"/api/v1/{instance_id}/get",
        json={"ref": "file:repo.notes", "detail": "history", "at": old},
    )
    assert result.status_code == 400, result.text
    assert result.json()["error_code"] == "cruxible.get.historical_read_unsupported"


def test_sdk_cli_ergonomics_062(playbill_http, tmp_path):
    """under= takes a bare heading; get takes at= as query does; no notes is no error."""

    from cruxible_client.contracts.get_reads import GetNotes

    cx, _instance, workspace = _context(playbill_http, tmp_path)
    top = cx.section("notes.md", heading="Notes", body="Why items moved.")
    assert cx.set(f"{KIND}/wi-1", "title", "One", evidence=top, because="Titled").docs
    bare = cx.section("notes.md", heading="wi-1", under="Notes", body="The checks passed.")
    assert bare.citation.section == ("Notes", "wi-1")
    assert bare.operation.under == ("Notes",)
    ready = cx.set(f"{KIND}/wi-1", "status", "ready", evidence=bare, because="Ready")
    assert ready.status == "accepted" and ready.docs[0].written, ready
    assert "## wi-1\n" in (workspace / "notes.md").read_text()

    # get(at=) reads back at the write's coordinate, in every form query takes.
    cx.refresh()
    later = cx.set(f"{KIND}/wi-1", "status", "blocked", because="Blocked")
    assert later.status == "accepted"
    for at in (ready.accepted_coordinate, ready.coordinate, ready.coordinate.git_oid):
        card = cx.get(f"{KIND}/wi-1", at=at)
        assert card.coordinate == ready.accepted_coordinate, at
        assert "ready" in str(card) and "blocked" not in str(card)
        page = cx.query(KIND, at=at)
        assert page.receipt.coordinate.git_oid == ready.accepted_coordinate.git_oid
    assert "blocked" in str(cx.get(f"{KIND}/wi-1"))

    # detail="notes" on a Subject with no notes answers an empty page.
    empty = cx.get(f"{KIND}/wi-2", detail="notes")
    assert isinstance(empty.value, GetNotes) and empty.value.notes == ()
    noted = cx.note(
        "notes.md",
        heading="Aside",
        under="Notes",
        text="An aside.",
        about=[f"{KIND}/wi-2"],
        because="Noted",
    )
    assert noted.status == "accepted" and noted.docs[0].written, noted
    page = cx.get(f"{KIND}/wi-2", detail="notes").value
    assert isinstance(page, GetNotes)
    assert [note.section for note in page.notes] == [("Notes", "Aside")]


def test_prose_surface_062_default_under_and_cited_refs_on_the_card(
    playbill_http, tmp_path, monkeypatch
):
    """No under=: a file's one H1 takes the section; the card lists cited sections, capped."""

    from cruxible_client.contracts.get_reads import GET_CARD_LINKS, GetCitedSection

    cx, _instance, workspace = _context(playbill_http, tmp_path)
    (workspace / "notes.md").write_text("# Notes\n\nWhy items moved.\n")
    add_catalog_entry(workspace, name="doc-notes.md", path=workspace / "notes.md", fields={})
    placed = cx.section("notes.md", heading="wi-1", body="The checks passed.")
    ready = cx.set(f"{KIND}/wi-1", "status", "ready", evidence=placed, because="Ready")
    assert ready.status == "accepted" and ready.docs[0].written, ready
    assert ready.docs[0].section == ("Notes", "wi-1")
    assert ready.changes[0].verdict == "supported"
    # Hand-written text keeps its bytes (a cited section never drifts from an
    # append after it); the new heading sits at the title's next depth.
    assert (workspace / "notes.md").read_text() == (
        "# Notes\n\nWhy items moved.\n## wi-1\n\nThe checks passed.\n\n"
    )
    noted = cx.note(
        "notes.md", heading="Aside", text="An aside.", about=[f"{KIND}/wi-1"], because="Noted"
    )
    assert noted.docs[0].section == ("Notes", "Aside")
    # The title itself, or a file with two H1s, appends at the root as before.
    (workspace / "two.md").write_text("# One\n\nx\n\n# Two\n\ny\n")
    add_catalog_entry(workspace, name="doc-two.md", path=workspace / "two.md", fields={})
    cx.refresh()
    root = cx.set(
        f"{KIND}/wi-2",
        "status",
        "blocked",
        evidence=cx.section("two.md", heading="Three", body="z"),
        because="Blocked",
    )
    assert root.docs[0].section == ("Three",)

    # The card points at the sections wi-1's live Claims cite, deduplicated.
    card = cx.get(f"{KIND}/wi-1").value
    assert card.cited == (GetCitedSection(file="doc-notes.md", section=("Notes", "wi-1")),)
    assert card.cited_total is None
    assert "cited notes.md#Notes/wi-1" in str(cx.get(f"{KIND}/wi-1"))

    # Many cited sections: the card stops at its cap and says how many in all
    # (the cap is lowered here; GET_CARD_LINKS is 5).
    assert GET_CARD_LINKS == 5
    for field, value in (("title", "One"), ("priority", "high"), ("ruling", "Keep it.")):
        cx.refresh()
        outcome = cx.set(
            f"{KIND}/wi-1",
            field,
            value,
            evidence=cx.section("notes.md", heading=field, body=f"Why {field}."),
            role=None if field == "title" else "normative",
            because="Cited",
        )
        assert outcome.status == "accepted", outcome
    monkeypatch.setattr("cruxible_core.service.discovery.get.GET_CARD_LINKS", 2)
    card = cx.get(f"{KIND}/wi-1").value
    assert len(card.cited) == 2 and card.cited_total == 4
    assert "(+2 more cited sections: --detail backlinks)" in str(cx.get(f"{KIND}/wi-1"))


def test_line_range_citation_is_content_anchored(playbill_http, tmp_path):
    """FileEvidence(lines=...) cites the lines' bytes: earlier edits never drift it."""

    from cruxible_client.contracts.write import FileEvidence

    cx, instance, workspace = _context(playbill_http, tmp_path)
    source = workspace / "src" / "app.py"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(
        "import os\n\ndef handler(request):\n    check(request)\n    return ready(request)\n"
    )
    outcome = cx.set(
        f"{KIND}/wi-1",
        "status",
        "ready",
        evidence=FileEvidence(file="src/app.py", lines=(3, 5)),
        because="The handler checks then returns ready.",
    )
    assert outcome.status == "accepted", outcome
    assert [item.name for item in outcome.catalogued] == ["doc-src-app.py"]
    assert len(cited_captures(instance, outcome.changes[0].claim)) == 1

    def drifted() -> bool:
        page = cx.next(expiring_within=Duration.days(count=1))
        return any(item.reason == "citation_drifted" for item in page.items)

    assert not drifted()
    # Unrelated edits earlier in the file move the lines but not their bytes.
    source.write_text(
        "import os\nimport sys\n\n# A comment added above.\n\ndef handler(request):\n"
        "    check(request)\n    return ready(request)\n"
    )
    assert not drifted()
    # An edit inside the cited lines is drift.
    source.write_text("import os\nimport sys\n\ndef handler(request):\n    return ready(request)\n")
    assert drifted()

    # Lines that occur more than once refuse with the widen repair, writing nothing.
    source.write_text("a = 1\nb = 2\na = 1\n")
    cx.refresh()
    with pytest.raises(WriteRefusalError, match="lines_not_unique") as refused:
        cx.set(
            f"{KIND}/wi-1",
            "title",
            "a",
            evidence=FileEvidence(file="src/app.py", lines=1),
            because="x",
        )
    assert "Widen the line range" in str(refused.value)
