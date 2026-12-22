"""Governed client-principal registration, rotation, revocation, and recovery."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from cruxible_client.contracts.approval_policy import (
    APPROVAL_POLICY_PATH,
    ApprovalPolicyFormatError,
    parse_approval_policy,
)
from cruxible_client.contracts.errors import PrincipalIntegrityError
from cruxible_client.contracts.principals import (
    PrincipalRegistrySnapshot,
    parse_principal_record,
)
from cruxible_client.contracts.types import PrincipalRecord
from cruxible_core.indexes.projection import AcceptedProjectionCoordinate

PrincipalLifecycleAction = Literal["register", "rotate", "revoke", "recover"]


@dataclass(frozen=True)
class PrincipalLifecycleEvaluation:
    """One principal transition's law result, in the shape every member law returns.

    This law used to assemble a whole candidate record of its own, which is why
    a single-member principal change had to bypass the evaluator every other
    member kind went through. It now answers the same question the other member
    laws answer -- what happened, what it costs to approve, and what the member's
    digest is -- and the one evaluator assembles the candidate.
    """

    action: PrincipalLifecycleAction | None
    error_code: str | None = None
    error_message: str | None = None


def _refused(code: str, message: str) -> PrincipalLifecycleEvaluation:
    return PrincipalLifecycleEvaluation(None, error_code=code, error_message=message)


def _actor(
    principals: PrincipalRegistrySnapshot,
    actor_id: str,
) -> PrincipalRecord | None:
    try:
        return principals.require_active(actor_id)
    except PrincipalIntegrityError:
        return None


def _classify(
    previous: PrincipalRecord | None,
    proposed: PrincipalRecord,
    *,
    actor: PrincipalRecord,
    allow_daemon_rotation: bool = True,
    replaying_accepted: bool = False,
) -> PrincipalLifecycleAction | None:
    if previous is None:
        if proposed.status != "active" or proposed.kind == "daemon":
            return None
        return "register"
    if previous.principal_id == "daemon" or proposed.principal_id == "daemon":
        if not allow_daemon_rotation:
            return None
        if (
            previous.principal_id != "daemon"
            or proposed.principal_id != "daemon"
            or previous.kind != "daemon"
            or proposed.kind != "daemon"
            or previous.status != "active"
            or proposed.status != "active"
            or proposed.algorithm != "ed25519-v1"
            or previous.public_key == proposed.public_key
        ):
            return None
        return "recover" if actor.kind == "recovery" else "rotate"
    if previous.kind != proposed.kind:
        return None
    # Historical generations classified any other actor's key change as
    # recovery. Keep their law evidence reproducible, but require recovery
    # authority at admission and again when settling a pending proposal.
    if not replaying_accepted and actor.kind != "recovery":
        if previous.kind == "recovery":
            return None
        if proposed.status == "active" and actor.principal_id != previous.principal_id:
            return None
    if previous.status == "active" and proposed.status == "active":
        if previous == proposed:
            return None
        if actor.principal_id == previous.principal_id:
            return "rotate"
        return "recover"
    if previous.status == "active" and proposed.status == "revoked":
        if (
            previous.algorithm != proposed.algorithm
            or previous.public_key != proposed.public_key
            or previous.webauthn != proposed.webauthn
        ):
            return None
        return "revoke"
    if previous.status == "revoked" and proposed.status == "active":
        # Revocation permanently kills the accepted key bytes. Recovery must
        # introduce fresh material before the Principal can become active.
        if previous.public_key == proposed.public_key:
            return None
        return "recover"
    return None


def evaluate_principal_lifecycle(
    *,
    candidate_content: bytes,
    parent_content: bytes | None,
    principals: PrincipalRegistrySnapshot,
    candidate_tree: Mapping[str, bytes],
    current: AcceptedProjectionCoordinate,
    path: str,
    actor_id: str | None,
    allow_daemon_rotation: bool = True,
    allow_webauthn: bool = True,
    replaying_accepted: bool = False,
) -> PrincipalLifecycleEvaluation:
    """Evaluate one control-plane principal mutation under parent-root key state."""

    if actor_id is None:
        return _refused(
            "cruxible.principal.actor_required",
            "Principal lifecycle evaluation requires an authenticated actor.",
        )
    try:
        proposed = parse_principal_record(candidate_content, path=path)
        previous = (
            parse_principal_record(parent_content, path=path)
            if parent_content is not None
            else None
        )
    except PrincipalIntegrityError as exc:
        return _refused("cruxible.principal.format_invalid", str(exc))
    if not allow_webauthn and proposed.algorithm != "ed25519-v1":
        return _refused(
            "cruxible.principal.transition_unauthorized",
            "Principal algorithm is outside historical revision 6 policy.",
        )
    actor = _actor(principals, actor_id)
    if actor is None or actor.kind == "daemon":
        return _refused(
            "cruxible.principal.actor_unauthorized",
            "Principal lifecycle actor is absent, revoked, or daemon-only at the parent root.",
        )
    action = _classify(
        previous,
        proposed,
        actor=actor,
        allow_daemon_rotation=allow_daemon_rotation,
        replaying_accepted=replaying_accepted,
    )
    if actor.kind == "recovery" and not (
        action == "recover"
        or (
            action == "rotate"
            and previous is not None
            and previous.principal_id == actor.principal_id
        )
    ):
        action = None
    if action is None:
        return _refused(
            "cruxible.principal.transition_unauthorized",
            "Principal transition is outside registration, self-rotation, "
            "revocation, or recovery policy. Only an active recovery principal may "
            "replace another principal's key.",
        )
    # The change set is exactly this one principal (the caller's scope rule), so
    # the candidate registry is the parent registry with this record applied:
    # no scan of the candidate tree for principal files.
    # The initial governed enrollment remains available on instances created
    # without recovery. Check the parent as we copy it, without another scan.
    enroll_recovery = (
        not replaying_accepted and action == "register" and proposed.kind == "recovery"
    )
    records = {}
    for record in principals.principals:
        if enroll_recovery and record.kind == "recovery":
            return _refused(
                "cruxible.principal.transition_unauthorized",
                "A recovery principal is already configured. Use the existing recovery key.",
            )
        records[record.principal_id] = record
    records[proposed.principal_id] = proposed
    try:
        candidate_principals = PrincipalRegistrySnapshot(
            semantic_root=current.semantic_root,
            principals=tuple(
                sorted(
                    records.values(),
                    key=lambda record: f"principals/{record.principal_id}.json".encode("utf-8"),
                )
            ),
        )
    except ValueError:
        return _refused(
            "cruxible.principal.registry_invalid", "principal registry snapshot is invalid"
        )
    try:
        approval_policy = parse_approval_policy(
            candidate_tree[APPROVAL_POLICY_PATH],
            path=APPROVAL_POLICY_PATH,
        )
    except (KeyError, ApprovalPolicyFormatError) as exc:
        return _refused(
            "cruxible.principal.approval_policy_invalid",
            f"Accepted approval policy is unavailable or invalid: {exc}",
        )
    active_ordinary_count = sum(
        record.kind == "ordinary" and record.status == "active"
        for record in candidate_principals.principals
    )
    if (
        action == "revoke"
        and approval_policy.mode == "independent_approval_required"
        and active_ordinary_count < 2
    ):
        return _refused(
            "cruxible.principal.independent_approval_minimum",
            "independent_approval_required mode must keep at least two active ordinary "
            "principals; register a replacement ordinary principal in its own ChangeSet "
            "first, then "
            "revoke. Policy loosening is unavailable until the coordinator convergence. "
            "For a lost key, use recovery re-keying instead of revocation.",
        )
    return PrincipalLifecycleEvaluation(action=action)


__all__ = [
    "PrincipalLifecycleAction",
    "PrincipalLifecycleEvaluation",
    "evaluate_principal_lifecycle",
]
