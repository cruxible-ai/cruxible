"""Durability closure of the changed accepted artifacts, before main publication."""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping

from cruxible_client.contracts.accepted_attestations import parse_accepted_attestation
from cruxible_client.contracts.captures import (
    CaptureEnvelope,
    InputReceiptSetManifest,
    ProviderInvocationCaptureEvidence,
    parse_capture_envelope,
    required_capture_bodies,
)
from cruxible_client.contracts.claim_evidence_attachments import parse_claim_evidence
from cruxible_client.contracts.claims import parse_claim
from cruxible_client.contracts.documents import parse_document
from cruxible_client.contracts.notes import parse_note
from cruxible_client.contracts.sources import SnapshotSourceSpec, parse_source
from cruxible_core.exhaust.promotions import (
    ExhaustReceiptSetManifestV1,
    parse_exhaust_promotion,
)
from cruxible_core.proposals.settlement import ChangeSetRecord
from cruxible_core.storage.cas import BodyAccessContext, ContentAddressedBodyStore

# These are immutable citation edges, not availability: another store still
# verifies/flushes every pending body. The digest alone names the same content
# across roots. A warm acceptance never re-reads a Capture already interpreted.
_CAPTURE_EDGES: OrderedDict[
    str, tuple[tuple[str, ...], tuple[str, ...], tuple[str, str] | None]
] = OrderedDict()
_CAPTURE_EDGES_LOCK = threading.Lock()
_CAPTURE_EDGES_CAPACITY = 65536

_ACCESS = BodyAccessContext(principal_id="acceptance-durability", can_read_body=True)


def cited_bodies(
    record: ChangeSetRecord,
    tree: Mapping[str, bytes],
    bodies: ContentAddressedBodyStore,
    resolve_manifest_entries: Callable[[str, str], str | None] | None = None,
) -> tuple[str, ...]:
    """Only changed members and their transitive CAS citations, O(change + closure).

    Typed artifacts distinguish CAS addresses from law, artifact and receipt
    digests. Capture manifests recurse only into input Captures; receipt ids
    themselves name journal records, not CAS objects. Batched ``workspace.files``
    Captures additionally depend on their shared source-read manifest entries
    CAS body, resolved once per unique ``(run_id, invocation_receipt_digest)``.
    """
    found: set[str] = set()
    captures: list[str] = []
    manifest_lookups: set[tuple[str, str]] = set()
    for member in record.members:
        path = member.path
        if path not in tree:
            continue
        if path.startswith("claims/"):
            captures.extend(parse_claim(tree[path], path=path).backing.capture_digests)
        elif path.startswith("claim-evidence/"):
            captures.extend(parse_claim_evidence(tree[path], path=path).backing.capture_digests)
        elif path.startswith("documents/"):
            found.add(parse_document(tree[path], path=path).body_digest)
        elif path.startswith("notes/"):
            captures.append(parse_note(tree[path], path=path).capture_digest)
        elif path.startswith("sources/"):
            source = parse_source(tree[path], path=path)
            if source.lifecycle.state == "live" and isinstance(source.spec, SnapshotSourceSpec):
                found.add(source.spec.body_digest)
        elif path.startswith("attestations/"):
            captures.extend(
                parse_accepted_attestation(tree[path], path=path).statement.cited_capture_digests
            )
        elif path.startswith("exhaust-promotions/"):
            promotion = parse_exhaust_promotion(tree[path], path=path)
            found.update((promotion.output_digest, promotion.receipt_set_manifest_digest))
            manifest = ExhaustReceiptSetManifestV1.model_validate_json(
                bodies.read(promotion.receipt_set_manifest_digest, access=_ACCESS)
            )
            found.update(manifest.payload_digests)
    visited: set[str] = set()
    while captures:
        digest = captures.pop()
        if digest in visited:
            continue
        visited.add(digest)
        with _CAPTURE_EDGES_LOCK:
            edges = _CAPTURE_EDGES.get(digest)
            if edges is not None:
                _CAPTURE_EDGES.move_to_end(digest)
        if edges is None:
            envelope = parse_capture_envelope(bodies.read(digest, access=_ACCESS))
            required = required_capture_bodies(envelope, digest)
            inputs: tuple[str, ...] = ()
            manifest_digest = envelope.input_receipt_set_manifest_digest
            if manifest_digest is not None:
                manifest_inputs = InputReceiptSetManifest.model_validate_json(
                    bodies.read(manifest_digest, access=_ACCESS)
                )
                inputs = manifest_inputs.input_capture_digests
            manifest_lookup: tuple[str, str] | None = None
            if (
                isinstance(envelope, CaptureEnvelope)
                and isinstance(envelope.production_evidence, ProviderInvocationCaptureEvidence)
                and envelope.production_evidence.operation == "workspace.files"
                and envelope.production_evidence.source_read_receipt_digest is not None
            ):
                manifest_lookup = (
                    envelope.run_coordinate.run_id,
                    envelope.production_evidence.invocation_receipt_digest,
                )
            edges = (required, inputs, manifest_lookup)
            with _CAPTURE_EDGES_LOCK:
                _CAPTURE_EDGES[digest] = edges
                _CAPTURE_EDGES.move_to_end(digest)
                while len(_CAPTURE_EDGES) > _CAPTURE_EDGES_CAPACITY:
                    _CAPTURE_EDGES.popitem(last=False)
        found.update(edges[0])
        captures.extend(edges[1])
        if edges[2] is not None:
            manifest_lookups.add(edges[2])
    if manifest_lookups and resolve_manifest_entries is not None:
        for run_id, receipt_digest in sorted(manifest_lookups):
            entries_digest = resolve_manifest_entries(run_id, receipt_digest)
            if entries_digest is not None:
                found.add(entries_digest)
    return tuple(sorted(found - _governed_erasures(found - visited, bodies)))


def _governed_erasures(candidates: set[str], bodies: ContentAddressedBodyStore) -> set[str]:
    """Retained bodies the store erased on purpose (``capture erase``), not lost.

    A Claim may keep citing a Capture whose body was erased under its contract's
    authority (its retirement or revision inherits it): the envelope stays and
    is flushed, the erased body is not there to flush. Only an ``erased``
    landing completion counts; a body lost any other way still fails the
    barrier. One lookup per cited body, from the landing log's index.
    """

    landings = getattr(bodies, "landings", None)
    if landings is None or not candidates:
        return set()
    head = landings.head()
    return {
        digest
        for digest in candidates
        if landings.last_completion(digest, identity=head.identity, sequence=head.sequence)
        == "erased"
    }


def flush_acceptance(
    record: ChangeSetRecord,
    tree: Mapping[str, bytes],
    bodies: ContentAddressedBodyStore,
    resolve_manifest_entries: Callable[[str, str], str | None] | None = None,
) -> None:
    """The single batched storage barrier immediately before main publication."""
    bodies.flush_cited(cited_bodies(record, tree, bodies, resolve_manifest_entries))
