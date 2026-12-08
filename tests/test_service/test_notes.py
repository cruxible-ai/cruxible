"""Notes: a workspace section linked `about` Subjects through `write` (D-R12, D-R17).

A note is a link, never a Claim: the section's own body is retained as its
workspace Capture, the link lands as one governed note artifact, linking again
moves it to the section's current bytes, and unlinking every Subject retires it.
"""

from __future__ import annotations

import base64
from pathlib import Path

from cruxible_client.contracts.authoring.models import (
    SectionSelector,
    WorkingAnchorWindow,
    WorkingDigestCoordinate,
    WorkingSelectionObservation,
)
from cruxible_client.contracts.doc_sections import section_digest
from cruxible_client.contracts.notes import note_id, note_path, parse_note
from cruxible_client.contracts.write import AboutChange, WriteRequest
from cruxible_core.service.authoring.write_verbs import service_playbill_write
from tests.core_support._write_support import KIND, caller, seed_write_surface

SOURCE = "repo.notes"


def observed(text: bytes = b"# Reason\nWords\n", path: tuple[str, ...] = ("Reason",)):
    return WorkingSelectionObservation(
        source_id=SOURCE,
        coordinate=WorkingDigestCoordinate(
            source_content_digest=section_digest(text), source_byte_length=len(text)
        ),
        selected_content_base64=base64.b64encode(text).decode(),
        selected_bytes_digest=section_digest(text),
        selector=WorkingAnchorWindow(
            anchor=text.splitlines()[0].decode(),
            start_byte=0,
            end_byte=len(text),
            observed_occurrence_count=1,
            section=SectionSelector(path=path),
        ),
    )


def about(*subjects: str, unlink: tuple[str, ...] = (), text: bytes = b"# Reason\nWords\n"):
    return AboutChange(
        file=SOURCE,
        section=("Reason",),
        subjects=subjects,
        unlink=unlink,
        observation=observed(text),
    )


def note_at(instance, name: str):
    tree = instance.immutable_tree_at(instance.accepted_coordinate().git_oid)
    content = tree.get(note_path(name))
    return None if content is None else parse_note(content, path=note_path(name))


def test_about_links_a_section_as_a_note_not_a_claim(tmp_path: Path) -> None:
    instance, _ = seed_write_surface(tmp_path)
    result = service_playbill_write(
        instance,
        request=WriteRequest(because="Context for wi-1", changes=(about(f"{KIND}/wi-1"),)),
        caller=caller(),
    )
    assert result.status == "accepted", result
    (change,) = result.changes
    name = note_id(SOURCE, ("Reason",))
    assert (change.op, change.note, change.about) == ("about", name, (f"{KIND}/wi-1",))
    assert change.claim is None and change.verdict is None
    note = note_at(instance, name)
    assert note is not None and note.lifecycle.state == "live"
    assert [item.qualified for item in note.about] == [f"Subject:{KIND}/wi-1"]
    assert note.section_digest == section_digest(b"# Reason\nWords\n")
    assert instance.body_store().verify(note.capture_digest)
    tree = instance.immutable_tree_at(instance.accepted_coordinate().git_oid)
    assert not [path for path in tree if path.startswith("claims/") and "Reason" in path]


def test_link_again_unions_unlink_retires_and_restating_is_a_no_op(tmp_path: Path) -> None:
    instance, _ = seed_write_surface(tmp_path)
    name = note_id(SOURCE, ("Reason",))

    def write(change: AboutChange):
        result = service_playbill_write(
            instance, request=WriteRequest(because="Note", changes=(change,)), caller=caller()
        )
        assert result.status == "accepted", result
        return result

    first = write(about(f"{KIND}/wi-1"))
    again = write(about(f"{KIND}/wi-1"))
    assert again.coordinate == first.coordinate
    write(about(f"{KIND}/wi-2", text=b"# Reason\nWords, revised\n"))
    note = note_at(instance, name)
    assert [item.qualified for item in note.about] == [
        f"Subject:{KIND}/wi-1",
        f"Subject:{KIND}/wi-2",
    ]
    assert note.section_digest == section_digest(b"# Reason\nWords, revised\n")
    assert note.lifecycle.predecessor_digest is not None
    write(AboutChange(file=SOURCE, section=("Reason",), unlink=(f"{KIND}/wi-1", f"{KIND}/wi-2")))
    assert note_at(instance, name).lifecycle.state == "retired"


