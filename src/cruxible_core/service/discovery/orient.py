"""The orient read: a bounded map of accepted state for a caller about to act.

``orient()`` names every Subject kind with its live Subject count and its
first field names, counts each artifact family, lists the named queries,
says who the caller is and whether it can author, summarizes what the ``next``
queue holds, and suggests runnable follow-up calls rendered for the caller's
surface. ``orient(kind=K)`` widens one kind to every predicate in full plus a
few sample Subject IDs; ``orient(section=S)`` pages one artifact family,
``orient(section="graph")`` the live Subjects and the Claims between them, and
``orient(section="pins")`` the pins between live definitions.

Everything here is read from the accepted index at one coordinate. The
attention summary uses the existing ``next`` service's queue fold, without
building health facets, a result digest or a continuation page. Evidence is
named by CaptureContract identity: v6 rules name
contracts by reference, and a v5 rule's digests are resolved through accepted
state, so a digest is shown only when no accepted contract carries it.
"""

from __future__ import annotations

import json
import re
import shlex
import sqlite3
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, cast

from cruxible_client import contracts
from cruxible_client.contracts.builtin_claim_types import concrete_subject_kinds
from cruxible_client.contracts.claim_type_structure import active_claim_role, active_claim_roles
from cruxible_client.contracts.claim_types import (
    ClaimType,
    claim_type_contention,
    claim_type_format_version,
    effective_evidence_requirement,
    effective_revision_evidence,
)
from cruxible_client.contracts.errors import CruxibleError
from cruxible_client.contracts.orient import (
    ORIENT_ATTENTION_TOP,
    ORIENT_DEFAULT_LIMIT,
    ORIENT_DEFAULT_QUERIES,
    ORIENT_KIND_FIELDS,
    ORIENT_SAMPLE_SUBJECTS,
    UNDECLARED_KIND_IDENTITY,
    Head,
    OrientArtifactCounts,
    OrientAttention,
    OrientCapability,
    OrientClaimCounts,
    OrientContract,
    OrientDocument,
    OrientEnablements,
    OrientEvidenceCounts,
    OrientKind,
    OrientKindDetail,
    OrientKindEnd,
    OrientKindSummary,
    OrientOperation,
    OrientPredicate,
    OrientProcedure,
    OrientQuery,
    OrientResult,
    OrientSection,
    OrientSubjectKind,
    OrientSurface,
    OrientYou,
)
from cruxible_client.contracts.policy_rows import PolicyInForce
from cruxible_client.contracts.public_names import public_name
from cruxible_client.contracts.query.definitions import QueryDefinition
from cruxible_client.contracts.repairs import RepairOperation
from cruxible_client.contracts.shapes import (
    Contract,
    claim_value_kind,
    render_type,
    subject_value_kinds,
    value_members,
)
from cruxible_client.contracts.subject_kinds import SubjectKind
from cruxible_client.contracts.types import PrincipalRecord
from cruxible_core.coverage.contracts import CoverageAccessProfile
from cruxible_core.exhaust.journal_index import RunPageInvalidated
from cruxible_core.indexes.evidence.citation_sql import CAPTURE_COUNT_SQL
from cruxible_core.indexes.projection import AcceptedCoordinate, AcceptedProjectionCoordinate
from cruxible_core.indexes.query_selection import (
    KIND_PREDICATE_COUNTS_SQL,
    LIVE_SUBJECT_COUNTS_SQL,
)
from cruxible_core.indexes.sql_batch import select_in
from cruxible_core.indexes.typed_state import CAPABILITY_COUNT_SQL, RUNBOOK_LIVE_COUNT_SQL
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.runtime.permissions import PermissionMode
from cruxible_core.runtime.request_scope import projection_request
from cruxible_core.service.discovery.activity import ActivityPosition, activity_page
from cruxible_core.service.discovery.capabilities import CapabilityKey, capabilities_page
from cruxible_core.service.discovery.change_reasons import ChangeReasons
from cruxible_core.service.discovery.contract_names import CaptureContractNames
from cruxible_core.service.discovery.contracts import ContractKey, contracts_page
from cruxible_core.service.discovery.discovery import accepted_provider_operations
from cruxible_core.service.discovery.field_names import short_field_name
from cruxible_core.service.discovery.generation_rows import generation_row
from cruxible_core.service.discovery.graph import GraphKey, graph_page
from cruxible_core.service.discovery.kit_owners import kit_owners, owned_by
from cruxible_core.service.discovery.next import (
    NextRequest,
    PlaybillNextItemV1,
    summarize_playbill_next,
)
from cruxible_core.service.discovery.operational import (
    capture_contract_rows,
    capture_rows,
    line_rows,
    live_view,
    mandate_rows,
    prediction_rows,
)
from cruxible_core.service.discovery.pins import PinKey, pins_page
from cruxible_core.service.discovery.query_vocabulary import render_duration
from cruxible_core.service.discovery.runs import run_counts, run_rows
from cruxible_core.service.discovery.sources import source_page
from cruxible_core.service.identity import authoring_refusal, principal_standing
from cruxible_core.service.list_pages import (
    ListContinuation,
    ListCursorMismatch,
    ListCursorStale,
    decode_list_cursor,
    encode_list_cursor,
    list_snapshot,
    page_after_boundary,
)
from cruxible_core.service.proposals.proposals import open_proposal_count
from cruxible_core.service.read_refusals import (
    ReadRefusalError,
    nearest,
    resolve_read_coordinate,
)
from cruxible_core.storage.cas import BodyAccessContext
from cruxible_core.storage.read_positions import positioned_read

if TYPE_CHECKING:
    from cruxible_core.consumers.next.facts import ReadHeads
    from cruxible_core.indexes.typed_state import TypedStateReader

_LIST = "orient"
_NEXT_PROFILE = CoverageAccessProfile(
    profile_id="orient", permitted_access_classes=("instance", "public")
)


def _request_invalid(message: str) -> ReadRefusalError:
    return ReadRefusalError(
        "cruxible.orient.request_invalid",
        message,
        repair=RepairOperation(operation="cruxible.orient"),
    )


def _kind_not_found(kind: str, known: Iterable[str]) -> ReadRefusalError:
    return ReadRefusalError(
        "cruxible.orient.kind_not_found",
        f"no accepted Subject or ClaimType has kind {kind!r}",
        http_status=404,
        candidates=nearest(kind, known),
        repair=RepairOperation(operation="cruxible.orient"),
        repair_line="Use one of these kinds; orient without a kind lists every kind",
        context={"kind": kind},
    )


@dataclass(frozen=True)
class OrientCaller:
    """Who is asking, as the transport authenticated it (whoami's answer)."""

    actor_id: str | None
    credential_permission_mode: str | None
    # False for the implicit local operator, which names no principal.
    configured: bool = True
    credential_label: str | None = None


# -- reading accepted state -------------------------------------------------


@dataclass(frozen=True)
class _State:
    """Everything one orient answer reads from the accepted index."""

    claim_types: tuple[ClaimType, ...]
    subjects_by_kind: dict[str, int]
    evidence: dict[str, tuple[str, ...]]
    procedures: tuple[OrientProcedure, ...]
    documents: tuple[OrientDocument, ...]
    queries: tuple[OrientQuery, ...]
    operations: tuple[OrientOperation, ...] = ()
    #: Each declared kind's identity rule as orient shows it: ``keys: a, b (unique)``
    #: or ``minted``.
    identities: dict[str, str] = dataclass_field(default_factory=dict)
    #: SubjectKinds that are retired at this coordinate (a removed kit's kinds).
    retired_kinds: frozenset[str] = frozenset()
    #: Each live ClaimType's ledger path and accepted revision, by predicate.
    placements: dict[str, tuple[str, int]] = dataclass_field(default_factory=dict)


def accepted_subject_kinds(typed: TypedStateReader) -> tuple[OrientSubjectKind, ...]:
    """Every live SubjectKind in one projection, by kind: one read of the index.

    The rows the ``subject_kinds`` section pages and the world stub types
    ``define`` from; it grows with the vocabulary, never with the Subjects. A
    pair kind's ends come from its Subject-valued key ClaimTypes: one batched
    read of the key parts' value kinds, then one definition read per
    Subject-valued part.
    """

    connection = typed.connection
    declared = [
        (str(identity).removeprefix("SubjectKind:"), str(rule), uniqueness, keys)
        for identity, rule, uniqueness, keys in connection.execute(
            "SELECT identity, rule, uniqueness, key_predicates FROM subject_kinds "
            "WHERE lifecycle='live' ORDER BY identity"
        )
    ]
    key_sets = {
        kind: () if rule == "minted" else tuple(str(item) for item in json.loads(str(keys)))
        for kind, rule, _uniqueness, keys in declared
    }
    subject_valued = {
        str(identity).removeprefix("ClaimType:")
        for identity, object_kind in select_in(
            connection,
            "SELECT identity, object_kind FROM claim_types WHERE identity IN ({})",
            sorted({f"ClaimType:{key}" for keys in key_sets.values() for key in keys}),
        )
        if str(object_kind) == "subject"
    }
    end_kinds: dict[str, tuple[str, ...]] = {}
    for predicate in sorted(subject_valued):
        claim_type = typed.source(f"ClaimType:{predicate}")
        end_kinds[predicate] = (
            subject_value_kinds(claim_type.value) if isinstance(claim_type, ClaimType) else ()
        )
    rows: list[OrientSubjectKind] = []
    for kind, rule, uniqueness, _keys in declared:
        minted = rule == "minted"
        # One definition read per kind (memoized by digest): the description
        # the index does not carry. Grows with the kinds, never the Subjects.
        definition = typed.source(f"SubjectKind:{kind}")
        rows.append(
            OrientSubjectKind(
                kind=kind,
                description=definition.description if isinstance(definition, SubjectKind) else None,
                rule="minted" if minted else "keys",
                keys=key_sets[kind],
                uniqueness=None if minted or uniqueness is None else str(uniqueness),  # type: ignore[arg-type]
                ends=tuple(
                    OrientKindEnd(key=key, kind=end_kinds[key][0])
                    for key in key_sets[kind]
                    if len(end_kinds.get(key, ())) == 1
                ),
            )
        )
    return tuple(rows)


