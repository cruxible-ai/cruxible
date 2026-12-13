"""Digest-pinned acceptance-law registry for Cruxible candidates.

One installed law per artifact tag: the revision this release judges with.
A generation that recorded any other law coordinate cannot be reproduced and
refuses (``require_historical``), as does a forged coordinate.
"""

from __future__ import annotations

from dataclasses import dataclass

from cruxible_client.contracts.canonical import AcceptanceLawDigest, typed_digest
from cruxible_client.contracts.errors import ProposalIntegrityError
from cruxible_client.contracts.governance import AcceptanceLawCoordinate

DOCUMENT_LAW_IDENTIFIER = "playbill.document.v1"
APPROVAL_POLICY_LAW_IDENTIFIER = "playbill.approval-policy.v1"
PROCEDURE_RUNTIME_POLICY_LAW_IDENTIFIER = "playbill.procedure-runtime-policy.v1"
CLAIM_TYPE_LAW_IDENTIFIER = "cruxible.claim-type.v10"
CLAIM_LAW_IDENTIFIER = "playbill.claim.v4"
CLAIM_EVIDENCE_LAW_IDENTIFIER = "cruxible.claim-evidence.v1"
CAPTURE_CONTRACT_LAW_IDENTIFIER = "playbill.capture-contract.v1"
PROVIDER_LAW_IDENTIFIER = "playbill.provider.v1"
PROVIDER_LAW_V2_IDENTIFIER = "playbill.provider.v2"
PROCEDURE_MANDATE_LAW_IDENTIFIER = "playbill.procedure-mandate.v1"
EXHAUST_PROMOTION_LAW_IDENTIFIER = "playbill.exhaust-promotion.v1"
PRINCIPAL_LIFECYCLE_LAW_IDENTIFIER = "playbill.principal-lifecycle.v1"
SUBJECT_LAW_IDENTIFIER = "playbill.subject.v1"


def _document_law_coordinate(semantic_revision: int = 4) -> AcceptanceLawCoordinate:
    """Return the reviewed semantic coordinate for the v1 Document law.

    The revision is deliberately explicit rather than derived from Python source
    bytes. Revision 4 (doc-backlinks) closes the indexed link vocabulary: an
    ``about``/``guides`` link must name the right kind of artifact, live in the
    candidate. Revision 3 is retained for exact replay of receipts recorded
    under it, judged without those link rules.
    """

    digest = typed_digest(
        AcceptanceLawDigest,
        "playbill-law-v1",
        {
            "identifier": DOCUMENT_LAW_IDENTIFIER,
            "artifact_tag": "playbill-document-v1",
            "semantic_revision": semantic_revision,
        },
    )
    return AcceptanceLawCoordinate(
        identifier=DOCUMENT_LAW_IDENTIFIER,
        digest=digest.tagged,
    )


DOCUMENT_LAW = _document_law_coordinate()
#: The Document law before the closed link vocabulary: replay only.
DOCUMENT_LAW_V3 = _document_law_coordinate(3)


def _principal_lifecycle_law_coordinate(
    semantic_revision: int = 7,
) -> AcceptanceLawCoordinate:
    return AcceptanceLawCoordinate(
        identifier=PRINCIPAL_LIFECYCLE_LAW_IDENTIFIER,
        digest=typed_digest(
            AcceptanceLawDigest,
            "playbill-law-v1",
            {
                "identifier": PRINCIPAL_LIFECYCLE_LAW_IDENTIFIER,
                "artifact_tag": "playbill-principal-v1",
                "semantic_revision": semantic_revision,
            },
        ).tagged,
    )


PRINCIPAL_LIFECYCLE_LAW = _principal_lifecycle_law_coordinate()
#: The Principal lifecycle law before WebAuthn ES256 and governed daemon rotation: replay only.
PRINCIPAL_LIFECYCLE_LAW_V6 = _principal_lifecycle_law_coordinate(6)


def _subject_law_coordinate() -> AcceptanceLawCoordinate:
    return AcceptanceLawCoordinate(
        identifier=SUBJECT_LAW_IDENTIFIER,
        digest=typed_digest(
            AcceptanceLawDigest,
            "playbill-law-v1",
            {
                "identifier": SUBJECT_LAW_IDENTIFIER,
                "artifact_tag": "playbill-subject-v1",
                "semantic_revision": 3,
            },
        ).tagged,
    )


