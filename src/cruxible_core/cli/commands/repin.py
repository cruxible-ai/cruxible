"""CLI command for governed safe classified batch-repin (``cruxible repin``)."""

from __future__ import annotations

from pathlib import Path

import click
from pydantic import ValidationError

from cruxible_client import CruxibleClient
from cruxible_client.contracts.repin import (
    RepinOutcome,
    RepinRequest,
    repin_outcome_lines,
)
from cruxible_core.cli.commands._common import (
    _dispatch_cli,
    _emit_json,
    _require_instance_id,
    json_option,
)
from cruxible_core.cli.handles import (
    echo_human,
    full_ids_option,
    full_ids_requested,
)
from cruxible_core.cli.main import handle_errors
from cruxible_core.cli.payloads import model_field_errors as _model_field_errors


def _emit_repin_outcome(outcome: RepinOutcome, *, output_json: bool) -> None:
    if output_json:
        _emit_json(outcome.model_dump(mode="json"))
    else:
        proposal_id = None if outcome.proposal is None else outcome.proposal.proposal_id
        for text, err in repin_outcome_lines(outcome):
            echo_human(text, digests=(proposal_id,), err=err)
    if outcome.refused:
        raise SystemExit(1)


@click.command("repin")
@click.argument("targets", metavar="[TARGET...]", nargs=-1)
@click.option(
    "--all-unchanged",
    "all_unchanged",
    is_flag=True,
    help=(
        "Select all stale based-on Claims whose upstream changes are proven "
        "meaning-preserving (same canonical value and governed meaning)."
    ),
)
@click.option(
    "--from-upstream",
    "from_upstream",
    default=None,
    metavar="REF",
    help=(
        "Select stale based-on dependents of one upstream Claim ID (CLM-...) "
        "or single-Claim slot (kind/id#field)."
    ),
)
@click.option(
    "--allow-value-changed",
    "allow_value_changed",
    is_flag=True,
    help=(
        "Permit repinning value_changed edges on explicitly named unambiguous "
        "Claim targets (never whole-Subject expansion, --all-unchanged, or --from-upstream)."
    ),
)
@click.option(
    "--because",
    required=True,
    metavar="TEXT",
    help="Why: rationale recorded on the repin change set and each Claim revision.",
)
@click.option(
    "--dry-run",
    "dry_run",
    is_flag=True,
    help="Classify, plan, and preflight the closure without writing anything.",
)
@click.option(
    "--no-accept",
    "no_accept",
    is_flag=True,
    help="Propose only; do not activate even when your tier and policy allow it.",
)
@click.option(
    "--at",
    "at_oid",
    default=None,
    metavar="OID",
    help="Coordinate you read at (12+ hex prefix); refuses if any repin input moved since.",
)
@full_ids_option
@json_option
@handle_errors
def repin(
    targets: tuple[str, ...],
    all_unchanged: bool,
    from_upstream: str | None,
    allow_value_changed: bool,
    because: str,
    dry_run: bool,
    no_accept: bool,
    at_oid: str | None,
    output_json: bool,
) -> None:
    """Re-pin stale based-on Claims onto current upstream versions in one atomic closure.

    TARGET accepts Claim IDs (CLM-...), kind/id#field slots, or whole Subject
    refs for mechanical repins. Preserves complete statement, backing,
    citations, and non-based-on pins without manufacturing a re-observation or
    re-bind. Traverses reverse based-on edges so grandchildren settle in the
    same atomic write (up to 500 Claim revisions).

    Use --all-unchanged to repin every stale Claim whose upstream changes are
    proven meaning-preserving. Upstreams with canonical value or semantic
    changes classify as value_changed and require --allow-value-changed with
    unambiguous Claim targets. Retired, contested, non-supported, or
    unverified upstreams are always refused.
    """
    try:
        request = RepinRequest.model_validate(
            {
                "targets": list(targets),
                "all_stale": all_unchanged,
                "from_upstream": from_upstream,
                "allow_value_changed": allow_value_changed,
                "because": because,
                "dry_run": dry_run,
                "accept": "never" if no_accept else "if_allowed",
                "at": at_oid,
                "surface": "cli",
                "full_ids": full_ids_requested(),
            }
        )
    except ValidationError as exc:
        example = 'cruxible repin --all-unchanged --because "Re-pin unchanged upstreams."'
        raise click.UsageError(
            "; ".join(_model_field_errors(exc)) + f" (example: {example})"
        ) from None

    instance_id = _require_instance_id()

    def _run_repin(client: CruxibleClient) -> RepinOutcome:
        outcome = client.repin(instance_id, request=request)
        if outcome.refused and outcome.required_workspace_sources:
            from cruxible_client.authoring.workspace import observe_next_workspace_with_coverage
            from cruxible_core.cli.commands.read_commands import _local_workspace_root

            ws = _local_workspace_root().workspace_root or Path.cwd().resolve()
            observed, _scanned = observe_next_workspace_with_coverage(
                client,
                instance_id,
                ws,
                only_source_ids=frozenset(outcome.required_workspace_sources),
            )
            effective = request.model_copy(update={"workspace_observation": observed})
            outcome = client.repin(instance_id, request=effective)
        return outcome

    outcome = _dispatch_cli(
        _run_repin,
        lambda: None,
        allow_local=False,
        command_name="cruxible repin",
    )
    assert outcome is not None
    _emit_repin_outcome(outcome, output_json=output_json)