def kind_identity(item: OrientSubjectKind) -> str:
    """How core names Subjects of one kind, as ``orient`` shows it per kind."""

    if item.rule == "minted":
        return "minted"
    ends = {end.key: end.kind for end in item.ends}
    parts = (key if key not in ends else f"{key}: subject<{ends[key]}>" for key in item.keys)
    return f"keys: {', '.join(parts)} ({item.uniqueness})"


def _query_row(query: QueryDefinition) -> OrientQuery:
    return OrientQuery(
        name=query.identity.name,
        description=query.description,
        params=tuple(
            f"{param.name}{'' if param.required else '?'}: {param.value_type}"
            for param in query.parameters
        ),
    )


def _admitted_evidence(names: CaptureContractNames, claim_type: ClaimType) -> tuple[str, ...]:
    """The contracts a ClaimType's rules admit and the families (``workspace_file``)
    they admit beside them, in byte order: a file citation is evidence too."""

    families = {
        family
        for rule in claim_type.evidence_admission_policy.rules
        for family in rule.capture_contract_families
    }
    return tuple(sorted({*names.admitted(claim_type), *families}, key=lambda i: i.encode()))


def _read_state(instance: PlaybillInstance, coordinate: AcceptedProjectionCoordinate) -> _State:
    with instance.bind_accepted_projection(coordinate) as projection:
        typed = projection.typed
        connection = typed.connection
        names = CaptureContractNames(instance, coordinate, connection=connection)
        claim_types: list[ClaimType] = []
        evidence: dict[str, tuple[str, ...]] = {}
        placements: dict[str, tuple[str, int]] = {}
        for identity, path, revision in connection.execute(
            "SELECT identity, path, revision FROM claim_types WHERE lifecycle='live' "
            "ORDER BY identity"
        ).fetchall():
            claim_type = typed.source(str(identity))
            if not isinstance(claim_type, ClaimType):
                continue
            claim_types.append(claim_type)
            placements[claim_type.predicate] = (str(path), int(revision))
            evidence[claim_type.predicate] = _admitted_evidence(names, claim_type)
        # The per-kind counters Subject writes maintain (vocabulary-sized), never a recount.
        subjects_by_kind = {
            str(kind): int(count) for kind, count in connection.execute(LIVE_SUBJECT_COUNTS_SQL)
        }
        identities = {item.kind: kind_identity(item) for item in accepted_subject_kinds(typed)}
        retired_kinds = frozenset(
            str(identity).removeprefix("SubjectKind:")
            for (identity,) in connection.execute(
                "SELECT identity FROM subject_kinds WHERE lifecycle='retired'"
            )
        )
        procedures = tuple(
            OrientProcedure(
                name=item.identity.removeprefix("Procedure:"),
                lifecycle="retired" if item.lifecycle == "retired" else "live",
                runnable=item.runnable,
            )
            for item in sorted(typed.procedure_inventory(), key=lambda item: item.identity)
        )
        documents = tuple(
            OrientDocument(
                name=str(identity).removeprefix("document:"),
                title=str(title),
                document_kind=str(document_kind),
                media_type=str(media_type),
            )
            for identity, title, document_kind, media_type in connection.execute(
                "SELECT identity, title, document_kind, media_type FROM documents ORDER BY identity"
            )
        )
        queries: list[OrientQuery] = []
        for row in typed.envelopes(kind="query-definition"):
            query = typed.source(row.identity)
            if isinstance(query, QueryDefinition) and query.lifecycle.state == "live":
                queries.append(_query_row(query))
    return _State(
        claim_types=tuple(claim_types),
        subjects_by_kind=subjects_by_kind,
        evidence=evidence,
        placements=placements,
        procedures=procedures,
        documents=documents,
        queries=tuple(sorted(queries, key=lambda item: item.name)),
        operations=accepted_provider_operations(instance, coordinate),
        identities=identities,
        retired_kinds=retired_kinds,
    )


# -- predicate descriptors ----------------------------------------------------


def _value_type(claim_type: ClaimType) -> tuple[str, tuple[Any, ...] | None]:
    return render_type(claim_type.value), value_members(claim_type.value) or None


def _short_names(predicates: Iterable[str], kind: str, state: _State) -> dict[str, str]:
    """Each predicate's advertised field name for ``kind``, by the shared rule."""

    accepted = {item.predicate for item in state.claim_types}
    return {predicate: short_field_name(predicate, kind, accepted) for predicate in predicates}


def _descriptor(
    claim_type: ClaimType,
    *,
    name: str,
    evidence: tuple[str, ...],
    full: bool,
    live_claims: int | None = None,
    subjects_with_value: int | None = None,
    placement: tuple[str, int] | None = None,
) -> OrientPredicate:
    value_type, members = _value_type(claim_type)
    freshness = claim_type.evidence_freshness
    requirement = effective_evidence_requirement(claim_type)
    return OrientPredicate(
        name=name,
        predicate=claim_type.predicate,
        cardinality=claim_type.cardinality,
        type=value_type,
        members=members,
        description=claim_type.description if full else None,
        evidence=evidence,
        evidence_requirement=None if requirement == "self" else requirement,
        subject_kinds=claim_type.allowed_subject_kinds if full else None,
        roles=active_claim_roles(claim_type.permitted_roles) if full else None,
        default_role=active_claim_role(claim_type.default_role) if full else None,
        member_descriptions=claim_type.member_descriptions if full else (),
        revision_evidence=effective_revision_evidence(claim_type) if full else None,
        stale_after=(
            render_duration(freshness.stale_after.microseconds)
            if full and freshness is not None
            else None
        ),
        contention=claim_type_contention(claim_type) if full else None,
        format=claim_type_format_version(claim_type) if full else None,
        revision=placement[1] if full and placement is not None else None,
        path=placement[0] if full and placement is not None else None,
        live_claims=live_claims if full else None,
        subjects_with_value=subjects_with_value if full else None,
    )


def _with_evidence_counts(
    connection: sqlite3.Connection, descriptors: Sequence[OrientPredicate]
) -> tuple[OrientPredicate, ...]:
    """W8: each full descriptor's live Claims by how they are backed.

    One primary-key seek per descriptor of the maintained per-predicate counters
    (``indexes/evidence/evidence_counts.py``); never a Claim scan. A Claim with
    no captured evidence is ``unmet`` under ``evidence_requirement: captured``
    and ``own_word`` otherwise.
    """

    if not descriptors:
        return ()
    held = {
        str(predicate): (int(live), int(captured))
        for predicate, live, captured in select_in(
            connection,
            "SELECT predicate, live, captured FROM claim_type_evidence_counts "
            "WHERE predicate IN ({})",
            sorted({item.predicate for item in descriptors}),
        )
    }
    out = []
    for item in descriptors:
        live, captured = held.get(item.predicate, (0, 0))
        rest = live - captured
        required = item.evidence_requirement == "captured"
        counts = OrientEvidenceCounts(
            admitted=captured, own_word=0 if required else rest, unmet=rest if required else 0
        )
        out.append(item.model_copy(update={"evidence_counts": counts}))
    return tuple(out)


def _kind_names(state: _State) -> tuple[str, ...]:
    """Every kind orient lists: declared, holding live Subjects, or named by a live
    ClaimType. A retired SubjectKind with no live Subject is not listed, though a
    ClaimType kept beside it (a pair kind's endpoint) still names it."""

    kinds = set(state.subjects_by_kind) | set(state.identities)
    for claim_type in state.claim_types:
        kinds.update(concrete_subject_kinds(claim_type.allowed_subject_kinds))
    kinds -= {kind for kind in state.retired_kinds if not state.subjects_by_kind.get(kind)}
    return tuple(sorted(kinds, key=lambda item: item.encode("utf-8")))