SUBJECT_LAW = _subject_law_coordinate()


def _capture_contract_law_coordinate(semantic_revision: int) -> AcceptanceLawCoordinate:
    return AcceptanceLawCoordinate(
        identifier=CAPTURE_CONTRACT_LAW_IDENTIFIER,
        digest=typed_digest(
            AcceptanceLawDigest,
            "playbill-law-v1",
            {
                "identifier": CAPTURE_CONTRACT_LAW_IDENTIFIER,
                "artifact_tag": "playbill-capture-contract-v1",
                "semantic_revision": semantic_revision,
            },
        ).tagged,
    )


# Revision 4: a live successor must be compatible with its predecessor (a
# breaking change is a new contract identity), revival is refused, retirement is
# its own transition, and a contract that live ClaimType evidence rules or
# ResolutionContract windows name cannot move without them.
CAPTURE_CONTRACT_LAW_REVISION_4 = _capture_contract_law_coordinate(4)


def _artifact_law_coordinate(
    identifier: str,
    artifact_tag: str,
    *,
    semantic_revision: int = 2,
) -> AcceptanceLawCoordinate:
    """Name one artifact law at the revision of its meaning.

    The revision is part of the digest, so a law that starts refusing something
    it used to accept must move it: accepted artifacts pin the digest their
    acceptance was judged under, and leaving it still would let one digest stand
    for two different laws.
    """

    return AcceptanceLawCoordinate(
        identifier=identifier,
        digest=typed_digest(
            AcceptanceLawDigest,
            "playbill-law-v1",
            {
                "identifier": identifier,
                "artifact_tag": artifact_tag,
                "semantic_revision": semantic_revision,
            },
        ).tagged,
    )


APPROVAL_POLICY_LAW = _artifact_law_coordinate(
    APPROVAL_POLICY_LAW_IDENTIFIER,
    "playbill-approval-policy-v1",
    semantic_revision=1,
)
PROCEDURE_RUNTIME_POLICY_LAW = _artifact_law_coordinate(
    PROCEDURE_RUNTIME_POLICY_LAW_IDENTIFIER,
    "playbill-procedure-runtime-policy-v1",
    semantic_revision=1,
)
# The one Claim law, for live Claims and attributed retirements alike. A live
# Claim: a key Claim core writes with its Subject's creation is covered by the
# creation, a revision that keeps its statement may replace a citation with one
# of the text it rests on now (same role, origin and CaptureContract; own words
# once located by a second Capture collapse into one located own-words Capture
# of the same file), and a ``none`` type's origin-only evidence needs no current
# replay. An attributed retirement: it may name the Subject version it was accepted about while that
# Subject is retired or succeeded, and keeps the retired ClaimType shape
# exemption. Capture-contract pins are provenance throughout.
CLAIM_LAW = _artifact_law_coordinate(
    CLAIM_LAW_IDENTIFIER,
    "playbill-claim-v4",
    semantic_revision=3,
)
CLAIM_EVIDENCE_LAW = _artifact_law_coordinate(
    CLAIM_EVIDENCE_LAW_IDENTIFIER,
    "cruxible-claim-evidence-v1",
    semantic_revision=1,
)
# The one ClaimType law: a default role must be permitted and never derivation,
# a declared evidence requirement must be satisfiable by the type's rules, and
# an inverse must name a unit (never exact content), evidence rules the type
# declares that admit evidence and, keyed by object_key, a key of every object
# SubjectKind; succession names the exact live predecessor and changes it.
CLAIM_TYPE_LAW = _artifact_law_coordinate(
    CLAIM_TYPE_LAW_IDENTIFIER,
    "cruxible-claim-type-v11",
    semantic_revision=1,
)
PROVIDER_LAW = _artifact_law_coordinate(
    PROVIDER_LAW_IDENTIFIER,
    "playbill-provider-v1",
    semantic_revision=3,
)
PROVIDER_LAW_V2 = _artifact_law_coordinate(
    PROVIDER_LAW_V2_IDENTIFIER,
    "playbill-provider-v2",
    semantic_revision=1,
)
PROCEDURE_MANDATE_LAW = _artifact_law_coordinate(
    PROCEDURE_MANDATE_LAW_IDENTIFIER,
    "playbill-procedure-mandate-v1",
    semantic_revision=1,
)
EXHAUST_PROMOTION_LAW = _artifact_law_coordinate(
    EXHAUST_PROMOTION_LAW_IDENTIFIER,
    "playbill-exhaust-promotion-v1",
    semantic_revision=3,
)


