"""End-to-end Subject handle round-trip tests (F2.2).

Covers canonical Subject references across reads, lookups, filters, writes,
comparisons, composite keys, notes, and WorldSubjectEdit staging/deduplication,
while verifying strict instance, kind, and coordinate checks against a real daemon.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from cruxible_client.authoring.sdk import Cruxible
from cruxible_client.authoring.sdk_types import SubjectRef
from cruxible_client.authoring.world import WorldStructureError
from cruxible_client.contracts.authoring.inputs import (
    ChangeSetInput,
    ClaimTypeInput,
    SubjectKindInput,
    lower_authoring_input,
)
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
from cruxible_core.proposals.proposals import AuthenticatedActor
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.service.authoring.documents import service_activate_playbill_proposal
from tests.core_support._identity_support import identity_claim_type
from tests.core_support._write_support import KIND, seed_write_vocabulary

LINK_KIND = "dev.link"


def _accept_link_kind(instance: PlaybillInstance, *, actor_id: str) -> None:
    """Author a composite Subject-keyed kind (`dev.link` keyed by two work_items)."""

    from tests.test_service.test_subject_identity import _field

    payload = lower_authoring_input(
        ChangeSetInput(
            kind="change_set",
            members=(
                ClaimTypeInput(
                    kind="claim_type",
                    claim_type=identity_claim_type(
                        "left",
                        predicate=f"{LINK_KIND}.left",
                        value_type=(KIND,),
                        canonical_form=None,
                        subject_kinds=(LINK_KIND,),
                    ),
                ),
                ClaimTypeInput(
                    kind="claim_type",
                    claim_type=identity_claim_type(
                        "right",
                        predicate=f"{LINK_KIND}.right",
                        value_type=(KIND,),
                        canonical_form=None,
                        subject_kinds=(LINK_KIND,),
                    ),
                ),
                ClaimTypeInput(
                    kind="claim_type",
                    claim_type=_field(LINK_KIND, "summary"),
                ),
                SubjectKindInput(
                    kind="subject_kind",
                    name=LINK_KIND,
                    keys=(f"{LINK_KIND}.left", f"{LINK_KIND}.right"),
                    uniqueness="unique",
                ),
            ),
        )
    )
    actor = AuthenticatedActor(actor_id=actor_id)
    submitted = AuthoringIntentCoordinator.for_instance(instance).compile_and_submit(
        actor=actor, payload=payload, canonical_timestamp="2026-09-29T11:59:40.000000Z"
    )
    assert submitted.status.proposal_id is not None, submitted.intent.last_preflight
    receipt = service_activate_playbill_proposal(
        instance, proposal_id=submitted.status.proposal_id, activated_by=actor_id
    )
    assert receipt.status == "accepted", receipt


def _sdk(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    workspace.mkdir(parents=True, exist_ok=True)
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime(2026, 9, 29, 12, tzinfo=UTC),
    )


@pytest.fixture
def sdk_pair(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> tuple[Cruxible, TestClient, str, Path]:
    client, instance_id, _key = playbill_http
    actor = client.get(f"/api/v1/{instance_id}/whoami").json()["actor_id"]
    instance = get_playbill_manager().get(instance_id)
    seed_write_vocabulary(instance, actor_id=actor)
    _accept_link_kind(instance, actor_id=actor)
    cx = _sdk(client, instance_id, tmp_path / "workspace")
    return cx, client, instance_id, tmp_path


def test_world_subject_edit_round_trip_setters_composite_key_and_note(
    sdk_pair: tuple[Cruxible, TestClient, str, Path],
) -> None:
    """WorldSubjectEdit flushes staged changes once across setters, composite keys, and notes."""

    cx, _client, _instance_id, _tmp = sdk_pair
    notes = cx._workspace_root / "notes.md"  # noqa: SLF001
    notes.write_text("# Notes\n\n## Log\n\nInitial log.\n", encoding="utf-8")

    w = cx.world()
    parent = w.project.work_item["wi-1"]
    child = w.project.work_item["wi-2"]

    parent_edit = parent.edit().set(status="ready")
    child_edit = child.edit().set(status="blocked").add(governs=parent_edit)
    link = w.dev.link.define(left=parent_edit, right=child_edit, summary="Parent to child")
    note = w.note(
        "notes.md",
        under=("Notes", "Log"),
        heading="Roundtrip Link",
        text="Linked parent and child via edits.",
        about=[parent_edit, child_edit, link],
    )

    # Dry run does not mutate accepted state or mark edits accepted.
    preview = w.write(link, note, because="Preview edit roundtrip.", dry_run=True)
    assert preview.status == "would_accept"
    assert not parent_edit._accepted
    assert not child_edit._accepted

    # Only `link` and `note` are passed at top level; both edits flush automatically once!
    outcome = w.write(link, note, because="Apply edit roundtrip atomically.")
    assert outcome.status == "accepted"
    assert link.address is not None
    assert link.address.startswith(f"{LINK_KIND}/")

    # Verify all changes landed cleanly on fresh World readback.
    fresh = cx.world()
    assert [v.value for v in fresh.project.work_item["wi-1"].status] == ["ready"]
    assert [v.value for v in fresh.project.work_item["wi-2"].status] == ["blocked"]
    governs = fresh.project.work_item["wi-2"].governs
    assert [v.value for v in governs] == [f"subjects/{KIND}/wi-1.json"]
    landed_link = fresh.dev.link[link.address]
    assert [v.value for v in landed_link.summary] == ["Parent to child"]
    assert [v.value for v in landed_link.left] == [f"subjects/{KIND}/wi-1.json"]
    assert [v.value for v in landed_link.right] == [f"subjects/{KIND}/wi-2.json"]

    # Verify note backlink landed on parent, child, and composite link.
    for ref in (fresh.project.work_item["wi-1"], fresh.project.work_item["wi-2"], landed_link):
        backlinks = cx.backlinks(ref)
        assert any("Roundtrip Link" in str(item) for item in backlinks.links)


def test_canonical_subject_handle_round_trip_across_reads_lookups_and_comparisons(
    sdk_pair: tuple[Cruxible, TestClient, str, Path],
) -> None:
    """Every canonical Subject spelling round-trips from ClaimView.value through reads/writes."""

    cx, _client, _instance_id, _tmp = sdk_pair
    w0 = cx.world()
    assert (
        w0.write(
            w0.project.work_item["wi-1"].edit(title="One"),
            w0.project.work_item["wi-2"]
            .edit(title="Two")
            .add(governs=w0.project.work_item["wi-1"]),
            because="Seed titles and link wi-2 to wi-1.",
        ).status
        == "accepted"
    )

    w = cx.world()
    parent = w.project.work_item["wi-1"]
    child = w.project.work_item["wi-2"]
    raw_value = child.governs[0].value
    assert raw_value == f"subjects/{KIND}/wi-1.json"

    # All canonical spellings resolve identically in lookup and membership.
    ref_from_path = SubjectRef(raw_value, w.coordinate)
    assert ref_from_path.address == f"{KIND}/wi-1"
    assert ref_from_path == parent
    assert parent == ref_from_path
    assert hash(ref_from_path) == hash(parent)
    assert cx.get(parent).ref == parent

    parent_edit = parent.edit()
    for spelling in (
        "wi-1",
        f"{KIND}/wi-1",
        f"@{KIND}/wi-1",
        f"Subject:{KIND}/wi-1",
        raw_value,
        f"Subject:{raw_value}",
        ref_from_path,
        parent,
        parent_edit,
    ):
        assert spelling in w.project.work_item
        assert w.project.work_item[spelling] == parent

    # Reads (`prefetch`, `values`, `where`) accept Subject paths and WorldSubjectEdit.
    prefetched = w.prefetch(subjects=[raw_value], predicates=[f"{KIND}.title"])
    assert any(view.subject == raw_value for view in prefetched)

    prefetched_edit = w.prefetch(subjects=[parent_edit], predicates=[f"{KIND}.title"])
    assert any(view.subject == raw_value for view in prefetched_edit)

    vals = w.values(subjects=[raw_value], predicates=[f"{KIND}.title"])
    assert [(item.subject, item.value) for item in vals] == [(f"{KIND}/wi-1", "One")]

    vals_edit = w.values(subjects=[parent_edit], predicates=[f"{KIND}.title"])
    assert [(item.subject, item.value) for item in vals_edit] == [(f"{KIND}/wi-1", "One")]

    by_id = w.project.work_item.where(subject_id=raw_value).select("title").run().rows
    assert [row["subject"] for row in by_id] == [f"{KIND}/wi-1"]

    by_edit_id = w.project.work_item.where(subject_id=parent_edit).select("title").run().rows
    assert [row["subject"] for row in by_edit_id] == [f"{KIND}/wi-1"]

    by_governs = w.project.work_item.where(governs=raw_value).select("title").run().rows
    assert [row["subject"] for row in by_governs] == [f"{KIND}/wi-2"]

    by_edit_governs = w.project.work_item.where(governs=parent_edit).select("title").run().rows
    assert [row["subject"] for row in by_edit_governs] == [f"{KIND}/wi-2"]

    # Round-trip raw `subjects/<kind>/<id>.json` value back into a write.
    outcome = w.project.work_item["wi-3"].add(governs=raw_value, because="Roundtrip path value.")
    assert outcome.status == "accepted"
    assert [v.value for v in cx.world().project.work_item["wi-3"].governs] == [raw_value]


def test_subject_handle_mismatches_refuse_kind_coordinate_and_instance(
    sdk_pair: tuple[Cruxible, TestClient, str, Path],
) -> None:
    """Cross-kind, stale-coordinate, and cross-instance handles are strictly refused."""

    cx, client, _instance_id, tmp_path = sdk_pair
    w_old = cx.world()
    old_parent = w_old.project.work_item["wi-1"]
    old_edit = old_parent.edit().set(status="ready")

    # Create a link Subject and move head to a new coordinate.
    link_draft = w_old.dev.link.define(
        left=old_parent, right=w_old.project.work_item["wi-2"], summary="Link"
    )
    assert link_draft.write(because="Advance coordinate.").status == "accepted"
    assert link_draft.address is not None

    w_new = cx.world()
    assert w_new.coordinate != w_old.coordinate
    new_parent = w_new.project.work_item["wi-1"]
    link_subject = w_new.dev.link[link_draft.address]

    # 1. Stale coordinate mismatches.
    assert old_parent != new_parent
    assert old_parent not in w_new.project.work_item
    assert old_edit not in w_new.project.work_item
    with pytest.raises(ValueError, match="accepted state has moved"):
        _ = w_new.project.work_item[old_parent]
    with pytest.raises(ValueError, match="accepted state has moved"):
        _ = w_new.project.work_item[old_edit]
    with pytest.raises(ValueError, match="accepted state has moved"):
        w_new.prefetch(subjects=[old_parent])
    with pytest.raises(ValueError, match="accepted state has moved"):
        w_new.values(subjects=[old_parent])
    with pytest.raises(ValueError, match="accepted state has moved"):
        w_new.project.work_item.where(governs=old_parent)
    with pytest.raises(ValueError, match="accepted state has moved"):
        w_new.write(
            w_new.project.work_item["wi-2"].edit().add(governs=old_parent),
            because="Stale ref in write.",
        )
    with pytest.raises(WorldStructureError, match="another World"):
        w_new.write(
            w_new.project.work_item["wi-2"].edit().add(governs=old_edit),
            because="Stale edit in write.",
        )

    # 2. Cross-kind mismatches.
    assert link_subject not in w_new.project.work_item
    assert link_subject.edit() not in w_new.project.work_item
    assert link_subject.address not in w_new.project.work_item
    with pytest.raises(WorldStructureError, match=f"not '{KIND}'"):
        _ = w_new.project.work_item[link_subject]
    with pytest.raises(WorldStructureError, match=f"not '{KIND}'"):
        _ = w_new.project.work_item[link_subject.edit()]
    with pytest.raises(WorldStructureError, match=f"not '{KIND}'"):
        _ = w_new.project.work_item[link_subject.address]
    with pytest.raises(WorldStructureError, match=f"not '{KIND}'"):
        _ = w_new.project.work_item[f"subjects/{link_subject.address}.json"]
    with pytest.raises(WorldStructureError, match=f"not {KIND}"):
        w_new.project.work_item.where(governs=link_subject)

    # 3. Cross-instance mismatches (second live instance on the same daemon).
    from cruxible_core.governance.keys import generate_client_principal_key
    from cruxible_core.server.registry import get_registry

    registered = get_registry().create_governed_instance_with_id("inst_second_handle")
    other_id = registered.record.instance_id
    other_managed = Path(registered.record.location)
    other_owner = generate_client_principal_key(
        tmp_path / "other-owner-custody",
        principal_id="operator",
        kind="ordinary",
        forbidden_roots=(other_managed,),
    )
    initialized = client.post(
        f"/api/v1/{other_id}/init",
        json={
            "require_independent_approval": False,
            "principals": [other_owner.principal.model_dump(mode="json")],
        },
    )
    assert initialized.status_code == 200, initialized.text
    other_actor = client.get(f"/api/v1/{other_id}/whoami").json()["actor_id"]
    seed_write_vocabulary(get_playbill_manager().get(other_id), actor_id=other_actor)
    cx_other = _sdk(client, other_id, tmp_path / "other-workspace")
    w_other = cx_other.world()
    other_parent = w_other.project.work_item["wi-1"]
    other_edit = other_parent.edit().set(status="ready")

    assert other_parent != new_parent
    assert other_parent not in w_new.project.work_item
    assert other_edit not in w_new.project.work_item
    with pytest.raises(WorldStructureError, match="another Cruxible instance"):
        _ = w_new.project.work_item[other_parent]
    with pytest.raises(WorldStructureError, match="another Cruxible instance"):
        _ = w_new.project.work_item[other_edit]
    with pytest.raises(WorldStructureError, match="another Cruxible instance"):
        w_new.prefetch(subjects=[other_parent])
    with pytest.raises(WorldStructureError, match="another Cruxible instance"):
        w_new.values(subjects=[other_parent])
    with pytest.raises(WorldStructureError, match="another Cruxible instance"):
        w_new.project.work_item.where(governs=other_parent)
    with pytest.raises(WorldStructureError, match="another Cruxible instance"):
        w_new.write(
            w_new.project.work_item["wi-2"].edit().add(governs=other_parent),
            because="Cross-instance subject.",
        )
    with pytest.raises(WorldStructureError, match="another Cruxible instance"):
        w_new.write(
            w_new.project.work_item["wi-2"].edit().add(governs=other_edit),
            because="Cross-instance edit.",
        )
    with pytest.raises(WorldStructureError, match="another Cruxible instance"):
        w_new.dev.link.define(left=other_edit, right=new_parent)


def test_world_stub_typechecks_subject_edit_and_lookup_handles_with_pyright(
    sdk_pair: tuple[Cruxible, TestClient, str, Path],
) -> None:
    """Generated world.pyi passes pyright for WorldSubjectEdit across setters, keys, and lookups."""

    pyright = shutil.which("pyright")
    if pyright is None:
        pytest.skip("pyright not installed")

    cx, _client, _instance_id, tmp_path = sdk_pair
    w = cx.world()
    project = tmp_path / "pyright-handles"
    project.mkdir()
    (project / "world.pyi").write_text(w.stub(), encoding="utf-8")
    (project / "pyrightconfig.json").write_text(
        json.dumps({"include": ["check.py"], "extraPaths": ["."]}),
        encoding="utf-8",
    )
    (project / "check.py").write_text(
        "from __future__ import annotations\n"
        "from typing import TYPE_CHECKING, cast\n"
        "from cruxible_client import Cruxible\n"
        "if TYPE_CHECKING:\n"
        "    from world import World\n"
        "\n"
        "def run(cx: Cruxible) -> None:\n"
        '    w = cast("World", cx.world())\n'
        '    parent = w.project.work_item["wi-1"]\n'
        '    child = w.project.work_item["wi-2"]\n'
        '    parent_edit = parent.edit(status="ready")\n'
        "    child_edit = child.edit().add(governs=parent_edit)\n"
        '    link = w.dev.link.define(left=parent_edit, right=child_edit, summary="ok")\n'
        "    _ = w.project.work_item[parent_edit]\n"
        "    _ = w.project.work_item[parent]\n"
        "    _ = w.prefetch(subjects=[parent, parent_edit])\n"
        "    _ = w.project.work_item.where(subject_id=parent_edit, governs=parent_edit)\n"
        '    note = w.note("notes.md", heading="H", text="Body", about=[parent_edit, link])\n'
        '    w.write(child_edit, link, note, because="Type-checked handles.")\n',
        encoding="utf-8",
    )

    proc = subprocess.run(
        [pyright, "-p", str(project), "--outputjson"],
        capture_output=True,
        text=True,
        check=False,
    )
    payload: dict[str, Any] = json.loads(proc.stdout)
    errors = [
        diag for diag in payload.get("generalDiagnostics", []) if diag.get("severity") == "error"
    ]
    assert errors == [], proc.stdout