def _kind_row(state: _State, kind: str) -> OrientKind:
    of_kind = [item for item in state.claim_types if kind in item.allowed_subject_kinds]
    names = _short_names((item.predicate for item in of_kind), kind, state)
    predicates = sorted(
        (
            _descriptor(
                item,
                name=names[item.predicate],
                evidence=state.evidence.get(item.predicate, ()),
                full=False,
            )
            for item in of_kind
        ),
        key=lambda item: item.name,
    )
    evidence, hoisted = _hoist_evidence(predicates)
    return OrientKind(
        kind=kind,
        subjects=state.subjects_by_kind.get(kind, 0),
        identity=state.identities.get(kind, UNDECLARED_KIND_IDENTITY),
        evidence=evidence,
        predicates=hoisted,
    )


def _kind_summary(row: OrientKind) -> OrientKindSummary:
    """The default map's line for one kind: counts and its first fields, by name."""

    names = tuple(item.name for item in row.predicates)
    return OrientKindSummary(
        kind=row.kind,
        subjects=row.subjects,
        identity=row.identity,
        fields=names[:ORIENT_KIND_FIELDS],
        more_fields=max(len(names) - ORIENT_KIND_FIELDS, 0),
    )


def _hoist_evidence(
    predicates: Sequence[OrientPredicate],
) -> tuple[tuple[str, ...], tuple[OrientPredicate, ...]]:
    """Name the modal set once; ties use byte order, independent of input order."""

    counts = Counter(item.evidence for item in predicates if item.evidence is not None)
    evidence = min(
        counts,
        key=lambda value: (-counts[value], tuple(name.encode("utf-8") for name in value)),
        default=(),
    )
    return evidence, tuple(
        item.model_copy(update={"evidence": None}) if item.evidence == evidence else item
        for item in predicates
    )


# -- next suggestions, rendered per surface ---------------------------------


@dataclass(frozen=True)
class _Call:
    verb: Literal["orient", "query", "get", "next"]
    args: tuple[tuple[str, object], ...] = ()


def _py(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


def _python(value: object) -> str:
    """A Python literal for an SDK suggestion: ``True``/``None``, never JSON's ``true``/``null``.

    Strings keep their double-quoted JSON spelling, which is also a valid Python
    string literal, so SDK and MCP suggestions read alike.
    """

    if isinstance(value, str):
        return _py(value)
    if isinstance(value, Mapping):
        return (
            "{" + ", ".join(f"{_python(key)}: {_python(item)}" for key, item in value.items()) + "}"
        )
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_python(item) for item in value) + "]"
    return repr(value)


def _cli_value(value: object) -> str:
    return shlex.quote(value if isinstance(value, str) else _py(value))


def _cli_where(item: Mapping[str, object]) -> str:
    field = str(item["field"])
    for op, symbol in (("eq", "="), ("ne", "!="), ("lt", "<"), ("gt", ">")):
        if op in item:
            return f"{field}{symbol}{item[op]}"
    return field


def render_orient_call(call: _Call, surface: OrientSurface) -> str:
    """One runnable call in the caller's own syntax."""

    args = dict(call.args)
    if surface == "mcp":
        tool = f"cruxible_{call.verb}"
        return f"{tool}({', '.join(f'{key}={_py(value)}' for key, value in call.args)})"
    if surface == "sdk":
        if call.verb == "next":
            return "cx.next(expiring_within=Duration.days(count=7))"
        if call.verb == "get":
            return f"cx.get({_python(args['ref'])})"
        return (
            f"cx.{call.verb}("
            + ", ".join(f"{key}={_python(value)}" for key, value in call.args)
            + ")"
        )
    # cli
    if call.verb == "next":
        return "cruxible next"
    if call.verb == "get":
        return f"cruxible get {_cli_value(args['ref'])}"
    parts = ["cruxible", call.verb]
    if call.verb == "query" and "kind" in args:
        parts.append(_cli_value(args.pop("kind")))
    for key, value in args.items():
        if key == "where" and isinstance(value, list):
            parts.extend(f"--where {_cli_value(_cli_where(item))}" for item in value)
        elif key == "select" and isinstance(value, list):
            parts.append(f"--select {_cli_value(','.join(str(item) for item in value))}")
        elif key == "follow" and isinstance(value, list):
            parts.extend(
                f"--follow{'-in' if item.get('direction') == 'reverse' else ''} "
                + _cli_value(f"{item['field']}:{item['as']}")
                for item in value
            )
        else:
            parts.append(f"--{key.replace('_', '-')} {_cli_value(value)}")
    return " ".join(parts)


def _select_names(kind: OrientKind) -> list[str]:
    return [item.name for item in kind.predicates[:3]]


def _enum_filter(kind: OrientKind) -> dict[str, object] | None:
    for item in kind.predicates:
        if item.members and item.cardinality == "one":
            return {"field": item.name, "eq": item.members[0]}
    return None


# -- attention ----------------------------------------------------------------


_FULL_DIGEST = re.compile(r"sha256:([0-9a-f]{12})[0-9a-f]{52}")


def _line(item: PlaybillNextItemV1) -> str:
    # A full digest is a unique prefix at 12 hex characters, which every
    # proposal selector (and get) accepts; the line stays one short line.
    subject = _FULL_DIGEST.sub(r"sha256:\1", item.subject_identity)
    return f"{item.severity} {item.reason}: {subject}"


def _attention(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    evaluation_time: datetime,
    state: _State,
    caller: OrientCaller | None,
    caller_rung: int | None,
    surface: OrientSurface,
    caller_tools: tuple[str, ...] | None,
    heads: ReadHeads | None,
    provider_lane: contracts.ProviderLaneStatus | None = None,
    consumers_running: bool = False,
) -> OrientAttention:
    notes: list[str] = []
    terminal = instance.descriptor.decommissioned
    if terminal is not None:
        notes.append(
            f"instance decommissioned at {terminal.decommissioned_at} ({terminal.reason}); "
            "reads serve, every write is refused"
        )
    items: tuple[PlaybillNextItemV1, ...] = ()
    total = setup = 0
    try:
        queue = summarize_playbill_next(
            instance,
            request=NextRequest(
                at=AcceptedCoordinate.from_internal(coordinate),
                evaluation_time=evaluation_time,
                access_profile=_NEXT_PROFILE,
                limit=contracts.NEXT_MAX_LIMIT,
                caller_surface=surface,
                caller_tools=caller_tools,
            ),
            caller_principal_id=None if caller is None else caller.actor_id,
            caller_rung=caller_rung,
            heads=heads,
        )
        items, total, setup = queue.items, queue.total_items, queue.setup_items
    except CruxibleError as exc:
        code = getattr(exc, "error_code", None) or getattr(exc, "code", None)
        notes.append(f"the next queue could not be read: {code or type(exc).__name__}")
    enablements = _enablements(instance, evaluation_time=evaluation_time)
    if provider_lane is not None and provider_lane.state == "unavailable":
        notes.append(
            f"the provider lane is unavailable ({provider_lane.code}): Procedures that call "
            "providers refuse until the daemon's provider runtime is repaired"
        )
    if (
        enablements is not None
        and enablements.running + enablements.stalled
        and not consumers_running
    ):
        notes.append(
            "the daemon's consumer loop is not running here: enabled Lines do not admit their "
            "own work and worker findings do not advance until a daemon runs it"
        )
    open_proposals = open_proposal_count(instance)
    return OrientAttention(
        next_items=total,
        open_proposals=open_proposals,
        top=tuple(_line(item) for item in items[:ORIENT_ATTENTION_TOP]),
        setup_items=setup,
        notes=tuple(notes),
        enablements=enablements,
    )


def _enablements(
    instance: PlaybillInstance, *, evaluation_time: datetime
) -> OrientEnablements | None:
    """Every Line's latest enablement as the Line consumer reports it, read from the instance."""

    from cruxible_core.consumers.lines import LINE_STALL_AFTER
    from cruxible_core.service.procedures.line_dispatch import line_arm_health

    health = line_arm_health(instance, now=evaluation_time, stall_after=LINE_STALL_AFTER)
    if not health:
        return None
    counts = Counter(state for state, _arm in health)
    flagged = [
        f"{arm.line} {state}" + (f" ({arm.stop_reason})" if arm.stop_reason else "")
        for state, arm in health
        if state != "running"
    ]
    return OrientEnablements(
        running=counts["running"],
        stalled=counts["stalled"],
        stopped=counts["stopped"],
        needs_attention=tuple(flagged[:ORIENT_ATTENTION_TOP]),
    )


def _you(caller: OrientCaller | None, *, instance: PlaybillInstance) -> OrientYou:
    """Whether the caller can author, with the same refusal whoami and authoring give."""

    actor_id = None if caller is None else caller.actor_id
    mode_name = None if caller is None else caller.credential_permission_mode
    refusal = authoring_refusal(
        instance,
        actor_id=actor_id,
        configured=True if caller is None else caller.configured,
        credential_id=None,
        credential_label=None if caller is None else caller.credential_label,
        permission_mode=(
            PermissionMode.READ_ONLY if mode_name is None else PermissionMode[mode_name.upper()]
        ),
    )
    active = actor_id is not None and principal_standing(instance, actor_id) == "active"
    return OrientYou(
        actor=actor_id,
        principal=actor_id if active else None,
        can_author=refusal is None,
        authoring_refusal=refusal,
    )


