"""Clean installed-wheel milestone gate for Wave 2 (F5.1, F5.2, F5.3).

Builds ``cruxible-client`` and ``cruxible`` wheels from sdist outside the
repository checkout, installs them into a throwaway venv, boots a scratch local
daemon with ``--require-independent-approval``, and proves from that installed
wheel:

1. Unified single-pass authoring preflight (F5.2) catching protected workspace
   paths and duplicate implicit key ClaimType writes in one preview pass.
2. Declarative single-target ``cx.pipeline(...)`` authoring (F5.1) plus
   procedure emission details in ``cruxible proposal review``.
3. Plain Python reducer publication (zero ``@derive``, zero runtime imports) via
   ``cruxible provider publish --pipeline ... --offline`` on unmodified
   ``cruxible-provider-runtime==0.6.0``, idempotent unchanged republish, and
   edited-reducer republish producing a distinct version and build with
   unchanged schema identities.
4. Independently reviewed Line binding and Run 1 settling directly under a
   Mandate.
5. First-class automation succession (``pipe_v2.succeed(...)``) carrying the
   Line onto the updated Procedure and provider build while demoting the settle
   Mandate, followed by scope-preserving Mandate renewal
   (``cx.line(...).renew_mandate(...)``) and Run 2 settling directly with the
   updated reducer and feed.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
from scripts.provision_provider_wheelhouse import (
    WHEELHOUSE_ENV,
    ProvisionedWheelhouse,
    load_provisioned_wheelhouse,
    provision_wheelhouse,
)

from tests.support.provider_checkout import provider_checkout_path
from tests.support.short_temporary_root import short_temporary_directory

REPO_ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.wheel

_IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", "console_dist", ".mypy_cache")

_REDUCER_V1 = """def reduce(source):
    data = source.json()
    return [
        {
            "slug": item["id"],
            "status": "affected" if item["vulnerable"] else "not_affected",
        }
        for item in data["items"]
    ]
"""

_REDUCER_V2 = """def reduce(source):
    data = source.json()
    return [
        {
            "slug": item["id"],
            "status": "not_affected" if item["vulnerable"] else "affected",
        }
        for item in data["items"]
    ]
"""

_SCRIPT_1_SEED_AND_PREFLIGHT = r"""
import json
import sys
from pathlib import Path
from typing import Annotated, Literal

import cruxible_client
import cruxible_core
from cruxible_client import Cruxible, Field, Subject
from cruxible_client.authoring.procedures import Sequence as ProcedureSequence
from cruxible_client.contracts._capture_decodings import (
    CaptureDecoding,
    CaptureDecodingLimits,
)
from cruxible_client.contracts.authoring.inputs import (
    CaptureContractInput,
    ContractInput,
)
from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
from cruxible_client.contracts.procedures.extract import (
    CaptureLayout,
    ExtractField,
    LayoutRecordSet,
)
from cruxible_client.authoring.procedures import item
from cruxible_client.authoring.tx import TxRefusalError
from cruxible_client.contracts.procedures.authored import ClaimsSubjectSpec, ClaimTemplateSpec

venv_prefix = Path(sys.prefix).resolve()
client_file = Path(cruxible_client.__file__).resolve()
core_file = Path(cruxible_core.__file__).resolve()
assert client_file.is_relative_to(venv_prefix), client_file
assert core_file.is_relative_to(venv_prefix), core_file


class WheelAdvisory(Subject):
    '''Security advisory subject.'''

    kind = "sec.advisory"
    slug: Annotated[str, Field(key=True, min_len=1, max_len=64)]
    status: Annotated[
        Literal["affected", "not_affected", "under_investigation"],
        Field(role="observation", contracts=("sec.raw_feed",)),
    ]


class WheelBadAdvisory(Subject):
    '''Security advisory subject.'''

    kind = "sec.advisory"
    slug: Annotated[str, Field(key=True, min_len=1, max_len=64)]


