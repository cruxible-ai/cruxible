# Routine hold transitions without repeated wakes (worked example)

When an automated Line monitors expiring attestations, waivers, or upstream dependencies, a naive reducer re-emits the same hold on every tick while a condition stays unresolved — producing repeated agent wakes on identical already-reviewed state.

Instead, compute a canonical **condition fingerprint** over each subject's active blocking causes and compare it against the subject's recorded **hold ledger** state:

1. **First expiry / new hold condition:** No matching acknowledgement exists -> record the unresolved block and emit one actionable hold (wakes review once).
2. **Reviewed / acknowledged expiry:** A reviewer records `hold_state="acknowledged"` pinned to that exact `acknowledged_fingerprint` while leaving the block unresolved (`gate_status="blocked"`).
3. **Unchanged repeat tick on identical acknowledged condition:** `current_fingerprint == acknowledged_fingerprint` -> emit **zero** holds and **zero** redundant writes (`no_changes`, **zero second wake**), while strictly preserving the unresolved block.
4. **Changed dependency:** Any dependency status or digest change produces a new `current_fingerprint != acknowledged_fingerprint` -> emit a new actionable hold (wakes review on the changed condition).
5. **New evidence / fresh attestation:** Blocking causes clear -> transition cleanly to `gate_status="ready"`, `hold_state="clear"`, `active_fingerprint="none"`, with zero holds.
6. **Missing authority:** Never settle unsafe promotion writes; preserve the unresolved block for the blocked subject while allowing independent eligible subjects to proceed under policy.

## 1. Hold-transition reducer (`routine_hold_transitions_reducer.py`)