# -- paging -------------------------------------------------------------------


def _continuation(
    instance: PlaybillInstance,
    cursor: str | None,
    *,
    view: str,
    at: AcceptedCoordinate | str | None,
) -> tuple[ListContinuation | None, AcceptedCoordinate | str | None]:
    if cursor is None:
        return None, at
    continuation = decode_list_cursor(cursor, list_name=_LIST, selection={"view": view})
    pinned = AcceptedCoordinate.model_validate(continuation.coordinate)
    if (
        at is not None
        and AcceptedCoordinate.from_internal(resolve_read_coordinate(instance, at)) != pinned
    ):
        raise ListCursorMismatch(
            f"{ListCursorMismatch.error_code}: the cursor continues a different "
            "coordinate; orient again without a cursor"
        )
    return continuation, pinned


def _contracts_section(
    instance: PlaybillInstance,
    base: dict[str, Any],
    *,
    coordinate: AcceptedProjectionCoordinate,
    served: AcceptedCoordinate,
    continuation: ListContinuation | None,
    limit: int,
    surface: OrientSurface,
) -> OrientResult:
    """One keyset page of accepted Contract versions, by name then version.

    Read through ``contracts_by_name_version``: a page costs its own rows,
    one more to detect truncation, never a scan or sort of every accepted
    Contract.
    """

    after = _keyset_after(continuation)
    key = None if after is None else ContractKey.decode(after)
    if after is not None and key is None:
        raise ListCursorMismatch(
            f"{ListCursorMismatch.error_code}: the cursor is malformed; "
            "orient again without a cursor"
        )
    with instance.bind_accepted_projection(coordinate) as projection:
        rows, stop = contracts_page(projection.typed.connection, limit=limit, after=key)
        listed = []
        for identity, name, version in rows:
            declared = cast(Contract, projection.typed.source(identity))
            listed.append(
                OrientContract(
                    contract=f"{name}@{version}",
                    fields=len(declared.fields),
                    description=declared.description,
                    pins=tuple(ref.spelling for ref in declared.refs()),
                )
            )
    next_cursor = (
        None
        if stop is None
        else _keyset_cursor(view="contracts", served=served, last_key=stop.encode())
    )
    calls: list[_Call] = []
    if listed:
        calls.append(_Call("get", (("ref", f"Contract:{listed[0].contract}"),)))
    if next_cursor is not None:
        calls.append(_Call("orient", (("section", "contracts"), ("cursor", next_cursor))))
    return OrientResult(
        **base,
        section="contracts",
        contracts=tuple(listed),
        truncated=next_cursor is not None,
        next_cursor=next_cursor,
        next=tuple(render_orient_call(call, surface) for call in calls),
    )


def _capabilities_section(
    instance: PlaybillInstance,
    base: dict[str, Any],
    *,
    coordinate: AcceptedProjectionCoordinate,
    served: AcceptedCoordinate,
    continuation: ListContinuation | None,
    limit: int,
    surface: OrientSurface,
) -> OrientResult:
    """One keyset page of accepted capability versions, by name then version.

    Read through ``capabilities_by_name_version``: a page costs its own rows,
    one more to detect truncation, never a scan or sort of every capability.
    """

    from cruxible_client.contracts.capabilities import Capability

    after = _keyset_after(continuation)
    key = None if after is None else CapabilityKey.decode(after)
    if after is not None and key is None:
        raise ListCursorMismatch(
            f"{ListCursorMismatch.error_code}: the cursor is malformed; "
            "orient again without a cursor"
        )
    with instance.bind_accepted_projection(coordinate) as projection:
        rows, stop = capabilities_page(projection.typed.connection, limit=limit, after=key)
        listed = []
        for identity, name, version in rows:
            declared = cast(Capability, projection.typed.source(identity))
            listed.append(
                OrientCapability.model_validate(
                    {
                        "capability": f"{name}@{version}",
                        "effect": declared.effect,
                        "in": declared.in_.spelling,
                        "out": declared.out.spelling,
                        "description": declared.description,
                    }
                )
            )
    next_cursor = (
        None
        if stop is None
        else _keyset_cursor(view="capabilities", served=served, last_key=stop.encode())
    )
    calls: list[_Call] = []
    if listed:
        calls.append(_Call("get", (("ref", f"Capability:{listed[0].capability}"),)))
    if next_cursor is not None:
        calls.append(_Call("orient", (("section", "capabilities"), ("cursor", next_cursor))))
    return OrientResult(
        **base,
        section="capabilities",
        capabilities=tuple(listed),
        truncated=next_cursor is not None,
        next_cursor=next_cursor,
        next=tuple(render_orient_call(call, surface) for call in calls),
    )


def _page(
    rows: Sequence[Any],
    keys: Sequence[str],
    *,
    view: str,
    served: AcceptedCoordinate,
    continuation: ListContinuation | None,
    limit: int,
) -> tuple[tuple[Any, ...], str | None]:
    """One page of ``rows`` (keyed by ``keys``) and the cursor that continues it."""

    snapshot = list_snapshot(list(keys))
    indices, truncated = page_after_boundary(
        tuple(range(len(rows))),
        keys=tuple((key,) for key in keys),
        snapshot=snapshot,
        continuation=continuation,
        limit=limit,
        list_name=_LIST,
    )
    next_cursor = (
        encode_list_cursor(
            list_name=_LIST,
            coordinate=served.model_dump(mode="json"),
            selection={"view": view},
            snapshot=snapshot,
            last_key=(keys[indices[-1]],),
        )
        if truncated and indices
        else None
    )
    return tuple(rows[index] for index in indices), next_cursor


# -- the verb -------------------------------------------------------------------


def _generation(instance: PlaybillInstance, coordinate: AcceptedProjectionCoordinate) -> int:
    return next(
        item.sequence for item in instance.accepted_history() if item.oid == coordinate.git_oid
    )


def service_playbill_head(
    instance: PlaybillInstance,
    *,
    at: AcceptedCoordinate | str | None = None,
) -> Head:
    """The accepted head (or ``at``) as a coordinate and its generation; nothing else."""

    coordinate = resolve_read_coordinate(instance, at)
    return Head(
        instance=instance.descriptor.instance_id,
        coordinate=AcceptedCoordinate.from_internal(coordinate),
        generation=_generation(instance, coordinate),
    )


@projection_request
@positioned_read
def service_playbill_orient(
    instance: PlaybillInstance,
    *,
    kind: str | None = None,
    section: OrientSection | None = None,
    limit: int = ORIENT_DEFAULT_LIMIT,
    cursor: str | None = None,
    at: AcceptedCoordinate | str | None = None,
    evaluation_time: datetime | None = None,
    surface: OrientSurface = "cli",
    caller: OrientCaller | None = None,
    caller_rung: int | None = None,
    caller_tools: tuple[str, ...] | None = None,
    provider_lane: contracts.ProviderLaneStatus | None = None,
    consumers_running: bool = False,
    vocabulary_at: str | None = None,
    full_ids: bool = False,
    access: BodyAccessContext | None = None,
) -> OrientResult:
    """Answer one orient read at one accepted coordinate.

    The runtime supplies its effective authenticated ``caller_rung``, just as
    for next; ``None`` is an unrestricted in-process read. ``surface`` and
    ``caller_tools`` select that same caller's repair view for attention.
    ``vocabulary_at`` is the Git OID a workspace's vocabulary file was exported
    at; the answer then says how many definitions it is behind (one ranged read
    of the change records since, never the vocabulary).
    """

    if kind is not None and section is not None:
        raise _request_invalid(
            "pass kind or section, not both; orient(kind=K) reads one kind, "
            "orient(section=S) pages one artifact family"
        )
    if kind is not None and cursor is not None:
        raise _request_invalid("orient(kind=K) is one page and takes no cursor; drop the cursor")
    view = section or ("kind" if kind is not None else "kinds")
    continuation, at = _continuation(instance, cursor, view=view, at=at)
    coordinate = resolve_read_coordinate(instance, at)
    with instance.historical_read(coordinate):
        result = _service_playbill_orient(
            instance,
            kind=kind,
            section=section,
            limit=limit,
            continuation=continuation,
            coordinate=coordinate,
            view=view,
            evaluation_time=evaluation_time,
            surface=surface,
            caller=caller,
            caller_rung=caller_rung,
            caller_tools=caller_tools,
            provider_lane=provider_lane,
            consumers_running=consumers_running,
            vocabulary_at=vocabulary_at,
            access=access,
        )
    if not full_ids:
        from cruxible_core.service.claims.shorten_payloads import shorten_orient_result

        result = shorten_orient_result(result)
    return result