with Cruxible.connect() as cx:
    # Seed vocabulary and raw feed CaptureContract.
    with cx.tx(
        because="Seed sec.advisory vocabulary and sec.raw_feed CaptureContract.",
        accept="never",
    ) as seed_tx:
        seed_tx.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="sec.raw_feed",
                    shape="http_response",
                    grade="observed",
                ),
            )
        )
        seed_tx.schema(WheelAdvisory)
    assert seed_tx.receipt is not None and seed_tx.receipt.proposal_id is not None, seed_tx.receipt

    # Exercise F5.2 unified single-pass dry-run preflight: protected workspace path and
    # duplicate implicit key ClaimType in one pass.
    bad_seq = ProcedureSequence(
        "sec.bad_preflight",
        slots={"read_file": {"capability": "workspace.file@1"}},
        description="Intentionally invalid sequence for unified preflight check.",
    )
    fetched = bad_seq.call(
        "read_secret",
        slot="read_file",
        input={"relative_path": ".cruxible/config.json", "logical_source": "bad.feed"},
        captures={"capture": "sec.bad_layout"},
    )
    rows = bad_seq.extract("rows", capture=fetched["capture"], records="items")
    bad_seq.claims(
        (ClaimTemplateSpec(type="sec.advisory.slug", value=item("key", "slug")),),
        for_each=rows["records"],
        subject=ClaimsSubjectSpec(
            kind="sec.advisory",
            key={"slug": item("key", "slug")},
            create="if_absent",
        ),
    )
    try:
        with cx.tx(because="Preflight check.", dry_run=True) as bad_tx:
            bad_tx.add_definitions(
                ContractInput(
                    kind="contract",
                    name="sec.bad_row",
                    version=1,
                    fields={"slug": "string{min_len: 1, max_len: 64}"},
                    description="Row contract for preflight check.",
                ),
                CaptureContractInput(
                    kind="capture_contract",
                    capture_contract=CaptureContractInputRecord(
                        name="sec.bad_layout",
                        shape="http_response",
                        grade="observed",
                        decoding=CaptureDecoding(
                            format="json",
                            limits=CaptureDecodingLimits(
                                decoded_bytes=65536, depth=16, records=100
                            ),
                        ),
                        layout=CaptureLayout(
                            records={
                                "items": LayoutRecordSet(
                                    at="/items/*",
                                    row="sec.bad_row@1",
                                    fields={"slug": ExtractField(at="/slug")},
                                )
                            }
                        ),
                    ),
                ),
            )
            bad_tx.schema(WheelBadAdvisory)
            bad_tx.add_definitions(bad_seq.build())
        raise AssertionError("expected TxRefusalError on invalid preflight")
    except TxRefusalError as exc:
        assert exc.outcome is not None and exc.outcome.frontier is not None
        codes = {d.code for d in exc.outcome.frontier.diagnostics}
    assert any("workspace_protected_path" in c for c in codes), sorted(codes)
    assert any("claims_implicit_key_duplicate" in c for c in codes), sorted(codes)

    print(
        json.dumps(
            {
                "client_file": str(client_file),
                "core_file": str(core_file),
                "seed_proposal_id": seed_tx.receipt.proposal_id,
                "preflight_codes": sorted(codes),
            }
        )
    )
"""

_SCRIPT_2_AUTHOR_PIPELINE = r"""
import json

from cruxible_client import Cruxible

with Cruxible.connect() as cx:
    pipe = cx.pipeline(
        "sec.triage",
        inputs=cx.file_input(
            "source",
            capture_contract="sec.raw_feed",
            logical_source="advisory.feed.v1",
            path="feeds/advisories.json",
        ),
        outputs=cx.target(
            "sec.advisory",
            fields=("status",),
            create="if_absent",
        ),
        description="Triage advisories into sec.advisory status Claims.",
        rationale="Author declarative sec.triage pipeline from wheel gate.",
    )
    with cx.tx(because="Preview sec.triage pipeline.", dry_run=True) as prev_tx:
        prev_tx.stage(pipe)
    assert prev_tx.receipt is not None and prev_tx.receipt.status in (
        "would_accept",
        "would_await_approval",
    ), prev_tx.receipt
    with cx.tx(
        because="Author declarative sec.triage pipeline from wheel gate.",
        accept="never",
    ) as tx:
        tx.stage(pipe)
    assert tx.receipt is not None and tx.receipt.proposal_id is not None, tx.receipt
    plan = pipe.plan()
    print(
        json.dumps(
            {
                "proposal_id": tx.receipt.proposal_id,
                "plan": {
                    "input_contract": plan.input_contract,
                    "output_contract": plan.output_contract,
                    "derived_capture_contract": plan.derived_capture_contract,
                    "capability_ref": plan.capability_ref,
                },
            }
        )
    )
