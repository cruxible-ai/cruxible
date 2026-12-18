"""Evidence overrides on a typed record apply to each emitted Claim."""

from pathlib import Path
from typing import Annotated, ClassVar

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Field, Subject, cite
from tests.test_client.test_parity_papercuts_and_based_on import _make_sdk
from tests.test_server.conftest import playbill_http  # noqa: F401


class Report(Subject):
    kind: ClassVar[str] = "mixed.report"
    title: str
    body: Annotated[str, Field(predicate="mixed.report.text")]
    note: str | None = None
    tags: list[str] = []


class Keyed(Subject):
    slug: Annotated[str, Field(key=True)]


def test_refusal_leaves_staged_changes_intact(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    client, instance, _ = playbill_http
    cx = _make_sdk(client, instance, tmp_path / "ws")
    with cx.tx(because="Keep only valid records") as tx:
        tx.schema(Report)
        tx.put(Report(id="first", title="First", body="one"))
        before = (tx._changes.copy(), tx._docs.copy(), tx._label_counter, tx._pending_refs.copy())
        record = Report(id="next", title="Next", body="two")
        with pytest.raises(TypeError, match="mapping"):
            tx.put(record, cite_by_field=["title"])  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Report.*text.*available fields: title, body"):
            tx.put(record, cite_by_field={"mixed.report.text": None})
        for name in ("note", "tags"):
            with pytest.raises(ValueError, match=f"Report.{name}"):
                tx.put(record, cite_by_field={name: None})
        with pytest.raises(ValueError, match="Keyed.slug"):
            tx.put(Keyed(slug="key"), cite_by_field={"slug": None})
        with pytest.raises(TypeError, match="unsupported cite"):
            tx.put(record, cite_by_field={"title": None, "body": object()})
        assert (tx._changes, tx._docs, tx._label_counter, tx._pending_refs) == before
        tx.put(record, cite=object(), cite_by_field={"title": None, "body": None})
    assert cx.get(Report, "next").body == "two"


def test_mixed_citations_round_trip(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    client, instance, _ = playbill_http
    workspace = tmp_path / "ws"
    cx = _make_sdk(client, instance, workspace)
    source = workspace / "facts.txt"
    source.write_text("First\nSecond\nThird\n")
    first, second, third = [cite(source, lines=n, snapshot=True) for n in (1, 2, 3)]
    with cx.tx(because="Define report") as tx:
        tx.schema(Report)
    with cx.tx(because="Record sources for each value") as tx:
        tx.put(
            Report(id="a", title="Title", body="Text", note="Uncited", tags=["x", "y"]),
            cite=first,
            cite_by_field={"body": second, "note": None, "tags": [second, third]},
        )
    report = cx.get(Report, "a")
    for name, line in (("title", 1), ("body", 2)):
        (claim,) = report.claims(name)
        assert cx.get(claim).value == cx.get(claim.claim).value
        assert len(claim.captures) == 1
        assert cx.verify_evidence(claim.claim, path=source, lines=line).status == "verified"
    assert all(c.citation_role == "copy" for c in report.claims("note")[0].captures)
    tags = report.claims("tags")
    assert len(tags) == 2
    for tag in tags:
        assert len(tag.captures) == 2
        assert {
            line
            for capture in tag.captures
            for line in (2, 3)
            if cx.verify_evidence(capture, path=source, lines=line).status == "verified"
        } == {2, 3}


def test_file_preflight_lists_all_fields_and_accepts_none_overrides(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    from cruxible_client import ClaimPolicy
    from cruxible_client.contracts.claim_type_inputs import default_evidence_policy

    policy = default_evidence_policy(("observation",), "self")
    policy["rules"][0].pop("capture_contract_families")  # type: ignore[index]
    self_only = ClaimPolicy(evidence_requirement="self", evidence_admission_policy=policy)

    class Mixed(Subject):
        kind: ClassVar[str] = "mixed.check"
        title: str
        body: Annotated[
            str, Field(role="observation", predicate="mixed.check.text", policy=self_only)
        ]
        note: Annotated[str, Field(role="observation", policy=self_only)]

    client, instance, _ = playbill_http
    workspace = tmp_path / "ws"
    cx = _make_sdk(client, instance, workspace)
    (workspace / "facts.txt").write_text("First\nSecond\n")
    with cx.tx(because="Define mixed admission") as tx:
        tx.schema(Mixed)
    with cx.tx(because="Only quote the title") as tx:
        record = Mixed(id="first", title="First", body="text", note="note")
        before = (tx._changes.copy(), tx._docs.copy(), tx._label_counter)
        with pytest.raises(ValueError) as err:
            tx.put(record, cite="facts.txt:1-2")
        assert "body (mixed.check.text), note (mixed.check.note)" in str(err.value)
        assert "cite_by_field={'body': None, 'note': None}" in str(err.value)
        with pytest.raises(ValueError, match="mixed.check.text"):
            tx.put(record, cite_by_field={"body": ["facts.txt:1-2"]})
        assert (tx._changes, tx._docs, tx._label_counter) == before
        tx.put(record, cite="facts.txt:1-2", cite_by_field={"body": None, "note": None})
    assert cx.get(Mixed, "first").body == "text"


def test_file_preflight_handles_captured_role_split_and_none_policies(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    from cruxible_client import ClaimPolicy
    from cruxible_client.contracts.claim_type_inputs import (
        COORDINATOR_SELF_SOURCE_CONTRACT_ID,
        default_evidence_policy,
    )
    from cruxible_client.contracts.public_names import public_name

    cap_pol = default_evidence_policy(
        ("observation",), "captured", (public_name(COORDINATOR_SELF_SOURCE_CONTRACT_ID),)
    )
    captured_policy = ClaimPolicy(
        evidence_requirement="captured", evidence_admission_policy=cap_pol
    )
    norm_rule = dict(default_evidence_policy(("normative",), "self")["rules"][0])  # type: ignore[index]
    norm_rule["rule_id"] = "norm_file"
    obs_rule = dict(default_evidence_policy(("observation",), "self")["rules"][0])  # type: ignore[index]
    obs_rule["rule_id"] = "obs_self"
    obs_rule.pop("capture_contract_families")
    role_split_policy = ClaimPolicy(
        evidence_requirement="self",
        evidence_admission_policy={"rules": [norm_rule, obs_rule]},
    )
    none_pol = default_evidence_policy(("normative",), "self")
    none_pol["rules"][0].pop("capture_contract_families")  # type: ignore[index]
    none_policy = ClaimPolicy(evidence_requirement="none", evidence_admission_policy=none_pol)

    class CapturedRec(Subject):
        kind: ClassVar[str] = "c2.cap"
        score: Annotated[int, Field(role="observation", policy=captured_policy)]

    class RoleSplitRec(Subject):
        kind: ClassVar[str] = "c2.split"
        obs_val: Annotated[
            str,
            Field(
                role="observation",
                permitted_roles=("normative", "observation"),
                policy=role_split_policy,
            ),
        ]

    class NoneRec(Subject):
        kind: ClassVar[str] = "c2.none"
        label: Annotated[str, Field(role="normative", policy=none_policy)]

    client, instance, _ = playbill_http
    workspace = tmp_path / "ws"
    cx = _make_sdk(client, instance, workspace)
    (workspace / "facts.txt").write_text("First\nSecond\n")
    with cx.tx(because="Register R1 policy test schemas") as tx:
        tx.schema(CapturedRec)
        tx.schema(RoleSplitRec)
        tx.schema(NoneRec)

    # 1. captured field directs caller to CaptureEvidence/ContractEvidence, not None
    with cx.tx(because="Check captured repair message") as tx:
        with pytest.raises(ValueError) as cap_err:
            tx.put(CapturedRec(id="a", score=7), cite="facts.txt:1-2")
        msg = str(cap_err.value)
        assert "CaptureEvidence or ContractEvidence" in msg
        assert "cite_by_field={'score': None}" not in msg

    # 2. role-split rejects observation write with file cite, allows normative write with file cite
    with cx.tx(because="Check role-split admission") as tx:
        with pytest.raises(ValueError, match="obs_val"):
            tx.put(RoleSplitRec(id="b", obs_val="v"), cite="facts.txt:1-2")
        tx.put(RoleSplitRec(id="c", obs_val="v"), cite="facts.txt:1-2", role="normative")
    assert cx.get(RoleSplitRec, "c").obs_val == "v"

    # 3. evidence_requirement="none" is NOT falsely refused and lands cleanly
    with cx.tx(because="Check none requirement") as tx:
        tx.put(NoneRec(id="d", label="ok"), cite="facts.txt:1-2")
    assert cx.get(NoneRec, "d").label == "ok"