def _service_playbill_orient(
    instance: PlaybillInstance,
    *,
    kind: str | None = None,
    section: OrientSection | None = None,
    limit: int = ORIENT_DEFAULT_LIMIT,
    continuation: ListContinuation | None,
    coordinate: AcceptedProjectionCoordinate,
    view: str,
    evaluation_time: datetime | None = None,
    surface: OrientSurface = "cli",
    caller: OrientCaller | None = None,
    caller_rung: int | None = None,
    caller_tools: tuple[str, ...] | None = None,
    provider_lane: contracts.ProviderLaneStatus | None = None,
    consumers_running: bool = False,
    vocabulary_at: str | None = None,
    access: BodyAccessContext | None = None,
) -> OrientResult:

    # Named by the caller or a cursor, or selected here: every read below is at it,
    # whatever is accepted meanwhile (a point-in-time read).
    served = AcceptedCoordinate.from_internal(coordinate)
    moment = (evaluation_time or datetime.now(UTC)).astimezone(UTC)
    base: dict[str, Any] = {
        "instance": instance.descriptor.instance_id,
        "coordinate": served,
        "generation": _generation(instance, coordinate),
        "proposed_at": instance.accepted_evaluation_time(coordinate.git_oid),
        "evaluation_time": moment,
        "mirror_url": instance.ledger_mirror_url(),
        "retention_generations": instance.retention.generations,
    }
    if vocabulary_at is not None:
        from cruxible_core.service.discovery.vocabulary_drift import vocabulary_file_drift

        drift = vocabulary_file_drift(instance, baseline=vocabulary_at, coordinate=served)
        base["vocabulary_file"] = contracts.OrientVocabularyFile(
            at=drift.at, state=drift.state, definitions_behind=drift.behind
        )
    calls: list[_Call] = []
    if section == "subject_kinds":
        # One read of the SubjectKind index: it grows with the vocabulary,
        # never with the Subjects the full map counts.
        with instance.bind_accepted_projection(coordinate) as projection:
            declared = accepted_subject_kinds(projection.typed)
            owners = kit_owners(instance, projection.typed.connection)
        declared = tuple(
            item.model_copy(update={"kit": owned_by(owners, "SubjectKind", item.kind)})
            for item in declared
        )
        page, next_cursor = _page(
            declared,
            [item.kind for item in declared],
            view=view,
            served=served,
            continuation=continuation,
            limit=limit,
        )
        if page:
            calls.append(_Call("get", (("ref", f"SubjectKind:{page[0].kind}"),)))
        if next_cursor is not None:
            calls.append(_Call("orient", (("section", section), ("cursor", next_cursor))))
        return OrientResult(
            **base,
            section=section,
            subject_kinds=page,
            truncated=next_cursor is not None,
            next_cursor=next_cursor,
            next=tuple(render_orient_call(call, surface) for call in calls),
        )
    if section == "capabilities":
        return _capabilities_section(
            instance,
            base,
            coordinate=coordinate,
            served=served,
            continuation=continuation,
            limit=limit,
            surface=surface,
        )
    if section == "contracts":
        return _contracts_section(
            instance,
            base,
            coordinate=coordinate,
            served=served,
            continuation=continuation,
            limit=limit,
            surface=surface,
        )
    # The Subject graph reads two projection indexes, never the vocabulary.
    if section == "graph":
        return _graph_section(
            instance,
            base,
            coordinate=coordinate,
            served=served,
            continuation=continuation,
            limit=limit,
            surface=surface,
        )
    # Definition pins read the pins primary key by definition kind, never the vocabulary.
    if section == "pins":
        return _pins_section(
            instance,
            base,
            coordinate=coordinate,
            served=served,
            continuation=continuation,
            limit=limit,
            surface=surface,
        )
    # Runbooks read their index by name, one page at a time, never the vocabulary.
    if section == "runbooks":
        return _runbooks_section(
            instance,
            base,
            coordinate=coordinate,
            served=served,
            continuation=continuation,
            limit=limit,
            surface=surface,
        )
    # The logical sources read the landing tallies and one seek per source, never the landings.
    if section == "sources":
        return _sources_section(
            instance,
            base,
            served=served,
            continuation=continuation,
            limit=limit,
            surface=surface,
            access=access,
        )
    # What just happened reads each journal's own index and the ledger, never the vocabulary.
    if section == "activity":
        return _activity_section(
            instance,
            base,
            served=served,
            continuation=continuation,
            limit=limit,
            surface=surface,
        )
    # The ledger timeline reads the history index alone, never the vocabulary.
    if section == "generations":
        return _generations_section(
            instance,
            base,
            served=served,
            continuation=continuation,
            limit=limit,
            surface=surface,
        )
    state = _read_state(instance, coordinate)

    if kind is not None:
        detail = _kind_detail(instance, coordinate, state, kind)
        select = _select_names(detail)
        calls.append(
            _Call("query", (("kind", kind), ("select", select), ("limit", 10)))
            if select
            else _Call("query", (("kind", kind), ("limit", 10)))
        )
        enum_filter = _enum_filter(detail)
        if enum_filter is not None:
            calls.append(_Call("query", (("kind", kind), ("where", [enum_filter]))))
        reverse = _reverse_follow(state, kind)
        if reverse is not None:
            calls.append(
                _Call(
                    "query",
                    (
                        ("kind", kind),
                        ("follow", [reverse]),
                        ("select", [reverse["as"]]),
                        ("limit", 10),
                    ),
                )
            )
        if detail.sample_subject_ids:
            calls.append(_Call("get", (("ref", f"{kind}/{detail.sample_subject_ids[0]}"),)))
        return OrientResult(
            **base,
            kind_detail=detail,
            next=tuple(render_orient_call(call, surface) for call in calls),
        )

    if section in {"runs", "running"}:
        return _runs_section(
            instance,
            base,
            section="running" if section == "running" else "runs",
            served=served,
            continuation=continuation,
            limit=limit,
            surface=surface,
        )
    if section == "captures":
        return _captures_section(
            instance,
            base,
            coordinate=coordinate,
            served=served,
            continuation=continuation,
            limit=limit,
            surface=surface,
        )
    if section is not None:
        rows, keys, first_ref = (
            _operational_rows(instance, coordinate, section, evaluation_time=moment)
            if section in _OPERATIONAL_SECTIONS
            else _governance_rows(instance, coordinate, section)
            if section in _GOVERNANCE_SECTIONS
            else _section_rows(state, section)
        )
        if section == "claim_types":
            with instance.bind_accepted_projection(coordinate) as projection:
                owners = kit_owners(instance, projection.typed.connection)
            rows = tuple(
                row.model_copy(update={"kit": owned_by(owners, "ClaimType", row.predicate)})
                for row in rows
            )
        page, next_cursor = _page(
            rows, keys, view=view, served=served, continuation=continuation, limit=limit
        )
        if section == "claim_types" and page:
            with instance.bind_accepted_projection(coordinate) as projection:
                page = _with_evidence_counts(projection.typed.connection, page)
        first = None if not page or first_ref is None else first_ref(page[0])
        if first is not None:
            calls.append(_Call("get", (("ref", first),)))
        if next_cursor is not None:
            calls.append(_Call("orient", (("section", section), ("cursor", next_cursor))))
        base[section] = page
        if section in _LIVE_SECTIONS:
            base["live"] = live_view(instance, _LIVE_SECTIONS[section])
        return OrientResult(
            **base,
            section=section,
            truncated=next_cursor is not None,
            next_cursor=next_cursor,
            next=tuple(render_orient_call(call, surface) for call in calls),
        )

    kind_rows = tuple(_kind_row(state, name) for name in _kind_names(state))
    kinds_page, next_cursor = _page(
        kind_rows,
        [row.kind for row in kind_rows],
        view=view,
        served=served,
        continuation=continuation,
        limit=limit,
    )
    if continuation is not None:
        # A continuation page carries only the next kinds; the rest was on page one.
        if next_cursor is not None:
            calls.append(_Call("orient", (("cursor", next_cursor),)))
        return OrientResult(
            **base,
            kinds=tuple(map(_kind_summary, kinds_page)),
            truncated=next_cursor is not None,
            next_cursor=next_cursor,
            next=tuple(render_orient_call(call, surface) for call in calls),
        )

    from cruxible_core.consumers.next.facts import read_heads

    # One set of heads for the whole read: the attention summary and the Claim
    # tally answer as of the same door, landing and re-observation positions.
    # Heads that cannot be read (an unreadable door) leave attention to report
    # its queue unreadable and the Claim counts to record their own positions.
    try:
        heads: ReadHeads | None = read_heads(instance, coordinate=coordinate)
    except CruxibleError:
        heads = None
    # S4: attention is the live queue; a read at an earlier generation omits it.
    historical = coordinate.git_oid != instance.accepted_coordinate().git_oid
    attention = (
        None
        if historical
        else _attention(
            instance,
            coordinate=coordinate,
            evaluation_time=moment,
            state=state,
            caller=caller,
            caller_rung=caller_rung,
            surface=surface,
            caller_tools=caller_tools,
            heads=heads,
            provider_lane=provider_lane,
            consumers_running=consumers_running,
        )
    )
    focus = max(kinds_page, key=lambda row: (row.subjects, len(row.predicates)), default=None)
    if focus is not None:
        calls.append(_Call("orient", (("kind", focus.kind),)))
        select = _select_names(focus)
        if select:
            calls.append(_Call("query", (("kind", focus.kind), ("select", select), ("limit", 10))))
    if attention is not None and (attention.next_items or attention.setup_items):
        calls.append(_Call("next"))
    if len(state.queries) > ORIENT_DEFAULT_QUERIES:
        calls.append(_Call("orient", (("section", "queries"),)))
    if state.operations:
        calls.append(_Call("orient", (("section", "operations"),)))
    counts = _operational_counts(instance, coordinate)
    # Operational families are listed by count, never inlined; point at the
    # two an agent most often needs: runs in flight and the Lines.
    if counts["running"]:
        calls.append(_Call("orient", (("section", "running"),)))
    if counts["lines"]:
        calls.append(_Call("orient", (("section", "lines"),)))
    if counts["runbooks"]:
        calls.append(_Call("orient", (("section", "runbooks"),)))
    if next_cursor is not None:
        calls.append(_Call("orient", (("cursor", next_cursor),)))
    live_procedures = sum(item.lifecycle == "live" for item in state.procedures)
    enablements = None if attention is None else attention.enablements
    if enablements is not None or counts["runs"]:
        base["live"] = live_view(
            instance,
            tuple(
                name
                for name, present in (
                    ("attention.enablements", enablements is not None),
                    ("artifacts.runs", bool(counts["runs"])),
                    ("artifacts.running", bool(counts["runs"])),
                )
                if present
            ),
        )
    return OrientResult(
        **base,
        you=_you(caller, instance=instance),
        kinds=tuple(map(_kind_summary, kinds_page)),
        artifacts=OrientArtifactCounts(
            claim_types=len(state.claim_types),
            procedures=live_procedures,
            documents=len(state.documents),
            queries=len(state.queries),
            operations=len(state.operations),
            **counts,
            claims=_claim_counts(instance, coordinate, evaluation_time=moment, heads=heads),
        ),
        queries=state.queries[:ORIENT_DEFAULT_QUERIES],
        queries_truncated=len(state.queries) > ORIENT_DEFAULT_QUERIES,
        attention=attention,
        attention_scope="head_only" if historical else None,
        truncated=next_cursor is not None,
        next_cursor=next_cursor,
        next=tuple(render_orient_call(call, surface) for call in calls),
    )