@dataclass(frozen=True)
class InstalledAcceptanceLaw:
    """The one installed evaluator coordinate for an artifact tag."""

    coordinate: AcceptanceLawCoordinate
    artifact_kind: str
    artifact_tag: str


class AcceptanceLawRegistry:
    """Closed registry; callers cannot substitute a law by label."""

    def __init__(
        self,
        laws: tuple[InstalledAcceptanceLaw, ...],
        *,
        historical: tuple[InstalledAcceptanceLaw, ...] = (),
    ) -> None:
        self._by_coordinate: dict[tuple[str, str], InstalledAcceptanceLaw] = {}
        self._current_by_tag: dict[str, InstalledAcceptanceLaw] = {}
        #: Superseded coordinates kept for exact replay of the receipts they
        #: recorded; never resolved for a new member.
        self._historical: dict[tuple[str, str], InstalledAcceptanceLaw] = {}
        for law in historical:
            key = (law.coordinate.identifier, law.coordinate.digest)
            if key in self._historical:
                raise ValueError("duplicate historical acceptance-law coordinate")
            self._historical[key] = law
        for law in laws:
            key = (law.coordinate.identifier, law.coordinate.digest)
            if key in self._by_coordinate:
                raise ValueError("duplicate installed acceptance-law coordinate")
            if law.artifact_tag in self._current_by_tag:
                raise ValueError("multiple acceptance laws for one artifact tag")
            self._by_coordinate[key] = law
            self._current_by_tag[law.artifact_tag] = law

    def resolve_member(self, *, artifact_tag: str) -> InstalledAcceptanceLaw:
        """Resolve from accepted/candidate artifact state, never caller selection."""

        try:
            return self._current_by_tag[artifact_tag]
        except KeyError as exc:
            raise ProposalIntegrityError(
                f"no acceptance law is registered for artifact tag {artifact_tag!r}"
            ) from exc

    def require_historical(
        self,
        *,
        identifier: str,
        digest: str,
    ) -> InstalledAcceptanceLaw:
        """Require the exact recorded evaluator during settlement or recovery."""

        try:
            key = (identifier, digest)
            return self._by_coordinate[key] if key in self._by_coordinate else self._historical[key]
        except KeyError as exc:
            raise ProposalIntegrityError(
                f"acceptance law cannot be reproduced at its recorded digest: {identifier}@{digest}"
            ) from exc


