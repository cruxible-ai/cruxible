"""Live calls, explicit snapshots, and detached World/draft ownership."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from cruxible_client import Cruxible
from cruxible_client import contracts as api
from cruxible_client.authoring.sdk_types import ClaimRef
from cruxible_client.contracts.projection import AcceptedCoordinate

from .test_playbill_sdk_world import _COORDINATE, _MOVED_COORDINATE, _WorldClient


class _LiveClient(_WorldClient):
    def __init__(self) -> None:
        super().__init__()
        self.gets: list[Any] = []
        self.closed = 0

    def close(self) -> None:
        self.closed += 1

    def get(self, instance_id: str, *, request: Any) -> Any:
        self.gets.append(request)
        return super().get(instance_id, request=request)

    def activate_proposal(self, instance: str, proposal_id: str) -> api.ActivationReceipt:
        self.coordinate = _MOVED_COORDINATE
        return api.ActivationReceipt(
            proposal_id=proposal_id,
            activated_by="owner",
            status="accepted",
            accepted_coordinate=self.coordinate,
            workspace_advertisement={"status": "not_attached", "workspace_path": None},
        )


@pytest.fixture
def connection(tmp_path: Path) -> tuple[Cruxible, _LiveClient]:
    client = _LiveClient()
    pb = Cruxible._from_client(
        client,  # type: ignore[arg-type]
        instance_id="inst_world",
        workspace=tmp_path,
        clock=lambda: datetime(2026, 9, 7, 12, tzinfo=UTC),
    )
    return pb, client


def test_live_read_follows_another_writer_without_head_lookup(connection):
    pb, client = connection
    before = len(client.head_reads)
    pb.get("CLM-first")
    client.coordinate = _MOVED_COORDINATE
    pb.get("CLM-first")
    assert [request.at for request in client.gets] == [None, None]
    assert pb.coordinate.git_oid == _MOVED_COORDINATE.git_oid
    assert len(client.head_reads) == before


def test_receipt_snapshot_reads_exact_acceptance_after_head_moves_again(connection):
    pb, client = connection
    old = pb.at(pb.coordinate)
    receipt = pb.activate("proposal-1")
    accepted = pb.at(receipt.accepted_coordinate)
    client.coordinate = _MOVED_COORDINATE.model_copy(update={"git_oid": "c" * 40})
    accepted.get("CLM-new")
    old.get("CLM-old")
    pb.get("CLM-new")
    assert [r.at for r in client.gets] == [_MOVED_COORDINATE, _COORDINATE, None]
    assert accepted.coordinate.git_oid == "b" * 40
    assert old.coordinate.git_oid == "a" * 40
    assert pb.coordinate.git_oid == "c" * 40


def test_snapshot_and_tx_do_not_share_the_live_coordinate_cell(connection):
    pb, client = connection
    snapshot = pb.at(pb.coordinate)
    tx = snapshot.tx(because="keep observed inputs stable")
    old = snapshot.coordinate
    client.coordinate = _MOVED_COORDINATE
    pb.refresh()
    assert snapshot.coordinate == old
    snapshot.get("sec.vulnerability/cve-2026-69247")
    assert client.gets[-1].at.git_oid == old.git_oid
    assert tx._at is not None and tx._at.git_oid == old.git_oid


def test_pinned_snapshot_and_refresh_keep_coordinate_without_reorienting_parent(connection):
    pb, client = connection
    snapshot = pb.at(pb.coordinate)
    client.coordinate = _MOVED_COORDINATE
    pb.refresh()
    assert snapshot.coordinate.git_oid == "a" * 40
    snapshot.refresh()
    assert client.head_reads[-1] == _COORDINATE
    assert pb.coordinate.git_oid == "b" * 40


def test_explicit_refs_pin_live_reads_and_refuse_a_foreign_coordinate(connection):
    pb, client = connection
    old = AcceptedCoordinate.model_validate(_COORDINATE.model_dump())
    new = AcceptedCoordinate.model_validate(_MOVED_COORDINATE.model_dump())
    client.coordinate = _MOVED_COORDINATE
    pb.get(ClaimRef("CLM-old", old))
    assert client.gets[-1].at == _COORDINATE
    with pytest.raises(
        ValueError,
        match=(
            rf"pinned to {old.git_oid}.*{new.git_oid}"
            r".*cx\.at\(target_coordinate\) on the unpinned client"
        ),
    ):
        pb.at(old).get(ClaimRef("CLM-new", new))
    assert len(client.gets) == 1


def test_closing_borrowed_context_does_not_close_shared_transport(connection):
    pb, client = connection
    with pb.at(pb.coordinate) as snapshot:
        snapshot.get("CLM-first")
    assert client.closed == 0
    pb.get("CLM-first")
    pb.close()
    assert client.closed == 1


def test_explicit_connect_skips_current_orientation(connection, monkeypatch, tmp_path):
    from cruxible_client.authoring import sdk

    _, client = connection
    client.head_reads.clear()
    monkeypatch.setattr(sdk, "CruxibleClient", lambda **kwargs: client)
    monkeypatch.setattr(sdk.client_compatibility, "check_daemon_compatibility", lambda c: None)
    with Cruxible.connect(
        target="http://test",
        instance="inst_world",
        workspace=tmp_path,
        context=tmp_path / "no-context.json",
        at=_COORDINATE,
    ) as pinned:
        assert client.head_reads == []
        client.coordinate = _MOVED_COORDINATE
        pinned.get("CLM-old")
        assert client.gets[-1].at == _COORDINATE


def test_projection_only_scan_can_bind_head_without_whole_world_orientation(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from cruxible_client.authoring import workspace

    calls = []
    monkeypatch.setattr(
        workspace,
        "WorkspaceFiles",
        lambda root: SimpleNamespace(procedure_projection_entries=("registered",)),
    )
    monkeypatch.setattr(
        workspace,
        "observe_projection_coverage",
        lambda root, *, coordinate: calls.append(coordinate),
    )

    def resolve():
        calls.append("metadata")
        return _MOVED_COORDINATE

    _, coordinate = workspace.observe_next_workspace_with_coverage(
        object(),
        "instance",
        tmp_path,
        observation={"source_observations": []},
        resolve_coordinate=resolve,
    )
    assert coordinate == _MOVED_COORDINATE
    assert calls == ["metadata", _MOVED_COORDINATE]
