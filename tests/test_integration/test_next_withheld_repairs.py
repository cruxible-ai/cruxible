"""Option (b): a next row whose repair the caller cannot run stays, its repair withheld.

Retired MCP operations (such as ``cruxible.line.enable``) render explicit CLI
fallbacks on MCP while still enforcing tier and authoring gates. MCP-served
operations excluded by a ``CRUXIBLE_MCP_TOOLS`` allowlist remain withheld with
``repair_requires`` naming what running them needs; all 16 tools at ADMIN never
withhold primary set/retire/write repairs or contradicting-capture alternatives.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from cruxible_core.mcp.curation import ToolCuration, advertised_tool_names
from cruxible_core.runtime.permissions import TOOL_PERMISSIONS, PermissionMode
from cruxible_core.service.discovery.next import (
    NextRequest,
    PlaybillNextRepairV1,
    _CallerView,
    _contradicting_capture_repair,
    _item,
    service_playbill_next,
)
from cruxible_core.service.discovery.orient import service_playbill_orient
from cruxible_core.service.procedures.line_dispatch import service_stop_line_arm
from tests.test_procedures.test_line_arming import _armed_world
from tests.test_procedures.test_line_dispatch import _active_segment
from tests.test_procedures.test_procedure_run_surface import _actor

_PROFILE = {"profile_id": "test", "permitted_access_classes": ["instance", "public"]}


def _mcp_surface_tools() -> tuple[str, ...]:
    return tuple(
        sorted(
            advertised_tool_names(
                mode=PermissionMode.ADMIN,
                registered_tools=set(TOOL_PERMISSIONS),
                curation=ToolCuration(),
            )
        )
    )


def _stopped_arm_world(tmp_path: Path):  # type: ignore[no-untyped-def]
    instance, line, _procedure, start = _armed_world(tmp_path)
    service_stop_line_arm(
        instance,
        _active_segment(instance),
        reason="credential_revoked",
        detail="The arming credential was revoked.",
        actor=_actor(instance),
        now=start + timedelta(seconds=1),
    )
    return instance, line, start + timedelta(seconds=2)


def test_retired_mcp_operation_renders_cli_fallback_and_still_enforces_tier(
    tmp_path: Path,
) -> None:
    instance, line, when = _stopped_arm_world(tmp_path)
    tools = _mcp_surface_tools()
    assert len(tools) == 16
    assert "cruxible_line_enable" not in tools

    # At ADMIN with all 16 tools, a retired MCP operation is not falsely withheld
    # behind the retired `full` profile; it renders its CLI fallback cleanly.
    request = NextRequest(
        evaluation_time=when,
        access_profile=_PROFILE,
        caller_surface="mcp",
        caller_tools=tools,
    )
    result = service_playbill_next(instance, request=request, caller_rung=3)

    (row,) = [item for item in result.items if item.reason == "consumer_stalled"]
    assert row.subject_identity == line.identity.qualified
    assert row.detail["state"] == "stopped"
    assert row.detail["stop_reason"] == "credential_revoked"
    assert row.repair is not None and row.repair_requires is None
    assert row.repair.command == (
        f"cruxible line enable {line.identity.name}  "
        "(on the CLI; the MCP has no form for cruxible.line.enable)"
    )
    assert "hidden" not in result.status.model_dump(mode="json")

    # At READ_ONLY on MCP, tier gating still withholds the repair (no `profile`).
    reader = service_playbill_next(instance, request=request, caller_rung=0)
    (withheld,) = [item for item in reader.items if item.reason == "consumer_stalled"]
    assert withheld.repair is None and withheld.repair_requires is not None
    assert withheld.repair_requires.model_dump(mode="json", exclude={"tag"}) == {
        "operation": "cruxible.line.enable",
        "tool": "cruxible_line_enable",
        "tier": "governed_write",
        "because": ["tier"],
    }


def test_admin_with_all_16_tools_keeps_primary_set_retire_and_contradicting_alternatives() -> None:
    """At ADMIN with all 16 MCP tools, set/retire primary repairs and contradicting-capture
    alternatives route to ``cruxible_write`` and are never withheld."""

    tools = _mcp_surface_tools()
    admin_view = _CallerView(None, surface="mcp", tools=tools, caller_rung=3)  # type: ignore[arg-type]
    restricted_view = _CallerView(
        None,  # type: ignore[arg-type]
        surface="mcp",
        tools=("cruxible_next", "cruxible_get"),
        caller_rung=3,
    )
    claim = "CLM-" + "a" * 32
    capture = "sha256:" + "d" * 64
    set_args = {
        "subject": "project.work_item/wi-1",
        "field": "project.work_item.status",
        "value": "done",
        "role": "observation",
    }

    set_row = _item(
        severity="repair",
        reason="claim_stale_evidence",
        subject_identity=f"Claim:{claim}",
        detail={},
        repair=PlaybillNextRepairV1(
            operation="cruxible.set",
            target=f"Claim:{claim}",
            required_change="restate_claim",
            arguments=set_args,
            operands_to_add=("because",),
        ),
    )
    retire_row = _item(
        severity="repair",
        reason="claim_uncovered",
        subject_identity=f"Claim:{claim}",
        detail={},
        repair=PlaybillNextRepairV1(
            operation="cruxible.claim.retire",
            target=f"Claim:{claim}",
            required_change="retire_claim_with_attribution",
            arguments={"claim_id": claim},
            operands_to_add=("because",),
        ),
    )
    contradicting_row = _item(
        severity="repair",
        reason="claim_contradicting_evidence_available",
        subject_identity=f"Claim:{claim}",
        detail={},
        repair=_contradicting_capture_repair(
            f"Claim:{claim}",
            claim_id=claim,
            capture_digest=capture,
            required_change="adjudicate_contradicting_evidence",
            set_arguments=set_args,
        ),
    )

    shown_set, shown_retire, shown_contra = admin_view.render(
        (set_row, retire_row, contradicting_row)
    )
    assert shown_set.repair is not None and shown_set.repair_requires is None
    assert shown_set.repair.command is not None
    assert shown_set.repair.command.startswith('cruxible_write(changes=[{"op": "set"')
    assert shown_retire.repair is not None and shown_retire.repair_requires is None
    assert shown_retire.repair.command == (
        f'cruxible_write(changes=[{{"op": "retire", "target": "{claim}"}}], because="<TEXT>")'
    )
    assert shown_contra.repair is not None and shown_contra.repair_requires is None
    assert shown_contra.repair.command == f'cruxible_get(ref="Capture:{capture}")'
    assert [alt.operation for alt in shown_contra.repair.alternatives] == [
        "cruxible.set",
        "cruxible.claim.retire",
    ]
    assert all(
        alt.command is not None and alt.command.startswith("cruxible_write(")
        for alt in shown_contra.repair.alternatives
    )

    # Excluding `cruxible_write` via allowlist withholds set/retire primaries and drops
    # the write alternatives on the contradicting-capture row.
    held_set, held_retire, held_contra = restricted_view.render(
        (set_row, retire_row, contradicting_row)
    )
    assert held_set.repair is None and held_set.repair_requires is not None
    assert held_set.repair_requires.tool == "cruxible_write"
    assert held_set.repair_requires.because == ("allowlist",)
    assert held_set.repair_requires.profile is None
    assert held_retire.repair is None and held_retire.repair_requires is not None
    assert held_retire.repair_requires.tool == "cruxible_write"
    assert held_retire.repair_requires.because == ("allowlist",)
    assert held_retire.repair_requires.profile is None
    assert held_contra.repair is not None and held_contra.repair.alternatives == ()


def test_a_read_only_cli_caller_keeps_the_row_with_the_tier_it_needs(tmp_path: Path) -> None:
    instance, _line, when = _stopped_arm_world(tmp_path)

    result = service_playbill_next(
        instance,
        request=NextRequest(evaluation_time=when, access_profile=_PROFILE),
        caller_rung=0,
    )

    (row,) = [item for item in result.items if item.reason == "consumer_stalled"]
    assert row.repair is None
    assert row.repair_requires is not None
    assert row.repair_requires.because == ("tier",)
    assert row.repair_requires.tier == "governed_write"
    assert "profile" not in row.repair_requires.model_dump(mode="json")


def test_orient_attention_counts_the_kept_operational_rows(tmp_path: Path) -> None:
    instance, line, when = _stopped_arm_world(tmp_path)

    answer = service_playbill_orient(
        instance,
        evaluation_time=when,
        surface="mcp",
        caller_rung=3,
        caller_tools=_mcp_surface_tools(),
    )

    assert answer.attention is not None
    assert answer.attention.next_items >= 1
    assert f"repair consumer_stalled: {line.identity.qualified}" in answer.attention.top
