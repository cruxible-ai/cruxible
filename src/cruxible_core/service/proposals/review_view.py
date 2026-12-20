"""The reviewer's view of a proposal: value changes in the write outcome's form, definitions.

Built once per candidate with the summary projection, from the members the cold
build already reads (O(changed members)). A page reads only its own rows; the
text a shown change cites is read then, one bounded body read per cited Capture
body (``CitedText``), never at build time.
"""

from __future__ import annotations

import codecs
import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal, cast

from pydantic import BaseModel, TypeAdapter

from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.claim_types import ClaimType, claim_type_path
from cruxible_client.contracts.documents import DocumentShell
from cruxible_client.contracts.errors import FormatError
from cruxible_client.contracts.notes import Note
from cruxible_client.contracts.operational_reads import GetCaptureErasure, MandateScope
from cruxible_client.contracts.primitives import canonical_json
from cruxible_client.contracts.procedure_mandates import ProcedureMandate
from cruxible_client.contracts.procedures.line_specs import LineSpec
from cruxible_client.contracts.proposal_summary import (
    REVIEW_CITATIONS_MAX,
    REVIEW_CITED_TEXT_MAX_CHARS,
    ReviewBasedOn,
    ReviewChange,
    ReviewCitation,
    ReviewClaimTypeDefinition,
    ReviewDefinition,
    ReviewDefinitionDetail,
    ReviewDocumentDefinition,
    ReviewFieldChange,
    ReviewLineBinding,
    ReviewLineDefinition,
    ReviewLink,
    ReviewMandateDefinition,
    ReviewNoteDefinition,
    ReviewProcedureDefinition,
    ReviewProcedureEmission,
    ReviewProviderDefinition,
    ReviewProviderOperation,
    ReviewRunbookDefinition,
    ReviewSourceDefinition,
    ReviewSummaryValue,
    ReviewTriggerDefinition,
)
from cruxible_client.contracts.providers import (
    NamedProviderBuild,
    NamedProviderIdentity,
    ProviderAny,
    is_runtime_provider,
)
from cruxible_client.contracts.public_names import public_name
from cruxible_client.contracts.read_values import summary_value, whole_value_read
from cruxible_client.contracts.runbooks import Runbook
from cruxible_client.contracts.shapes import coerce_field_type, render_type
from cruxible_client.contracts.sources import (
    RemoteSourceSpec,
    SnapshotSourceSpec,
    SourceRegistration,
    WorkspaceSourceSpec,
)
from cruxible_client.contracts.text_display import short_provider_build
from cruxible_client.contracts.triggers import ActionTarget, LineTarget, RunbookTarget, Trigger
from cruxible_client.contracts.write import ChangeOutcome, capture_handle
from cruxible_core.indexes.subject_identity import subject_kind_of
from cruxible_core.service.discovery.field_names import is_reserved_field_name

_ACTION: dict[str, Literal["created", "revised", "retired"]] = {
    "create": "created",
    "replace": "revised",
    "retire": "retired",
    "delete": "retired",
}
#: Definitions with a text block come first, in this order; the rest by kind.
#: Providers come first so combined kit/provider proposals never hide added
#: provider operations or external egress behind paginated kit definitions.
_DETAIL_ORDER = {
    "provider": 0,
    "line": 1,
    "procedure": 2,
    "procedure-mandate": 3,
    "runbook": 4,
    "trigger": 5,
}
_SERVICE_ACCESS = BodyAccessContext(principal_id="playbill-review-view", can_read_body=True)
_PROVIDER: TypeAdapter[ProviderAny] = TypeAdapter(ProviderAny)