def test_about_refuses_unknown_subject_and_unobserved_section(tmp_path: Path) -> None:
    instance, _ = seed_write_surface(tmp_path)
    missing = service_playbill_write(
        instance,
        request=WriteRequest(because="Note", changes=(about(f"{KIND}/wi-404"),)),
        caller=caller(),
    )
    assert missing.refusal is not None
    assert missing.refusal.code in (
        "cruxible.write.subject_not_found",
        "cruxible.write.subject_unknown",
    ), missing.refusal
    unobserved = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Note",
            changes=(AboutChange(file=SOURCE, section=("Reason",), subjects=(f"{KIND}/wi-1",)),),
        ),
        caller=caller(),
    )
    assert unobserved.refusal.code == "cruxible.write.section_evidence_unobserved"


def test_about_defaults_to_the_write_subject(tmp_path: Path) -> None:
    instance, _ = seed_write_surface(tmp_path)
    result = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Note",
            subject=f"{KIND}/wi-3",
            changes=(AboutChange(file=SOURCE, section=("Reason",), observation=observed()),),
        ),
        caller=caller(),
    )
    assert result.status == "accepted", result
    assert result.changes[0].about == (f"{KIND}/wi-3",)


def test_note_law_refuses_a_capture_of_another_section() -> None:
    from cruxible_client.contracts.artifacts import ArtifactIdentity
    from cruxible_client.contracts.notes import Note, evaluate_note_law, note_identity

    note = Note(
        identity=note_identity(SOURCE, ("Reason",)),
        source_id=SOURCE,
        section=("Reason",),
        capture_digest="sha256:" + "1" * 64,
        section_digest=section_digest(b"x"),
        about=(ArtifactIdentity(kind="Subject", name=f"{KIND}/wi-1"),),
    )
    path = note_path(note.identity.name)
    live = frozenset({f"Subject:{KIND}/wi-1"})
    other = evaluate_note_law(
        note,
        path=path,
        predecessor=None,
        live_subjects=live,
        capture_section=(SOURCE, ("Other",), section_digest(b"x")),
    )
    assert other.diagnostics[0].code == "cruxible.note.capture_mismatch"
    gone = evaluate_note_law(
        note,
        path=path,
        predecessor=None,
        live_subjects=frozenset(),
        capture_section=(SOURCE, ("Reason",), section_digest(b"x")),
    )
    assert gone.diagnostics[0].code == "cruxible.note.subject_unavailable"
    ok = evaluate_note_law(
        note,
        path=path,
        predecessor=None,
        live_subjects=live,
        capture_section=(SOURCE, ("Reason",), section_digest(b"x")),
    )
    assert ok.verdict == "accepted" and ok.required_tier == "governed_write"


def test_unlink_without_an_observation_keeps_the_retained_bytes_then_retires(
    tmp_path: Path,
) -> None:
    """A section (or file) that is gone: unlinking one Subject edits links only."""

    instance, _ = seed_write_surface(tmp_path)
    name = note_id(SOURCE, ("Reason",))
    linked = service_playbill_write(
        instance,
        request=WriteRequest(because="Note", changes=(about(f"{KIND}/wi-1", f"{KIND}/wi-2"),)),
        caller=caller(),
    )
    assert linked.status == "accepted", linked
    before = note_at(instance, name)

    def unlink(*subjects: str):
        return service_playbill_write(
            instance,
            request=WriteRequest(
                because="Unlink",
                changes=(AboutChange(file=SOURCE, section=("Reason",), unlink=subjects),),
            ),
            caller=caller(),
        )

    partial = unlink(f"{KIND}/wi-1")
    assert partial.status == "accepted", partial
    assert partial.changes[0].about == (f"{KIND}/wi-2",)
    after = note_at(instance, name)
    assert [item.qualified for item in after.about] == [f"Subject:{KIND}/wi-2"]
    assert (after.capture_digest, after.section_digest) == (
        before.capture_digest,
        before.section_digest,
    )
    assert after.lifecycle.state == "live" and after.lifecycle.predecessor_digest is not None
    full = unlink(f"{KIND}/wi-2")
    assert full.status == "accepted", full
    assert note_at(instance, name).lifecycle.state == "retired"
    gone = unlink(f"{KIND}/wi-2")
    assert gone.refusal is not None and gone.refusal.code == "cruxible.write.note_not_found"


