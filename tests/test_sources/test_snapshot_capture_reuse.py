"""Re-cite the held named snapshot while retaining its original production evidence."""

import sqlite3
from pathlib import Path

from tests.core_support._write_support import KIND
from tests.test_service.test_write_verbs import _claim_citations
from tests.test_sources.test_next_source_semantics import _caller, _register_and_write_snapshot
from tests.test_sources.test_snapshot_evidence_and_uploads import _seed_family_admitting_world

from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.snapshot_selectors import select_snapshot_observation
from cruxible_client.contracts.write import SetChange, SnapshotEvidence, WriteRequest
from cruxible_core.service.authoring.write_verbs import service_playbill_write


def test_repeated_named_snapshot_citations_reuse_the_original_live_capture(tmp_path: Path) -> None:
    instance, keys = _seed_family_admitting_world(tmp_path)
    body = b"First finding.\nSecond finding.\n"
    name = "findings"
    observation = select_snapshot_observation(body, source_id=name, anchor="First finding.")
    change = SetChange(
        subject=f"{KIND}/wi-1",
        field="title",
        value="First title",
        evidence=SnapshotEvidence(source_id=name, observation=observation),
    )
    first = _register_and_write_snapshot(
        instance, keys, source_id=name, content=body, label="findings.txt", changes=(change,)
    )
    store = instance.body_store()

    def envelopes() -> set[str]:
        with sqlite3.connect(store.capture_envelopes.path) as db:
            return {row[0] for row in db.execute("SELECT capture_digest FROM envelopes")}

    original = envelopes()
    access = BodyAccessContext(principal_id="test", can_read_body=True)
    claim = first.changes[0].claim
    held = _claim_citations(instance, claim)
    assert len(held) == 1 and held[0].capture_digest in original
    original_bytes = {digest: store.read(digest, access=access) for digest in original}
    for value in ("Updated title", "Updated title"):
        recited = change.model_copy(
            update={
                "value": value,
                "evidence": SnapshotEvidence(source_id=name, anchor="First finding."),
            }
        )
        result = service_playbill_write(
            instance,
            request=WriteRequest(changes=(recited,), because="Cite the registered finding again."),
            caller=_caller(keys),
        )
        assert result.status in {"accepted", "unchanged"}, result
        assert _claim_citations(instance, claim) == held
        assert envelopes() == original
    assert {digest: store.read(digest, access=access) for digest in original} == original_bytes

    other = change.model_copy(
        update={"evidence": SnapshotEvidence(source_id=name, anchor="Second finding.")}
    )
    result = service_playbill_write(
        instance,
        request=WriteRequest(changes=(other,), because="Cite the other finding."),
        caller=_caller(keys),
    )
    assert result.status == "accepted", result
    assert envelopes() > original

    # A fresh observation of the original bytes has its own time and run receipt.
    # Citing it cannot alias the previously recorded envelope.
    before_fresh = envelopes()
    result = service_playbill_write(
        instance,
        request=WriteRequest(changes=(change,), because="A new observation of the first finding."),
        caller=_caller(keys),
    )
    assert result.status in {"accepted", "unchanged"}, result
    assert envelopes() > before_fresh
    assert (
        store.read(held[0].capture_digest, access=access) == original_bytes[held[0].capture_digest]
    )