DOCUMENT_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=DOCUMENT_LAW,
    artifact_kind="document",
    artifact_tag="playbill-document-v1",
)
DOCUMENT_V3_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=DOCUMENT_LAW_V3,
    artifact_kind="document",
    artifact_tag="playbill-document-v1",
)
APPROVAL_POLICY_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=APPROVAL_POLICY_LAW,
    artifact_kind="approval-policy",
    artifact_tag="playbill-approval-policy-v1",
)
PROCEDURE_RUNTIME_POLICY_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=PROCEDURE_RUNTIME_POLICY_LAW,
    artifact_kind="procedure-runtime-policy",
    artifact_tag="playbill-procedure-runtime-policy-v1",
)
PRINCIPAL_LIFECYCLE_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=PRINCIPAL_LIFECYCLE_LAW,
    artifact_kind="principal-lifecycle",
    artifact_tag="playbill-principal-v1",
)
PRINCIPAL_LIFECYCLE_V6_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=PRINCIPAL_LIFECYCLE_LAW_V6,
    artifact_kind="principal-lifecycle",
    artifact_tag="playbill-principal-v1",
)
SUBJECT_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=SUBJECT_LAW,
    artifact_kind="subject",
    artifact_tag="playbill-subject-v1",
)
CLAIM_TYPE_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=CLAIM_TYPE_LAW,
    artifact_kind="claim-type",
    artifact_tag="cruxible-claim-type-v11",
)
CAPTURE_CONTRACT_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=CAPTURE_CONTRACT_LAW_REVISION_4,
    artifact_kind="capture-contract",
    artifact_tag="playbill-capture-contract-v1",
)
LIGHT_CAPTURE_CONTRACT_LAW = InstalledAcceptanceLaw(
    coordinate=AcceptanceLawCoordinate(
        identifier="cruxible.capture-contract.v2",
        digest=typed_digest(
            AcceptanceLawDigest,
            "playbill-law-v1",
            {
                "identifier": "cruxible.capture-contract.v2",
                "artifact_tag": "cruxible-capture-contract-v2",
                "semantic_revision": 1,
            },
        ).tagged,
    ),
    artifact_kind="capture-contract",
    artifact_tag="cruxible-capture-contract-v2",
)
CLAIM_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=CLAIM_LAW,
    artifact_kind="claim",
    artifact_tag="playbill-claim-v4",
)
PROVIDER_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=PROVIDER_LAW,
    artifact_kind="provider",
    artifact_tag="playbill-provider-v1",
)
PROVIDER_V2_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=PROVIDER_LAW_V2,
    artifact_kind="provider",
    artifact_tag="playbill-provider-v2",
)
PROCEDURE_MANDATE_V2_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=_artifact_law_coordinate(
        "playbill.procedure-mandate.v2", "playbill-procedure-mandate-v2", semantic_revision=1
    ),
    artifact_kind="procedure-mandate",
    artifact_tag="playbill-procedure-mandate-v2",
)
#: A Mandate pins one exact Line (ruling C3).
PROCEDURE_MANDATE_V3_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=_artifact_law_coordinate(
        "cruxible.procedure-mandate.v3", "cruxible-procedure-mandate-v3", semantic_revision=1
    ),
    artifact_kind="procedure-mandate",
    artifact_tag="cruxible-procedure-mandate-v3",
)
#: A Mandate grants authority within the Procedure's hard caps; the Line owns
#: the operating budget, so no Mandate carries a resource ceiling (B4-0).
PROCEDURE_MANDATE_V4_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=_artifact_law_coordinate(
        "cruxible.procedure-mandate.v4", "cruxible-procedure-mandate-v4", semantic_revision=1
    ),
    artifact_kind="procedure-mandate",
    artifact_tag="cruxible-procedure-mandate-v4",
)
PROCEDURE_MANDATE_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=PROCEDURE_MANDATE_LAW,
    artifact_kind="procedure-mandate",
    artifact_tag="playbill-procedure-mandate-v1",
)
EXHAUST_PROMOTION_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=EXHAUST_PROMOTION_LAW,
    artifact_kind="exhaust-promotion",
    artifact_tag="playbill-exhaust-promotion-v1",
)
ATTESTATION_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=_artifact_law_coordinate(
        "cruxible.accepted-claim-attestation.v1",
        "playbill-claim-attestation-envelope-v2",
        semantic_revision=1,
    ),
    artifact_kind="attestation",
    artifact_tag="playbill-claim-attestation-envelope-v2",
)

#: A workspace section linked ``about`` Subjects (contracts/notes.py): a link,
#: never a Claim; its Capture is the section's observed body.
NOTE_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=_artifact_law_coordinate(
        "cruxible.note.v1", "playbill-note-v1", semantic_revision=1
    ),
    artifact_kind="note",
    artifact_tag="playbill-note-v1",
)

#: An ordered list of Trigger targets (contracts/runbooks.py, D-R36): every
#: Line it names live and event-free, every action registered.
RUNBOOK_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=_artifact_law_coordinate(
        "cruxible.runbook.v1", "cruxible-runbook-v1", semantic_revision=1
    ),
    artifact_kind="runbook",
    artifact_tag="cruxible-runbook-v1",
)

#: A governed evidence source registration (`sources/<source_id>.json`):
#: workspace locator, remote URI, or static universal-CAS snapshot.
SOURCE_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=_artifact_law_coordinate(
        "cruxible.source.v1", "cruxible-source-v1", semantic_revision=1
    ),
    artifact_kind="source",
    artifact_tag="cruxible-source-v1",
)


