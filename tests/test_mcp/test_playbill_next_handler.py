"""MCP reaches next the way the CLI and SDK do."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from cruxible_core.mcp import handlers
from cruxible_core.runtime.permissions import TOOL_PERMISSIONS, PermissionMode


def test_next_observes_the_mcp_workspace_and_stamps_the_default_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CRUXIBLE_MCP_WORKSPACE_ROOT", str(tmp_path))
    sent: dict[str, Any] = {}
    answer = object()

    class StubClient:
        def next(self, instance_id: str, **kwargs: Any) -> object:
            sent.update(kwargs, instance_id=instance_id)
            return answer

    monkeypatch.setattr(handlers, "_get_client", lambda: StubClient())

    result = handlers.handle_playbill_next("inst_test", since_result_digest="sha256:" + "a" * 64)

    assert result is answer
    assert sent["instance_id"] == "inst_test"
    assert sent["access_profile"]["permitted_access_classes"] == ["instance", "public"]
    assert sent["evaluation_time"].endswith("Z")
    assert sent["workspace_observation"]["tag"] == "playbill-next-workspace-observation-v1"
    assert sent["since_result_digest"] == "sha256:" + "a" * 64
    assert sent["limit"] is None and sent["cursor"] is None


def test_next_is_a_read() -> None:
    assert TOOL_PERMISSIONS["cruxible_next"] == PermissionMode.READ_ONLY
    assert "cruxible_authoring_rebase" not in TOOL_PERMISSIONS


def test_next_skips_uncited_v1_sources(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CRUXIBLE_MCP_WORKSPACE_ROOT", str(tmp_path))
    observed_calls: list[tuple[Path, dict[str, Any]]] = []
    original = handlers.observe_next_workspace

    def spy(workspace: str | Path, **kwargs: Any) -> dict[str, object]:
        observed_calls.append((Path(workspace), dict(kwargs)))
        return original(workspace, **kwargs)

    class StubClientWithSources:
        def list_sources(self, *args: Any, **kwargs: Any) -> Any:
            from types import SimpleNamespace

            return SimpleNamespace(items=[], next_cursor=None)

        def next(self, instance_id: str, **kwargs: Any) -> str:
            return instance_id

    class StubClientWithoutSources:
        def next(self, instance_id: str, **kwargs: Any) -> str:
            return instance_id

    monkeypatch.setattr(handlers, "observe_next_workspace", spy)
    monkeypatch.setattr(handlers, "_get_client", lambda: StubClientWithSources())
    assert handlers.handle_playbill_next("inst_test") == "inst_test"
    assert len(observed_calls) == 1
    assert observed_calls[0][1] == {"skip_uncited_v1_sources": True}

    observed_calls.clear()
    monkeypatch.setattr(handlers, "_get_client", lambda: StubClientWithoutSources())
    assert handlers.handle_playbill_next("inst_test") == "inst_test"
    assert len(observed_calls) == 1
    assert observed_calls[0][1] == {"skip_uncited_v1_sources": False}


def test_mcp_next_does_not_report_existing_files_gone_when_list_sources_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Swallowed list_sources failures must never report existing cited files as gone."""
    import yaml

    from cruxible_client.authoring.workspace import (
        observe_next_workspace,
        observe_next_workspace_with_coverage,
    )
    from cruxible_client.contracts.sources import WorkspaceSourceSpec
    from cruxible_client.contracts.write import (
        SetChange,
        WriteRequest,
        WriteSourceRegistration,
    )
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.discovery.coverage import service_resolve_playbill_coverage
    from cruxible_core.service.discovery.next import (
        NextRequest,
        NextWorkspaceObservation,
        service_playbill_next,
    )
    from tests.test_sources.test_next_source_semantics import (
        _EVAL_TIME,
        KIND,
        _caller,
        _seed_family_admitting_world,
        _whole_file_obs,
    )

    inst_dir = tmp_path / "inst"
    inst_dir.mkdir()
    ws_dir = tmp_path / "ws"
    (ws_dir / "docs").mkdir(parents=True)
    (ws_dir / ".cruxible").mkdir(parents=True)
    body_a = b"alpha real file\n"
    body_b = b"beta real file\n"
    (ws_dir / "docs" / "a.md").write_bytes(body_a)
    (ws_dir / "docs" / "b.md").write_bytes(body_b)
    (ws_dir / ".cruxible" / "files.yaml").write_text(
        yaml.safe_dump(
            {
                "format": "cruxible-sources-v1",
                "sources": {
                    "ws-a": {"class": "workspace", "path": "docs/a.md"},
                    "ws-b": {"class": "workspace", "path": "docs/b.md"},
                    "ws-missing-uncited": {"class": "workspace", "path": "docs/absent.md"},
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    # First verify uncited missing evidence-only binding parity on cruxible-sources-v1
    # without reading existing uncited files.
    skipped_obs = observe_next_workspace(ws_dir, skip_uncited_v1_sources=True)
    assert skipped_obs["source_observations"] == []
    assert [m["source_id"] for m in skipped_obs["missing_bindings"]] == ["ws-missing-uncited"]

    instance, keys = _seed_family_admitting_world(inst_dir)
    outcome = service_playbill_write(
        instance,
        request=WriteRequest(
            changes=(
                SetChange(
                    subject=f"{KIND}/f1",
                    field="title",
                    value="One",
                    evidence=_whole_file_obs("ws-a", body_a),
                ),
                SetChange(
                    subject=f"{KIND}/f2",
                    field="title",
                    value="Two",
                    evidence=_whole_file_obs("ws-b", body_b),
                ),
            ),
            sources=(
                WriteSourceRegistration(
                    source_id="ws-a",
                    spec=WorkspaceSourceSpec(root="default", path="docs/a.md"),
                ),
                WriteSourceRegistration(
                    source_id="ws-b",
                    spec=WorkspaceSourceSpec(root="default", path="docs/b.md"),
                ),
            ),
            because="seed two cited files",
        ),
        caller=_caller(keys),
    )
    assert outcome.status == "accepted", outcome

    class FailingListSourcesClient:
        def list_sources(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("list_sources unavailable")

        def resolve_coverage(self, _instance_id: str, **kwargs: Any) -> Any:
            from cruxible_core.coverage.adapter import WorkingSourceObservation

            obs = [WorkingSourceObservation.model_validate(item) for item in kwargs["observations"]]
            result = service_resolve_playbill_coverage(
                instance,
                instance_id="inst_test",
                observations=obs,
                only_observed_sources=bool(kwargs.get("only_observed_sources", False)),
            )
            from types import SimpleNamespace

            return SimpleNamespace(
                coordinate=result.at,
                result=result.model_dump(mode="json"),
                observation_receipt=None,
            )

        def next(self, _instance_id: str, **kwargs: Any) -> Any:
            return service_playbill_next(
                instance,
                request=NextRequest(
                    evaluation_time=_EVAL_TIME,
                    access_profile=kwargs["access_profile"],
                    workspace_observation=NextWorkspaceObservation.model_validate(
                        kwargs["workspace_observation"]
                    ),
                ),
            )

    monkeypatch.setenv("CRUXIBLE_MCP_WORKSPACE_ROOT", str(ws_dir))
    monkeypatch.setattr(handlers, "_get_client", lambda: FailingListSourcesClient())
    result = handlers.handle_playbill_next("inst_test", evaluation_time=_EVAL_TIME.isoformat())
    gone_items = [
        item
        for item in result.items
        if item.reason == "citation_drifted" and item.detail.get("drift_state") == "gone"
    ]
    assert gone_items == [], gone_items

    # Also verify pure governed workspace (no files.yaml): listing failure omits observed_roots
    # so existing cited sources report unobserved rather than false gone.
    empty_ws = tmp_path / "ws_no_catalog"
    empty_ws.mkdir()
    obs_no_cat, _ = observe_next_workspace_with_coverage(
        FailingListSourcesClient(),  # type: ignore[arg-type]
        "inst_test",
        empty_ws,
    )
    assert "observed_roots" not in obs_no_cat
    res_no_cat = service_playbill_next(
        instance,
        request=NextRequest(
            evaluation_time=_EVAL_TIME,
            access_profile={"profile_id": "mcp-next", "permitted_access_classes": ["instance"]},
            workspace_observation=NextWorkspaceObservation.model_validate(obs_no_cat),
        ),
    )
    assert not any(
        item.reason == "citation_drifted" and item.detail.get("drift_state") == "gone"
        for item in res_no_cat.items
    )


def test_handle_playbill_next_preserves_legacy_citation_in_v1_catalog_without_uncited_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Successful governed listing preserves accepted legacy citations while skipping uncited v1."""
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from cruxible_client.authoring import workspace as ws_mod
    from cruxible_client.contracts.sources import SourceListItem, SourceListResponse
    from cruxible_client.contracts.write import SetChange, WriteRequest
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.discovery.next import (
        NextRequest,
        NextWorkspaceObservation,
        service_playbill_next,
    )
    from cruxible_core.service.discovery.source_reads import (
        list_registered_sources,
        list_unregistered_cited_source_ids,
    )
    from tests.test_sources.test_next_source_semantics import (
        KIND,
        _caller,
        _seed_family_admitting_world,
        _whole_file_obs,
    )

    eval_time = datetime.now(UTC)

    instance, keys = _seed_family_admitting_world(tmp_path)
    legacy_body = b"legacy cited body unchanged\n"
    # Accept a Claim citing `legacy-a` with NO governed SourceRegistration.
    outcome = service_playbill_write(
        instance,
        request=WriteRequest(
            changes=(
                SetChange(
                    subject=f"{KIND}/legacy-claim",
                    field="title",
                    value="Legacy",
                    evidence=_whole_file_obs("legacy-a", legacy_body),
                ),
            ),
            because="seed accepted legacy citation without governed SourceRegistration",
        ),
        caller=_caller(keys),
    )
    assert outcome.status == "accepted", outcome

    ws_dir = tmp_path / "ws_legacy_v1"
    (ws_dir / ".cruxible").mkdir(parents=True)
    (ws_dir / "docs").mkdir(parents=True)
    (ws_dir / "docs" / "legacy.md").write_bytes(legacy_body)
    lines = [
        "format: cruxible-sources-v1",
        "sources:",
        "  legacy-a:",
        "    class: workspace",
        "    path: docs/legacy.md",
    ]
    for i in range(20):
        (ws_dir / "docs" / f"uncited-{i:02d}.md").write_text(f"uncited {i}\n")
        lines.extend(
            [
                f"  uncited-{i:02d}:",
                "    class: workspace",
                f"    path: docs/uncited-{i:02d}.md",
            ]
        )
    (ws_dir / ".cruxible" / "files.yaml").write_text("\n".join(lines) + "\n")

    read_paths: list[str] = []
    coverage_sources: list[str] = []
    reads_at_coverage: list[str] = []
    real_read = ws_mod.read_projection_source

    def _tracking_read(path: Path) -> bytes:
        read_paths.append(path.name)
        return real_read(path)

    monkeypatch.setattr(ws_mod, "read_projection_source", _tracking_read)

    class GovernedClient:
        def list_sources(
            self,
            _instance_id: str,
            *,
            source_class: Any = None,
            include_retired: bool = False,
            cited_only: bool = False,
            after: str | None = None,
            limit: int = 200,
            at: str | None = None,
        ) -> SourceListResponse:
            coord = instance.accepted_coordinate()
            rows, next_cursor = list_registered_sources(
                instance,
                coord,
                source_class=source_class,
                include_retired=include_retired,
                cited_only=cited_only,
                after=after,
                limit=limit,
            )
            unregistered = (
                list_unregistered_cited_source_ids(instance, coord)
                if cited_only and after is None and source_class in (None, "workspace")
                else ()
            )
            return SourceListResponse(
                git_oid=coord.git_oid,
                items=tuple(
                    SourceListItem(source=src, artifact_digest=digest) for src, digest in rows
                ),
                next_cursor=next_cursor,
                unregistered_cited_ids=unregistered,
            )

        def resolve_coverage(self, _instance_id: str, **kwargs: Any) -> Any:
            from cruxible_core.coverage.adapter import WorkingSourceObservation
            from cruxible_core.service.discovery.coverage import service_resolve_playbill_coverage

            reads_at_coverage.extend(read_paths)
            coverage_sources.extend(
                str(item["source"]["identity"]) for item in kwargs["observations"]
            )
            obs = [WorkingSourceObservation.model_validate(item) for item in kwargs["observations"]]
            result = service_resolve_playbill_coverage(
                instance,
                instance_id="inst_test",
                observations=obs,
                only_observed_sources=bool(kwargs.get("only_observed_sources", False)),
            )
            return SimpleNamespace(
                coordinate=result.at,
                result=result.model_dump(mode="json"),
                observation_receipt=None,
            )

        def next(self, _instance_id: str, **kwargs: Any) -> Any:
            return service_playbill_next(
                instance,
                request=NextRequest(
                    evaluation_time=eval_time,
                    access_profile=kwargs["access_profile"],
                    workspace_observation=NextWorkspaceObservation.model_validate(
                        kwargs["workspace_observation"]
                    ),
                ),
            )

    monkeypatch.setenv("CRUXIBLE_MCP_WORKSPACE_ROOT", str(ws_dir))
    monkeypatch.setattr(handlers, "_get_client", lambda: GovernedClient())
    result = handlers.handle_playbill_next("inst_test", evaluation_time=eval_time.isoformat())
    assert not any(
        item.reason in {"citation_source_unobserved", "citation_drifted"} for item in result.items
    ), result.items
    assert coverage_sources == ["legacy-a"], coverage_sources
    assert reads_at_coverage == ["legacy.md"], reads_at_coverage


def test_handle_playbill_next_binds_one_coordinate_across_head_advance_and_historical_pin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Source listing, coverage, and next stay pinned to one coordinate across concurrent writes."""
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from cruxible_client.authoring.workspace import observe_next_workspace_with_coverage
    from cruxible_client.contracts.projection import AcceptedCoordinate
    from cruxible_client.contracts.sources import (
        RemoteSourceSpec,
        SourceListItem,
        SourceListResponse,
        WorkspaceSourceSpec,
    )
    from cruxible_client.contracts.write import (
        SetChange,
        WriteRequest,
        WriteSourceRegistration,
    )
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.discovery.coverage import service_resolve_playbill_coverage
    from cruxible_core.service.discovery.next import (
        NextRequest,
        NextWorkspaceObservation,
        service_playbill_next,
    )
    from cruxible_core.service.discovery.source_reads import (
        list_registered_sources,
        list_unregistered_cited_source_ids,
    )
    from cruxible_core.service.read_refusals import resolve_read_coordinate
    from tests.test_sources.test_next_source_semantics import (
        KIND,
        _caller,
        _seed_family_admitting_world,
        _whole_file_obs,
    )

    eval_time = datetime.now(UTC)
    inst_dir = tmp_path / "inst"
    inst_dir.mkdir()
    instance, keys = _seed_family_admitting_world(inst_dir)
    ws_dir = tmp_path / "ws"
    (ws_dir / ".cruxible").mkdir(parents=True)
    (ws_dir / "docs").mkdir(parents=True)
    body_a = b"alpha file body\n"
    body_b = b"beta file body\n"
    body_leg = b"legacy file body\n"
    (ws_dir / "docs" / "a.md").write_bytes(body_a)
    (ws_dir / "docs" / "b.md").write_bytes(body_b)
    (ws_dir / "docs" / "legacy.md").write_bytes(body_leg)
    (ws_dir / ".cruxible" / "files.yaml").write_text(
        "format: cruxible-sources-v1\n"
        "sources:\n"
        "  ws-a:\n"
        "    class: workspace\n"
        "    path: docs/a.md\n"
        "  ws-b:\n"
        "    class: workspace\n"
        "    path: docs/b.md\n"
        "  legacy-a:\n"
        "    class: workspace\n"
        "    path: docs/legacy.md\n"
    )

    # Gen A: ws-a (governed workspace) + legacy-a (unregistered legacy citation).
    out_a = service_playbill_write(
        instance,
        request=WriteRequest(
            changes=(
                SetChange(
                    subject=f"{KIND}/sa",
                    field="title",
                    value="A",
                    evidence=_whole_file_obs("ws-a", body_a),
                ),
                SetChange(
                    subject=f"{KIND}/sl",
                    field="title",
                    value="L",
                    evidence=_whole_file_obs("legacy-a", body_leg),
                ),
            ),
            sources=(
                WriteSourceRegistration(
                    source_id="ws-a",
                    spec=WorkspaceSourceSpec(root="default", path="docs/a.md"),
                ),
            ),
            because="seed gen A",
        ),
        caller=_caller(keys),
    )
    assert out_a.status == "accepted", out_a
    coord_a = AcceptedCoordinate.from_internal(instance.accepted_coordinate())

    advanced = False
    recorded_coords: list[tuple[str, str | None]] = []

    def _advance_head_to_gen_b() -> None:
        nonlocal advanced
        if advanced:
            return
        advanced = True
        out_b = service_playbill_write(
            instance,
            request=WriteRequest(
                changes=(
                    SetChange(
                        subject=f"{KIND}/sb",
                        field="title",
                        value="B",
                        evidence=_whole_file_obs("ws-b", body_b),
                    ),
                ),
                sources=(
                    WriteSourceRegistration(
                        source_id="ws-b",
                        spec=WorkspaceSourceSpec(root="default", path="docs/b.md"),
                    ),
                    WriteSourceRegistration(
                        source_id="legacy-a",
                        spec=RemoteSourceSpec(
                            uri="https://example.com/legacy-a", provider="web.fetch"
                        ),
                    ),
                ),
                because="concurrent head advance adding ws-b and reclassifying legacy-a",
            ),
            caller=_caller(keys),
        )
        assert out_b.status == "accepted", out_b

    class PinnedAdvancingClient:
        def head(self, _instance_id: str, *, at: Any = None) -> Any:
            coord = resolve_read_coordinate(instance, at=at)
            return SimpleNamespace(coordinate=AcceptedCoordinate.from_internal(coord))

        def list_sources(
            self,
            _instance_id: str,
            *,
            source_class: Any = None,
            include_retired: bool = False,
            cited_only: bool = False,
            after: str | None = None,
            limit: int = 200,
            at: str | None = None,
        ) -> SourceListResponse:
            recorded_coords.append(("list_sources", at))
            coord = resolve_read_coordinate(instance, at=at)
            rows, next_cursor = list_registered_sources(
                instance,
                coord,
                source_class=source_class,
                include_retired=include_retired,
                cited_only=cited_only,
                after=after,
                limit=limit,
            )
            unregistered = (
                list_unregistered_cited_source_ids(instance, coord)
                if cited_only and after is None and source_class in (None, "workspace")
                else ()
            )
            # Advance head right after listing returns (before coverage/next run).
            _advance_head_to_gen_b()
            return SourceListResponse(
                git_oid=coord.git_oid,
                items=tuple(
                    SourceListItem(source=src, artifact_digest=digest) for src, digest in rows
                ),
                next_cursor=next_cursor,
                unregistered_cited_ids=unregistered,
            )

        def resolve_coverage(self, _instance_id: str, **kwargs: Any) -> Any:
            from cruxible_core.coverage.adapter import WorkingSourceObservation

            req_at = kwargs.get("at")
            at_oid = (
                req_at.git_oid
                if hasattr(req_at, "git_oid")
                else req_at.get("git_oid")
                if isinstance(req_at, dict)
                else req_at
            )
            recorded_coords.append(("resolve_coverage", at_oid))
            obs = [WorkingSourceObservation.model_validate(item) for item in kwargs["observations"]]
            at_coord = (
                AcceptedCoordinate.from_internal(resolve_read_coordinate(instance, at=at_oid))
                if at_oid is not None
                else None
            )
            result = service_resolve_playbill_coverage(
                instance,
                instance_id="inst_test",
                observations=obs,
                at=at_coord,
                only_observed_sources=bool(kwargs.get("only_observed_sources", False)),
            )
            return SimpleNamespace(
                coordinate=result.at,
                result=result.model_dump(mode="json"),
                observation_receipt=None,
            )

        def next(self, _instance_id: str, **kwargs: Any) -> Any:
            req_at = kwargs.get("at")
            at_oid = req_at.git_oid if hasattr(req_at, "git_oid") else req_at
            recorded_coords.append(("next", at_oid))
            at_coord = (
                AcceptedCoordinate.from_internal(resolve_read_coordinate(instance, at=at_oid))
                if at_oid is not None
                else None
            )
            return service_playbill_next(
                instance,
                request=NextRequest(
                    evaluation_time=eval_time,
                    at=at_coord,
                    access_profile=kwargs["access_profile"],
                    workspace_observation=NextWorkspaceObservation.model_validate(
                        kwargs["workspace_observation"]
                    ),
                ),
            )

    # 1. Head advances right after list_sources: handler pins head -> list_sources -> coverage
    #    -> next all to coord_a, so existing ws-b.md is NEVER reported gone.
    monkeypatch.setenv("CRUXIBLE_MCP_WORKSPACE_ROOT", str(ws_dir))
    monkeypatch.setattr(handlers, "_get_client", lambda: PinnedAdvancingClient())
    result = handlers.handle_playbill_next("inst_test", evaluation_time=eval_time.isoformat())
    assert advanced is True
    assert recorded_coords == [
        ("list_sources", coord_a.git_oid),
        ("resolve_coverage", coord_a.git_oid),
        ("next", coord_a.git_oid),
    ], recorded_coords
    assert not any(
        item.reason in {"citation_source_unobserved", "citation_drifted"} for item in result.items
    ), result.items

    # 2. Pinned historical read at coord_a after head moved to gen B (where legacy-a is remote):
    #    must still list at coord_a and preserve legacy-a!
    recorded_coords.clear()
    hist_obs, hist_coord = observe_next_workspace_with_coverage(
        PinnedAdvancingClient(),  # type: ignore[arg-type]
        "inst_test",
        ws_dir,
        coordinate=coord_a,
    )
    assert hist_coord == coord_a
    assert recorded_coords == [
        ("list_sources", coord_a.git_oid),
        ("resolve_coverage", coord_a.git_oid),
    ], recorded_coords
    hist_ids = {item["source_id"] for item in hist_obs["source_observations"]}  # type: ignore[index]
    assert hist_ids == {"legacy-a", "ws-a"}, hist_ids