_KEYSET = "keyset"
#: The sections that carry live operational state, and which of their fields do.
_LIVE_SECTIONS: dict[str, tuple[str, ...]] = {
    "lines": ("lines.enablement", "lines.triggers_inactive", "lines.due", "lines.waiting"),
    "predictions": ("predictions.open", "predictions.settleable", "predictions.resolved"),
}
_OPERATIONAL_SECTIONS: frozenset[str] = frozenset(
    {"lines", "capture_contracts", "predictions", "mandates"}
)


def _claim_counts(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    *,
    evaluation_time: datetime,
    heads: ReadHeads | None = None,
) -> OrientClaimCounts:
    """Every accepted Claim counted by status: from the next facts' tally.

    The next worker keeps each Claim's resolution status from change records
    and counts them as they move; a worker behind or an instant outside its
    facts' intervals costs the change, read through the same rolled-back
    overlay next's rows use. Only where next folds (the worker disabled or not
    yet run, a historical coordinate) or a slot did not resolve does the
    remembered resolution answer, and a miss derive the statuses once. Both
    read at ``heads``, the ones orient's attention read at (None: recorded here).
    """

    from cruxible_core.consumers.next.facts import claim_status_tally, read_positions
    from cruxible_core.storage.read_positions import reading_at

    tally = claim_status_tally(
        instance, coordinate=coordinate, evaluation_time=evaluation_time, heads=heads
    )
    if tally is not None:
        return OrientClaimCounts(**tally)
    with reading_at(read_positions(instance) if heads is None else heads.positions):
        return _derived_claim_counts(instance, coordinate, evaluation_time=evaluation_time)


def _derived_claim_counts(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    *,
    evaluation_time: datetime,
) -> OrientClaimCounts:
    """Every accepted Claim counted by status, derived at one read's recorded positions."""

    from cruxible_core.service.authoring.documents import AcceptedCoordinate
    from cruxible_core.service.discovery.claim_status import (
        claim_resolution_statuses,
        remembered_resolution_statuses,
    )
    from cruxible_core.service.evidence.evidence import ClaimVerdictReadContext

    with instance.bind_accepted_projection(coordinate) as projection:
        identities = tuple(
            str(row[0])
            for row in projection.typed.connection.execute(
                "SELECT identity FROM claims ORDER BY identity"
            )
        )
    at = AcceptedCoordinate.from_internal(coordinate)
    statuses = remembered_resolution_statuses(
        instance, identities=identities, at=at, evaluation_time=evaluation_time
    )
    if statuses is None or len(statuses) != len(identities):
        context = ClaimVerdictReadContext(instance, coordinate)
        statuses = claim_resolution_statuses(
            instance,
            claims=context.claims(),
            at=at,
            evaluation_time=evaluation_time,
            read_context=context,
        )
    counts = Counter(statuses.values())
    return OrientClaimCounts(
        accepted=counts["accepted"],
        conflicted=counts["conflicted"],
        overturned=counts["overturned"],
        ineligible=counts["ineligible"],
        retired=counts["retired"],
    )


def _operational_counts(
    instance: PlaybillInstance, coordinate: AcceptedProjectionCoordinate
) -> dict[str, int]:
    """Counts of each operational family: index counts only, never a row."""

    with instance.bind_accepted_projection(coordinate) as projection:
        connection = projection.typed.connection

        def count(sql: str) -> int:
            row = connection.execute(sql).fetchone()
            return 0 if row is None else int(row[0])

        counts = {
            "lines": count("SELECT count(*) FROM lines WHERE lifecycle='live'"),
            # D-R48 F1: the maintained singleton, never a scan of runbooks.
            "runbooks": count(RUNBOOK_LIVE_COUNT_SQL),
            # The counter Capture inserts and deletes keep, never a count of the Captures.
            "captures": count(CAPTURE_COUNT_SQL),
            "capture_contracts": count(
                "SELECT count(*) FROM capture_contracts WHERE lifecycle='live'"
            ),
            "resolution_contracts": count(
                "SELECT count(*) FROM resolution_contracts WHERE lifecycle='live'"
            ),
            "mandates": count("SELECT count(*) FROM procedure_mandates WHERE lifecycle='live'"),
            # The maintained singleton, never a count of the capability rows.
            "capabilities": count(CAPABILITY_COUNT_SQL),
        }
    counts["runs"], counts["running"] = run_counts(instance)
    return counts


_GOVERNANCE_SECTIONS: frozenset[str] = frozenset({"principals", "policies"})
# Declaring artifacts ``get`` resolves by their identity, for a policy row's next call.
_GETTABLE_POLICY_DECLARERS = (
    "ApprovalPolicy:",
    "ProcedureRuntimePolicy:",
    "Trigger:",
    "ClaimType:",
    "CaptureContract:",
    "QueryDefinition:",
    "document:",
    "Procedure:",
    "Line:",
)


def _governance_rows(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    section: str,
) -> tuple[tuple[Any, ...], list[str], Any]:
    """The principal registry, or every live governed policy, at the coordinate."""

    if section == "principals":
        generation = next(
            item for item in instance.accepted_history() if item.oid == coordinate.git_oid
        )
        principals = tuple(
            PrincipalRecord.model_validate(item.model_dump(mode="json"))
            for item in generation.principals.principals
        )
        return (
            principals,
            [row.principal_id for row in principals],
            lambda row: f"Principal:{row.principal_id}",
        )
    from cruxible_core.service.claims.policies import service_playbill_policies_in_force

    policies = tuple(
        PolicyInForce.model_validate(row.model_dump(mode="json"))
        for row in service_playbill_policies_in_force(
            instance,
            at=contracts.AcceptedCoordinate.model_validate(
                AcceptedCoordinate.from_internal(coordinate).model_dump(mode="json")
            ),
        ).policies
    )
    return (
        policies,
        [f"{row.path}#{row.field_path}" for row in policies],
        lambda row: (
            row.declaring_artifact_identity
            if row.declaring_artifact_identity.startswith(_GETTABLE_POLICY_DECLARERS)
            else None
        ),
    )


def _operational_rows(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    section: str,
    *,
    evaluation_time: datetime,
) -> tuple[tuple[Any, ...], list[str], Any]:
    """An accepted operational family's rows, their keys, and each row's get reference.

    Operational state (enablement state, pending counts, bound windows) is read live at
    the current head; the section's answer carries ``live`` to say so.
    """

    if section == "lines":
        lines = line_rows(instance, coordinate, evaluation_time=evaluation_time)
        return lines, [row.line for row in lines], lambda row: row.line
    if section == "capture_contracts":
        contracts = capture_contract_rows(instance, coordinate)
        return (
            contracts,
            [row.contract for row in contracts],
            lambda row: public_name(row.contract),
        )
    if section == "predictions":
        predictions = prediction_rows(instance, coordinate, evaluation_time=evaluation_time)
        return predictions, [row.contract for row in predictions], lambda row: row.contract
    mandates = mandate_rows(instance, coordinate, evaluation_time=evaluation_time)
    return (
        mandates,
        [row.mandate for row in mandates],
        lambda row: "Mandate:" + row.mandate.removeprefix("ProcedureMandate:"),
    )


