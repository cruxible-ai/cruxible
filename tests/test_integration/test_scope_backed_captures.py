"""The starter scan recipe through a local daemon and the public CLI."""

from __future__ import annotations

import base64
import json
import re
from pathlib import Path
from typing import Any

from tests.test_cli.test_hook_session_start import _cruxible, live  # noqa: F401

GUIDE = Path(__file__).resolve().parents[2] / "docs/evidence-and-admission.md"
SUBJECT = "audit.check/legacy-helper-in-src"


def _recipe() -> list[dict[str, Any]]:
    section = GUIDE.read_text(encoding="utf-8").split(
        "## Scope-backed scans for negative Claims\n"
    )[1]
    section = section.split("\n## ", 1)[0]
    return [
        json.loads(block) for block in re.findall(r"^~~~json\n(.*?)\n~~~$", section, re.M | re.S)
    ]


def test_a_complete_scan_reopens_only_the_negative_claim(live: dict[str, Any]) -> None:  # noqa: F811
    workspace: Path = live["workspace"]

    def cli(*args: str) -> str:
        result = _cruxible(live, *args, cwd=workspace)
        assert result.returncode == 0, f"cruxible {' '.join(args)}\n{result.stdout}{result.stderr}"
        return result.stdout

    def save(name: str, value: object) -> str:
        (workspace / name).write_text(json.dumps(value), encoding="utf-8")
        return name

    def next_items() -> list[dict[str, Any]]:
        return json.loads(cli("next", "--json"))["items"]

    from cruxible_client.authoring.examples import authoring_example
    from cruxible_client.contracts.claim_type_inputs import (
        ClaimTypeInputRecord,
        lower_claim_type_input,
    )

    cli("init")
    report, row, capture_contract, procedure, first_match = _recipe()
    kind_example = json.loads(
        json.dumps(authoring_example("subject-kind").model_dump(mode="json")).replace(
            "project.work_item", "audit.check"
        )
    )
    cli(
        "write",
        save(
            "audit-kind.json",
            {"because": "Declare audit.check SubjectKind.", "definitions": kind_example["members"]},
        ),
    )
    row_defs = row["definitions"] if "definitions" in row else row["members"]
    cli(
        "write",
        save(
            "scan-match.json",
            {"because": "Type the rows of a completed scope scan.", "definitions": row_defs},
        ),
    )
    cc_def = (
        capture_contract["definitions"][0]
        if "definitions" in capture_contract
        else {"kind": "capture_contract", **capture_contract}
    )
    cli(
        "write",
        save(
            "scope-scan.json",
            {"because": "Declare audit.scope-scan CaptureContract.", "definitions": [cc_def]},
        ),
    )
    proc_defs = procedure["definitions"] if "definitions" in procedure else [procedure]
    cli(
        "write",
        save(
            "record-scan.json",
            {"because": "Declare audit.record-scan Procedure.", "definitions": proc_defs},
        ),
    )
    first_match_ct = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(first_match), tree={}
    )
    proposed = json.loads(
        cli(
            "write",
            save(
                "first-match.json",
                {
                    "because": "Declare audit.check.first_match ClaimType.",
                    "definitions": [
                        {"kind": "claim_type", "claim_type": first_match_ct.model_dump(mode="json")}
                    ],
                },
            ),
            "--json",
        )
    )
    assert proposed["status"] == "accepted", proposed
    ceiling_ct = lower_claim_type_input(
        ClaimTypeInputRecord.model_validate(
            {"predicate": "audit.check.pool_ceiling", "cardinality": "one", "value": "int"}
        ),
        tree={},
    )
    cli(
        "write",
        save(
            "ceiling.json",
            {
                "because": "Declare audit.check.pool_ceiling ClaimType.",
                "definitions": [
                    {"kind": "claim_type", "claim_type": ceiling_ct.model_dump(mode="json")}
                ],
            },
        ),
    )

    src = workspace / "src"
    src.mkdir()
    (src / "pool.py").write_text("MAX_POOL = 20\n", encoding="utf-8")
    passage = json.loads(
        cli(
            "set",
            SUBJECT,
            "pool_ceiling",
            "20",
            "--evidence-file",
            "src/pool.py#MAX_POOL = 20",
            "--because",
            "Configuration sets the pool ceiling.",
            "--json",
        )
    )
    assert passage["status"] == "accepted", passage
    passage_id = passage["changes"][-1]["claim"]
    before = json.loads(cli("get", SUBJECT, "--json"))["card"]
    assert not any(cell["predicate"] == "first_match" for cell in before["claims"])

    def scan() -> tuple[str, list[dict[str, Any]]]:
        matches = [
            {"path": path.relative_to(workspace).as_posix(), "line": line}
            for path in sorted((workspace / report["scope"]).rglob("*"))
            if path.is_file()
            for line, text in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
            if report["query"] in text
        ]
        observed = {**report, "matches": matches, "match_count": len(matches)}
        save("scan-report.json", observed)
        run = json.loads(
            cli("procedure", "run", "audit.record-scan", save("input.json", {}), "--json")
        )
        assert run["status"] == "succeeded", run
        capture = run["source_observations"][0]["capture_digest"]
        retained = json.loads(cli("capture", "read", capture, "--inline"))
        assert retained["status"] == "verified", retained
        body = retained["material"]["body_access"]["body_base64"]
        assert json.loads(base64.b64decode(body)) == observed
        return capture, matches

    empty, matches = scan()
    assert matches == []
    result = json.loads(
        cli(
            "set",
            SUBJECT,
            "first_match",
            "--none",
            "--capture",
            empty,
            "--because",
            "The complete src/ scan returned zero matches.",
            "--json",
        )
    )
    assert result["status"] == "accepted", result
    negative = result["changes"][-1]
    assert negative["verdict"] == "supported", negative
    absence_id = negative["claim"]
    accepted = json.loads(cli("get", SUBJECT, "--json"))["card"]
    (field,) = [cell for cell in accepted["claims"] if cell["predicate"] == "first_match"]
    assert field["value"] == []
    assert field["nones"] == [{"claim": absence_id, "verdict": "supported"}]
    assert not any(
        item["subject_identity"] in {f"Claim:{absence_id}", absence_id, f"{SUBJECT}#first_match"}
        for item in next_items()
    )

    (src / "new_caller.py").write_text("legacy_helper()\n", encoding="utf-8")
    assert not {
        f"Claim:{passage_id}",
        f"Claim:{absence_id}",
        passage_id,
        absence_id,
        f"{SUBJECT}#pool_ceiling",
        f"{SUBJECT}#first_match",
    } & {item["subject_identity"] for item in next_items()}

    changed, matches = scan()
    assert matches == [{"path": "src/new_caller.py", "line": 1}]
    assert changed != empty
    cli("claim", "attest", absence_id, "--contradict", "--capture", changed)
    items = next_items()
    (finding,) = [
        item
        for item in items
        if item["subject_identity"] == f"Claim:{absence_id}"
        and item.get("detail", {}).get("claim_id") == absence_id
    ]
    assert finding["reason"] == "claim_contradicting_evidence_available", finding
    assert finding["detail"]["attestation_basis"] == "new_capture", finding
    assert finding["detail"]["capture_digest"] == changed, finding
    assert not any(
        item["subject_identity"] in {f"Claim:{passage_id}", passage_id, f"{SUBJECT}#pool_ceiling"}
        or item.get("detail", {}).get("claim") == passage_id
        or item.get("detail", {}).get("claim_id") == passage_id
        for item in items
    )

    (src / "pool.py").write_text("MAX_POOL = 30\n", encoding="utf-8")
    assert any(
        item["subject_identity"] == f"Claim:{passage_id}"
        and item.get("detail", {}).get("accepted_claim_identity") == f"Claim:{passage_id}"
        and item["reason"] == "citation_drifted"
        for item in next_items()
    )
