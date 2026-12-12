"""Shared fake transport for client SDK tests and clean-cut verification."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import cruxible_client
from cruxible_client import Cruxible
from cruxible_client import contracts as api
from cruxible_client.authoring.schema_stub import SCHEMA_HEADER_TAG, schema_vocabulary_digest
from cruxible_client.contracts.projection import AcceptedCoordinate
from tests.support.claim_types import ClaimValueType, claim_type_changes
from tests.test_client._read_fakes import ClaimTypeListing, ClaimTypeRead

_DIGEST = "sha256:" + "1" * 64
_COORDINATE = api.AcceptedCoordinate(
    git_oid="a" * 40,
    semantic_root=_DIGEST,
    generation_root="sha256:" + "2" * 64,
    compiler_digest="sha256:" + "3" * 64,
)
_MOVED_COORDINATE = api.AcceptedCoordinate(
    git_oid="b" * 40,
    semantic_root=_DIGEST,
    generation_root="sha256:" + "2" * 64,
    compiler_digest="sha256:" + "3" * 64,
)

SEVERITY = "sec.vuln.severity"
AFFECTS = "sec.vuln.affects_package"
LANDED_AT = "dev.batch.landed_at"


def _claim_type(
    predicate: str, *, value_type: ClaimValueType | None = None, **overrides: object
) -> ClaimTypeRead:
    envelope: dict[str, Any] = claim_type_changes(
        value_type={"type": "string", "enum": ["high", "low"]}
        if value_type is None
        else value_type,
        artifact_format="cruxible-claim-type-v11",
        identity={"kind": "ClaimType", "name": predicate},
        predicate=predicate,
        allowed_subject_kinds=("sec.vulnerability",),
        cardinality="one",
        permitted_roles=("observation",),
        referent_sensitivity="identity",
        lifecycle={"state": "live"},
    )
    envelope.setdefault("evidence_admission_policy", {})
    envelope.setdefault("admission_policy", {})
    card = overrides.get("cardinality", envelope.get("cardinality", "one"))
    envelope.setdefault(
        "resolution_policy",
        {
            "cardinality": card,
            "eligible_verdicts": ["supported"],
            "selector": "only_contender" if card == "one" else "all_eligible",
        },
    )
    envelope.update(overrides)
    return ClaimTypeRead(
        coordinate=_COORDINATE,
        path=f"claim-types/{predicate}.json",
        predicate=predicate,
        identity=f"ClaimType:{predicate}",
        artifact_digest=_DIGEST,
        envelope=envelope,
    )


def _projection(coordinate: Any) -> AcceptedCoordinate:
    return AcceptedCoordinate.model_validate(coordinate.model_dump(mode="json"))


def _proof_result(
    ref: str, kind: str, proof: Any, coordinate: Any, *, why: str | None = None
) -> Any:
    from cruxible_client.contracts.get_reads import GetCoordinate, GetResult

    coord_obj = (
        _COORDINATE
        if isinstance(coordinate, str) and coordinate == _COORDINATE.git_oid
        else _MOVED_COORDINATE
        if isinstance(coordinate, str) and coordinate == _MOVED_COORDINATE.git_oid
        else _COORDINATE.model_copy(update={"git_oid": coordinate})
        if isinstance(coordinate, str)
        else coordinate
    )
    return GetResult(
        ref=ref,
        kind=kind,  # type: ignore[arg-type]
        detail="why" if why is not None else "proof",
        proof=proof,
        why=None if why is None else {"explained": why},
        coordinate=GetCoordinate(git_oid=coord_obj.git_oid[:12], generation=1),
        accepted_coordinate=api.AcceptedCoordinate.model_validate(
            coord_obj.model_dump(mode="json")
        ),
        evaluation_time=datetime(2026, 9, 7, tzinfo=UTC),
    )


class _WorldClient:
    """A spy over exactly the read verbs the world facade is allowed to use."""

    def __init__(self) -> None:
        self.coordinate = _COORDINATE
        self.subject_list_calls = 0
        self.subject_get_requests: list[Any] = []
        self.subjects = {
            "sec.package/cryptography": "live",
            "sec.vulnerability/cve-2026-69247": "live",
            "dev.batch/p2c": "live",
            "dev.batch/retired_batch": "retired",
        }
        self.subject_spellings: dict[str, str] = {}
        self.claim_type_list_calls = 0
        self.claim_type_coordinates: list[Any] = []
        self.claim_reads: list[str] = []
        self.claim_predicates: dict[str, str] = {}
        self.retired_severity = False
        self.severity_overrides: dict[str, Any] = {}
        self.claim_type_reads: list[str] = []
        self.subject_queries: list[str] = []
        # Replaces the Subject listing's answer, to serve pages a real daemon could.
        self.subject_pages: Any = None
        self.head_reads: list[Any] = []
        self.batch_requests: list[Any] = []
        self.write_requests: list[Any] = []
        # How each kind names a new Subject, as the subject_kinds section lists them.
        self.subject_kinds: list[dict[str, Any]] = [
            {
                "kind": "dev.batch",
                "rule": "keys",
                "keys": ("dev.batch.repo", "dev.batch.number"),
                "uniqueness": "hint",
            },
            {
                "kind": "sec.package",
                "rule": "keys",
                "keys": ("sec.package.name",),
                "uniqueness": "unique",
            },
            {"kind": "sec.vulnerability", "rule": "minted"},
        ]

    def _claim_type_view(
        self, _instance_id: str, predicate: str, *, at: Any = None
    ) -> ClaimTypeRead:
        self.claim_type_reads.append(predicate)
        return _claim_type(predicate)

    def _claim_type_list(self, _instance_id: str, *, at: Any = None) -> ClaimTypeListing:
        self.claim_type_list_calls += 1
        self.claim_type_coordinates.append(at)
        return ClaimTypeListing(
            coordinate=at or self.coordinate,
            claim_types=[
                _claim_type(
                    SEVERITY,
                    lifecycle={"state": "retired" if self.retired_severity else "live"},
                    **self.severity_overrides,
                ),
                _claim_type(AFFECTS, value_type=("sec.package",)),
                _claim_type(
                    LANDED_AT,
                    value_type={"type": "string", "pattern": "^[0-9a-f]{40}$"},
                    allowed_subject_kinds=("dev.batch",),
                ),
            ],
        )

    def _subject_index(self) -> list[tuple[str, str, str]]:
        """Every Subject as (kind, id, lifecycle)."""

        self.subject_list_calls += 1
        return [(*ref.split("/", 1), lifecycle) for ref, lifecycle in self.subjects.items()]

    def _claim_view(self, _instance_id: str, identity: str, **_values: Any) -> Any:
        self.claim_reads.append(identity)
        predicate = self.claim_predicates.get(identity, SEVERITY)
        return api.ClaimViewRecord(
            tag="playbill-claim-read-v2",
            coordinate_kind="canonical",
            coordinate=_values.get("at") or self.coordinate,
            envelope={"identity": identity, "revision": 1},
            admission_evaluation_time="2026-09-07T12:00:00Z",
            statement=api.ClaimStatementCard(
                subject={
                    "artifact_path": "subjects/sec.vulnerability/cve-2026-69247.json",
                    "selector": {"scheme": "artifact-v1", "value": ""},
                },
                predicate=predicate,
                object={"kind": "literal", "value": "high"},
                role="observation",
                qualifier=None,
                lifecycle="live",
            ),
            facts=[
                {
                    "schema_id": "cruxible.claim.statement",
                    "value": {
                        "subject": {
                            "artifact_path": "subjects/sec.vulnerability/cve-2026-69247.json"
                        },
                        "predicate": predicate,
                        "qualifier": None,
                        "role": "observation",
                        "object": {"kind": "literal", "value": "high"},
                    },
                },
                {
                    "schema_id": "cruxible.claim.lifecycle",
                    "value": {"lifecycle": {"state": "live"}},
                },
                {
                    "schema_id": "cruxible.claim.current_verdict",
                    "value": {"verdict": "supported"},
                },
            ],
            admission_accounts=[],
        )

    # -- the read verbs the SDK calls, served from this fake's data ----------

    def head(self, instance_id: str, *, at: Any = None) -> api.Head:
        self.head_reads.append(at)
        coordinate = self.coordinate if at is None else at
        return api.Head(
            instance=instance_id,
            coordinate=_projection(coordinate),
            generation=1,
        )

    def orient(
        self, instance_id: str, *, section: Any = None, at: Any = None, **_values: Any
    ) -> api.OrientResult:
        from cruxible_client.contracts.orient import OrientPredicate, OrientSubjectKind

        if section == "subject_kinds":
            return api.OrientResult(
                instance=instance_id,
                coordinate=_projection(at or self.coordinate),
                generation=1,
                proposed_at=datetime(2026, 9, 7, tzinfo=UTC),
                evaluation_time=datetime(2026, 9, 7, tzinfo=UTC),
                section="subject_kinds",
                subject_kinds=tuple(
                    OrientSubjectKind.model_validate(row) for row in self.subject_kinds
                ),
            )
        assert section == "claim_types"
        listing = self._claim_type_list(instance_id, at=at)
        self._listing = listing
        return api.OrientResult(
            instance=instance_id,
            coordinate=_projection(listing.coordinate),
            generation=1,
            proposed_at=datetime(2026, 9, 7, tzinfo=UTC),
            evaluation_time=datetime(2026, 9, 7, tzinfo=UTC),
            section="claim_types",
            claim_types=tuple(
                OrientPredicate(
                    name=view.predicate,
                    predicate=view.predicate,
                    cardinality="one",
                    type="string",
                )
                for view in listing.claim_types
                if view.envelope.get("lifecycle", {}).get("state", "live") == "live"
            ),
        )

    def get_batch(self, instance_id: str, *, request: Any) -> Any:
        from cruxible_client.contracts.get_reads import GetBatchResult, GetRequest

        if request.detail == "summary":
            self.subject_get_requests.append(request)
            return GetBatchResult(
                coordinate=request.at or self.coordinate,
                results=tuple(
                    self.get(
                        instance_id,
                        request=GetRequest(ref=ref, detail=request.detail, at=request.at),
                    )
                    for ref in request.refs
                ),
            )

        by_ref = {f"ClaimType:{view.predicate}": view for view in self._listing.claim_types}
        coordinate = self._listing.coordinate
        return GetBatchResult(
            coordinate=coordinate,
            results=tuple(
                _proof_result(ref, "claim_type", by_ref[ref].model_dump(mode="json"), coordinate)
                for ref in request.refs
            ),
        )

    def get(self, instance_id: str, *, request: Any) -> Any:
        coordinate = request.at or self.coordinate
        if request.detail == "why":
            return _proof_result(request.ref, "subject", None, coordinate, why=request.ref)
        if "/" in request.ref and request.detail == "summary":
            from cruxible_client.contracts.errors import ReadRefusalError
            from cruxible_client.contracts.get_reads import GetCoordinate, GetResult, GetSubjectCard

            spelling = request.ref.removeprefix("Subject:")
            ref = self.subject_spellings.get(spelling, spelling)
            if ref not in self.subjects:
                raise ReadRefusalError("cruxible.get.ref_not_found", f"No Subject {ref}")
            return GetResult(
                ref=ref,
                kind="subject",
                detail="summary",
                card=GetSubjectCard(
                    subject=ref,
                    kind=ref.split("/", 1)[0],
                    lifecycle=self.subjects[ref],
                    claims=(),
                    incoming_count=0,
                ),
                coordinate=GetCoordinate(git_oid=coordinate.git_oid[:12], generation=1),
                accepted_coordinate=coordinate,
                evaluation_time=datetime(2026, 9, 7, tzinfo=UTC),
            )
        if request.ref.startswith("ClaimType:"):
            view: Any = self._claim_type_view(
                instance_id, request.ref.removeprefix("ClaimType:"), at=request.at
            )
            return _proof_result(
                request.ref, "claim_type", view.model_dump(mode="json"), coordinate
            )
        view = self._claim_view(instance_id, request.ref, at=request.at)
        return _proof_result(request.ref, "claim", view.model_dump(mode="json"), coordinate)

    def query(self, instance_id: str, *, request: Any) -> api.QueryResultRecord:
        assert request.kind is not None
        self.subject_queries.append(request.kind)
        if self.subject_pages is not None:
            return self.subject_pages(request)
        # As the served query does: the evaluator binds every Subject shell; a
        # status naming "retired" lists retired ones too, each row stating its
        # lifecycle, and otherwise only live ones are listed.
        with_retired = "retired" in request.status
        return api.QueryResultRecord(
            kind=request.kind,
            columns=(),
            rows=tuple(
                {
                    "subject": f"{kind}/{subject_id}",
                    "subject_id": subject_id,
                    **({"lifecycle": lifecycle} if with_retired else {}),
                }
                for kind, subject_id, lifecycle in sorted(
                    self._subject_index(), key=lambda row: row[1]
                )
                if kind == request.kind and (with_retired or lifecycle == "live")
            ),
            receipt=self._receipt(request),
        )

    def _receipt(self, request: Any) -> api.QueryReceipt:
        return api.QueryReceipt(
            mode="inline",
            spec_digest=_DIGEST,
            coordinate=request.at or _projection(self.coordinate),
            evaluation_time=datetime(2026, 9, 7, tzinfo=UTC),
        )

    def _claims_of(self, subject_path: str) -> list[str]:
        """The live Claims this fake holds about one Subject."""

        if subject_path != "subjects/sec.vulnerability/cve-2026-69247.json":
            return []
        return ["CLM-" + "9" * 32]

    def read_claim_batch(self, instance_id: str, *, request: Any) -> Any:
        from cruxible_client.contracts.claim_reads import ClaimReadBatchResult

        self.batch_requests.append(request)
        identities = [
            identity
            for path in request.subject_paths
            for identity in self._claims_of(path)
            if not request.predicates
            or self.claim_predicates.get(identity, SEVERITY) in request.predicates
        ]
        start = 0 if request.cursor is None else int(request.cursor)
        page, truncated, cursor = self._page(identities, start)
        return ClaimReadBatchResult(
            coordinate=request.at,
            claims=tuple(
                self._claim_view(instance_id, identity, at=request.at) for identity in page
            ),
            truncated=truncated,
            cursor=cursor,
        )

    def _page(self, identities: list[str], start: int) -> tuple[list[str], bool, str | None]:
        return identities[start:], False, None

    def write(self, instance_id: str, *, request: Any) -> Any:
        """Accept every write, naming each create's Subject after its label."""

        from cruxible_client.contracts.get_reads import GetCoordinate
        from cruxible_client.contracts.write import ChangeOutcome, CreateChange, WriteOutcome

        self.write_requests.append(request)
        return WriteOutcome(
            status="would_accept" if request.dry_run else "accepted",
            changes=tuple(
                ChangeOutcome(
                    op="create", subject=f"{change.subject_kind}/{change.label}", resolved="created"
                )
                if isinstance(change, CreateChange)
                else ChangeOutcome(op=change.op)
                for change in request.changes
            ),
            coordinate=GetCoordinate(git_oid="c" * 12, generation=2),
            base=GetCoordinate(git_oid="a" * 12, generation=1),
        )

    def close(self) -> None:
        return None