def _captures_section(
    instance: PlaybillInstance,
    base: dict[str, Any],
    *,
    coordinate: AcceptedProjectionCoordinate,
    served: AcceptedCoordinate,
    continuation: ListContinuation | None,
    limit: int,
    surface: OrientSurface,
) -> OrientResult:
    after = _keyset_after(continuation)
    if after is not None and (len(after) != 2 or not after[0].isdigit()):
        raise ListCursorMismatch(
            f"{ListCursorMismatch.error_code}: the cursor is malformed; "
            "orient again without a cursor"
        )
    rows, stop = capture_rows(
        instance,
        coordinate,
        limit=limit,
        after=None if after is None else (after[0], after[1]),
    )
    next_cursor = (
        None
        if stop is None
        else _keyset_cursor(view="captures", served=served, last_key=[stop[0], stop[1]])
    )
    calls = [_Call("get", (("ref", rows[0].capture),))] if rows else []
    if next_cursor is not None:
        calls.append(_Call("orient", (("section", "captures"), ("cursor", next_cursor))))
    return OrientResult(
        **base,
        section="captures",
        captures=rows,
        truncated=next_cursor is not None,
        next_cursor=next_cursor,
        next=tuple(render_orient_call(call, surface) for call in calls),
    )


def _runbooks_section(
    instance: PlaybillInstance,
    base: dict[str, Any],
    *,
    coordinate: AcceptedProjectionCoordinate,
    served: AcceptedCoordinate,
    continuation: ListContinuation | None,
    limit: int,
    surface: OrientSurface,
) -> OrientResult:
    """One keyset page of accepted Runbooks by name; each row's latest run is read live."""

    from cruxible_core.service.discovery.runbook_reads import runbook_rows

    after = _keyset_after(continuation)
    if after is not None and len(after) != 1:
        raise ListCursorMismatch(
            f"{ListCursorMismatch.error_code}: the cursor is malformed; "
            "orient again without a cursor"
        )
    rows, stop = runbook_rows(
        instance, coordinate, limit=limit, after=None if after is None else after[0]
    )
    next_cursor = (
        None if stop is None else _keyset_cursor(view="runbooks", served=served, last_key=[stop])
    )
    calls = [_Call("get", (("ref", rows[0].runbook),))] if rows else []
    if next_cursor is not None:
        calls.append(_Call("orient", (("section", "runbooks"), ("cursor", next_cursor))))
    return OrientResult(
        **base,
        section="runbooks",
        live=live_view(instance, ("runbooks.last_run", "runbooks.last_run_at")),
        runbooks=rows,
        truncated=next_cursor is not None,
        next_cursor=next_cursor,
        next=tuple(render_orient_call(call, surface) for call in calls),
    )


def _sources_section(
    instance: PlaybillInstance,
    base: dict[str, Any],
    *,
    served: AcceptedCoordinate,
    continuation: ListContinuation | None,
    limit: int,
    surface: OrientSurface,
    access: BodyAccessContext | None = None,
) -> OrientResult:
    """One keyset page of logical sources by name, from the landing records, read live.

    Landings are operational state: like the activity feed, the section reads
    them at the current head whatever coordinate the read names, and ``live``
    says so (``service.discovery.sources``).
    """

    after = _keyset_after(continuation)
    if after is not None and len(after) != 1:
        raise ListCursorMismatch(
            f"{ListCursorMismatch.error_code}: the cursor is malformed; "
            "orient again without a cursor"
        )
    rows, stop, unattributed = source_page(
        instance, limit=limit, after=None if after is None else after[0], access=access
    )
    next_cursor = (
        None if stop is None else _keyset_cursor(view="sources", served=served, last_key=[stop])
    )
    # The full ref opens a Capture nobody cites; a CAP- handle resolves only verified ones.
    first = next((row.latest.ref for row in rows if row.latest.ref is not None), None)
    calls = [] if first is None else [_Call("get", (("ref", first),))]
    if next_cursor is not None:
        calls.append(_Call("orient", (("section", "sources"), ("cursor", next_cursor))))
    return OrientResult(
        **base,
        section="sources",
        live=live_view(instance, ("sources",)),
        sources=rows,
        sources_unattributed=unattributed,
        truncated=next_cursor is not None,
        next_cursor=next_cursor,
        next=tuple(render_orient_call(call, surface) for call in calls),
    )


def _graph_section(
    instance: PlaybillInstance,
    base: dict[str, Any],
    *,
    coordinate: AcceptedProjectionCoordinate,
    served: AcceptedCoordinate,
    continuation: ListContinuation | None,
    limit: int,
    surface: OrientSurface,
) -> OrientResult:
    """One keyset page of live Subjects, then the live Claims between them."""

    after = _keyset_after(continuation)
    key = None if after is None else GraphKey.decode(after)
    if after is not None and key is None:
        raise ListCursorMismatch(
            f"{ListCursorMismatch.error_code}: the cursor is malformed; "
            "orient again without a cursor"
        )
    with instance.bind_accepted_projection(coordinate) as projection:
        graph, stop = graph_page(projection.typed.connection, limit=limit, after=key)
    next_cursor = (
        None
        if stop is None
        else _keyset_cursor(view="graph", served=served, last_key=stop.encode())
    )
    calls: list[_Call] = []
    if graph.nodes:
        calls.append(_Call("get", (("ref", graph.nodes[0].subject),)))
    elif graph.edges:
        calls.append(_Call("get", (("ref", graph.edges[0].claim),)))
    if next_cursor is not None:
        calls.append(_Call("orient", (("section", "graph"), ("cursor", next_cursor))))
    return OrientResult(
        **base,
        section="graph",
        graph=graph,
        truncated=next_cursor is not None,
        next_cursor=next_cursor,
        next=tuple(render_orient_call(call, surface) for call in calls),
    )


def _pins_section(
    instance: PlaybillInstance,
    base: dict[str, Any],
    *,
    coordinate: AcceptedProjectionCoordinate,
    served: AcceptedCoordinate,
    continuation: ListContinuation | None,
    limit: int,
    surface: OrientSurface,
) -> OrientResult:
    """One keyset page of the required pins of live definitions."""

    after = _keyset_after(continuation)
    key = None if after is None else PinKey.decode(after)
    if after is not None and key is None:
        raise ListCursorMismatch(
            f"{ListCursorMismatch.error_code}: the cursor is malformed; "
            "orient again without a cursor"
        )
    with instance.bind_accepted_projection(coordinate) as projection:
        pins, stop = pins_page(projection.typed.connection, limit=limit, after=key)
    next_cursor = (
        None if stop is None else _keyset_cursor(view="pins", served=served, last_key=stop.encode())
    )
    calls: list[_Call] = []
    if pins:
        calls.append(_Call("get", (("ref", pins[0].source),)))
    if next_cursor is not None:
        calls.append(_Call("orient", (("section", "pins"), ("cursor", next_cursor))))
    return OrientResult(
        **base,
        section="pins",
        pins=pins,
        truncated=next_cursor is not None,
        next_cursor=next_cursor,
        next=tuple(render_orient_call(call, surface) for call in calls),
    )


def _keyset_cursor(*, view: str, served: AcceptedCoordinate, last_key: Sequence[str]) -> str:
    """A cursor that continues a keyset listing after its last row.

    An operational listing (runs land continuously) is paged by key rather
    than by snapshot, so a run admitted after the first page never makes a
    later page stale or shifts it.
    """

    return encode_list_cursor(
        list_name=_LIST,
        coordinate=served.model_dump(mode="json"),
        selection={"view": view},
        snapshot=_KEYSET,
        last_key=last_key,
    )


def _keyset_after(continuation: ListContinuation | None) -> tuple[str, ...] | None:
    if continuation is None:
        return None
    if continuation.snapshot != _KEYSET:
        raise ListCursorMismatch(
            f"{ListCursorMismatch.error_code}: the cursor does not continue this "
            "listing; orient again without a cursor"
        )
    return continuation.last_key


def _runs_section(
    instance: PlaybillInstance,
    base: dict[str, Any],
    *,
    section: Literal["runs", "running"],
    served: AcceptedCoordinate,
    continuation: ListContinuation | None,
    limit: int,
    surface: OrientSurface,
) -> OrientResult:
    """Procedure runs newest admission first; ``running`` keeps only runs still running.

    The order never depends on a run's status, which changes as runs finish,
    so a page continues by an immutable key: no run is repeated or skipped.
    """

    after = _keyset_after(continuation)
    if after is not None and (len(after) != 2 or not after[1].isdigit()):
        raise ListCursorMismatch(
            f"{ListCursorMismatch.error_code}: the cursor is malformed; "
            "orient again without a cursor"
        )
    try:
        rows, stop = run_rows(
            instance,
            limit=limit,
            running_only=section == "running",
            after=None if after is None else (after[0], int(after[1])),
        )
    except RunPageInvalidated as exc:
        raise ListCursorStale(
            f"{ListCursorStale.error_code}: {exc}; orient again without a cursor"
        ) from exc
    next_cursor = (
        None
        if stop is None
        else _keyset_cursor(view=section, served=served, last_key=[stop[0], str(stop[1])])
    )
    calls = [_Call("get", (("ref", f"ProcedureRun:{rows[0].run}"),))] if rows else []
    if next_cursor is not None:
        calls.append(_Call("orient", (("section", section), ("cursor", next_cursor))))
    return OrientResult(
        **base,
        section=section,
        live=live_view(instance, ("runs",)),
        runs=rows,
        truncated=next_cursor is not None,
        next_cursor=next_cursor,
        next=tuple(render_orient_call(call, surface) for call in calls),
    )