# A Line with no embedded trigger. Retiring it, or changing the event it
# accepts, cannot strand live Triggers aimed at it: they move in the same set.
LINE_V6_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=_artifact_law_coordinate(
        "playbill.line.v6", "playbill-line-v6", semantic_revision=1
    ),
    artifact_kind="line",
    artifact_tag="playbill-line-v6",
)
# A SubjectKind declares how Subjects of one kind are identified: by key parts
# (each a key ClaimType -- live, literal, one-valued, about that kind only --
# and a pinned identity normalizer from the fixed core set) or by minted ids.
# A retired SubjectKind is never revived.
SUBJECT_KIND_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=_artifact_law_coordinate(
        "cruxible.subject-kind.v2", "cruxible-subject-kind-v2", semantic_revision=1
    ),
    artifact_kind="subject-kind",
    artifact_tag="cruxible-subject-kind-v2",
)
# A Contract is one immutable data shape: a version never changes, a successor
# names its predecessor's digest, and every nested Contract pin resolves exactly.
CONTRACT_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=_artifact_law_coordinate(
        "cruxible.contract.v1", "cruxible-contract-v1", semantic_revision=1
    ),
    artifact_kind="contract",
    artifact_tag="cruxible-contract-v1",
)
# A Capability is one immutable, versioned kind of call (contracts/capabilities.py):
# a version never changes, a successor names its predecessor's digest and keeps
# its effect, both Contract pins resolve exactly, and ``workspace.`` names are
# only those core's builtin serves.
CAPABILITY_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=_artifact_law_coordinate(
        "cruxible.capability.v1", "cruxible-capability-v1", semantic_revision=1
    ),
    artifact_kind="capability",
    artifact_tag="cruxible-capability-v1",
)
RESOLUTION_CONTRACT_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=_artifact_law_coordinate(
        "cruxible.resolution-contract.v1", "playbill-resolution-contract-v1", semantic_revision=1
    ),
    artifact_kind="resolution-contract",
    artifact_tag="playbill-resolution-contract-v1",
)


PROVIDER_V3_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=_artifact_law_coordinate(
        "playbill.provider.v3", "playbill-provider-v3", semantic_revision=1
    ),
    artifact_kind="provider",
    artifact_tag="playbill-provider-v3",
)
# One provider build per artifact: a build is added beside
# the other builds of its name and never replaced; a contract registration is
# added beside the other contracts of its interface id and never replaced.
PROVIDER_BUILD_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=_artifact_law_coordinate(
        "cruxible.provider.v4", "cruxible-provider-v4", semantic_revision=1
    ),
    artifact_kind="provider",
    artifact_tag="cruxible-provider-v4",
)


NAMED_REFERENCE_FORMATS = {
    "capture-contract": "cruxible-capture-contract-v4",
    "procedure": "cruxible-procedure-v4",
    "query-definition": "cruxible-query-definition-v3",
    "trigger": "cruxible-trigger-v2",
    "line": "cruxible-line-v8",
    "provider": "cruxible-provider-v6",
}
NAMED_REFERENCE_LAWS = tuple(
    InstalledAcceptanceLaw(
        coordinate=_artifact_law_coordinate(f"cruxible.{kind}.named.v1", tag, semantic_revision=1),
        artifact_kind=kind,
        artifact_tag=tag,
    )
    for kind, tag in NAMED_REFERENCE_FORMATS.items()
)

# Public names refer to the one current named-law entry for each v3 tag.
LIGHT_PROCEDURE_LAW = next(law for law in NAMED_REFERENCE_LAWS if law.artifact_kind == "procedure")
QUERY_DEFINITION_V3_ACCEPTANCE_LAW = next(
    law for law in NAMED_REFERENCE_LAWS if law.artifact_kind == "query-definition"
)
# A QueryDefinition that shifts ``now`` (``now - 3d``). Same law as v3 over a
# format that also holds the offset; a definition without one stays v3.
QUERY_DEFINITION_V4_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=_artifact_law_coordinate(
        "cruxible.query-definition.v4", "cruxible-query-definition-v4", semantic_revision=1
    ),
    artifact_kind="query-definition",
    artifact_tag="cruxible-query-definition-v4",
)
# A Provider build declaring operation secret slots. Builds without secret slots stay v6.
PROVIDER_V7_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=_artifact_law_coordinate(
        "cruxible.provider.v7", "cruxible-provider-v7", semantic_revision=1
    ),
    artifact_kind="provider",
    artifact_tag="cruxible-provider-v7",
)
# A Line binding provider operation secret slots. Lines without secret bindings stay v8.
LINE_V9_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=_artifact_law_coordinate(
        "cruxible.line.v9", "cruxible-line-v9", semantic_revision=1
    ),
    artifact_kind="line",
    artifact_tag="cruxible-line-v9",
)
#: Formats a kind admits for a new artifact beside its NAMED_REFERENCE_FORMATS
#: entry: each is written only for content the named format cannot hold.
NAMED_REFERENCE_SUCCESSOR_FORMATS: dict[str, frozenset[str]] = {
    "query-definition": frozenset({"cruxible-query-definition-v4"}),
    "provider": frozenset({"cruxible-provider-v7"}),
    "line": frozenset({"cruxible-line-v9"}),
}