"""

_SCRIPT_3_BIND_LINE = r"""
import json
import sys

from cruxible_client import Cruxible

pub1_build = sys.argv[1]

with Cruxible.connect() as cx:
    pipe = cx.pipeline(
        "sec.triage",
        inputs=cx.file_input(
            "source",
            capture_contract="sec.raw_feed",
            logical_source="advisory.feed.v1",
            path="feeds/advisories.json",
        ),
        outputs=cx.target(
            "sec.advisory",
            fields=("status",),
            create="if_absent",
        ),
        description="Triage advisories into sec.advisory status Claims.",
        rationale="Bind sec.triage Line and settle Mandate.",
    )
    with cx.tx(because="Bind sec.triage Line and settle Mandate.", accept="never") as tx:
        tx.stage(
            pipe,
            provider=pub1_build,
            mandate="settle",
            allow_create=True,
            expires="P30D",
        )
    assert tx.receipt is not None and tx.receipt.proposal_id is not None, tx.receipt
    print(json.dumps({"line_proposal_id": tx.receipt.proposal_id}))
"""

_SCRIPT_4_RUN_AND_CHECK_1 = r"""
import json
from typing import Any

from cruxible_client import Cruxible

with Cruxible.connect() as cx:
    run1 = cx.line("sec.triage").run()
    assert run1.succeeded, run1

    pred = "sec.advisory.status"
    adv1 = [(c.value, c.verdict) for c in cx.get("sec.advisory/ADV-1").claims(pred)]
    adv2 = [(c.value, c.verdict) for c in cx.get("sec.advisory/ADV-2").claims(pred)]
    assert adv1 == [("affected", "supported")], adv1
    assert adv2 == [("not_affected", "supported")], adv2
    print(json.dumps({"adv1": adv1, "adv2": adv2}))
"""

_SCRIPT_5_VERIFY_SCHEMA_AND_SUCCEED = r"""
import json
import sys
from typing import Any

from cruxible_client import Cruxible

expected_plan = json.loads(sys.argv[1])
pub2_build = sys.argv[2]

with Cruxible.connect() as cx:
    pipe_same = cx.pipeline(
        "sec.triage",
        inputs=cx.file_input(
            "source",
            capture_contract="sec.raw_feed",
            logical_source="advisory.feed.v1",
            path="feeds/advisories.json",
        ),
        outputs=cx.target(
            "sec.advisory",
            fields=("status",),
            create="if_absent",
        ),
        description="Triage advisories into sec.advisory status Claims.",
        rationale="Verify unchanged schema identities after reducer republish.",
    )
    plan_after = pipe_same.plan()
    assert plan_after.input_contract == expected_plan["input_contract"]
    assert plan_after.output_contract == expected_plan["output_contract"]
    assert plan_after.derived_capture_contract == expected_plan["derived_capture_contract"]
    assert plan_after.capability_ref == expected_plan["capability_ref"]
    assert plan_after.created_artifacts == (), plan_after.created_artifacts

    pipe_v2 = cx.pipeline(
        "sec.triage",
        inputs=cx.file_input(
            "source",
            capture_contract="sec.raw_feed",
            logical_source="advisory.feed.v2",
            path="feeds/advisories_v2.json",
        ),
        outputs=cx.target(
            "sec.advisory",
            fields=("status",),
            create="if_absent",
        ),
        description="Triage advisories v2 feed with updated reducer.",
        rationale="Succeed sec.triage automation onto advisories_v2 feed and v2 reducer.",
    )
    with cx.tx(
        because="Succeed sec.triage onto v2 feed and v2 reducer build.",
        dry_run=True,
    ) as prev_tx:
        prev_tx.stage(
            pipe_v2,
            carry_lines=True,
            bindings={"reduce": f"{pub2_build}#sec.triage.reduce"},
        )
    assert prev_tx.receipt is not None and prev_tx.receipt.status in (
        "would_accept",
        "would_await_approval",
    ), prev_tx.receipt

    with cx.tx(
        because="Succeed sec.triage onto v2 feed and v2 reducer build.",
        accept="never",
    ) as succ_tx:
        succ_tx.stage(
            pipe_v2,
            carry_lines=True,
            bindings={"reduce": f"{pub2_build}#sec.triage.reduce"},
        )
    assert succ_tx.receipt is not None and succ_tx.receipt.proposal_id is not None, succ_tx.receipt
    print(json.dumps({"succeed_proposal_id": succ_tx.receipt.proposal_id}))