def _generations_section(
    instance: PlaybillInstance,
    base: dict[str, Any],
    *,
    served: AcceptedCoordinate,
    continuation: ListContinuation | None,
    limit: int,
    surface: OrientSurface,
) -> OrientResult:
    """Accepted generations newest first from the served one, paged by sequence.

    Each row is one history-index locator, the generation record's small facts
    (parsed once per process per generation) and its accepting admission (read
    once per process by digest): a page costs its own generations, never the
    accepted history before or after it.
    """

    after = _keyset_after(continuation)
    if after is not None and (len(after) != 1 or not after[0].isdigit()):
        raise ListCursorMismatch(
            f"{ListCursorMismatch.error_code}: the cursor is malformed; "
            "orient again without a cursor"
        )
    reasons = ChangeReasons(instance)
    records = instance.retained_record_reader()
    with instance.accepted_history_reader(at=served) as history:
        top = history.sequence if after is None else int(after[0]) - 1
        locations = [
            history.generation(sequence) for sequence in range(top, max(top - limit, -1), -1)
        ]
        reasons.prefetch(item for item in locations if item.sequence > 0)
        rows = [
            generation_row(instance, history, records, reasons, location) for location in locations
        ]
    last = rows[-1].sequence if rows else 0
    next_cursor = (
        _keyset_cursor(view="generations", served=served, last_key=[str(last)])
        if last > 0
        else None
    )
    calls: list[_Call] = []
    if rows and rows[0].proposal is not None:
        calls.append(_Call("get", (("ref", rows[0].proposal),)))
    if next_cursor is not None:
        calls.append(_Call("orient", (("section", "generations"), ("cursor", next_cursor))))
    return OrientResult(
        **base,
        section="generations",
        generations=tuple(rows),
        truncated=next_cursor is not None,
        next_cursor=next_cursor,
        next=tuple(render_orient_call(call, surface) for call in calls),
    )


def _activity_section(
    instance: PlaybillInstance,
    base: dict[str, Any],
    *,
    served: AcceptedCoordinate,
    continuation: ListContinuation | None,
    limit: int,
    surface: OrientSurface,
) -> OrientResult:
    """What just happened, newest first: operational state read live, like the runs.

    Each source reads at most ``limit + 1`` index rows through its own index
    and only the page's rows read payloads (``service.discovery.activity``), so
    a page costs its rows; it continues by key, so a record landing between
    pages is never repeated or skipped.
    """

    after = _keyset_after(continuation)
    position = None if after is None else ActivityPosition.decode(after)
    if after is not None and position is None:
        raise ListCursorMismatch(
            f"{ListCursorMismatch.error_code}: the cursor is malformed; "
            "orient again without a cursor"
        )
    rows, stop = activity_page(instance, limit=limit, after=position)
    next_cursor = (
        None
        if stop is None
        else _keyset_cursor(view="activity", served=served, last_key=stop.encode())
    )
    calls: list[_Call] = []
    first = next(
        (
            ref
            for row in rows
            if (ref := getattr(row, "ref", None)) is not None and not ref.startswith("INB-")
        ),
        None,
    )
    if first is not None:
        calls.append(_Call("get", (("ref", first),)))
    if next_cursor is not None:
        calls.append(_Call("orient", (("section", "activity"), ("cursor", next_cursor))))
    return OrientResult(
        **base,
        section="activity",
        live=live_view(instance, ("activity",)),
        activity=rows,
        truncated=next_cursor is not None,
        next_cursor=next_cursor,
        next=tuple(render_orient_call(call, surface) for call in calls),
    )


def _kind_detail(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    state: _State,
    kind: str,
) -> OrientKindDetail:
    known = _kind_names(state)
    if kind not in known:
        raise _kind_not_found(kind, known)
    of_kind = [item for item in state.claim_types if kind in item.allowed_subject_kinds]
    names = _short_names((item.predicate for item in of_kind), kind, state)
    with instance.bind_accepted_projection(coordinate) as projection:
        connection = projection.typed.connection
        # The kind's per-predicate counters Claim writes maintain: one prefix seek.
        counts = {
            str(predicate): (int(claims), int(subjects))
            for predicate, claims, subjects in connection.execute(
                KIND_PREDICATE_COUNTS_SQL, (kind,)
            )
        }
        samples = tuple(
            str(subject_id)
            for (subject_id,) in connection.execute(
                "SELECT subject_id FROM subjects WHERE subject_kind=? AND lifecycle='live' "
                "ORDER BY subject_id LIMIT ?",
                (kind, ORIENT_SAMPLE_SUBJECTS),
            )
        )
        predicates = sorted(
            _with_evidence_counts(
                connection,
                tuple(
                    _descriptor(
                        item,
                        name=names[item.predicate],
                        evidence=state.evidence.get(item.predicate, ()),
                        full=True,
                        live_claims=counts.get(item.predicate, (0, 0))[0],
                        subjects_with_value=counts.get(item.predicate, (0, 0))[1],
                        placement=state.placements.get(item.predicate),
                    )
                    for item in of_kind
                ),
            ),
            key=lambda item: item.name,
        )
    evidence, hoisted = _hoist_evidence(predicates)
    return OrientKindDetail(
        kind=kind,
        subjects=state.subjects_by_kind.get(kind, 0),
        identity=state.identities.get(kind, UNDECLARED_KIND_IDENTITY),
        evidence=evidence,
        predicates=hoisted,
        incoming=tuple(item.predicate for item in _incoming(state, kind)),
        sample_subject_ids=samples,
    )


def _incoming(state: _State, kind: str) -> tuple[ClaimType, ...]:
    """The live Subject-valued ClaimTypes whose values may name ``kind`` Subjects.

    The same set ``query`` resolves a reverse follow against: a predicate points
    at a kind only when it admits that kind as its object.
    """

    return tuple(
        sorted(
            (
                item
                for item in state.claim_types
                if claim_value_kind(item.value) == "subject"
                and kind in subject_value_kinds(item.value)
            ),
            key=lambda item: item.predicate.encode("utf-8"),
        )
    )


def _reverse_follow(state: _State, kind: str) -> dict[str, str] | None:
    """One runnable reverse follow into ``kind``, aliased by its source kind."""

    incoming = _incoming(state, kind)
    if not incoming:
        return None
    first = incoming[0]
    reserved = {"subject", "subject_id", "value"}
    reserved.update(item.predicate.split(".", 1)[0] for item in state.claim_types)
    reserved.update(name.split(".", 1)[0] for name in _kind_names(state))
    source = sorted(first.allowed_subject_kinds)[0] if first.allowed_subject_kinds else ""
    for alias in (source.rsplit(".", 1)[-1], "source"):
        if re.fullmatch(r"[a-z][a-z0-9_]{0,63}", alias) and alias not in reserved:
            return {"field": first.predicate, "as": alias, "direction": "reverse"}
    return None


def _section_rows(state: _State, section: OrientSection) -> tuple[tuple[Any, ...], list[str], Any]:
    if section == "documents":
        return (
            state.documents,
            [item.name for item in state.documents],
            lambda row: f"Document:{row.name}",
        )
    if section == "procedures":
        return (
            state.procedures,
            [item.name for item in state.procedures],
            lambda row: f"Procedure:{row.name}",
        )
    if section == "queries":
        return (
            state.queries,
            [item.name for item in state.queries],
            lambda row: f"query:{row.name}",
        )
    if section == "operations":
        return (
            state.operations,
            [f"{item.build}#{item.operation}" for item in state.operations],
            lambda row: row.build,
        )
    accepted = {item.predicate for item in state.claim_types}
    rows = tuple(
        _descriptor(
            item,
            # One subject kind: its advertised field name; otherwise the predicate.
            name=(
                short_field_name(item.predicate, item.allowed_subject_kinds[0], accepted)
                if len(item.allowed_subject_kinds) == 1
                else item.predicate
            ),
            evidence=state.evidence.get(item.predicate, ()),
            full=True,
            placement=state.placements.get(item.predicate),
        )
        for item in sorted(state.claim_types, key=lambda item: item.predicate)
    )
    return rows, [row.predicate for row in rows], lambda row: f"ClaimType:{row.predicate}"


__all__ = [
    "OrientCaller",
    "accepted_subject_kinds",
    "kind_identity",
    "render_orient_call",
    "service_playbill_head",
    "service_playbill_orient",
]