def test_a_missing_note_handle_reads_no_note_at_two_sizes(tmp_path, monkeypatch) -> None:
    """Review F-005: a full note handle that misses read every note envelope for a
    nearest-name repair; it now costs one keyed lookup, as a full Claim id does."""

    import pytest

    from cruxible_client.contracts.get_reads import GetRequest
    from cruxible_core.errors import CoreError
    from cruxible_core.indexes import typed_state
    from cruxible_core.service.discovery.get import service_playbill_get
    from cruxible_core.storage.cas import BodyAccessContext

    access = BodyAccessContext(principal_id="reader", can_read_body=True)
    rows_read: list[int] = []
    listed = typed_state.TypedStateReader.envelopes

    def counted(self, *args, **kwargs):
        found = listed(self, *args, **kwargs)
        rows_read.append(len(found))
        return found

    for size in (2, 12):
        (tmp_path / f"size-{size}").mkdir()
        instance, _owner = seed_write_surface(tmp_path / f"size-{size}")
        changes = []
        for index in range(size):
            heading = f"Reason {index}"
            text = f"# {heading}\nWords {index}\n".encode()
            changes.append(
                AboutChange(
                    file=SOURCE,
                    section=(heading,),
                    subjects=(f"{KIND}/wi-1",),
                    observation=observed(text, (heading,)),
                )
            )
        result = service_playbill_write(
            instance, request=WriteRequest(because="Context", changes=changes), caller=caller()
        )
        assert result.status == "accepted", result
        missing = "NOTE-" + "0" * 32
        with monkeypatch.context() as patched:
            patched.setattr(typed_state.TypedStateReader, "envelopes", counted)
            for ref in (missing, f"Note:{missing}"):
                with pytest.raises(CoreError) as refused:
                    service_playbill_get(instance, request=GetRequest(ref=ref), access=access)
                assert refused.value.error_code == "cruxible.get.ref_not_found"
        assert sum(rows_read) == 0, (size, rows_read)


def _seed_minted_kind(instance) -> str:
    """Accept one minted SubjectKind (``project.finding``) on ``instance``."""
    from cruxible_client.contracts.subject_kinds import render_subject_kind, subject_kind_path
    from cruxible_core.proposals.proposals import AuthenticatedActor, ProposalAdmissionRequest
    from cruxible_core.service.authoring.documents import service_activate_playbill_proposal
    from tests.core_support._subject_kind_support import minted_subject_kind

    minted_kind = "project.finding"
    base = instance.accepted_coordinate()
    tree = instance.tree_at(base.git_oid)
    tree[subject_kind_path(minted_kind)] = render_subject_kind(minted_subject_kind(minted_kind))
    proposed = instance.proposal_service().submit(
        actor=AuthenticatedActor(actor_id="owner"),
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/minted-kind",
            proposed_base_oid=base.git_oid,
        ),
        candidate_tree=tree,
        timestamp="2026-09-29T12:00:00.000000Z",
    )
    assert proposed.candidate is not None, proposed.evaluation
    receipt = service_activate_playbill_proposal(
        instance, proposal_id=proposed.admission.proposal_id, activated_by="owner"
    )
    assert receipt.status == "accepted"
    return minted_kind


