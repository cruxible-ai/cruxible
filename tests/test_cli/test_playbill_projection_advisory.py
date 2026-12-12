"""Client-local projection evidence for proposal review."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from cruxible_client import contracts
from cruxible_core.cli.main import cli

COORDINATE = contracts.AcceptedCoordinate(
    git_oid="1" * 40,
    semantic_root="sha256:" + "2" * 64,
    generation_root="sha256:" + "3" * 64,
    compiler_digest="sha256:" + "4" * 64,
)


@pytest.mark.parametrize("detail", [False, True])
def test_cli_review_sends_bounded_coordinate_bound_projection_observation(
    monkeypatch: pytest.MonkeyPatch,
    detail: bool,
) -> None:
    projection = {
        "tag": "playbill-projection-coverage-observation-v1",
        "coordinate": COORDINATE.model_dump(mode="json"),
        "complete_kinds": ["Procedure"],
        "bindings": [],
    }

    grouped: list[object] = []
    compact_flags: list[tuple[object, object]] = []

    class StubClient:
        def resolve_proposal_selector(
            self, instance_id: str, selector: str
        ) -> contracts.ProposalSelectorResult:
            assert instance_id == "inst_review"
            return contracts.ProposalSelectorResult(
                selector=selector,
                proposal_id=selector,
            )

        def head(self, instance_id: str) -> SimpleNamespace:
            assert instance_id == "inst_review"
            return SimpleNamespace(coordinate=COORDINATE)

        def review_proposal(
            self,
            instance_id: str,
            proposal_id: str,
            **values: object,
        ) -> contracts.ProposalReview | contracts.ProposalReviewSummary:
            assert instance_id == "inst_review"
            assert proposal_id == "sha256:" + "a" * 64
            observation = values["workspace_observation"]
            assert values["detail"] == detail
            grouped.append(values["groups"])
            compact_flags.append(
                (values.get("include_changes", True), values.get("include_blast_radius", True))
            )
            if detail:
                assert isinstance(observation, dict)
                assert "source_observations" not in observation
                assert observation["tag"] == "playbill-review-workspace-observation-v1"
                assert observation["projection_coverage"] == projection
            else:
                assert observation is None
                assert values["include_body"] is None
            if not detail:
                return contracts.ProposalReviewSummary.model_validate(
                    {
                        "proposal_id": proposal_id,
                        "candidate_digest": "sha256:" + "b" * 64,
                        "settlement_base": COORDINATE,
                        "counts": {"created": 1000, "revised": 0, "retired": 0},
                        "subject_kinds": {},
                        "subject_kind_count": 0,
                        "required_tier": "graph_write",
                        "activation_policy": "snapshot",
                        "approval_requirements": [],
                        "findings": [],
                        "finding_count": 0,
                        "groups": [],
                        "group_count": 0,
                    }
                )
            return contracts.ProposalReview(
                proposal_id=proposal_id,
                candidate={},
                candidate_digest="sha256:" + "b" * 64,
                parent_semantic_root="sha256:" + "c" * 64,
                settlement_base=COORDINATE,
                base_oid=COORDINATE.git_oid,
                complete_members=[],
                members=[],
                governance={},
                provenance={},
                attestation_coverage={},
                documents=[],
                redactions=[],
                projection_advisory=contracts.ProjectionAdvisory(
                    unprojected_count=1,
                    artifact_identities=["Procedure:release-guard"],
                    message=(
                        "1 changed artifact has no projection coverage; "
                        "reviewers will see raw JSON only"
                    ),
                ),
            )

    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: StubClient())
    monkeypatch.setattr(
        "cruxible_core.cli.commands.playbill.observe_next_workspace",
        lambda _workspace: {
            "tag": "playbill-next-workspace-observation-v1",
            "source_observations": [{"source_id": "not-yet-enriched"}],
        },
    )
    monkeypatch.setattr(
        "cruxible_core.cli.commands.playbill.observe_projection_coverage",
        lambda _workspace, *, coordinate: projection,
    )

    result = CliRunner().invoke(
        cli,
        [
            "--server-url",
            "https://review.example.test",
            "--instance-id",
            "inst_review",
            "proposal",
            "review",
            "sha256:" + "a" * 64,
            "--json",
            *(["--detail"] if detail else []),
        ],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    if detail:
        advisory = payload["projection_advisory"]
        assert advisory["unprojected_count"] == 1
        assert "reviewers will see raw JSON only" in advisory["message"]
    else:
        assert payload["tag"] == "playbill-proposal-review-summary-v1"
        assert payload["counts"]["created"] == 1000

        text = CliRunner().invoke(
            cli,
            [
                "--server-url",
                "https://review.example.test",
                "--instance-id",
                "inst_review",
                "proposal",
                "review",
                "sha256:" + "a" * 64,
            ],
        )
        assert text.exit_code == 0, text.output
        assert "Changes: 1000 created / 0 revised / 0 retired" in text.output
        assert "Every member's artifact and delta: --detail" in text.output
        # --json defaults to compact summary (no groups, no changes page, blast-radius counts only);
        # --include-groups asks for the grouped rows explicitly.
        with_groups = CliRunner().invoke(
            cli,
            [
                "--server-url",
                "https://review.example.test",
                "--instance-id",
                "inst_review",
                "proposal",
                "review",
                "sha256:" + "a" * 64,
                "--json",
                "--include-groups",
            ],
        )
        assert with_groups.exit_code == 0, with_groups.output
        assert grouped == [False, False, True]
        assert compact_flags == [(False, False), (True, True), (False, False)]
