"""Client-only Claim -> reviewed approval -> acceptance -> drift -> repair demo.

Run only in a disposable, initialized instance with an empty demo namespace and
an operator-provisioned reviewer signer. The CLI prompts before each approval
and before each acceptance. Server initialization and key provisioning are
operator responsibilities; this program never creates or discovers keys.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, ClassVar

from cruxible_client import Cruxible, Field, Subject, cite
from cruxible_client.advanced import (
    Duration,
    LocalEd25519ApprovalSigner,
    ReviewedProposal,
)
from cruxible_client.authoring.sdk import ClaimView
from cruxible_client.authoring.signing import ApprovalSigner

SUBJECT = "sdk.demo/patch-sla"
PREDICATE = "sdk.demo.patch_sla"
SOURCE = "corpus.sdk-demo"


class DemoItem(Subject):
    kind: ClassVar[str] = "sdk.demo"
    slug: Annotated[str, Field(key=True)]
    patch_sla: Annotated[int, Field(role="normative", permitted_roles=("normative",))]


def run(
    cx: Cruxible,
    workspace: Path,
    signer: ApprovalSigner,
    *,
    review_decision: Callable[[ReviewedProposal], bool],
    accept_decision: Callable[[str], bool],
) -> dict[str, object]:
    """Callbacks make review and activation decisions explicit to the consumer."""
    source = workspace / "sdk-demo.md"
    catalog = workspace / ".cruxible" / "files.yaml"
    if source.exists() or catalog.exists():
        raise ValueError("Use a fresh disposable workspace; demo source/catalog already exists")
    catalog.parent.mkdir(parents=True, exist_ok=True)
    catalog.write_text(
        "tag: playbill-source-catalog-v1\ncatalog_kind: portable\nentries:\n"
        f"  - name: {SOURCE}\n    locator: sdk-demo.md\n"
        "    document_id: sdk-demo\n    document_kind: runbook\n"
        "    title: SDK demo\n    media_type: text/markdown\n"
        "    governance_scope: [Document:sdk-demo]\n",
        encoding="utf-8",
    )
    source.write_text("Patch within forty-eight hours.\n", encoding="utf-8")

    def settle(proposal_id: str | None) -> ClaimView:
        if proposal_id is None:
            raise ValueError("Submission did not produce a proposal")
        proposal = cx.proposal(proposal_id)
        reviewed = proposal.review()
        if not review_decision(reviewed):
            raise RuntimeError(f"Left proposal {proposal_id} pending after review")
        # Hold: acceptance is its own decision below, so the approval signs only.
        proposal.approve(signer=signer, reviewed=reviewed, hold=True)
        if not accept_decision(proposal_id):
            raise RuntimeError(f"Left approved proposal {proposal_id} pending acceptance")
        receipt = cx.activate(proposal_id)
        if receipt.status != "accepted":
            raise RuntimeError(f"Acceptance did not win: {receipt.status}")
        assert receipt.accepted_coordinate is not None
        card = cx.get(SUBJECT)
        assert card.coordinate.model_dump(mode="json") == receipt.accepted_coordinate.model_dump(
            mode="json"
        )
        rows = card.claims(PREDICATE)
        if len(rows) != 1 or rows[0].verdict != "supported":
            raise ValueError("Expected one supported demo contender after acceptance")
        return rows[0]

    with cx.tx(
        because="Name demo items, then state the first deadline.", accept="never"
    ) as opening:
        opening.schema(DemoItem)
        opening.put(
            DemoItem(slug="patch-sla", patch_sla=48),
            cite=cite("sdk-demo.md", anchor="forty-eight hours"),
        )
    assert opening.receipt is not None
    first = settle(opening.receipt.proposal_id)
    cx.audit()  # Free deterministic audit worklist.
    source.write_text("Patch within forty-nine hours.\n", encoding="utf-8")
    drift = cx.next(expiring_within=Duration.days(count=7))
    assert any(row.reason == "citation_drifted" for row in drift.items)
    with cx.tx(
        because="The source deadline changed; revise the same Claim with new evidence.",
        accept="never",
    ) as repair:
        repair.update(
            DemoItem,
            "patch-sla",
            patch_sla=49,
            cite=cite("sdk-demo.md", anchor="forty-nine hours"),
        )
    assert repair.receipt is not None
    repaired = settle(repair.receipt.proposal_id)
    assert repaired.claim_id == first.claim_id and repaired.value == 49
    after = cx.next(expiring_within=Duration.days(count=7))
    assert not any(row.reason == "citation_drifted" for row in after.items)
    return {
        "claim_id": repaired.claim_id,
        "value": repaired.value,
        "verdict": repaired.verdict,
        "revision": repaired.revision,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", required=True)
    parser.add_argument("--instance", required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--signer-id", required=True)
    parser.add_argument("--private-key", type=Path, required=True)
    parser.add_argument("--public-key", required=True)
    parser.add_argument("--forbidden-root", type=Path, action="append", required=True)
    args = parser.parse_args()
    workspace = args.workspace.resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    signer = LocalEd25519ApprovalSigner.open(
        signer_id=args.signer_id,
        private_key_path=args.private_key,
        expected_public_key=args.public_key,
        forbidden_roots=(workspace, *args.forbidden_root),
    )
    cx = Cruxible.connect(target=args.target, instance=args.instance, workspace=workspace)

    def decide(reviewed: ReviewedProposal) -> bool:
        print(reviewed.details.model_dump_json(indent=2))
        return input("Approve this exact reviewed candidate? [yes/no] ") == "yes"

    result = run(
        cx,
        workspace,
        signer,
        review_decision=decide,
        accept_decision=lambda proposal: input(f"Accept {proposal}? [yes/no] ") == "yes",
    )
    print(result)


if __name__ == "__main__":
    main()
