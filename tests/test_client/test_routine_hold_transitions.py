"""W3C-2 Deliverable F tests: routine hold-transition example (Starlette T32-T40 regression).

Extracts the real Python reducer from ``skills/automate-state/examples/routine-hold-transitions.md``
and verifies ALL 6 required transitions end-to-end across BOTH local ``pipe.test(...)`` and live
governed ``line.run()`` execution:
1. First expiry / new hold condition -> triggers wake & records unresolved block + fingerprint.
2. Reviewed / acknowledged expiry -> records acknowledgement pinned to fingerprint while
   preserving unresolved block.
3. Unchanged repeat tick on identical acknowledged condition (T33-T40) -> ZERO second wake,
   ZERO redundant notification, ZERO unsafe writes, unresolved block strictly preserved.
4. Changed dependency -> new condition fingerprint surfaces a NEW actionable wake.
5. New evidence / fresh attestation -> clears hold cleanly (``gate_status == "ready"``).
6. Missing authority -> refuses unsafe writes, preserves unresolved block, and allows
   independent non-blocked work only under existing policy.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import pytest
from fastapi.testclient import TestClient

from cruxible_client import (
    ClaimPolicy,
    Cruxible,
    CruxibleClient,
    Emit,
    Field,
    Pipeline,
    Read,
    Subject,
    cite,
)
from cruxible_core.governance.keys import generate_client_principal_key
from cruxible_core.procedures.execution import SystemProcedureClock
from cruxible_core.runtime import host_api
from cruxible_core.runtime.permissions import reset_permissions
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.server.app import create_app
from cruxible_core.server.credentials import reset_runtime_credential_store
from cruxible_core.server.registry import get_registry, reset_registry

_EXAMPLE_DOC = (
    Path(__file__).resolve().parents[2]
    / "skills"
    / "automate-state"
    / "examples"
    / "routine-hold-transitions.md"
)


class ServiceSpec(Subject):
    kind: ClassVar[str] = "w3c2f.service_spec"
    slug: Annotated[str, Field(key=True, description="Service slug")]
    requires_waiver: Annotated[
        bool,
        Field(
            role="normative",
            permitted_roles=("normative", "observation"),
            description="Whether service requires a current waiver attestation",
        ),
    ]
    has_settle_authority: Annotated[
        bool,
        Field(
            role="normative",
            permitted_roles=("normative", "observation"),
            description="Whether automation holds settlement authority for this service",
        ),
    ]


class WaiverRecord(Subject):
    kind: ClassVar[str] = "w3c2f.waiver_record"
    slug: Annotated[str, Field(key=True, description="Target service slug")]
    decision: Annotated[
        Literal["allow", "deny"],
        Field(
            role="normative",
            policy=ClaimPolicy(
                evidence_requirement="self",
                evidence_stale_after="PT1H",
            ),
            description="Time-limited waiver decision",
        ),
    ]


class DependencyCheck(Subject):
    kind: ClassVar[str] = "w3c2f.dependency_check"
    dep_id: Annotated[str, Field(key=True, description="Dependency identifier")]
    service_slug: Annotated[
        str,
        Field(
            role="normative",
            permitted_roles=("normative", "observation"),
            description="Dependent service slug",
        ),
    ]
    status: Annotated[
        Literal["green", "failing"],
        Field(
            role="normative",
            permitted_roles=("normative", "observation"),
            description="Dependency health status",
        ),
    ]
    revision: Annotated[
        str,
        Field(
            role="normative",
            permitted_roles=("normative", "observation"),
            description="Dependency artifact revision",
        ),
    ]


class ReleaseGate(Subject):
    kind: ClassVar[str] = "w3c2f.release_gate"
    slug: Annotated[str, Field(key=True, description="Service slug")]
    gate_status: Annotated[
        Literal["ready", "blocked"],
        Field(
            role="normative",
            permitted_roles=("normative", "observation"),
            description="Current release gate status",
        ),
    ]
    hold_state: Annotated[
        Literal["clear", "open", "acknowledged"],
        Field(
            role="normative",
            permitted_roles=("normative", "observation"),
            description="Hold acknowledgement lifecycle state",
        ),
    ]
    active_fingerprint: Annotated[
        str,
        Field(
            role="normative",
            permitted_roles=("normative", "observation"),
            description="Canonical SHA-256 fingerprint of active blocking causes, or 'none'",
        ),
    ]
    acknowledged_fingerprint: Annotated[
        str,
        Field(
            role="normative",
            permitted_roles=("normative", "observation"),
            description="Canonical SHA-256 fingerprint last acknowledged by a reviewer, or 'none'",
        ),
    ]


def _extract_reducer_source() -> str:
    text = _EXAMPLE_DOC.read_text(encoding="utf-8")
    blocks = re.findall(r"```python\n(.*?)```", text, flags=re.DOTALL)
    assert blocks, f"No python block found in {_EXAMPLE_DOC}"
    for block in blocks:
        if "def evaluate_hold_transitions(" in block:
            return block
    raise AssertionError(f"evaluate_hold_transitions not found in {_EXAMPLE_DOC}")


def _load_module(path: Path, mod_name: str) -> Any:
    sys.modules.pop(mod_name, None)
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_routine_hold_transitions_all_six_transitions_zero_repeat_wake(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reproduce Starlette T32-T40 offline and verify all 6 hold transitions end-to-end."""
    state = tmp_path / "server-state"
    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(state))
    monkeypatch.delenv("CRUXIBLE_SERVER_AUTH", raising=False)
    monkeypatch.delenv("CRUXIBLE_SERVER_TOKEN", raising=False)
    monkeypatch.delenv("CRUXIBLE_PRINCIPAL_KEY", raising=False)
    monkeypatch.delenv("CRUXIBLE_PRINCIPAL_ID", raising=False)
    reset_permissions()
    reset_registry()
    reset_runtime_credential_store()
    get_playbill_manager().clear()

    registered = get_registry().create_governed_instance_with_id("inst_w3c2f_holds")
    instance_id = registered.record.instance_id
    managed = Path(registered.record.location)
    owner = generate_client_principal_key(
        tmp_path / "owner-custody",
        principal_id="operator",
        kind="ordinary",
        forbidden_roots=(managed, state),
    )
    workspace = tmp_path / "ws_holds"
    workspace.mkdir(parents=True, exist_ok=True)
    host_api.attach_workspace(instance_id, str(workspace))

    t0 = datetime.now(UTC).replace(microsecond=0)
    current_clock = [t0]
    monkeypatch.setattr(SystemProcedureClock, "now", lambda _self: current_clock[0])
    monkeypatch.setattr("cruxible_core.runtime.playbill_api.utc_now", lambda: current_clock[0])
    monkeypatch.setattr(
        "cruxible_core.service.authoring.write_verbs.utc_now", lambda: current_clock[0]
    )
    monkeypatch.setattr(
        "cruxible_core.service.evidence.claim_attestations.utc_now", lambda: current_clock[0]
    )

    reducer_file = tmp_path / "routine_hold_transitions_reducer.py"
    reducer_file.write_text(_extract_reducer_source(), encoding="utf-8")
    mod_name = "w3c2f_hold_transitions_mod"

    try:
        mod = _load_module(reducer_file, mod_name)
        with TestClient(create_app()) as http_client:
            init_resp = http_client.post(
                f"/api/v1/{instance_id}/init",
                json={
                    "require_independent_approval": False,
                    "principals": [owner.principal.model_dump(mode="json")],
                },
            )
            assert init_resp.status_code == 200, init_resp.text

            manager = get_playbill_manager()
            operator = manager.provider_runtime_operator()
            monkeypatch.setattr(
                operator,
                "config",
                operator.config.model_copy(
                    update={"workspace_allowed_roots": (str(workspace.resolve()),)}
                ),
            )

            transport = CruxibleClient(base_url="http://testserver")
            transport._client._client = http_client  # type: ignore[attr-defined]  # noqa: SLF001
            cx = Cruxible._from_client(  # noqa: SLF001
                transport,
                instance_id=instance_id,
                workspace=workspace,
                clock=lambda: current_clock[0],
            )

            waiver_ev = workspace / "waiver_v1.txt"
            waiver_ev.write_text("signed waiver v1\n", encoding="utf-8")

            with cx.tx(because="Seed hold-transition schemas and initial healthy state") as tx:
                tx.schema(ServiceSpec, WaiverRecord, DependencyCheck, ReleaseGate)
                tx.put(
                    ServiceSpec(
                        slug="svc-core",
                        requires_waiver=True,
                        has_settle_authority=True,
                    )
                )
                tx.put(
                    ServiceSpec(
                        slug="svc-indep",
                        requires_waiver=False,
                        has_settle_authority=True,
                    )
                )
                tx.put(
                    WaiverRecord(slug="svc-core", decision="allow"),
                    cite=cite(waiver_ev, whole=True),
                )
                tx.put(
                    DependencyCheck(
                        dep_id="dep-auth",
                        service_slug="svc-core",
                        status="green",
                        revision="r1",
                    )
                )
            assert tx.receipt is not None and tx.receipt.status == "accepted"
            cx.refresh()

            pipe = Pipeline(
                "release.hold_transitions",
                inputs={
                    "services": Read(ServiceSpec),
                    "waivers": Read(WaiverRecord),
                    "dependencies": Read(DependencyCheck),
                    "hold_ledger": Read(ReleaseGate),
                },
                output=Emit(
                    ReleaseGate,
                    fields=("gate_status", "hold_state", "active_fingerprint"),
                    role="normative",
                    replaces=("normative", "observation"),
                ),
                fn=mod.evaluate_hold_transitions,
            )

            with cx.tx(because="Stage hold-transitions pipeline") as tx_s:
                tx_s.stage(
                    pipe,
                    line_name="release.hold_transitions",
                    mandate="settle",
                    valid_from=t0 - timedelta(minutes=1),
                    expires="P30D",
                )
            assert tx_s.receipt is not None and tx_s.receipt.status == "accepted"
            cx.refresh()
            cx.line("release.hold_transitions").enable()

            # Baseline tick (T0 + 30s): both services are green/ready, zero holds.
            current_clock[0] = t0 + timedelta(seconds=30)
            run_base = cx.line("release.hold_transitions").run()
            assert run_base.status == "succeeded"
            cx.refresh()
            assert cx.get(ReleaseGate, "svc-core").gate_status == "ready"
            assert cx.get(ReleaseGate, "svc-indep").gate_status == "ready"
            assert len(cx.inbox().list().rows) == 0

            # ------------------------------------------------------------------
            # TRANSITION 1: First expiry / new hold condition (T32 = T0 + 2h)
            # WaiverRecord expires (stale_after=PT1H) -> triggers wake & records block!
            # ------------------------------------------------------------------
            t32 = t0 + timedelta(hours=2)
            current_clock[0] = t32
            local_t1 = pipe.test(cx, evaluation_time=t32)
            assert local_t1.settled is False
            assert len(local_t1.holds) == 1
            assert local_t1.holds[0]["target"] == "svc-core"
            fp_expiry = local_t1.writes["release_gate"][0]["active_fingerprint"]
            assert fp_expiry.startswith("sha256:")
            assert fp_expiry in local_t1.holds[0]["reason"]
            assert "waiver_expired" in local_t1.holds[0]["reason"]

            run_t1 = cx.line("release.hold_transitions").run()
            assert run_t1.status == "succeeded"
            cx.refresh()
            gate_t1 = cx.get(ReleaseGate, "svc-core")
            assert gate_t1.gate_status == "blocked"
            assert gate_t1.hold_state == "open"
            assert gate_t1.active_fingerprint == fp_expiry
            # Independent service stays ready!
            assert cx.get(ReleaseGate, "svc-indep").gate_status == "ready"
            inbox_after_t1 = len(cx.inbox().list().rows)
            assert inbox_after_t1 == 1

            # ------------------------------------------------------------------
            # TRANSITION 2: Reviewed / acknowledged expiry
            # Reviewer records acknowledgement pinned to fp_expiry while keeping block!
            # ------------------------------------------------------------------
            with cx.tx(because="Reviewer acknowledges T32 waiver expiry hold") as tx_ack:
                tx_ack.put(
                    ReleaseGate(
                        slug="svc-core",
                        gate_status="blocked",
                        hold_state="acknowledged",
                        active_fingerprint=fp_expiry,
                        acknowledged_fingerprint=fp_expiry,
                    )
                )
            assert tx_ack.receipt is not None and tx_ack.receipt.status == "accepted"
            cx.refresh()
            gate_t2 = cx.get(ReleaseGate, "svc-core")
            assert gate_t2.gate_status == "blocked"
            assert gate_t2.hold_state == "acknowledged"
            assert gate_t2.acknowledged_fingerprint == fp_expiry

            # ------------------------------------------------------------------
            # TRANSITION 3: Unchanged repeat ticks on identical acknowledged condition
            # (Starlette T33..T40) -> ZERO second wake, ZERO redundant writes, block preserved!
            # ------------------------------------------------------------------
            for minutes_after in (5, 10, 15):
                t_repeat = t32 + timedelta(minutes=minutes_after)
                current_clock[0] = t_repeat
                local_rep = pipe.test(cx, evaluation_time=t_repeat)
                assert local_rep.settled is False
                assert local_rep.status == "no_changes"
                assert local_rep.holds == ()
                assert local_rep.writes == {"release_gate": []}

                run_rep = cx.line("release.hold_transitions").run()
                assert run_rep.status == "succeeded"
                cx.refresh()
                # ZERO new inbox wakes created across repeat ticks!
                assert len(cx.inbox().list().rows) == inbox_after_t1
                # Unresolved block strictly preserved!
                gate_rep = cx.get(ReleaseGate, "svc-core")
                assert gate_rep.gate_status == "blocked"
                assert gate_rep.hold_state == "acknowledged"
                assert gate_rep.active_fingerprint == fp_expiry

            # ------------------------------------------------------------------
            # TRANSITION 4: Changed dependency -> NEW fingerprint surfaces NEW wake!
            # ------------------------------------------------------------------
            t4 = t32 + timedelta(minutes=25)
            current_clock[0] = t4
            with cx.tx(because="Dependency dep-auth turns failing at rev r2") as tx_dep:
                tx_dep.put(
                    DependencyCheck(
                        dep_id="dep-auth",
                        service_slug="svc-core",
                        status="failing",
                        revision="r2",
                    )
                )
            assert tx_dep.receipt is not None and tx_dep.receipt.status == "accepted"
            cx.refresh()

            local_t4 = pipe.test(cx, evaluation_time=t4)
            assert local_t4.settled is False
            assert len(local_t4.holds) == 1
            fp_dep_change = local_t4.writes["release_gate"][0]["active_fingerprint"]
            assert fp_dep_change != fp_expiry
            assert fp_dep_change in local_t4.holds[0]["reason"]
            assert "dependency_blocked" in local_t4.holds[0]["reason"]

            run_t4 = cx.line("release.hold_transitions").run()
            assert run_t4.status == "succeeded"
            cx.refresh()
            gate_t4 = cx.get(ReleaseGate, "svc-core")
            assert gate_t4.gate_status == "blocked"
            assert gate_t4.hold_state == "open"
            assert gate_t4.active_fingerprint == fp_dep_change
            assert len(cx.inbox().list().rows) == inbox_after_t1 + 1

            # ------------------------------------------------------------------
            # TRANSITION 5: New evidence / fresh attestation -> clears cleanly!
            # ------------------------------------------------------------------
            t5 = t32 + timedelta(minutes=35)
            current_clock[0] = t5
            waiver_ev_v2 = workspace / "waiver_v2.txt"
            waiver_ev_v2.write_text("fresh signed waiver v2\n", encoding="utf-8")
            with cx.tx(because="Fresh waiver evidence and green dep-auth rev r3") as tx_fresh:
                tx_fresh.put(
                    WaiverRecord(slug="svc-core", decision="allow"),
                    cite=cite(waiver_ev_v2, whole=True),
                )
                tx_fresh.put(
                    DependencyCheck(
                        dep_id="dep-auth",
                        service_slug="svc-core",
                        status="green",
                        revision="r3",
                    )
                )
            assert tx_fresh.receipt is not None and tx_fresh.receipt.status == "accepted"
            cx.refresh()

            t5_run = t5 + timedelta(seconds=10)
            current_clock[0] = t5_run
            local_t5 = pipe.test(cx, evaluation_time=t5_run)
            assert local_t5.settled is False
            assert local_t5.status == "would_write"
            assert local_t5.holds == ()
            assert local_t5.writes["release_gate"] == [
                {
                    "active_fingerprint": "none",
                    "gate_status": "ready",
                    "hold_state": "clear",
                    "slug": "svc-core",
                }
            ]

            run_t5 = cx.line("release.hold_transitions").run()
            assert run_t5.status == "succeeded"
            cx.refresh()
            gate_t5 = cx.get(ReleaseGate, "svc-core")
            assert gate_t5.gate_status == "ready"
            assert gate_t5.hold_state == "clear"
            assert gate_t5.active_fingerprint == "none"

            # ------------------------------------------------------------------
            # TRANSITION 6: Missing authority -> refuses unsafe writes, preserves
            # unresolved block, allows independent work only under existing policy!
            # ------------------------------------------------------------------
            t6 = t5_run + timedelta(minutes=5)
            current_clock[0] = t6
            with cx.tx(
                because="Revoke settlement authority on svc-core and add independent svc-other"
            ) as tx_auth:
                tx_auth.put(
                    ServiceSpec(
                        slug="svc-core",
                        requires_waiver=True,
                        has_settle_authority=False,
                    )
                )
                tx_auth.put(
                    ServiceSpec(
                        slug="svc-other",
                        requires_waiver=False,
                        has_settle_authority=True,
                    )
                )
            assert tx_auth.receipt is not None and tx_auth.receipt.status == "accepted"
            cx.refresh()

            t6_run = t6 + timedelta(seconds=10)
            current_clock[0] = t6_run
            local_t6 = pipe.test(cx, evaluation_time=t6_run)
            assert local_t6.settled is False
            # svc-core blocked with authority_missing hold; svc-other allowed independently!
            by_slug = {row["slug"]: row for row in local_t6.writes["release_gate"]}
            assert by_slug["svc-core"]["gate_status"] == "blocked"
            assert by_slug["svc-core"]["hold_state"] == "open"
            assert by_slug["svc-other"]["gate_status"] == "ready"
            assert by_slug["svc-other"]["hold_state"] == "clear"
            assert len(local_t6.holds) == 1
            assert local_t6.holds[0]["target"] == "svc-core"
            assert "authority_missing" in local_t6.holds[0]["reason"]

            run_t6 = cx.line("release.hold_transitions").run()
            assert run_t6.status == "succeeded"
            cx.refresh()
            assert cx.get(ReleaseGate, "svc-core").gate_status == "blocked"
            assert cx.get(ReleaseGate, "svc-other").gate_status == "ready"

            # Also verify governed Line mandate boundary: when Line is demoted to propose-only
            # (missing settle Mandate), even a ready transition NEVER auto-settles!
            with cx.tx(because="Demote line mandate to propose-only") as tx_demote:
                tx_demote.stage(
                    pipe,
                    mandate="propose",
                    line_name="release.hold_transitions",
                )
            assert tx_demote.receipt is not None and tx_demote.receipt.status == "accepted"
            cx.refresh()
            with cx.tx(because="Add svc-unmandated while mandate is propose-only") as tx_u:
                tx_u.put(
                    ServiceSpec(
                        slug="svc-unmandated",
                        requires_waiver=False,
                        has_settle_authority=True,
                    )
                )
            assert tx_u.receipt is not None and tx_u.receipt.status == "accepted"
            cx.refresh()

            current_clock[0] = t6_run + timedelta(minutes=2)
            run_prop = cx.line("release.hold_transitions").run()
            assert run_prop.status == "succeeded"
            assert run_prop.gate_outcome is not None
            assert run_prop.gate_outcome.status in ("proposed", "review_required")
            assert run_prop.gate_outcome.written_coordinate is None
            cx.refresh()
            # Unmandated service was NOT settled; blocked svc-core STILL blocked!
            assert cx.get(ReleaseGate, "svc-core").gate_status == "blocked"
            with pytest.raises(Exception):
                cx.get(ReleaseGate, "svc-unmandated")
    finally:
        sys.modules.pop(mod_name, None)