def _workspace(path: Path) -> None:
    (path / ".cruxible").mkdir()
    (path / ".cruxible" / "files.yaml").write_text(
        """\
tag: playbill-source-catalog-v1
catalog_kind: portable
entries:
  - name: corpus.runbook
    locator: corpus/runbook.md
    document_id: runbook
    document_kind: runbook
    title: Runbook
    media_type: text/markdown
    compiler_profile: document-v1
    required_tier: governed_write
    governance_scope: [Document:runbook]
""",
        encoding="utf-8",
    )
    (path / "corpus").mkdir()
    (path / "corpus" / "runbook.md").write_text("Patch within 48 hours.\n", encoding="utf-8")


@pytest.fixture
def connection(tmp_path: Path) -> tuple[Cruxible, _WorldClient]:
    _workspace(tmp_path)
    client = _WorldClient()
    playbill = Cruxible._from_client(  # type: ignore[arg-type]
        client,
        instance_id="inst_world",
        workspace=tmp_path,
        clock=lambda: datetime(2026, 9, 7, 12, tzinfo=UTC),
    )
    return playbill, client


def test_legacy_world_surface_is_removed_and_primary_surface_is_clean(tmp_path: Path) -> None:
    _workspace(tmp_path)
    cx = Cruxible._from_client(  # noqa: SLF001
        _WorldClient(),  # type: ignore[arg-type]
        instance_id="inst_world",
        workspace=tmp_path,
        clock=lambda: datetime(2026, 9, 7, 12, tzinfo=UTC),
    )
    assert not hasattr(cx, "world")
    for removed in (
        "World",
        "KindNamespace",
        "WorldClaimType",
        "WorldNote",
        "WorldStructureError",
        "WorldSubject",
        "CompactQuery",
    ):
        assert not hasattr(cruxible_client, removed)
        assert removed not in cruxible_client.__all__

    rendered = cx.stub()
    assert SCHEMA_HEADER_TAG in rendered
    assert schema_vocabulary_digest(rendered) is not None
    assert "class Vulnerability(Subject):" in rendered
    compile(rendered, "schema.py", "exec")