"""

_SCRIPT_6_RENEW_MANDATE = r"""
import json

from cruxible_client import Cruxible

with Cruxible.connect() as cx:
    with cx.tx(
        because="Renew sec.triage settle Mandate after v2 succession.",
        accept="never",
    ) as ren_tx:
        ren_tx.renew_mandate(
            "sec.triage.mandate",
            line_name="sec.triage",
            preserve_scope=True,
            expires="P60D",
        )
    assert ren_tx.receipt is not None and ren_tx.receipt.proposal_id is not None, ren_tx.receipt
    print(json.dumps({"renew_proposal_id": ren_tx.receipt.proposal_id}))
"""

_SCRIPT_7_RUN_AND_CHECK_2 = r"""
import json
from typing import Any

from cruxible_client import Cruxible

with Cruxible.connect() as cx:
    run2 = cx.line("sec.triage").run()
    assert run2.succeeded, run2

    pred = "sec.advisory.status"
    adv1 = [(c.value, c.verdict) for c in cx.get("sec.advisory/ADV-1").claims(pred)]
    adv2 = [(c.value, c.verdict) for c in cx.get("sec.advisory/ADV-2").claims(pred)]
    adv3 = [(c.value, c.verdict) for c in cx.get("sec.advisory/ADV-3").claims(pred)]
    assert adv1 == [("not_affected", "supported")], adv1
    assert adv2 == [("affected", "supported")], adv2
    assert adv3 == [("affected", "supported")], adv3
    print(json.dumps({"adv1": adv1, "adv2": adv2, "adv3": adv3}))
