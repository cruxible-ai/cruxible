"""Bounded Claim selection over a single verified accepted coordinate."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime
from typing import Any

from pydantic import TypeAdapter

from cruxible_client.contracts import AcceptedCoordinate as ClientAcceptedCoordinate
from cruxible_client.contracts import (
    CaptureAdmissionAccount,
    CaptureEvidenceAdmission,
    ClaimViewRecord,
)
from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.capture_reads import BodyRestricted
from cruxible_client.contracts.captures import (
    AcceptedCaptureContract,
    CaptureEnvelopeAny,
)
from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.claim_reads import (
    ClaimBackingsRequest,
    ClaimBackingsResult,
    ClaimReadBatchRequest,
    ClaimReadBatchResult,
    ClaimValueRecord,
    ClaimValuesRequest,
    ClaimValuesResult,
)
from cruxible_client.contracts.claim_types import ClaimType, claim_type_path, parse_claim_type
from cruxible_client.contracts.claims import (
    ClaimArtifact,
    ClaimFormatError,
    claim_path,
    claim_statement_digest,
    parse_claim,
)
from cruxible_client.contracts.content_memo import artifact_request, is_sealed, seal
from cruxible_client.contracts.declared_blocks import ProjectionClaimBacking
from cruxible_client.contracts.errors import (
    ClaimNotFoundError,
    FormatError,
)
from cruxible_core.authoring.id_prefixes import resolve_id_prefix
from cruxible_core.evidence.attestation_verification import _capture_contracts
from cruxible_core.indexes.projection import AcceptedCoordinate, AcceptedProjectionCoordinate
from cruxible_core.indexes.sql_batch import select_in
from cruxible_core.runtime.instance import PlaybillInstance, accepted_coordinate_at
from cruxible_core.runtime.request_scope import projection_request
from cruxible_core.service.claims.claims import (
    ClaimViewRecord as CoreClaimViewRecord,
)
from cruxible_core.service.claims.claims import (
    _accepted_generation_time,
    _public_claim,
    materialize_playbill_claim_view,
)
from cruxible_core.service.evidence.attachments import (
    batch_active_claim_evidence_attachments,
    merge_claim_with_attachments,
)
from cruxible_core.service.evidence.body_access import (
    NO_RESTRICTED_ACCESS,
    capture_access_resolver,
    named_captures,
    withhold_evidence_payload,
)
from cruxible_core.service.evidence.evidence import (
    _claim_read_history_index,
    _IndexedClaimLawEvidence,
)
from cruxible_core.storage.read_positions import positioned_read

_NON_CAPTURE_FACT_SCHEMAS = frozenset(
    {
        "cruxible.claim.identity",
        "cruxible.claim.backing",
        "cruxible.claim.lifecycle",
        "cruxible.claim.history",
        "cruxible.claim.governance",
        "cruxible.claim.source_mapping",
        "cruxible.claim.provenance",
    }
)


_EVALUATION_TIME_ADAPTER: TypeAdapter[datetime] = TypeAdapter(datetime)


def _to_client_claim_view(
    view: CoreClaimViewRecord,
    *,
    coordinate: ClientAcceptedCoordinate,
    evaluation_time_str: str,
) -> ClaimViewRecord:
    """Convert a core ClaimViewRecord directly to the wire contract without JSON round-trip."""

    return ClaimViewRecord.model_construct(
        tag=view.tag,
        coordinate_kind=view.coordinate_kind,
        coordinate=coordinate,
        envelope=view.envelope,
        facts=list(view.facts),
        admission_evaluation_time=evaluation_time_str,
        admission_accounts=[
            CaptureAdmissionAccount.model_construct(
                tag=account.tag,
                citation_id=account.citation_id,
                capture_digest=account.capture_digest,
                citation_role=account.citation_role,
                citation_origin=account.citation_origin,
                capture_contract_identity=account.capture_contract_identity,
                capture_contract_digest=account.capture_contract_digest,
                status=account.status,
                decision=(
                    CaptureEvidenceAdmission.model_construct(
                        tag=account.decision.tag,
                        status=account.decision.status,
                        rule_id=account.decision.rule_id,
                        admission=account.decision.admission,
                        refusal_code=account.decision.refusal_code,
                        closest_rule_id=account.decision.closest_rule_id,
                    )
                    if account.decision is not None
                    else None
                ),
            )
            for account in view.admission_accounts
        ],
        statement=view.statement,
    )


def _claim_view_capture_digests(claim: ClaimArtifact, view: CoreClaimViewRecord) -> tuple[str, ...]:
    """Every Capture digest named in ``view`` without dumping the view to JSON."""

    found: set[str] = set(claim.backing.capture_digests)
    for citation in claim.backing.citations:
        found.add(citation.capture_digest)
    procedure_evidence = claim.backing.procedure_evidence
    if procedure_evidence is not None:
        value = procedure_evidence.value
        capture = getattr(value, "capture_digest", None)
        if isinstance(capture, str):
            found.add(capture)
        for extraction in getattr(value, "extractions", ()):
            ext_digest = getattr(extraction, "capture_digest", None)
            if isinstance(ext_digest, str):
                found.add(ext_digest)
        absence = procedure_evidence.absence
        if absence is not None:
            found.add(absence.capture)
            found.update(absence.captures)
    for account in view.admission_accounts:
        found.add(account.capture_digest)
    for fact in view.facts:
        schema_id = fact.get("schema_id")
        if schema_id in _NON_CAPTURE_FACT_SCHEMAS:
            continue
        fact_value = fact.get("value")
        if schema_id == "cruxible.claim.statement":
            obj = fact_value.get("object") if isinstance(fact_value, dict) else None
            lit = obj.get("value") if isinstance(obj, dict) else None
            if isinstance(lit, (dict, list)):
                found.update(named_captures(lit))
            continue
        if schema_id == "cruxible.claim.attestation_coverage" and isinstance(fact_value, dict):
            atts = fact_value.get("attestations")
            if atts:
                found.update(named_captures(atts))
            claim_atts = fact_value.get("claim_attestations")
            if claim_atts:
                found.update(named_captures(claim_atts))
            continue
        if schema_id == "cruxible.claim.current_verdict" and isinstance(fact_value, dict):
            expirations = fact_value.get("freshness_expirations")
            if expirations:
                found.update(named_captures(expirations))
            continue
        if schema_id == "cruxible.claim.evidence_basis" and isinstance(fact_value, dict):
            atts = fact_value.get("attestations")
            if atts:
                found.update(named_captures(atts))
            continue
        found.update(named_captures(fact_value))
    return tuple(sorted(found))


def _cursor_selection(request: ClaimReadBatchRequest) -> str:
    body = request.model_dump(mode="json", exclude={"cursor", "limit"})
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


_OID_LENGTHS = {"sha1": 40, "sha256": 64}


def _exact_oid_coordinate(instance: PlaybillInstance, oid: str) -> AcceptedProjectionCoordinate:
    """The accepted generation whose git oid is exactly ``oid``, as a preview pins it.

    Never a prefix: the oid must have this instance's full object-format length
    and equal one accepted generation's oid, or the read is refused.
    """

    expected = _OID_LENGTHS[instance.descriptor.git_object_format]
    if len(oid) != expected:
        raise FormatError(
            f"at must be a whole {expected}-character git oid of this instance's "
            f"{instance.descriptor.git_object_format} history, not a prefix"
        )
    return instance.coordinate_for_oid(oid)


@projection_request
@positioned_read
def service_read_claim_batch(
    instance: PlaybillInstance,
    *,
    request: ClaimReadBatchRequest,
    access: BodyAccessContext | None = None,
) -> ClaimReadBatchResult:
    """Claim views at one coordinate; ``access`` decides restricted evidence (C14).

    Each view keeps its accepted value; spans, evidence locators and absence
    witnesses of Captures withheld from ``access`` go from every copy, and the
    result names them in ``withheld``. ``None`` reads without the restricted key.
    """
    if request.cursor is not None and request.at is None:
        raise FormatError("Claim batch cursor requires an explicit accepted coordinate")
    coordinate = (
        _exact_oid_coordinate(instance, request.at)
        if isinstance(request.at, str)
        else accepted_coordinate_at(
            instance,
            AcceptedCoordinate.model_validate(request.at.model_dump())
            if request.at is not None
            else None,
        )
    )
    resolved_at = ClientAcceptedCoordinate.model_validate(
        AcceptedCoordinate.from_internal(coordinate).model_dump()
    )
    # A latest-head request becomes one immutable selection before any reads or
    # cursor binding. Subsequent pages must supply this returned coordinate.
    request = request.model_copy(update={"at": resolved_at})
    with instance.accepted_history_reader(
        at=AcceptedCoordinate.from_internal(coordinate)
    ) as history:
        generation_sequence = history.sequence
    after = ""
    if request.cursor:
        try:
            binding, after = json.loads(base64.urlsafe_b64decode(request.cursor))
            if binding != _cursor_selection(request) or not isinstance(after, str):
                raise ValueError("cursor selection differs")
        except (ValueError, TypeError, UnicodeError) as exc:
            raise FormatError("Claim batch cursor does not match this selection") from exc
    if generation_sequence == 0:
        if request.claim_ids:
            raise ClaimNotFoundError("the accepted generation contains no Claims")
        return ClaimReadBatchResult(coordinate=resolved_at, claims=())
    from cruxible_core.runtime.direct_ledger import (
        run_with_direct_ledger_fallback,
        scope_for_claim_reads,
    )

    result, _notices = run_with_direct_ledger_fallback(
        instance,
        coordinate,
        scope_factory=lambda: scope_for_claim_reads(
            subject_paths=request.subject_paths,
            claim_ids=request.claim_ids,
        ),
        operation=lambda: _execute_read_claim_batch(
            instance,
            coordinate=coordinate,
            resolved_at=resolved_at,
            request=request,
            after=after,
            access=access,
        ),
        access=access,
    )
    return result


def _execute_read_claim_batch(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    resolved_at: ClientAcceptedCoordinate,
    request: ClaimReadBatchRequest,
    after: str,
    access: BodyAccessContext | None,
) -> ClaimReadBatchResult:
    truncated = False
    with instance.bind_accepted_projection(coordinate) as projection:
        if request.claim_ids:

            def resolve(identity: str) -> str:
                bare = identity.removeprefix("Claim:")
                try:
                    claim_path(bare)
                except ClaimFormatError:
                    lower = f"Claim:{bare}"
                    rows = projection.typed.connection.execute(
                        "SELECT identity FROM claims WHERE identity >= ? AND identity < ? "
                        "ORDER BY identity LIMIT 16",
                        (lower, lower + "\ufffd"),
                    ).fetchall()
                    candidates = tuple(str(row[0]).removeprefix("Claim:") for row in rows)
                    bare = resolve_id_prefix(bare, candidates, marker="CLM-", label="Claim")
                return "Claim:" + bare

            identities = tuple(resolve(identity) for identity in request.claim_ids)
        else:
            identities = projection.select_claim_identities(
                subject_paths=request.subject_paths,
                predicates=request.predicates,
                include_retired=request.include_retired,
                after=after,
                limit=request.limit + 1,
            )
            truncated = len(identities) > request.limit
            identities = identities[: request.limit]
        views: list[ClaimViewRecord] = []
        withheld_digests: set[str] = set()
        withheld_kinds: set[str] = set()
        public_views = []
        projected_views = {view.envelope.identity: view for view in projection.claims(identities)}
        for identity in identities:
            projected = projected_views.get(identity)
            if projected is None:
                raise ClaimNotFoundError(f"Claim not found: {identity}")
            public_views.append(_public_claim(projected))
        # One shared exact accepted blob selection; single-view admission logic
        # still evaluates each Claim independently against this same material.
        wanted: set[str] = set()
        if identities:
            wanted.update(
                str(row[0])
                for row in select_in(
                    projection.typed.connection,
                    "SELECT DISTINCT t.path FROM citation_uses u "
                    "JOIN captures c ON c.capture_digest=u.capture_digest "
                    "JOIN capture_contracts t ON t.artifact_digest=c.contract_digest "
                    "WHERE u.owner_kind='Claim' AND u.owner_key IN ({})",
                    identities,
                )
            )
        for public in public_views:
            statement = next(
                fact["value"]
                for fact in public.facts
                if fact["schema_id"] == "cruxible.claim.statement"
            )
            if isinstance(statement, dict):
                wanted.add(claim_type_path(str(statement["predicate"])))
        # Resolve needed ClaimTypes and CaptureContracts from the instance's
        # content-keyed admission memo first, fetching only cache misses from Git.
        parsed_claim_types: dict[str, ClaimType] = {}
        parsed_contracts: dict[str, AcceptedCaptureContract] = {}
        admission_tree: dict[str, bytes] = {}
        if public_views and wanted:
            sorted_wanted = tuple(sorted(wanted))
            member_digests = {
                str(row[0]): str(row[1])
                for row in select_in(
                    projection.typed.connection,
                    "SELECT path, file_digest FROM main.members WHERE path IN ({})",
                    sorted_wanted,
                )
            }
            missing_wanted: list[str] = []
            for path in sorted_wanted:
                file_digest = member_digests.get(path)
                cached = (
                    instance.admission_artifact_memo.get((path, file_digest))
                    if file_digest is not None
                    else None
                )
                if isinstance(cached, ClaimType):
                    parsed_claim_types[path] = cached
                elif isinstance(cached, AcceptedCaptureContract):
                    parsed_contracts[cached.artifact_digest] = cached
                else:
                    missing_wanted.append(path)
            if missing_wanted:
                fetched = instance.blobs_at(coordinate.git_oid, tuple(missing_wanted))
                admission_tree.update(fetched)
                for path, raw in fetched.items():
                    file_digest = member_digests.get(path)
                    if path.startswith("claim-types/"):
                        ct = parse_claim_type(raw, path=path)
                        parsed_claim_types[path] = ct
                        if file_digest is not None and (is_sealed(ct) or seal(ct)):
                            instance.admission_artifact_memo.put(
                                (path, file_digest), ct, weight=len(raw) * 5 + len(path)
                            )
                fetched_contracts = _capture_contracts(fetched)
                for contract_digest, contract in fetched_contracts.items():
                    parsed_contracts[contract_digest] = contract
                    cpath = contract.path
                    contract_raw = fetched.get(cpath)
                    file_digest = member_digests.get(cpath)
                    if (
                        contract_raw is not None
                        and file_digest is not None
                        and (is_sealed(contract) or seal(contract))
                    ):
                        instance.admission_artifact_memo.put(
                            (cpath, file_digest),
                            contract,
                            weight=len(contract_raw) * 5 + len(cpath),
                        )
        claim_history = _claim_read_history_index(
            instance, coordinate=coordinate, records=projection.typed.records
        )
        if isinstance(claim_history.law_evidence, _IndexedClaimLawEvidence):
            # Every selected view's law evidence under one history snapshot.
            claim_history.law_evidence.prefetch(
                tuple(str(public.envelope["path"]) for public in public_views)
            )
        evaluation_time = request.evaluation_time or (
            _accepted_generation_time(instance, coordinate) if public_views else None
        )
        bodies = instance.body_store() if public_views else None
        parsed_envelopes: dict[str, CaptureEnvelopeAny | None] = {}
        superseded_contracts: dict[str, AcceptedCaptureContract | None] = {}
        # Reuse sealed Claim parses keyed by immutable (path, artifact_digest),
        # reading Git blobs only for Claims not yet in the instance memo.
        claim_keys = tuple(
            (str(public.envelope["path"]), str(public.envelope["artifact_digest"]))
            for public in public_views
        )
        parsed_claims: list[ClaimArtifact | None] = []
        missing_claim_paths: list[str] = []
        for path, artifact_digest in claim_keys:
            cached_claim = instance.parsed_claim_memo.get((path, artifact_digest))
            if isinstance(cached_claim, ClaimArtifact):
                parsed_claims.append(cached_claim)
            else:
                parsed_claims.append(None)
                missing_claim_paths.append(path)
        if missing_claim_paths:
            projection.typed.prefetch_members(tuple(missing_claim_paths))
        attached_by_claim = (
            batch_active_claim_evidence_attachments(
                instance,
                coordinate,
                identities,
                connection=projection.typed.connection,
            )
            if public_views
            else {}
        )
        effective_access = access or NO_RESTRICTED_ACCESS
        access_resolver = (
            None
            if effective_access.can_read_restricted or not public_views
            else capture_access_resolver(instance, coordinate, projection=projection)
        )
        materialized: list[tuple[ClaimArtifact, CoreClaimViewRecord]] = []
        with artifact_request():
            for public, (path, artifact_digest), cached_claim in zip(
                public_views, claim_keys, parsed_claims, strict=True
            ):
                assert evaluation_time is not None
                if cached_claim is None:
                    raw = projection.typed.member_bytes(path)
                    parsed_claim = parse_claim(raw, path=path)
                    if is_sealed(parsed_claim) or seal(parsed_claim):
                        instance.parsed_claim_memo.put(
                            (path, artifact_digest),
                            parsed_claim,
                            weight=len(raw) * 5 + len(path),
                        )
                else:
                    parsed_claim = cached_claim
                attached = attached_by_claim.get(parsed_claim.identity.qualified, ())
                effective_claim = (
                    merge_claim_with_attachments(
                        parsed_claim, tuple(att for _att_path, att in attached)
                    )
                    if attached
                    else parsed_claim
                )
                view = materialize_playbill_claim_view(
                    instance,
                    public=public,
                    coordinate=coordinate,
                    evaluation_time=evaluation_time,
                    admission_tree=admission_tree,
                    law=claim_history.law_evidence.get(path),
                    bodies=bodies,
                    claim=parsed_claim,
                    effective_claim=effective_claim,
                    connection=projection.typed.connection,
                    claim_types=parsed_claim_types,
                    contracts=parsed_contracts,
                    envelopes=parsed_envelopes,
                    superseded_contracts=superseded_contracts,
                    projection=projection,
                    access_resolver=access_resolver,
                )
                materialized.append((effective_claim, view))
        evaluation_time_str = (
            str(_EVALUATION_TIME_ADAPTER.dump_python(evaluation_time, mode="json"))
            if evaluation_time is not None
            else ""
        )
        if effective_access.can_read_restricted or not materialized:
            views.extend(
                _to_client_claim_view(
                    view, coordinate=resolved_at, evaluation_time_str=evaluation_time_str
                )
                for _claim, view in materialized
            )
        else:
            # One access memo for every view, checked in a single batched pass so
            # clean/unwithheld Claims skip model_dump + model_validate completely.
            resolver = access_resolver or capture_access_resolver(
                instance, coordinate, projection=projection
            )
            view_captures = [
                _claim_view_capture_digests(parsed_claim, view)
                for parsed_claim, view in materialized
            ]
            all_captures: set[str] = set()
            for digests in view_captures:
                all_captures.update(digests)
            batch_withheld, batch_notice = resolver.withheld(all_captures, effective_access)
            if batch_notice is None:
                views.extend(
                    _to_client_claim_view(
                        view, coordinate=resolved_at, evaluation_time_str=evaluation_time_str
                    )
                    for _claim, view in materialized
                )
            else:
                withheld_set = set(batch_withheld)
                for (_parsed_claim, view), digests in zip(materialized, view_captures, strict=True):
                    if any(digest in withheld_set for digest in digests):
                        payload, notice = withhold_evidence_payload(
                            instance,
                            coordinate,
                            view.model_dump(mode="json"),
                            access,
                            resolver=resolver,
                        )
                        if notice is not None:
                            withheld_digests.update(notice.capture_digests)
                            withheld_kinds.update(notice.capture_kinds)
                        views.append(ClaimViewRecord.model_validate(payload))
                    else:
                        views.append(
                            _to_client_claim_view(
                                view,
                                coordinate=resolved_at,
                                evaluation_time_str=evaluation_time_str,
                            )
                        )
    cursor = None
    if truncated:
        cursor = base64.urlsafe_b64encode(
            json.dumps([_cursor_selection(request), identities[-1]]).encode()
        ).decode()
    return ClaimReadBatchResult(
        coordinate=resolved_at,
        claims=tuple(views),
        truncated=truncated,
        cursor=cursor,
        withheld=BodyRestricted(
            capture_digests=tuple(sorted(withheld_digests)),
            capture_kinds=tuple(sorted(withheld_kinds)),
        )
        if withheld_digests
        else None,
    )


@projection_request
def service_read_claim_backings(
    instance: PlaybillInstance,
    *,
    request: ClaimBackingsRequest,
) -> ClaimBackingsResult:
    coordinate = accepted_coordinate_at(
        instance, AcceptedCoordinate.model_validate(request.at.model_dump())
    )
    from cruxible_client.contracts.claim_handles import CLAIM_FULL_RE
    from cruxible_core.service.claims.claim_refs import resolve_claim_ref

    resolved_names: list[str] = []
    for raw in request.claim_ids:
        bare = raw.removeprefix("Claim:")
        if CLAIM_FULL_RE.fullmatch(bare):
            resolved_names.append(bare)
        else:
            resolved_names.append(
                resolve_claim_ref(instance, coordinate, raw, require_live=False).claim_id
            )
    names = tuple(resolved_names)
    try:
        paths = tuple(claim_path(name) for name in names)
    except ValueError as exc:
        raise FormatError("Claim backings require valid Claim references") from exc
    bodies = instance.blobs_at(coordinate.git_oid, paths)
    backings: list[ProjectionClaimBacking] = []
    for name, path in zip(names, paths, strict=True):
        if path not in bodies:
            raise ClaimNotFoundError(f"Claim backing not found: {name}")
        claim = parse_claim(bodies[path], path=path)
        if claim.identity != ArtifactIdentity(kind="Claim", name=name):
            raise FormatError("Claim backing identity differs from its accepted path")
        if claim.lifecycle.state != "live":
            raise FormatError(f"Claim backing must identify a live Claim: {name}")
        backings.append(
            ProjectionClaimBacking(
                identity=claim.identity,
                statement_digest=claim_statement_digest(claim.statement).tagged,
            )
        )
    return ClaimBackingsResult(coordinate=request.at, backings=tuple(backings))


@projection_request
def service_read_claim_values(
    instance: PlaybillInstance,
    *,
    request: ClaimValuesRequest,
) -> ClaimValuesResult:
    """Live Claim values and verdicts for selected Subjects, without full Claim views.

    Subjects are explicit paths or every Subject of one kind, read through the
    Subject index. Selecting by Subject (and predicate) returns every live contender of
    each slot it touches, so each verdict is the slot's full resolution. The
    verdicts come from the same per-slot derivation orient and block checks use,
    and are reused across coordinates wherever its reads still hold.
    """

    coordinate = accepted_coordinate_at(
        instance,
        AcceptedCoordinate.model_validate(request.at.model_dump())
        if request.at is not None
        else None,
    )
    from cruxible_core.runtime.direct_ledger import (
        _BASE_VOCABULARY_PREFIXES,
        DirectLedgerReadScope,
        run_with_direct_ledger_fallback,
        scope_for_claim_reads,
    )

    def _values_scope() -> DirectLedgerReadScope:
        if request.subject_kind is not None:
            return DirectLedgerReadScope(
                tree_prefixes=(
                    *_BASE_VOCABULARY_PREFIXES,
                    f"subjects/{request.subject_kind}",
                    "claims",
                    "attestations",
                ),
                target_subject_kinds=frozenset({request.subject_kind}),
                include_backlinks=False,
                label="claim_values_kind_direct_ledger",
            )
        return scope_for_claim_reads(subject_paths=request.subject_paths)

    from cruxible_core.service.evidence.body_access import active_body_access

    result, _notices = run_with_direct_ledger_fallback(
        instance,
        coordinate,
        scope_factory=_values_scope,
        operation=lambda: _execute_read_claim_values(
            instance, coordinate=coordinate, request=request
        ),
        access=active_body_access(),
    )
    return result


def _execute_read_claim_values(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    request: ClaimValuesRequest,
) -> ClaimValuesResult:
    from cruxible_client.contracts.claim_reads import MAX_CLAIM_VALUE_ROWS
    from cruxible_client.contracts.errors import FormatError as ValuesFormatError
    from cruxible_core.service.discovery.claim_status import claim_resolution_statuses
    from cruxible_core.service.evidence.evidence import ClaimVerdictReadContext

    at = AcceptedCoordinate.from_internal(coordinate)
    clauses = ["lifecycle='live'"]
    values: list[object]
    if request.subject_kind is not None:
        clauses.append("subject_path IN (SELECT path FROM subjects WHERE subject_kind=?)")
        values = [request.subject_kind]
    else:
        clauses.append("subject_path IN (" + ",".join("?" * len(request.subject_paths)) + ")")
        values = list(request.subject_paths)
    if request.predicates:
        clauses.append("predicate IN (" + ",".join("?" * len(request.predicates)) + ")")
        values.extend(request.predicates)
    with instance.bind_accepted_projection(coordinate) as projection:
        identities = tuple(
            str(row[0])
            for row in projection.typed.connection.execute(
                "SELECT identity FROM claims WHERE " + " AND ".join(clauses) + " ORDER BY identity",
                values,
            )
        )
    if len(identities) > MAX_CLAIM_VALUE_ROWS:
        raise ValuesFormatError("Claim value selection exceeds its row bound; narrow it")
    evaluation_time = request.evaluation_time or _accepted_generation_time(instance, coordinate)
    context = ClaimVerdictReadContext(instance, coordinate)
    context.prefetch(tuple(claim_path(identity.removeprefix("Claim:")) for identity in identities))
    claims = tuple(context.claim(identity) for identity in identities)
    verdicts: dict[str, object] = {}
    statuses = claim_resolution_statuses(
        instance,
        claims=claims,
        at=at,
        evaluation_time=evaluation_time,
        verdicts_by_identity=verdicts,  # type: ignore[arg-type]
        read_context=context,
    )
    rows = tuple(
        _claim_value_row(
            claim,
            verdict=verdicts.get(claim.identity.qualified),
            status=statuses[claim.identity.name],
        )
        for claim in claims
    )
    return ClaimValuesResult(
        coordinate=ClientAcceptedCoordinate.model_validate(at.model_dump()),
        evaluation_time=evaluation_time,
        values=rows,
    )


def _claim_value_row(claim: Any, *, verdict: object, status: str) -> ClaimValueRecord:
    """One Claim's value row, for every statement object variant."""

    from cruxible_client.contracts.claims import (
        NoneClaimObject,
        SubjectClaimObject,
    )

    statement = claim.statement
    claim_object = statement.object
    if isinstance(claim_object, SubjectClaimObject):
        value: object = claim_object.address.artifact_path
    elif isinstance(claim_object, NoneClaimObject):
        # A none states no value: ``object`` carries the unit it says is empty.
        value = None
    else:
        value = claim_object.value
    subject_path = statement.subject.artifact_path
    return ClaimValueRecord(
        claim_id=claim.identity.name,
        subject_path=subject_path,
        # Subject paths are `subjects/<kind>/<id>.json`; kinds hold no slash.
        subject_id=subject_path.split("/", 2)[2].removesuffix(".json"),
        predicate=statement.predicate,
        qualifier=statement.qualifier,
        role=statement.role,
        object_kind=claim_object.kind,
        object=claim_object,
        value=value,
        verdict=str(getattr(verdict, "verdict", "unevaluated")),
        status=status,
    )