def _value(value: Any, limit: int = 1024) -> ReviewSummaryValue:
    text = canonical_json(value)
    if len(text.encode("utf-8")) <= limit:
        return ReviewSummaryValue(value=value)
    return ReviewSummaryValue(
        value=text.encode("utf-8")[: limit // 2].decode("utf-8", "ignore"), truncated=True
    )


# -- value changes -----------------------------------------------------------------


def _subject_ref(path: str) -> tuple[str, str]:
    """``(kind, kind/id)`` of a Claim's subject path; a non-Subject path stays a path."""

    if path.startswith("subjects/"):
        kind, subject_id = subject_kind_of(path)
        return kind, f"{kind}/{subject_id}"
    if path.startswith("claim-types/"):
        return "semantic.claim_type", path.removesuffix(".json")
    return path.split("/", 1)[0], path.removesuffix(".json")


def _field(predicate: str, kind: str) -> str:
    """The short field name ``get`` shows: the predicate without ``kind.``.

    Every predicate holds a dot, so a dot-free short name never names another
    predicate; anything else keeps the full predicate.
    """

    short = predicate.removeprefix(f"{kind}.")
    if short != predicate and "." not in short and not is_reserved_field_name(short):
        return short
    return predicate


def _object_value(statement: Mapping[str, Any]) -> object:
    item = statement.get("object")
    if isinstance(item, Mapping):
        if item.get("kind") == "literal":
            return item.get("value")
        address = item.get("address")
        if item.get("kind") == "subject" and isinstance(address, Mapping):
            return _subject_ref(str(address.get("artifact_path", "")))[1]
    return item


def _claim_id(path: str) -> str:
    return path.rsplit("/", 1)[-1].removesuffix(".json")


def based_on_claim_ids(artifact: Mapping[str, Any] | None) -> tuple[str, ...]:
    """The Claims a stored Claim artifact's ``based-on`` pins name, in pin order."""

    from cruxible_client.contracts.claims import BASED_ON_CLAIM_PIN_ROLE

    found: list[str] = []
    for pin in (artifact or {}).get("pins", ()):
        if not isinstance(pin, Mapping) or pin.get("role") != BASED_ON_CLAIM_PIN_ROLE:
            continue
        target = pin.get("target")
        name = target.get("name") if isinstance(target, Mapping) else None
        if isinstance(name, str) and name not in found:
            found.append(name)
    return tuple(found)


def based_on_rows(
    claim_ids: tuple[str, ...], read: Callable[[tuple[str, ...]], Mapping[str, bytes]]
) -> list[dict[str, str]]:
    """Each pinned Claim with the Subject and field it is about, where its artifact reads.

    ``read`` maps Claim paths to their stored bytes in the tree the pins resolve
    in (one batched read per call); an unreadable Claim keeps only its id.
    Cost: one read of the pinned Claims, bounded by the pins of one Claim.
    """

    from cruxible_client.contracts.claims import claim_path

    if not claim_ids:
        return []
    paths: dict[str, str] = {}
    for claim in claim_ids:
        try:
            paths[claim] = claim_path(claim)
        except ValueError:
            continue
    contents = read(tuple(paths.values())) if paths else {}
    rows: list[dict[str, str]] = []
    for claim in claim_ids:
        row = {"claim": claim}
        content = contents.get(paths.get(claim, ""))
        if content is not None:
            try:
                statement = json.loads(content)["statement"]
                kind, subject = _subject_ref(str(statement["subject"]["artifact_path"]))
                row["subject"] = subject
                row["field"] = _field(str(statement["predicate"]), kind)
            except (KeyError, TypeError, ValueError):
                pass
        rows.append(row)
    return rows


def _live(artifact: Mapping[str, Any] | None) -> bool:
    return artifact is not None and artifact.get("lifecycle", {}).get("state", "live") == "live"


def _citation_ids(artifact: Mapping[str, Any] | None) -> set[str]:
    backing = (artifact or {}).get("backing") or {}
    return {
        str(item["citation_id"])
        for item in backing.get("citations", ())
        if isinstance(item, Mapping) and isinstance(item.get("citation_id"), str)
    }


def drops_citation(old: Mapping[str, Any] | None, new: Mapping[str, Any] | None) -> bool:
    """Whether a same-value revision left out a citation its predecessor held (a re-bind).

    One that only adds evidence is a re-observation: a ``set`` of the same value,
    as the write outcome and history (``reobserved``) show it.
    """

    return not _citation_ids(old) <= _citation_ids(new)


def claim_change_row(
    *,
    path: str,
    disposition: str,
    old: Mapping[str, Any] | None,
    new: Mapping[str, Any] | None,
    verdict: str | None,
    cardinality: Callable[[str], str | None],
    base_oid: str,
    read_claims: Callable[[tuple[str, ...]], Mapping[str, bytes]] | None = None,
) -> tuple[tuple[str, ...], str, str | None, str, dict[str, Any]]:
    """One Claim member as a change row: (sort key, Subject kind, field, op, stored data).

    ``read_claims`` reads Claim paths in the candidate's tree, so each
    ``based_on`` pin is stored with the Subject and field it is about.
    """

    artifact = new if new is not None else old
    assert artifact is not None
    statement = artifact["statement"]
    kind, subject = _subject_ref(str(statement["subject"]["artifact_path"]))
    predicate = str(statement["predicate"])
    field = _field(predicate, kind)
    claim = _claim_id(path)
    after_value = None if new is None else _object_value(new["statement"])
    before_value = None if old is None else _object_value(old["statement"])
    if disposition in {"retire", "delete"} or (disposition == "replace" and not _live(new)):
        op, shown_after = "retire", None
        if old is None:
            shown_before = summary_value(after_value)
        else:
            shown_before = summary_value(before_value, read_whole=whole_value_read(claim, base_oid))
        verdict = None
    elif (
        disposition == "replace"
        and canonical_json(before_value) == canonical_json(after_value)
        and drops_citation(old, new)
    ):
        # A re-bind, as history reads one: the same value with a held citation left out.
        op, shown_after, shown_before = "rebind", summary_value(after_value), None
    elif disposition == "replace":
        op = "set"
        shown_after = summary_value(after_value)
        shown_before = summary_value(before_value, read_whole=whole_value_read(claim, base_oid))
    else:
        op = "add" if cardinality(predicate) == "many" else "set"
        shown_after, shown_before = summary_value(after_value), None
    change = ChangeOutcome(
        op=op,  # type: ignore[arg-type]
        subject=subject,
        field=field,
        predicate=predicate,
        before=shown_before,
        after=shown_after,
        claim=claim,
        verdict=verdict,
    )
    backing = (new or {}).get("backing", {}) if op != "retire" else {}
    citations = [
        {"capture": str(item["capture_digest"]), "origin": str(item.get("origin", "legacy"))}
        for item in backing.get("citations", ())
        if isinstance(item, Mapping) and isinstance(item.get("capture_digest"), str)
    ]
    if not citations:
        citations = [
            {"capture": str(digest), "origin": "legacy"}
            for digest in backing.get("capture_digests", ())
        ]
    if old is not None and op != "retire":
        # A revision keeps its earlier revisions' citations: show what it adds.
        kept = set((old.get("backing") or {}).get("capture_digests", ()))
        citations = [item for item in citations if item["capture"] not in kept] or citations
    spans = sorted(
        {
            (str(span["content_digest"]), int(span["start_byte"]), int(span["end_byte"]))
            for mapping in backing.get("source_mappings", ())
            for span in mapping.get("spans", ())
            if isinstance(span, Mapping) and isinstance(span.get("content_digest"), str)
        }
    )
    data = {
        "change": change.model_dump(mode="json"),
        "role": statement.get("role"),
        "path": path,
        "citations": citations,
        "spans": [list(span) for span in spans],
    }
    pinned = based_on_claim_ids(new) if op != "retire" else ()
    if pinned:
        data["based_on"] = based_on_rows(pinned, read_claims or (lambda paths: {}))
    return (subject, "1", field, claim), kind, field, op, data


def subject_change_row(
    *, path: str, disposition: str
) -> tuple[tuple[str, ...], str, str | None, str, dict[str, Any]]:
    """A Subject created or retired, as the write outcome's create or retire line."""

    kind, subject_id = subject_kind_of(path)
    subject = f"{kind}/{subject_id}"
    if disposition == "create":
        change = ChangeOutcome(op="create", subject=subject, resolved="created")
        op = "create"
    else:
        change = ChangeOutcome(op="retire", subject=subject)
        op = "retire"
    data = {"change": change.model_dump(mode="json"), "path": path, "citations": [], "spans": []}
    return (subject, "0", "", ""), kind, None, op, data


def claim_type_cardinality(read: Callable[[str], bytes | None]) -> Callable[[str], str | None]:
    """A memoized lookup of a ClaimType's cardinality, one blob read per predicate."""

    known: dict[str, str | None] = {}

    def lookup(predicate: str) -> str | None:
        if predicate not in known:
            try:
                content = read(claim_type_path(predicate))
            except ValueError:
                content = None
            value = None if content is None else json.loads(content).get("cardinality")
            known[predicate] = value if isinstance(value, str) else None
        return known[predicate]

    return lookup


_EXCERPT_DECODE_CHUNK_BYTES = 4096


def _decode_stripped_span_bounded(
    view: memoryview,
    *,
    limit: int,
) -> tuple[str, bool]:
    """Incrementally decode and strip one byte span, stopping once ``limit`` chars are proven."""
    n = len(view)
    if n == 0:
        return "", False
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    if limit <= 0:
        for pos in range(0, n, _EXCERPT_DECODE_CHUNK_BYTES):
            chunk = decoder.decode(
                view[pos : pos + _EXCERPT_DECODE_CHUNK_BYTES],
                final=(pos + _EXCERPT_DECODE_CHUNK_BYTES >= n),
            )
            if chunk.strip():
                return "", True
        return "", False

    kept: list[str] = []
    kept_len = 0
    pending_ws: list[str] = []
    pending_ws_len = 0
    pending_ws_overflow = False
    started = False
    need = limit + 1

    for pos in range(0, n, _EXCERPT_DECODE_CHUNK_BYTES):
        is_final = pos + _EXCERPT_DECODE_CHUNK_BYTES >= n
        chunk = decoder.decode(view[pos : pos + _EXCERPT_DECODE_CHUNK_BYTES], final=is_final)
        if not chunk:
            continue
        if not started:
            chunk = chunk.lstrip()
            if not chunk:
                continue
            started = True
        rstripped = chunk.rstrip()
        if not rstripped:
            room = max(0, need - kept_len - pending_ws_len)
            if room > 0:
                take = chunk[:room]
                pending_ws.append(take)
                pending_ws_len += len(take)
            if len(chunk) > room:
                pending_ws_overflow = True
            continue
        if pending_ws:
            room = need - kept_len
            ws_str = "".join(pending_ws)
            pending_ws.clear()
            if len(ws_str) >= room:
                kept.append(ws_str[:room])
                return "".join(kept)[:limit], True
            kept.append(ws_str)
            kept_len += len(ws_str)
            pending_ws_len = 0
        if pending_ws_overflow:
            return "".join(kept)[:limit], True
        room = need - kept_len
        if len(rstripped) >= room:
            kept.append(rstripped[:room])
            return "".join(kept)[:limit], True
        kept.append(rstripped)
        kept_len += len(rstripped)
        trail = chunk[len(rstripped) :]
        if trail:
            ws_room = max(0, need - kept_len)
            if ws_room > 0:
                take = trail[:ws_room]
                pending_ws.append(take)
                pending_ws_len = len(take)
            if len(trail) > ws_room:
                pending_ws_overflow = True

    text = "".join(kept)
    return text[:limit], len(text) > limit


def _bounded_excerpt(
    body: bytes,
    ranges: Sequence[tuple[int, int]],
    *,
    max_chars: int = REVIEW_CITED_TEXT_MAX_CHARS,
) -> tuple[str, bool]:
    """Render mapped spans incrementally into a bounded excerpt without full-span decoding."""
    view = memoryview(body)
    parts: list[str] = []
    total_len = 0
    cut = False
    sep = " ... "
    for idx, (start, end) in enumerate(ranges):
        if idx > 0:
            if total_len + len(sep) > max_chars:
                rem = max(0, max_chars - total_len)
                if rem > 0:
                    parts.append(sep[:rem])
                    total_len += rem
                cut = True
                break
            parts.append(sep)
            total_len += len(sep)
        s_idx, e_idx, _ = slice(start, end).indices(len(body))
        span_text, span_exceeded = _decode_stripped_span_bounded(
            view[s_idx:e_idx],
            limit=max_chars - total_len,
        )
        if span_text:
            parts.append(span_text)
            total_len += len(span_text)
        if span_exceeded:
            cut = True
            break
    rendered = "".join(parts)
    if cut:
        return rendered[:max_chars].rstrip(), True
    return rendered, False


class CitedText:
    """Reads the text shown changes cite: one verified body read per Capture body, per page."""

    def __init__(
        self,
        instance: Any,
        access: BodyAccessContext,
        *,
        withheld: bool,
        evidence_only: bool = False,
        budget_guard: Any = None,
    ) -> None:
        from cruxible_core.runtime.direct_ledger import active_direct_ledger_guard

        self._instance = instance
        self._bodies = instance.body_store()
        self._access = access
        self._withheld = withheld
        self._evidence_only = evidence_only
        self._budget_guard = (
            budget_guard if budget_guard is not None else active_direct_ledger_guard()
        )
        self._read: dict[str, bytes | None] = {}

    def _body(self, digest: str, *, declared_byte_length: int | None = None) -> bytes | None:
        if digest not in self._read:
            from cruxible_client.contracts.errors import ReadRefusalError
            from cruxible_core.storage.read_positions import read_body

            if self._budget_guard is not None:
                self._budget_guard.before_mapped_body(
                    digest,
                    self._bodies,
                    declared_byte_length=declared_byte_length,
                )
            try:
                raw = read_body(self._bodies, digest, access=_SERVICE_ACCESS)
            except ReadRefusalError:
                raise
            except Exception:  # noqa: BLE001 - a missing or damaged body is unavailable here
                raw = None
            if raw is not None and self._budget_guard is not None:
                self._budget_guard.record_mapped_body(digest, len(raw))
            self._read[digest] = raw
        return self._read[digest]

    def citation(self, raw: Mapping[str, Any], spans: list[list[Any]]) -> ReviewCitation:
        from cruxible_client.contracts.errors import ReadRefusalError
        from cruxible_client.contracts.source_references import ExternalSourceReference
        from cruxible_core.storage.capture_metadata import capture_envelope

        digest = str(raw["capture"])
        handle = capture_handle(digest)
        origin = str(raw.get("origin", "legacy"))
        if self._withheld:
            return ReviewCitation(capture=handle, origin=origin, text_withheld=True)
        try:
            envelope = capture_envelope(self._bodies, digest, access=_SERVICE_ACCESS)
        except ReadRefusalError:
            raise
        except Exception:  # noqa: BLE001 - an unavailable Capture shows only its handle
            return ReviewCitation(capture=handle, origin=origin, unavailable=True)
        source_ref = envelope.source
        source = getattr(source_ref, "source_identity", None)
        if source is None:
            source = getattr(getattr(envelope, "producer", None), "qualified", None)
        selector = getattr(source_ref, "selector", None)
        window = selector.get("working_selection") if isinstance(selector, Mapping) else None
        section = anchor = None
        if isinstance(window, Mapping):
            label = window.get("section")
            if isinstance(label, Mapping) and isinstance(label.get("path"), list):
                section = tuple(str(part) for part in label["path"])
            if isinstance(window.get("anchor"), str):
                anchor = window["anchor"]
        commitment_obj = getattr(envelope, "commitment", None)
        commitment = getattr(commitment_obj, "digest", None)
        declared_length = getattr(commitment_obj, "byte_length", None)
        ranges = [(int(span[1]), int(span[2])) for span in spans if span[0] == commitment]
        # The envelope proves the excerpt, not the origin of the local file.
        # Qualify the review label only. Keep the accepted citation origin for
        # evidence filtering and never modify the signed citation.
        asserted = (
            isinstance(source_ref, ExternalSourceReference)
            and source_ref.replayability == "attested_only"
            and isinstance(window, Mapping)
        )
        common: dict[str, Any] = {
            "capture": handle,
            "origin": f"{origin}:proposer_asserted" if asserted else origin,
            "source": source,
            "section": section or None,
            "anchor": None if section else anchor,
        }
        # Presence comes from the landing index, as reads take it (no stat or hash
        # on the clean path); an absent body is erased when an erasure names it.
        from cruxible_core.evidence.capture_erasures import erased_body
        from cruxible_core.storage.read_positions import body_present

        erasure = erased_body(self._instance, envelope)
        if erasure is not None:
            return ReviewCitation(
                **common,
                erased=GetCaptureErasure(
                    by=erasure.erased_by, at=erasure.erased_at, because=erasure.because
                ),
            )
        # Missing or damaged, whether or not it maps an excerpt: the landing index
        # answers, without reading the body.
        if commitment is not None and body_present(self._bodies, str(commitment)) is False:
            return ReviewCitation(**common, unavailable=True)
        if self._evidence_only and origin == "self_source":
            return ReviewCitation(**common)
        if not ranges or commitment is None:
            return ReviewCitation(**common)
        if not self._access.can_read_body:
            return ReviewCitation(**common, text_withheld=True)
        body = self._body(
            str(commitment),
            declared_byte_length=(
                int(declared_length) if isinstance(declared_length, int) else None
            ),
        )
        if body is None:
            return ReviewCitation(**common, unavailable=True)
        text, cut = _bounded_excerpt(body, ranges, max_chars=REVIEW_CITED_TEXT_MAX_CHARS)
        return ReviewCitation(
            **common,
            text=text,
            text_truncated=cut,
        )


def review_change(
    data: Mapping[str, Any],
    *,
    cited: CitedText,
    reason: Callable[[str], str | None],
    withheld: bool,
    full_ids: bool = False,
) -> ReviewChange:
    """One stored change row as a page shows it, with its citations and item reason."""

    from cruxible_client.contracts.claim_handles import short_claim_id
    from cruxible_core.service.claims.shorten_payloads import _shorten_change_outcome

    change = ChangeOutcome.model_validate(data["change"])
    if not full_ids:
        change = _shorten_change_outcome(change)
    if withheld:
        change = change.model_copy(update={"after": None, "verdict": None})
    citations = list(data.get("citations", ()))
    shown = tuple(
        cited.citation(item, list(data.get("spans", ())))
        for item in citations[:REVIEW_CITATIONS_MAX]
    )
    rationale = None if withheld or change.op in {"create"} else reason(str(data["path"]))
    return ReviewChange(
        change=change,
        role=data.get("role"),
        rationale=rationale,
        citations=shown,
        citations_more=max(0, len(citations) - REVIEW_CITATIONS_MAX),
        based_on=tuple(
            ReviewBasedOn.model_validate(
                item if full_ids else {**item, "claim": short_claim_id(str(item["claim"]))}
            )
            for item in data.get("based_on", ())
        ),
    )


# -- definitions -------------------------------------------------------------------


def _identity(artifact: Mapping[str, Any], path: str, artifact_kind: str) -> tuple[str, str]:
    identity = artifact.get("identity")
    if isinstance(identity, Mapping) and identity.get("kind") and identity.get("name"):
        return str(identity["kind"]), str(identity["name"])
    if isinstance(identity, str) and ":" in identity:
        kind, _, name = identity.partition(":")
        return kind[:1].upper() + kind[1:], name
    # Versioned definitions (Capability, Contract) name themselves NAME/vN.
    kind = "".join(part.capitalize() for part in artifact_kind.split("-"))
    stored, version = artifact.get("name"), artifact.get("version")
    if isinstance(stored, str) and isinstance(version, int):
        return kind, f"{stored}/v{version}"
    if isinstance(stored, str):
        return kind, stored
    return kind, path.removesuffix(".json").split("/", 1)[-1]


def _line_detail(spec: LineSpec) -> ReviewLineDefinition:
    parameters = spec.parameters
    return ReviewLineDefinition(
        procedure=spec.procedure.target.name,
        authority=spec.max_authority,
        bindings=tuple(
            ReviewLineBinding(
                slot=slot,
                provider=short_provider_build(binding.build.target.name),
                operation=binding.operation,
                secrets={
                    secret_slot: (
                        secret_ref.ref
                        if secret_ref.resolver_kind is None
                        else f"{secret_ref.ref} ({secret_ref.resolver_kind})"
                    )
                    for secret_slot, secret_ref in binding.secrets.items()
                },
            )
            for slot, binding in spec.bindings.items()
        ),
        parameters=(
            {str(name): _value(value) for name, value in parameters.items()}
            if isinstance(parameters, Mapping)
            else {}
        ),
        acquisition={
            output: tuple(getattr(rule, "origins", None) or ())
            for output, rule in spec.acquisition.items()
        },
        budgets={
            name: value
            for name, value in spec.budgets.model_dump(mode="json").items()
            if isinstance(value, int)
        },
        inbox=tuple(spec.findings.inbox),
        trigger_input=spec.trigger_input,
    )


def _mandate_detail(mandate: ProcedureMandate) -> ReviewMandateDefinition:
    return ReviewMandateDefinition(
        line=mandate.line.target.name,
        grants=mandate.grants,
        valid_from=mandate.valid_from,
        expires_at=mandate.expires_at,
        namespace=mandate.namespace,
        scope=tuple(
            MandateScope(
                claim_type=item.claim_type.target.qualified,
                changes=item.changes,
                value=item.value,
                binds=item.binding_subject_role,
            )
            for item in mandate.scope
        ),
        subjects=mandate.subjects,
        condition=None if mandate.condition is None else mandate.condition.query.target.qualified,
        subject_creation=mandate.subject_creation,
        suspended=mandate.suspended,
    )


def _step(step: object) -> str:
    from cruxible_client.contracts.runbooks import ProcedureTarget
    from cruxible_client.contracts.text_display import runbook_target_text

    if isinstance(step, (LineTarget, ProcedureTarget, ActionTarget)):
        return runbook_target_text(step)
    return str(step)


def _trigger_detail(trigger: Trigger) -> ReviewTriggerDefinition:
    from cruxible_core.service.discovery.operational import schedule_summary

    target = trigger.target
    shown = target.runbook.target.qualified if isinstance(target, RunbookTarget) else _step(target)
    return ReviewTriggerDefinition(schedule=schedule_summary(trigger.schedule), target=shown)


def _claim_type_detail(claim_type: ClaimType) -> ReviewClaimTypeDefinition:
    """A new field's type, kinds, roles and admitted evidence, names public."""

    try:
        value: str = render_type(coerce_field_type(cast(Any, claim_type.value)))
    except (FormatError, ValueError):
        value = canonical_json(claim_type.model_dump(mode="json")["value"])
    default = claim_type.default_role
    roles = tuple(claim_type.permitted_roles)
    if default in roles:
        roles = (default, *(role for role in roles if role != default))
    evidence: list[str] = []
    for rule in claim_type.evidence_admission_policy.rules:
        for item in rule.capture_contracts:
            name = public_name(item.target.qualified).removeprefix("CaptureContract:")
            if name not in evidence:
                evidence.append(name)
        evidence.extend(
            f"family:{family}"
            for family in rule.capture_contract_families
            if f"family:{family}" not in evidence
        )
    return ReviewClaimTypeDefinition(
        value=value,
        cardinality=claim_type.cardinality,
        subject_kinds=tuple(claim_type.allowed_subject_kinds),
        roles=roles,
        default_role=claim_type.default_role,
        evidence_requirement=claim_type.evidence_requirement,
        evidence=tuple(evidence),
        description=None if claim_type.description is None else _value(claim_type.description, 512),
    )


def _document_detail(shell: DocumentShell) -> ReviewDocumentDefinition:
    return ReviewDocumentDefinition(
        title=shell.title,
        document_kind=shell.document_kind,
        links=tuple(
            ReviewLink(relation=link.relation, target=link.target_identity) for link in shell.links
        ),
    )


def _note_detail(note: Note) -> ReviewNoteDefinition:
    return ReviewNoteDefinition(
        file=note.source_id,
        section=note.section,
        about=tuple(item.name for item in note.about),
    )


def _provider_detail(provider: ProviderAny) -> ReviewProviderDefinition:
    """The package a Provider build runs, and each operation with where it may reach."""

    if isinstance(provider, NamedProviderBuild | NamedProviderIdentity):
        captures = [ref.target.qualified for ref in provider.capture_contracts]
    else:
        captures = [pin.target.qualified for pin in provider.pins if pin.role == "capture-contract"]
    package = version = None
    materialization: Literal["registry", "local", "cas_python", "cas_wheel"] | None = None
    source_digest = getattr(provider, "source_digest", None)
    operations: list[ReviewProviderOperation] = []
    if is_runtime_provider(provider):
        runtime = provider.runtime_artifact
        package, version = runtime.distribution.name, runtime.distribution.version
        materialization = runtime.distribution.materialization_source
        rows = {item.entrypoint: item for item in runtime.manifest.implementations}
        for operation in provider.operations:
            row = rows.get(operation.entrypoint)
            operations.append(
                ReviewProviderOperation(
                    name=operation.name,
                    effect=operation.effect,
                    serves=operation.serves,
                    # The field's wire name is ``in``, as on the build itself.
                    **{"in": operation.in_.spelling},
                    out=operation.out.spelling,
                    may_truncate=operation.may_truncate,
                    entrypoint=operation.entrypoint,
                    declared_endpoints=() if row is None else row.declared_endpoints,
                    requires_extras=() if row is None else row.requires_extras,
                    secrets=tuple(
                        slot.name if slot.required else f"{slot.name} (optional)"
                        for slot in operation.secrets
                    ),
                )
            )
    return ReviewProviderDefinition(
        provider=provider.provider_name,
        build=provider.build_key,
        control_domain=provider.control_domain,
        package=package,
        version=version,
        materialization=materialization,
        source_digest=source_digest,
        capture_contracts=tuple(
            public_name(name).removeprefix("CaptureContract:") for name in captures
        ),
        operations=tuple(operations),
    )


def _source_detail(source: SourceRegistration) -> ReviewSourceDefinition:
    spec = source.spec
    if isinstance(spec, WorkspaceSourceSpec):
        locator = spec.path if spec.root == "default" else f"{spec.root}:{spec.path}"
    elif isinstance(spec, RemoteSourceSpec):
        locator = f"{spec.uri} ({spec.provider})" if spec.provider else spec.uri
    else:
        assert isinstance(spec, SnapshotSourceSpec)
        short = spec.body_digest.removeprefix("sha256:")[:12]
        prefix = f"{spec.label} " if spec.label else ""
        locator = f"{prefix}cas:{short} ({spec.byte_length} B)"
    return ReviewSourceDefinition(
        source_class=source.source_class,
        observation=source.observation,
        locator=locator,
        media_type=source.media_type,
        document_id=source.document_id,
    )


def _procedure_detail(
    artifact: Mapping[str, Any],
    *,
    read_candidate: Callable[[str], bytes | None] | None = None,
) -> ReviewProcedureDefinition:
    """Summarize one Procedure's authority, slots, and emitted Claims (with evidence grade)."""

    from cruxible_client.contracts.captures import capture_contract_path
    from cruxible_client.contracts.procedures.artifacts import ProcedureArtifact
    from cruxible_client.contracts.procedures.claims import ClaimsNode
    from cruxible_client.contracts.procedures.layout_extract import LayoutExtractNode
    from cruxible_client.contracts.procedures.nodes import CallNode, ReadNode

    proc = ProcedureArtifact.model_validate(artifact)
    defn = proc.definition
    has_claims = any(isinstance(node, ClaimsNode) for node in defn.nodes)
    authority = "settle" if has_claims else "observe"
    slots = tuple(
        f"{slot_name} -> {slot.capability.spelling}"
        for slot_name, slot in sorted(defn.slots.items())
    )
    by_id = {node.node_id: node for node in defn.nodes}
    by_alias: dict[str, Any] = {}
    for node in defn.nodes:
        alias = getattr(node, "as_", None)
        if isinstance(alias, str) and alias:
            by_alias[alias] = node
    cc_grades: dict[str, str | None] = {}

    def _capture_grade(cc_name: str) -> str | None:
        if cc_name not in cc_grades:
            grade: str | None = None
            if read_candidate is not None:
                try:
                    raw = read_candidate(capture_contract_path(cc_name))
                    if raw is not None:
                        doc = json.loads(raw)
                        found = doc.get("epistemic_grade") or doc.get("grade")
                        if isinstance(found, str):
                            grade = found
                except Exception:
                    grade = None
            cc_grades[cc_name] = grade
        return cc_grades[cc_name]

    def _source_node(ref: object) -> Any | None:
        if not isinstance(ref, str):
            return None
        if ref.startswith("$nodes."):
            return by_id.get(ref.split(".")[1])
        if ref.startswith("$steps."):
            return by_alias.get(ref.split(".")[1])
        return None

    def _capture_field(ref: object) -> str | None:
        if not isinstance(ref, str):
            return None
        parts = ref.split(".")
        return parts[2] if len(parts) >= 3 else None

    emissions: list[ReviewProcedureEmission] = []
    for node in defn.nodes:
        if not isinstance(node, ClaimsNode):
            continue
        for group in node.target_groups():
            captures: list[str] = []
            extract_node = _source_node(group.for_each)
            if isinstance(extract_node, LayoutExtractNode):
                call_node = _source_node(extract_node.capture)
                field_name = _capture_field(extract_node.capture)
                if isinstance(call_node, CallNode) and field_name is not None:
                    pin = call_node.captures.get(field_name)
                elif (
                    isinstance(call_node, ReadNode)
                    and call_node.reads_source
                    and field_name == "capture"
                ):
                    pin = call_node.capture_contract
                else:
                    pin = None
                if pin is not None:
                    cc_name = public_name(pin.target.qualified).removeprefix("CaptureContract:")
                    if cc_name not in captures:
                        captures.append(cc_name)
            grades = sorted(
                {g for cc_name in captures if (g := _capture_grade(cc_name)) is not None}
            )
            emissions.append(
                ReviewProcedureEmission(
                    subject_kind=group.subject.kind,
                    create=group.subject.create,
                    keys=tuple(sorted(group.subject.key.keys())),
                    fields=tuple(sorted({m.claim_type.target.name for m in group.claims})),
                    evidence_captures=tuple(captures),
                    evidence_grade=", ".join(grades) if grades else None,
                )
            )
    return ReviewProcedureDefinition(
        description=defn.description,
        authority=authority,
        slots=slots,
        emissions=tuple(emissions),
    )


def _detail(
    artifact_kind: str,
    artifact: Mapping[str, Any],
    *,
    read_candidate: Callable[[str], bytes | None] | None = None,
) -> ReviewDefinitionDetail | None:
    """The typed text block of a Line, Procedure, Mandate, Runbook, Source, Trigger, ClaimType,
    Document, note or Provider; None for other kinds."""

    parse: dict[str, Callable[[Mapping[str, Any]], BaseModel]] = {
        "line": lambda item: _line_detail(LineSpec.model_validate(item)),
        "procedure": lambda item: _procedure_detail(item, read_candidate=read_candidate),
        "procedure-mandate": lambda item: _mandate_detail(ProcedureMandate.model_validate(item)),
        "runbook": lambda item: ReviewRunbookDefinition(
            description=(runbook := Runbook.model_validate(item)).description,
            steps=tuple(_step(step) for step in runbook.steps),
        ),
        "source": lambda item: _source_detail(SourceRegistration.model_validate(item)),
        "trigger": lambda item: _trigger_detail(Trigger.model_validate(item)),
        "claim-type": lambda item: _claim_type_detail(ClaimType.model_validate(item)),
        "document": lambda item: _document_detail(DocumentShell.model_validate(item)),
        "note": lambda item: _note_detail(Note.model_validate(item)),
        "provider": lambda item: _provider_detail(_PROVIDER.validate_python(item)),
    }
    builder = parse.get(artifact_kind)
    if builder is None:
        return None
    try:
        return builder(artifact)  # type: ignore[return-value]
    except ValueError:
        return None


def definition_row(
    *,
    path: str,
    artifact_kind: str,
    disposition: str,
    old: Mapping[str, Any] | None,
    new: Mapping[str, Any] | None,
    before: Mapping[str, Any] | None,
    after: Mapping[str, Any] | None,
    carry: str | None = None,
    read_candidate: Callable[[str], bytes | None] | None = None,
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    """One definition member: (sort key, the stored ``ReviewDefinition``).

    ``before`` and ``after`` are a revision's changed top-level fields only;
    ``carry`` is a carried Mandate's note (``mandate_carry_note``).
    """

    artifact = new if new is not None else old
    assert artifact is not None
    kind, name = _identity(artifact, path, artifact_kind)
    action: Literal["created", "revised", "retired"] = _ACTION[disposition]
    if action == "revised" and not _live(new):
        action = "retired"
    if artifact_kind == "provider":
        # A Provider shows the build it adds, revises or retires: the reviewer
        # approves (or withdraws) exactly that code and what it may reach.
        detail = _detail(artifact_kind, artifact, read_candidate=read_candidate)
    else:
        detail = (
            None
            if action == "retired"
            or new is None
            # A revised ClaimType lists its changed fields below instead.
            or (artifact_kind == "claim-type" and action != "created")
            else _detail(artifact_kind, new, read_candidate=read_candidate)
        )
    if carry is not None and isinstance(detail, ReviewMandateDefinition):
        detail = detail.model_copy(update={"carry": carry})
    changed: tuple[ReviewFieldChange, ...] = ()
    if action == "revised" and before is not None and after is not None:
        changed = tuple(
            ReviewFieldChange(
                field=field,
                before=None if field not in before else _value(before[field], 512),
                after=None if field not in after else _value(after[field], 512),
            )
            for field in sorted(set(before) | set(after))
            if field != "artifact_digest"
        )
    definition = ReviewDefinition(
        kind=kind, name=name, action=action, detail=detail, changed=changed
    )
    rank = _DETAIL_ORDER.get(artifact_kind, len(_DETAIL_ORDER))
    return (rank, kind, name), definition.model_dump(mode="json")


def mandate_carry_note(
    old: Mapping[str, Any], new: Mapping[str, Any], demotion: Callable[[], str | None]
) -> str | None:
    """What carrying a Mandate to its Line's successor did to its grant; None otherwise.

    ``demotion`` names why a settle grant demoted (``providers.observation_carry``),
    asked only for one that did.
    """

    try:
        previous = ProcedureMandate.model_validate(old)
        current = ProcedureMandate.model_validate(new)
    except ValueError:
        return None
    if previous.line == current.line or current.lifecycle.state != "live":
        return None
    if current.grants == "settle":
        scope = ", ".join(item.claim_type.target.name for item in current.scope)
        return f"retains observation settle on {scope}; retains Line enablement"
    if previous.grants != "settle":
        return None
    reason = demotion()
    return "settle -> propose" + (f": {reason.replace('_', ' ')}" if reason else "")


def subject_revision_row(path: str) -> tuple[tuple[Any, ...], dict[str, Any]]:
    """A Subject revised in place (its pins): a one-line definition row."""

    kind, subject_id = subject_kind_of(path)
    definition = ReviewDefinition(kind="Subject", name=f"{kind}/{subject_id}", action="revised")
    return (len(_DETAIL_ORDER), "Subject", definition.name), definition.model_dump(mode="json")


__all__ = [
    "CitedText",
    "based_on_claim_ids",
    "based_on_rows",
    "claim_change_row",
    "claim_type_cardinality",
    "definition_row",
    "drops_citation",
    "mandate_carry_note",
    "review_change",
    "subject_change_row",
    "subject_revision_row",
]