"""


@dataclass(frozen=True)
class InstalledWheelEnv:
    venv: Path
    outside_cwd: Path

    @property
    def bin_dir(self) -> Path:
        return self.venv / ("Scripts" if sys.platform == "win32" else "bin")

    @property
    def cruxible_bin(self) -> Path:
        candidate = self.bin_dir / "cruxible"
        if sys.platform == "win32" and not candidate.exists():
            candidate = self.bin_dir / "cruxible.exe"
        return candidate


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("CRUXIBLE_") and key != "PYTHONPATH"
    }
    if extra:
        env.update(extra)
    return env


def _run(
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    timeout: int = 180,
) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        args,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(
            f"command failed ({completed.returncode}): {' '.join(args)}\n"
            f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
        )
    return completed


def _parse_last_json(stdout: str) -> dict[str, object]:
    for line in reversed(stdout.strip().splitlines()):
        stripped = line.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            parsed = json.loads(stripped)
            assert isinstance(parsed, dict)
            return parsed
    raise AssertionError(f"No JSON object line found in output:\n{stdout}")


@pytest.fixture(scope="module")
def installed_wheel_env(tmp_path_factory: pytest.TempPathFactory) -> InstalledWheelEnv:
    uv = shutil.which("uv")
    if uv is None:
        if os.environ.get("CRUXIBLE_RUN_WHEEL_TESTS") == "1":
            raise AssertionError("uv is required when CRUXIBLE_RUN_WHEEL_TESTS=1")
        pytest.skip("uv is not available; cannot build the wheel")

    work = tmp_path_factory.mktemp("wheel-wave2-pipeline-gate")
    project = work / "project"
    project.mkdir()
    for name in (
        "pyproject.toml",
        "hatch_build.py",
        "README.md",
        "LICENSE",
        "NOTICE",
        ".gitignore",
    ):
        shutil.copy2(REPO_ROOT / name, project / name)
    shutil.copytree(REPO_ROOT / "src", project / "src", ignore=_IGNORE)
    shutil.copytree(REPO_ROOT / "skills", project / "skills", ignore=_IGNORE)
    shutil.copytree(REPO_ROOT / "docs", project / "docs", ignore=_IGNORE)
    shutil.copytree(
        REPO_ROOT / "packages" / "cruxible-client",
        project / "packages" / "cruxible-client",
        ignore=_IGNORE,
    )

    out = work / "dist"
    out.mkdir()
    _run([uv, "build", "--package", "cruxible-client", "--out-dir", str(out)], cwd=project)
    _run([uv, "build", "--package", "cruxible", "--out-dir", str(out)], cwd=project)
    [wheel] = list(out.glob("cruxible-*.whl"))

    venv = work / "venv"
    _run([uv, "venv", "--python", sys.executable, str(venv)], cwd=work)

    bin_dir = venv / ("Scripts" if sys.platform == "win32" else "bin")
    install = subprocess.run(
        [
            uv,
            "pip",
            "install",
            "--python",
            str(bin_dir / "python"),
            "--find-links",
            str(out),
            f"cruxible @ {wheel}",
        ],
        cwd=work,
        capture_output=True,
        text=True,
        check=False,
    )
    if install.returncode != 0:
        detail = (
            "could not install built wheels into throwaway venv\n"
            f"stdout:\n{install.stdout}\nstderr:\n{install.stderr}"
        )
        if os.environ.get("CRUXIBLE_RUN_WHEEL_TESTS") == "1":
            raise AssertionError(detail)
        pytest.skip(detail)

    outside_cwd = work / "outside"
    outside_cwd.mkdir()
    return InstalledWheelEnv(venv=venv, outside_cwd=outside_cwd)


@pytest.fixture(scope="module")
def wheel_offline_wheelhouse(
    tmp_path_factory: pytest.TempPathFactory,
) -> ProvisionedWheelhouse:
    env_root = os.environ.get(WHEELHOUSE_ENV)
    if env_root:
        loaded = load_provisioned_wheelhouse(Path(env_root))
        if loaded is not None:
            return loaded
    directory = tmp_path_factory.mktemp("wheel-wave2-wheelhouse")
    return provision_wheelhouse(
        directory,
        providers_checkout=provider_checkout_path(),
        repo_root=REPO_ROOT,
    )


def test_installed_wheel_wave2_pipeline_publish_succeed_renew_gate(
    installed_wheel_env: InstalledWheelEnv,
    wheel_offline_wheelhouse: ProvisionedWheelhouse,
) -> None:
    """Wave 2 Milestone Gate from clean installed wheel with independent approval."""

    scratch = short_temporary_directory("cxw2")
    state = scratch / "s"
    workspace = scratch / "w"
    owner_keys = scratch / "ko"
    reviewer_keys = scratch / "kr"
    cold_uv_cache = scratch / "uvc"
    workspace.mkdir()
    cold_uv_cache.mkdir()

    # Initialize workspace as a Git repo so cruxible init attaches it and writes
    # .cruxible/config.json, and configure operational workspace_allowed_roots
    # before the daemon boots.
    _run(["git", "init", "-q"], cwd=workspace)
    daemon_dir = state / "daemon"
    daemon_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    (daemon_dir / "provider-runtime.json").write_text(
        json.dumps(
            {
                "tag": "cruxible-provider-runtime-operational-config-v1",
                "workspace_allowed_roots": [str(workspace.resolve())],
            }
        ),
        encoding="utf-8",
    )

    feeds = workspace / "feeds"
    feeds.mkdir()
    (feeds / "advisories.json").write_text(
        json.dumps(
            {
                "items": [
                    {"id": "ADV-1", "vulnerable": True},
                    {"id": "ADV-2", "vulnerable": False},
                ]
            }
        ),
        encoding="utf-8",
    )
    (feeds / "advisories_v2.json").write_text(
        json.dumps(
            {
                "items": [
                    {"id": "ADV-1", "vulnerable": True},
                    {"id": "ADV-2", "vulnerable": False},
                    {"id": "ADV-3", "vulnerable": False},
                ]
            }
        ),
        encoding="utf-8",
    )

    sock = state / "run" / "daemon.sock"
    base_env = _clean_env(
        {
            "HOME": str(scratch),
            "XDG_CONFIG_HOME": str(scratch / "cfg"),
            "XDG_STATE_HOME": str(scratch / "xdg"),
            "CRUXIBLE_STATE_ROOT": str(state),
            "TMPDIR": str(scratch),
        }
    )
    offline_env = {
        **base_env,
        "UV_CACHE_DIR": str(cold_uv_cache),
        "UV_NO_CONFIG": "1",
        "HTTP_PROXY": "http://127.0.0.1:1",
        "HTTPS_PROXY": "http://127.0.0.1:1",
        "ALL_PROXY": "http://127.0.0.1:1",
        "NO_PROXY": "cruxible,localhost,127.0.0.1",
    }
    cli_bin = str(installed_wheel_env.cruxible_bin)
    venv_root = installed_wheel_env.venv.resolve()
    repo_root = REPO_ROOT.resolve()

    dep_flags: list[str] = []
    for path in (*wheel_offline_wheelhouse.runtime_deps, *wheel_offline_wheelhouse.build_deps):
        dep_flags.extend(["--dependency", str(path)])

    def approve_as_reviewer(reviewer_env: dict[str, str], proposal_id: str) -> None:
        approved = _run(
            [cli_bin, "proposal", "approve", proposal_id, "--yes", "--json"],
            cwd=workspace,
            env=reviewer_env,
        )
        payload = json.loads(approved.stdout)
        activation = payload.get("activation")
        assert isinstance(activation, dict) and activation.get("status") == "accepted", payload

    try:
        # 1. Initialize instance with independent approval policy and reviewer principal.
        init_res = _run(
            [
                cli_bin,
                "init",
                "--principal-id",
                "owner",
                "--key-dir",
                str(owner_keys),
                "--require-independent-approval",
                "--reviewer-key-dir",
                str(reviewer_keys),
                "--json",
            ],
            cwd=workspace,
            env=base_env,
        )
        init_payload = json.loads(init_res.stdout[init_res.stdout.index("{") :])
        assert init_payload["instance_id"].startswith("inst_")
        assert init_payload["approval_policy_mode"] == "independent_approval_required"
        assert sock.exists()

        reviewer_env = {**base_env, "CRUXIBLE_ENV_FILE": init_payload["reviewer_settings_path"]}

        base_kit = init_payload.get("base_kit")
        if isinstance(base_kit, dict) and base_kit.get("proposal_id"):
            approve_as_reviewer(reviewer_env, str(base_kit["proposal_id"]))

        # 2. Seed vocabulary + exercise F5.2 unified preflight inside installed wheel.
        script1 = workspace / "s1_seed.py"
        script1.write_text(_SCRIPT_1_SEED_AND_PREFLIGHT, encoding="utf-8")
        res1 = _run([cli_bin, "python", str(script1)], cwd=workspace, env=base_env)
        out1 = _parse_last_json(res1.stdout)
        client_file = Path(str(out1["client_file"])).resolve()
        core_file = Path(str(out1["core_file"])).resolve()
        assert client_file.is_relative_to(venv_root)
        assert core_file.is_relative_to(venv_root)
        assert not client_file.is_relative_to(repo_root)
        assert not core_file.is_relative_to(repo_root)
        approve_as_reviewer(reviewer_env, str(out1["seed_proposal_id"]))

        # 3. Author declarative cx.pipeline(...) and inspect procedure review summary.
        script2 = workspace / "s2_pipeline.py"
        script2.write_text(_SCRIPT_2_AUTHOR_PIPELINE, encoding="utf-8")
        res2 = _run([cli_bin, "python", str(script2)], cwd=workspace, env=base_env)
        out2 = _parse_last_json(res2.stdout)
        pipe_proposal_id = str(out2["proposal_id"])
        plan_before = out2["plan"]

        review_res = _run(
            [cli_bin, "proposal", "review", pipe_proposal_id, "--json"],
            cwd=workspace,
            env=reviewer_env,
        )
        review_payload = json.loads(review_res.stdout)
        definitions = review_payload.get("definitions", [])
        def_kinds = {item["kind"] for item in definitions}
        assert {"Contract", "CaptureContract", "Capability", "Procedure"} == def_kinds
        proc_defs = [
            item
            for item in definitions
            if item.get("kind") == "Procedure" and item.get("name") == "sec.triage"
        ]
        assert len(proc_defs) == 1, review_payload
        proc_detail = proc_defs[0]["detail"]
        assert proc_detail["authority"] == "settle"
        assert proc_detail["emissions"][0]["subject_kind"] == "sec.advisory"
        assert proc_detail["emissions"][0]["create"] == "if_absent"
        assert proc_detail["emissions"][0]["keys"] == ["slug"]
        assert proc_detail["emissions"][0]["fields"] == ["sec.advisory.status"]
        assert proc_detail["emissions"][0]["evidence_grade"] == "derived"

        # Independent approval enforcement: owner cannot self-approve.
        self_approve = subprocess.run(
            [cli_bin, "proposal", "approve", pipe_proposal_id, "--yes", "--json"],
            cwd=workspace,
            env=base_env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert self_approve.returncode != 0, self_approve.stdout + self_approve.stderr
        approve_as_reviewer(reviewer_env, pipe_proposal_id)

        # 4. Publish plain Python reducer via --pipeline (offline, zero @derive).
        reducer = workspace / "triage.py"
        reducer.write_text(_REDUCER_V1, encoding="utf-8")
        v1_digest = "sha256:" + hashlib.sha256(_REDUCER_V1.encode("utf-8")).hexdigest()

        pub1_res = _run(
            [
                cli_bin,
                "provider",
                "publish",
                str(reducer),
                "--pipeline",
                "sec.triage",
                "--offline",
                "--runtime-wheel",
                str(wheel_offline_wheelhouse.runtime_wheel),
                *dep_flags,
                "--json",
            ],
            cwd=workspace,
            env=offline_env,
        )
        pub1 = json.loads(pub1_res.stdout)
        assert pub1["package"]["pipeline"] == "sec.triage", pub1
        assert pub1["package"]["source_digest"] == v1_digest, pub1
        assert pub1["package"]["operations"] == ["sec.triage.reduce"], pub1
        assert pub1["install"]["status"] == "awaiting_approval", pub1
        approve_as_reviewer(reviewer_env, str(pub1["install"]["proposal_id"]))

        # Repeat publish unchanged -> exact same version & build, status ready.
        pub1_repeat_res = _run(
            [
                cli_bin,
                "provider",
                "publish",
                str(reducer),
                "--pipeline",
                "sec.triage",
                "--offline",
                "--runtime-wheel",
                str(wheel_offline_wheelhouse.runtime_wheel),
                *dep_flags,
                "--json",
            ],
            cwd=workspace,
            env=offline_env,
        )
        pub1_repeat = json.loads(pub1_repeat_res.stdout)
        assert pub1_repeat["package"]["version"] == pub1["package"]["version"]
        assert pub1_repeat["install"]["build"] == pub1["install"]["build"]
        assert pub1_repeat["install"]["status"] == "ready"

        # 5. Bind Line + settle Mandate, independently approve, and Run 1.
        script3 = workspace / "s3_bind_line.py"
        script3.write_text(_SCRIPT_3_BIND_LINE, encoding="utf-8")
        res3 = _run(
            [cli_bin, "python", str(script3), str(pub1["install"]["build"])],
            cwd=workspace,
            env=base_env,
        )
        out3 = _parse_last_json(res3.stdout)
        approve_as_reviewer(reviewer_env, str(out3["line_proposal_id"]))

        script4 = workspace / "s4_run1.py"
        script4.write_text(_SCRIPT_4_RUN_AND_CHECK_1, encoding="utf-8")
        _run([cli_bin, "python", str(script4)], cwd=workspace, env=base_env)
        open_after_run1 = json.loads(
            _run(
                [cli_bin, "proposal", "list", "--status", "open", "--json"],
                cwd=workspace,
                env=base_env,
            ).stdout
        )
        assert open_after_run1["entries"] == [], open_after_run1

        # 6. Edit reducer logic -> republish -> distinct version & build.
        reducer.write_text(_REDUCER_V2, encoding="utf-8")
        v2_digest = "sha256:" + hashlib.sha256(_REDUCER_V2.encode("utf-8")).hexdigest()

        pub2_res = _run(
            [
                cli_bin,
                "provider",
                "publish",
                str(reducer),
                "--pipeline",
                "sec.triage",
                "--offline",
                "--runtime-wheel",
                str(wheel_offline_wheelhouse.runtime_wheel),
                *dep_flags,
                "--json",
            ],
            cwd=workspace,
            env=offline_env,
        )
        pub2 = json.loads(pub2_res.stdout)
        assert pub2["package"]["version"] != pub1["package"]["version"]
        assert pub2["install"]["build"] != pub1["install"]["build"]
        assert pub2["package"]["source_digest"] == v2_digest
        assert pub2["install"]["status"] == "awaiting_approval"
        approve_as_reviewer(reviewer_env, str(pub2["install"]["proposal_id"]))

        # 7. Verify unchanged schema identities, then succeed onto v2 feed & reducer build.
        script5 = workspace / "s5_succeed.py"
        script5.write_text(_SCRIPT_5_VERIFY_SCHEMA_AND_SUCCEED, encoding="utf-8")
        res5 = _run(
            [
                cli_bin,
                "python",
                str(script5),
                json.dumps(plan_before),
                str(pub2["install"]["build"]),
            ],
            cwd=workspace,
            env=base_env,
        )
        out5 = _parse_last_json(res5.stdout)
        approve_as_reviewer(reviewer_env, str(out5["succeed_proposal_id"]))

        # 8. Renew demoted settle Mandate via F5.3 renew_mandate and independently approve.
        script6 = workspace / "s6_renew.py"
        script6.write_text(_SCRIPT_6_RENEW_MANDATE, encoding="utf-8")
        res6 = _run([cli_bin, "python", str(script6)], cwd=workspace, env=base_env)
        out6 = _parse_last_json(res6.stdout)
        approve_as_reviewer(reviewer_env, str(out6["renew_proposal_id"]))

        # 9. Run 2 settles directly under the renewed Mandate with updated reducer & v2 feed.
        script7 = workspace / "s7_run2.py"
        script7.write_text(_SCRIPT_7_RUN_AND_CHECK_2, encoding="utf-8")
        _run([cli_bin, "python", str(script7)], cwd=workspace, env=base_env)
        open_after_run2 = json.loads(
            _run(
                [cli_bin, "proposal", "list", "--status", "open", "--json"],
                cwd=workspace,
                env=base_env,
            ).stdout
        )
        assert open_after_run2["entries"] == [], open_after_run2
    finally:
        if sock.exists():
            subprocess.run(
                [
                    cli_bin,
                    "server",
                    "stop",
                    "--state-root",
                    str(state),
                    "--timeout",
                    "15",
                    "--json",
                ],
                cwd=workspace,
                env={**base_env, "CRUXIBLE_SERVER_SOCKET": str(sock)},
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        shutil.rmtree(scratch, ignore_errors=True)