def test_about_links_minted_and_keyed_subjects_created_in_same_write(tmp_path: Path) -> None:
    """D3: AboutChange.subjects accepts CreatedSubject for minted, keyed, and existing creates."""
    from cruxible_client.contracts.text_display import render_write_outcome
    from cruxible_client.contracts.write import CreateChange, CreatedSubject

    instance, _ = seed_write_surface(tmp_path)
    minted_kind = _seed_minted_kind(instance)

    # 1. Minted Subject + Note in one write: dry_run vs submit parity.
    minted_req = WriteRequest(
        because="Create minted finding with note",
        changes=(
            CreateChange(label="f", subject_kind=minted_kind),
            AboutChange(
                file=SOURCE,
                section=("Minted",),
                subjects=(CreatedSubject(created="f"),),
                observation=observed(b"# Minted\nFinding context.\n", ("Minted",)),
            ),
        ),
    )
    dry_minted = service_playbill_write(
        instance,
        request=minted_req.model_copy(update={"dry_run": True}),
        caller=caller(),
    )
    assert dry_minted.status == "would_accept", dry_minted
    assert dry_minted.changes[0].subject is None
    assert dry_minted.changes[1].about is None
    rendered_dry = render_write_outcome(dry_minted)
    assert "(id assigned on submit)" in rendered_dry
    assert "(unlinked: retired)" not in rendered_dry

    live_minted = service_playbill_write(instance, request=minted_req, caller=caller())
    assert live_minted.status == "accepted", live_minted
    minted_subject = live_minted.changes[0].subject
    assert minted_subject is not None and minted_subject.startswith(f"{minted_kind}/")
    assert live_minted.changes[1].about == (minted_subject,)
    assert live_minted.subjects_added == (minted_subject,)
    minted_note = note_at(instance, note_id(SOURCE, ("Minted",)))
    assert minted_note is not None and minted_note.lifecycle.state == "live"
    assert [item.qualified for item in minted_note.about] == [f"Subject:{minted_subject}"]

    # 2. Keyed new Subject + Note in one write (plus existing Subject): dry_run predicts keyed id.
    keyed_req = WriteRequest(
        because="Create keyed work item with note",
        changes=(
            CreateChange(label="w", subject_kind=KIND, key="wi-new"),
            AboutChange(
                file=SOURCE,
                section=("Keyed",),
                subjects=(CreatedSubject(created="w"), f"{KIND}/wi-1"),
                observation=observed(b"# Keyed\nKeyed context.\n", ("Keyed",)),
            ),
        ),
    )
    dry_keyed = service_playbill_write(
        instance,
        request=keyed_req.model_copy(update={"dry_run": True}),
        caller=caller(),
    )
    assert dry_keyed.status == "would_accept", dry_keyed
    assert dry_keyed.changes[0].subject == f"{KIND}/wi-new"
    assert dry_keyed.changes[1].about == (f"{KIND}/wi-1", f"{KIND}/wi-new")

    live_keyed = service_playbill_write(instance, request=keyed_req, caller=caller())
    assert live_keyed.status == "accepted", live_keyed
    assert live_keyed.changes[0].subject == f"{KIND}/wi-new"
    assert live_keyed.changes[1].about == (f"{KIND}/wi-1", f"{KIND}/wi-new")
    keyed_note = note_at(instance, note_id(SOURCE, ("Keyed",)))
    assert keyed_note is not None
    assert [item.qualified for item in keyed_note.about] == [
        f"Subject:{KIND}/wi-1",
        f"Subject:{KIND}/wi-new",
    ]

    # 3. Keyed create that resolves to an EXISTING Subject + Note in one write.
    existing_req = WriteRequest(
        because="Reuse keyed subject and link note",
        changes=(
            CreateChange(label="reused", subject_kind=KIND, key="wi-new"),
            AboutChange(
                file=SOURCE,
                section=("Existing",),
                subjects=(CreatedSubject(created="reused"),),
                observation=observed(b"# Existing\nReused context.\n", ("Existing",)),
            ),
        ),
    )
    dry_existing = service_playbill_write(
        instance,
        request=existing_req.model_copy(update={"dry_run": True}),
        caller=caller(),
    )
    assert dry_existing.status == "would_accept", dry_existing
    assert dry_existing.changes[0].resolved == "existing"
    assert dry_existing.changes[1].about == (f"{KIND}/wi-new",)

    live_existing = service_playbill_write(instance, request=existing_req, caller=caller())
    assert live_existing.status == "accepted", live_existing
    assert live_existing.changes[0].resolved == "existing"
    assert live_existing.subjects_added == ()
    assert live_existing.changes[1].about == (f"{KIND}/wi-new",)

    # 4. Unknown created label refuses cleanly.
    bad_label = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Unknown created label",
            changes=(
                AboutChange(
                    file=SOURCE,
                    section=("Bad",),
                    subjects=(CreatedSubject(created="missing"),),
                    observation=observed(b"# Bad\nBody.\n", ("Bad",)),
                ),
            ),
        ),
        caller=caller(),
    )
    assert bad_label.refusal is not None
    assert bad_label.refusal.code == "cruxible.write.label_unknown"

    # 5. Linking a created label that resolves to an existing Subject while unlinking it refuses.
    conflict = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Conflicting link and unlink",
            changes=(
                CreateChange(label="same", subject_kind=KIND, key="wi-new"),
                AboutChange(
                    file=SOURCE,
                    section=("Existing",),
                    subjects=(CreatedSubject(created="same"),),
                    unlink=(f"{KIND}/wi-new",),
                    observation=observed(b"# Existing\nReused context.\n", ("Existing",)),
                ),
            ),
        ),
        caller=caller(),
    )
    assert conflict.refusal is not None
    assert conflict.refusal.code == "cruxible.write.about_conflict"