#: A governed move of the accepted head to another installed compiler along one
#: explicit forward edge (``compiler/upgrades.py``): the whole proposal, signed
#: by an ordinary principal, bound to the exact base it moves.
COMPILER_UPGRADE_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=_artifact_law_coordinate(
        "cruxible.compiler-upgrade.v1", "playbill-compiler-upgrade-v1", semantic_revision=1
    ),
    artifact_kind="compiler-upgrade",
    artifact_tag="playbill-compiler-upgrade-v1",
)

NAMED_PROVIDER_IDENTITY_LAW = InstalledAcceptanceLaw(
    coordinate=_artifact_law_coordinate(
        "cruxible.provider-identity.v3", "cruxible-provider-identity-v3", semantic_revision=1
    ),
    artifact_kind="provider",
    artifact_tag="cruxible-provider-identity-v3",
)

CLAIM_EVIDENCE_ACCEPTANCE_LAW = InstalledAcceptanceLaw(
    coordinate=CLAIM_EVIDENCE_LAW,
    artifact_kind="claim-evidence",
    artifact_tag="cruxible-claim-evidence-v1",
)

ACCEPTANCE_LAWS = AcceptanceLawRegistry(
    (
        *NAMED_REFERENCE_LAWS,
        QUERY_DEFINITION_V4_ACCEPTANCE_LAW,
        PROVIDER_V7_ACCEPTANCE_LAW,
        LINE_V9_ACCEPTANCE_LAW,
        NAMED_PROVIDER_IDENTITY_LAW,
        LIGHT_CAPTURE_CONTRACT_LAW,
        PROVIDER_V3_ACCEPTANCE_LAW,
        PROVIDER_BUILD_ACCEPTANCE_LAW,
        APPROVAL_POLICY_ACCEPTANCE_LAW,
        PROCEDURE_RUNTIME_POLICY_ACCEPTANCE_LAW,
        CAPTURE_CONTRACT_ACCEPTANCE_LAW,
        ATTESTATION_ACCEPTANCE_LAW,
        NOTE_ACCEPTANCE_LAW,
        RUNBOOK_ACCEPTANCE_LAW,
        SOURCE_ACCEPTANCE_LAW,
        RESOLUTION_CONTRACT_ACCEPTANCE_LAW,
        CLAIM_ACCEPTANCE_LAW,
        CLAIM_EVIDENCE_ACCEPTANCE_LAW,
        CLAIM_TYPE_ACCEPTANCE_LAW,
        DOCUMENT_ACCEPTANCE_LAW,
        EXHAUST_PROMOTION_ACCEPTANCE_LAW,
        PRINCIPAL_LIFECYCLE_ACCEPTANCE_LAW,
        LINE_V6_ACCEPTANCE_LAW,
        SUBJECT_KIND_ACCEPTANCE_LAW,
        CONTRACT_ACCEPTANCE_LAW,
        CAPABILITY_ACCEPTANCE_LAW,
        PROVIDER_ACCEPTANCE_LAW,
        PROVIDER_V2_ACCEPTANCE_LAW,
        PROCEDURE_MANDATE_ACCEPTANCE_LAW,
        PROCEDURE_MANDATE_V2_ACCEPTANCE_LAW,
        PROCEDURE_MANDATE_V3_ACCEPTANCE_LAW,
        PROCEDURE_MANDATE_V4_ACCEPTANCE_LAW,
        SUBJECT_ACCEPTANCE_LAW,
        COMPILER_UPGRADE_ACCEPTANCE_LAW,
    ),
    historical=(DOCUMENT_V3_ACCEPTANCE_LAW, PRINCIPAL_LIFECYCLE_V6_ACCEPTANCE_LAW),
)


__all__ = [
    "AcceptanceLawRegistry",
    "InstalledAcceptanceLaw",
]