def test_routine_hold_example_fails_closed_when_authority_field_is_absent(
    tmp_path: Path,
) -> None:
    """Finding #11: missing, None, or explicit False authority blocks safely; only True passes."""
    reducer_file = tmp_path / "routine_hold_fail_closed.py"
    reducer_file.write_text(_extract_reducer_source(), encoding="utf-8")
    mod_name = "w3c2f_hold_fail_closed_mod"
    try:
        mod = _load_module(reducer_file, mod_name)
        pipe = Pipeline(
            "release.hold_fail_closed",
            inputs={
                "services": Read(ServiceSpec),
                "waivers": Read(WaiverRecord),
                "dependencies": Read(DependencyCheck),
                "hold_ledger": Read(ReleaseGate),
            },
            output=Emit(
                ReleaseGate,
                fields=("gate_status", "hold_state", "active_fingerprint"),
                role="normative",
                replaces=("normative", "observation"),
            ),
            fn=mod.evaluate_hold_transitions,
        )
        res = pipe.test(
            isolated=True,
            inputs={
                "services": [
                    # Absent authority field -> MUST fail closed (blocked)!
                    {"slug": "svc-absent-auth", "requires_waiver": False},
                    # Explicit None -> MUST fail closed (blocked)!
                    {
                        "slug": "svc-none-auth",
                        "requires_waiver": False,
                        "has_settle_authority": None,
                    },
                    # Explicit False -> MUST fail closed (blocked)!
                    {
                        "slug": "svc-false-auth",
                        "requires_waiver": False,
                        "has_settle_authority": False,
                    },
                    # Non-boolean truthy value -> MUST fail closed (blocked)!
                    {
                        "slug": "svc-str-auth",
                        "requires_waiver": False,
                        "has_settle_authority": "yes",
                    },
                    # Explicit True -> permitted!
                    {
                        "slug": "svc-true-auth",
                        "requires_waiver": False,
                        "has_settle_authority": True,
                    },
                ],
                "waivers": [],
                "dependencies": [],
                "hold_ledger": [],
            },
        )
        assert res.settled is False
        assert res.status == "held"
        by_slug = {row["slug"]: row for row in res.writes["release_gate"]}
        for blocked_slug in ("svc-absent-auth", "svc-none-auth", "svc-false-auth", "svc-str-auth"):
            assert by_slug[blocked_slug]["gate_status"] == "blocked", blocked_slug
            assert by_slug[blocked_slug]["hold_state"] == "open", blocked_slug
        assert by_slug["svc-true-auth"]["gate_status"] == "ready"
        assert by_slug["svc-true-auth"]["hold_state"] == "clear"

        held_targets = {h["target"]: h["reason"] for h in res.holds}
        assert set(held_targets) == {
            "svc-absent-auth",
            "svc-none-auth",
            "svc-false-auth",
            "svc-str-auth",
        }
        for reason in held_targets.values():
            assert "authority_missing" in reason
    finally:
        sys.modules.pop(mod_name, None)