```python
from __future__ import annotations

import hashlib
import json
from typing import Any


def compute_condition_fingerprint(
    slug: str,
    *,
    causes: list[dict[str, Any]],
) -> str:
    """Return a deterministic SHA-256 fingerprint over one subject's active blocking causes."""
    canonical = json.dumps(
        {"slug": slug, "causes": sorted(causes, key=lambda c: (c["kind"], c["id"], c["detail"]))},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


def evaluate_hold_transitions(
    services: list[dict[str, Any]],
    waivers: list[dict[str, Any]],
    dependencies: list[dict[str, Any]],
    hold_ledger: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """Distinguish new actionable hold transitions from already-acknowledged holds.

    - Preserves unresolved blocks across acknowledged repeat ticks with ZERO second wake.
    - Emits a fresh wake only when the condition fingerprint is new or changed.
    - Never writes unsafe ``ready`` transitions when authority or waivers are missing.
    - Allows independent unblocked services to settle normally under existing policy.
    """
    waivers_by_slug = {
        str(w["slug"]): w for w in waivers if isinstance(w, dict) and w.get("slug")
    }
    deps_by_service: dict[str, list[dict[str, Any]]] = {}
    for dep in dependencies:
        if isinstance(dep, dict) and dep.get("service_slug"):
            deps_by_service.setdefault(str(dep["service_slug"]), []).append(dep)
    ledger_by_slug = {
        str(h["slug"]): h for h in hold_ledger if isinstance(h, dict) and h.get("slug")
    }

    updates: list[dict[str, Any]] = []
    holds: list[dict[str, Any]] = []

    for svc in sorted(services, key=lambda s: str(s.get("slug", ""))):
        slug = str(svc["slug"])
        requires_waiver = bool(svc.get("requires_waiver", False))
        # Fail closed when settlement authority is absent or not explicitly True.
        has_settle_authority = svc.get("has_settle_authority") is True

        causes: list[dict[str, Any]] = []
        if requires_waiver:
            waiver = waivers_by_slug.get(slug)
            # An expired or stale attestation/waiver hides its `decision` field in state reads.
            if waiver is None or waiver.get("decision") != "allow":
                causes.append(
                    {
                        "kind": "waiver_expired",
                        "id": f"waiver:{slug}",
                        "detail": "Required waiver attestation is missing or expired.",
                    }
                )

        for dep in sorted(deps_by_service.get(slug, []), key=lambda d: str(d.get("dep_id", ""))):
            dep_id = str(dep["dep_id"])
            dep_status = str(dep.get("status", "unknown"))
            dep_rev = str(dep.get("revision", ""))
            if dep_status != "green":
                causes.append(
                    {
                        "kind": "dependency_blocked",
                        "id": dep_id,
                        "detail": f"status={dep_status}:rev={dep_rev}",
                    }
                )

        if not has_settle_authority:
            causes.append(
                {
                    "kind": "authority_missing",
                    "id": f"authority:{slug}",
                    "detail": "Missing release settlement authority for this service.",
                }
            )

        prior = ledger_by_slug.get(slug)
        prior_gate = prior.get("gate_status") if prior else None
        prior_hold_state = prior.get("hold_state") if prior else None
        prior_fp = prior.get("active_fingerprint") if prior else None
        ack_fp = prior.get("acknowledged_fingerprint") if prior else None

        # Transition 5: No blocking causes -> clear cleanly (only write if state changed).
        if not causes:
            if (
                prior_gate != "ready"
                or prior_hold_state != "clear"
                or prior_fp != "none"
            ):
                updates.append(
                    {
                        "slug": slug,
                        "gate_status": "ready",
                        "hold_state": "clear",
                        "active_fingerprint": "none",
                    }
                )
            continue

        # Blocking condition exists -> compute canonical fingerprint.
        current_fp = compute_condition_fingerprint(slug, causes=causes)

        # Transition 3: Identical already-acknowledged condition -> ZERO second wake,
        # ZERO redundant writes, and unresolved block strictly preserved!
        if ack_fp == current_fp and prior_gate == "blocked" and prior_fp == current_fp:
            if prior_hold_state != "acknowledged":
                updates.append(
                    {
                        "slug": slug,
                        "gate_status": "blocked",
                        "hold_state": "acknowledged",
                        "active_fingerprint": current_fp,
                    }
                )
            continue

        # Transitions 1, 4, 6: First expiry, changed dependency, or missing authority ->
        # preserve/record blocked state and emit ONE actionable hold!
        if (
            prior_gate != "blocked"
            or prior_hold_state != "open"
            or prior_fp != current_fp
        ):
            updates.append(
                {
                    "slug": slug,
                    "gate_status": "blocked",
                    "hold_state": "open",
                    "active_fingerprint": current_fp,
                }
            )

        summary = "; ".join(f"{c['kind']}({c['id']}: {c['detail']})" for c in causes)
        holds.append(
            {
                "target": slug,
                "reason": f"[{current_fp}] Actionable hold transition for {slug}: {summary}"[:512],
            }
        )

    return {"release_gate": updates, "holds": holds}
```

## 2. Pipeline declaration and zero-LLM hook check

```python
from cruxible_client import Emit, Pipeline, Read
from routine_hold_transitions_reducer import evaluate_hold_transitions
from schema import DependencyCheck, ReleaseGate, ServiceSpec, WaiverRecord

gate_pipeline = Pipeline(
    "release.hold_transitions",
    inputs={
        "services": Read(ServiceSpec),
        "waivers": Read(WaiverRecord),
        "dependencies": Read(DependencyCheck),
        "hold_ledger": Read(ReleaseGate),
    },
    # Automation owns gate_status, hold_state, active_fingerprint; reviewers exclusively own
    # acknowledged_fingerprint so automation can never self-acknowledge a hold.
    output=Emit(
        ReleaseGate,
        fields=("gate_status", "hold_state", "active_fingerprint"),
        role="normative",
        replaces=("normative", "observation"),
    ),
    fn=evaluate_hold_transitions,
)
```

- When a reviewer acknowledges an active hold in accepted state (`hold_state="acknowledged"`, `acknowledged_fingerprint=current_fp`, keeping `gate_status="blocked"`), the next tick sees `current_fp == acknowledged_fingerprint` and returns `{"release_gate": [], "holds": []}` (`status="no_changes"`, **zero second wake**).
- If an upstream dependency later changes, `current_fp` changes and the next tick emits a fresh hold with the updated fingerprint.
- If a fresh attestation/waiver restores eligibility and dependencies are green, the next tick clears the block cleanly (`gate_status="ready"`, `hold_state="clear"`, `holds=[]`).
