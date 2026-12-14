"""Clean installed-wheel milestone gates for Wave 3 (F6.1, F6.2, F6.3, F6.4).

Builds ``cruxible-client`` and ``cruxible`` wheels from a clean copy outside the
repository checkout, installs them into a throwaway venv, boots a real local
daemon with ``--require-independent-approval``, and proves from that installed
wheel on unmodified ``cruxible-provider-runtime==0.6.0``:

1. Multi-target rev-77 atomic grouped-target ``cx.pipeline(..., outputs={...})``
   combining governed ``source_input(source_id=...)`` (remote Source) and
   ``state_input(query=...)`` (governed baselines), plain multi-output reducer
   published offline, independently approved Line & settle Mandate, atomic
   settlement across both SubjectKinds, declared domain refusal ``GateOutcome``
   (``review_required`` / ``retryable=False``), and a reviewed data-only
   baseline Claim change updating the settled output for a previously unseen
   routine input with ZERO provider rebuild and ZERO Mandate re-approval.
2. Mandatory F6.3 Installed-Wheel Crash/Restart Gate 1 (crash after durable
   arrival, before processing): land durable observation -> evaluate pending
   obligation -> stop real wheel daemon BEFORE dispatch -> restart real wheel
   daemon -> ``cruxible next`` discovers the exact pending obligation ->
   ``cruxible line dispatch`` reaches one authorized settled outcome and clears
   the obligation.
3. Mandatory F6.3 Installed-Wheel Crash/Restart Gate 2 (crash after commit,
   before acknowledgment): land durable observation -> evaluate -> commit run
   to Git ledger while crashing before ``LineDispatchStore`` acknowledgment ->
   wipe disposable SQLite projection -> restart real wheel daemon ->
   ``cruxible next`` sees the unacknowledged obligation -> redelivering via
   ``cruxible line dispatch`` recovers the original receipt, creates ZERO
   second commit or proposal, and clears the obligation.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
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

_MULTI_REDUCER = """from cruxible_provider_runtime import decline

def reduce(feed, baselines):
    data = feed.json()
    if data.get("mode") == "decline":
        raise decline(
            "ambiguous_waiver",
            "Multiple active waivers conflict for ADV-DECLINE.",
            affected_identities=["sec.advisory/ADV-DECLINE"],
            repair="Supersede the older waiver before re-running.",
        )
    thresholds = {row["component"]: row["min_major"] for row in baselines}
    advisories = []
    for item in data["items"]:
        min_major = thresholds.get(item["component"], 1)
        status = "affected" if item["observed_major"] < min_major else "not_affected"
        advisories.append({"slug": item["slug"], "status": status})
    ticks = [{"tick_id": data["tick_id"], "count": len(advisories)}]
    return {"advisories": advisories, "ticks": ticks}
"""

_SCRIPT_1_SEED = r"""
import json
import sys
from pathlib import Path
from typing import Annotated, Literal

import cruxible_client
import cruxible_core
from cruxible_client import Cruxible, Field, Subject
from cruxible_client.contracts.authoring.inputs import (
    CaptureContractInput,
    ContractInput,
)
from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.authoring.inputs import (
    QueryDefinitionInput,
    SourceInput,
)
from cruxible_client.contracts.query.definitions import QueryDefinitionSpec
from cruxible_client.contracts.query.grammar import (
    QueryClaimValueRef,
    QueryEntry,
    QueryProjection,
    QueryProjectionField,
)
from cruxible_client.contracts.sources import RemoteSourceSpec

venv_prefix = Path(sys.prefix).resolve()
client_file = Path(cruxible_client.__file__).resolve()
core_file = Path(cruxible_core.__file__).resolve()
assert client_file.is_relative_to(venv_prefix), client_file
assert core_file.is_relative_to(venv_prefix), core_file


class WheelW3Advisory(Subject):
    '''Advisory target.'''

    kind = "sec.advisory"
    slug: Annotated[str, Field(key=True, min_len=1, max_len=64)]
    status: Annotated[
        Literal["affected", "not_affected"],
        Field(role="observation", contracts=("sec.raw_feed",)),
    ]


class WheelW3Tick(Subject):
    '''Batch tick target.'''

    kind = "sec.tick"
    tick_id: Annotated[str, Field(key=True, min_len=1, max_len=64)]
    count: Annotated[int, Field(min=0, max=10000, role="observation", contracts=("sec.raw_feed",))]


class WheelW3Baseline(Subject):
    '''Governed component baseline.'''

    kind = "sec.baseline"
    component: Annotated[str, Field(key=True, min_len=1, max_len=64)]
    min_major: Annotated[int, Field(min=1, max=100, role="normative")]


with Cruxible.connect() as cx:
    with cx.tx(
        because="Seed Wave 3 vocabulary, baseline Query, and remote Source.",
        accept="never",
    ) as tx:
        tx.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="sec.raw_feed",
                    shape="http_response",
                    grade="observed",
                    max_bytes=16384,
                ),
            ),
        )
        tx.schema(WheelW3Advisory, WheelW3Tick, WheelW3Baseline)
        tx.add_definitions(
            ContractInput(
                kind="contract",
                name="sec.baseline_row",
                version=1,
                fields={
                    "component": "string{min_len: 1, max_len: 64}",
                    "min_major": "int{min: 1, max: 100}",
                },
                description="Projected baseline row.",
            ),
            QueryDefinitionInput(
                kind="query_definition",
                query_definition=QueryDefinitionSpec(
                    identity=ArtifactIdentity(kind="QueryDefinition", name="sec.active_baselines"),
                    entry=QueryEntry(binding="b", subject_kinds=("sec.baseline",)),
                    result_binding="b",
                    projection=QueryProjection(
                        fields=(
                            QueryProjectionField(
                                name="component",
                                value=QueryClaimValueRef(
                                    binding="b", predicate="sec.baseline.component"
                                ),
                            ),
                            QueryProjectionField(
                                name="min_major",
                                value=QueryClaimValueRef(
                                    binding="b", predicate="sec.baseline.min_major"
                                ),
                            ),
                        )
                    ),
                    row_contract="sec.baseline_row@1",
                ),
            ),
            SourceInput(
                kind="source",
                source_id="remote-adv-feed",
                spec=RemoteSourceSpec(
                    uri="https://feeds.example.com/advisories.json",
                    provider="example_feed",
                ),
                media_type="application/json",
            ),
        )
    assert tx.receipt is not None and tx.receipt.proposal_id is not None, tx.receipt
    print(
        json.dumps(
            {
                "client_file": str(client_file),
                "core_file": str(core_file),
                "seed_proposal_id": tx.receipt.proposal_id,
            }
        )
    )
"""

_SCRIPT_2_SEED_BASELINE_AND_PIPELINE = r"""
import json
from cruxible_client import Cruxible

with Cruxible.connect() as cx:
    with cx.tx(
        because="Initial governed baseline: openssl min_major=3.",
        accept="never",
    ) as b_tx:
        b_tx.put_raw("sec.baseline", "openssl", min_major=3)
    assert b_tx.receipt is not None and b_tx.receipt.proposal_id is not None
    print(json.dumps({"baseline_proposal_id": b_tx.receipt.proposal_id}))
"""

_SCRIPT_3_AUTHOR_MULTI_PIPELINE = r"""
import json
from cruxible_client import Cruxible

with Cruxible.connect() as cx:
    pipe = cx.pipeline(
        "sec.multi_triage",
        inputs=[
            cx.source_input(
                "feed",
                source_id="remote-adv-feed",
                capture_contract="sec.raw_feed",
            ),
            cx.state_input(
                "baselines",
                query="sec.active_baselines",
            ),
        ],
        outputs={
            "advisories": cx.target("sec.advisory", fields=("status",), create="if_absent"),
            "ticks": cx.target("sec.tick", fields=("count",), create="if_absent"),
        },
        refusals={
            "ambiguous_waiver": "Multiple active waivers conflict for one or more advisories.",
        },
        description="Multi-target advisory + tick pipeline over remote Source and baselines.",
        rationale="Author Wave 3 multi-target rev-77 pipeline.",
    )
    with cx.tx(because="Preview Wave 3 multi-target pipeline.", dry_run=True) as prev_tx:
        prev_tx.stage(pipe)
    assert prev_tx.receipt is not None and prev_tx.receipt.status in (
        "would_accept",
        "would_await_approval",
    ), prev_tx.receipt
    with cx.tx(because="Author Wave 3 multi-target rev-77 pipeline.", accept="never") as tx:
        tx.stage(pipe)
    assert tx.receipt is not None and tx.receipt.proposal_id is not None, tx.receipt
    print(json.dumps({"pipeline_proposal_id": tx.receipt.proposal_id}))
"""

_SCRIPT_4_BIND_LINES = r"""
import json
import sys
from cruxible_client import Cruxible
from cruxible_client.contracts.authoring.inputs import (
    LineInput,
    ProcedureMandateInput,
    TriggerInput,
)
from cruxible_client.contracts.procedures.line_specs import LineFindings
from cruxible_client.contracts.authoring.models import CaptureLandingByNameSchedule

pub_build = sys.argv[1]

with Cruxible.connect() as cx:
    pipe = cx.pipeline(
        "sec.multi_triage",
        inputs=[
            cx.source_input(
                "feed",
                source_id="remote-adv-feed",
                capture_contract="sec.raw_feed",
            ),
            cx.state_input(
                "baselines",
                query="sec.active_baselines",
            ),
        ],
        outputs={
            "advisories": cx.target("sec.advisory", fields=("status",), create="if_absent"),
            "ticks": cx.target("sec.tick", fields=("count",), create="if_absent"),
        },
        refusals={
            "ambiguous_waiver": "Multiple active waivers conflict for one or more advisories.",
        },
    )
    # 1. Manual/direct remote-source Line for Gate A.
    with cx.tx(
        because="Bind direct remote-source multi-target Line.",
        accept="never",
    ) as manual_tx:
        manual_tx.stage(
            pipe,
            line_name="sec.multi_line",
            provider=pub_build,
            mandate="settle",
            allow_create=True,
            expires="P30D",
        )
    assert manual_tx.receipt is not None and manual_tx.receipt.proposal_id is not None

    # 2. Trigger-driven Line (same pipeline & provider) for F6.3 Crash Gates 1 & 2.
    from cruxible_client.contracts.authoring.models import MandateScopeAuthoring

    with cx.tx(
        because="Bind capture-landing Trigger Line for F6.3 crash gates.",
        accept="never",
    ) as trig_tx:
        trig_tx.add_definitions(
            LineInput(
                kind="line",
                name="sec.trig_line",
                procedure_name="sec.multi_triage",
                bindings={"reduce": pub_build},
                findings=LineFindings(inbox=("item_held",)),
                max_authority="settle",
                trigger_input="fetch_feed.capture",
            ),
            ProcedureMandateInput(
                kind="procedure_mandate",
                name="sec.trig_line.mandate",
                line_name="sec.trig_line",
                grants="settle",
                namespace=("claims",),
                scope=tuple(
                    MandateScopeAuthoring.model_validate(
                        {
                            "claim_type": pred,
                            "changes": {
                                "create": {"basis": ["extracted", "derived"]},
                                "revise": {"basis": ["extracted", "derived"]},
                            },
                        }
                    )
                    for pred in ("sec.advisory.status", "sec.tick.count")
                ),
                subject_creation=("sec.advisory", "sec.tick"),
                expires="P30D",
            ),
            TriggerInput(
                kind="trigger",
                name="sec.feed_landing",
                line_name="sec.trig_line",
                schedule=CaptureLandingByNameSchedule(
                    capture_contract="sec.raw_feed",
                    logical_sources=("remote-adv-feed",),
                ),
            ),
        )
    assert trig_tx.receipt is not None and trig_tx.receipt.proposal_id is not None

    print(
        json.dumps(
            {
                "manual_line_proposal_id": manual_tx.receipt.proposal_id,
                "trig_line_proposal_id": trig_tx.receipt.proposal_id,
            }
        )
    )
"""

_SCRIPT_5_GATE_A_RUN1_DECLINE_BASELINE_RUN2 = r"""
import json
from cruxible_client import Cruxible

def _advisories(cx):
    return {
        str(row["slug"]): str(row["status"])
        for row in cx.query("sec.advisory", select=("slug", "status")).rows
    }

def _ticks(cx):
    return {
        str(row["tick_id"]): int(row["count"])
        for row in cx.query("sec.tick", select=("tick_id", "count")).rows
    }

with Cruxible.connect() as cx:
    # Routine input 1: openssl observed_major=3 against baseline min_major=3 -> not_affected.
    cx.admit_source_capture(
        "remote-adv-feed",
        capture_contract="sec.raw_feed",
        content=json.dumps(
            {
                "tick_id": "T1",
                "items": [{"slug": "ADV-W3-1", "component": "openssl", "observed_major": 3}],
            }
        ),
        uri="https://feeds.example.com/v1/adv.json",
    )
    run1 = cx.line("sec.multi_line").run()
    assert run1.status == "succeeded", run1.outcome
    assert run1.gate_outcome is not None and run1.gate_outcome.status == "settled"
    assert _advisories(cx) == {"ADV-W3-1": "not_affected"}
    assert _ticks(cx) == {"T1": 1}

    # Declared domain refusal (F6.2): review_required, retryable=False, exact code & repair.
    cx.admit_source_capture(
        "remote-adv-feed",
        capture_contract="sec.raw_feed",
        content=json.dumps({"mode": "decline", "tick_id": "T-DECL", "items": []}),
    )
    decl_run = cx.line("sec.multi_line").run()
    assert decl_run.status == "node_refused", decl_run.outcome
    assert decl_run.gate_outcome is not None
    assert decl_run.gate_outcome.status == "review_required"
    assert decl_run.gate_outcome.cause == "declared_domain_refusal"
    assert decl_run.gate_outcome.code == "ambiguous_waiver"
    assert decl_run.gate_outcome.affected_identities == ("sec.advisory/ADV-DECLINE",)
    assert decl_run.gate_outcome.retryable is False
    assert _ticks(cx) == {"T1": 1}

    # Propose data-only baseline update (min_major 3 -> 4) for reviewer approval.
    (openssl_row,) = cx.query("sec.baseline").rows
    upd = cx.set(
        f"sec.baseline/{openssl_row['subject_id']}",
        "min_major",
        4,
        because="Reviewed data-only baseline update: openssl min_major 3 -> 4.",
        accept="never",
    )
    assert upd.proposal is not None
    print(json.dumps({"baseline_update_proposal_id": upd.proposal.proposal_id}))
"""

_SCRIPT_6_GATE_A_RUN2 = r"""
import json
from cruxible_client import Cruxible

with Cruxible.connect() as cx:
    # Unseen routine input 2 under ORIGINAL build & live Mandate (no rebuild/re-approval).
    cx.admit_source_capture(
        "remote-adv-feed",
        capture_contract="sec.raw_feed",
        content=json.dumps(
            {
                "tick_id": "T2",
                "items": [{"slug": "ADV-W3-2", "component": "openssl", "observed_major": 3}],
            }
        ),
        uri="https://feeds.example.com/v2/adv.json",
    )
    run2 = cx.line("sec.multi_line").run()
    assert run2.status == "succeeded", run2.outcome
    assert run2.gate_outcome is not None and run2.gate_outcome.status == "settled"
    advisories = {
        str(row["slug"]): str(row["status"])
        for row in cx.query("sec.advisory", select=("slug", "status")).rows
    }
    ticks = {
        str(row["tick_id"]): int(row["count"])
        for row in cx.query("sec.tick", select=("tick_id", "count")).rows
    }
    assert advisories == {"ADV-W3-1": "not_affected", "ADV-W3-2": "affected"}, advisories
    assert ticks == {"T1": 1, "T2": 1}, ticks
    print(json.dumps({"advisories": advisories, "ticks": ticks}))
"""

_SCRIPT_7_ADMIT_CRASH_EVENT = r"""
import json
import sys
from cruxible_client import Cruxible

slug = sys.argv[1]
tick_id = sys.argv[2]
with Cruxible.connect() as cx:
    admitted = cx.admit_source_capture(
        "remote-adv-feed",
        capture_contract="sec.raw_feed",
        content=json.dumps(
            {
                "tick_id": tick_id,
                "items": [{"slug": slug, "component": "openssl", "observed_major": 3}],
            }
        ),
    )
    print(
        json.dumps(
            {
                "capture_digest": admitted.capture_digest,
                "event": admitted.event.model_dump(mode="json"),
            }
        )
    )
"""

_SCRIPT_8_CRASH_GATE2_COMMIT_WITHOUT_ACK = r"""
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from cruxible_client.contracts.line_dispatch import LineDispatchRequest
from cruxible_core.exhaust.line_dispatch import LineDispatchStore
from cruxible_core.governance.actor_context import GovernedActorContext
from cruxible_core.runtime.playbill_manager import PlaybillInstanceManager
from cruxible_core.service.procedures.line_dispatch import service_dispatch_line

state_root = Path(sys.argv[1])
instance_id = sys.argv[2]
occ_id = sys.argv[3]

manager = PlaybillInstanceManager()
instance = manager.get(instance_id)
before_oid = instance.accepted_coordinate().git_oid

orig_append = LineDispatchStore.append

def crash_on_ack(self, conn, kind, *args, **kwargs):
    if kind == "admitted":
        raise RuntimeError("simulated crash after commit before dispatch ack")
    return orig_append(self, conn, kind, *args, **kwargs)

LineDispatchStore.append = crash_on_ack
actor = GovernedActorContext(
    actor_type="human_user",
    actor_id="owner",
    org_id=instance_id,
    operation_id="crash-gate-2-sim",
    timestamp=datetime.now(UTC),
)
crashed = False
try:
    service_dispatch_line(
        instance,
        "sec.trig_line",
        LineDispatchRequest(occurrence_id=occ_id, limit=1),
        actor=actor,
        now=datetime.now(UTC),
        caller_rung=3,
        provider_runtime_operator=manager.provider_runtime_operator(),
        workspace_file_reader=manager.workspace_file_reader(instance_id),
    )
except RuntimeError as exc:
    if "simulated crash after commit" not in str(exc):
        raise
    crashed = True
finally:
    LineDispatchStore.append = orig_append

assert crashed, "expected simulated post-commit pre-ack crash"
committed_oid = instance.accepted_coordinate().git_oid
assert committed_oid != before_oid, "expected governed write to commit before crash"

# Wipe disposable SQLite projection to prove clean rebuild on daemon restart.
dispatch_db = LineDispatchStore(instance).path
if dispatch_db.exists():
    dispatch_db.unlink()
print(json.dumps({"before_oid": before_oid, "committed_oid": committed_oid}))
"""

_SCRIPT_9_VERIFY_FINAL_STATE = r"""
import json
from cruxible_client import Cruxible

with Cruxible.connect() as cx:
    advisories = {
        str(row["slug"]): str(row["status"])
        for row in cx.query("sec.advisory", select=("slug", "status")).rows
    }
    ticks = {
        str(row["tick_id"]): int(row["count"])
        for row in cx.query("sec.tick", select=("tick_id", "count")).rows
    }
    head = cx._client.head(cx._instance_id)
    assert head.coordinate is not None
    print(
        json.dumps(
            {
                "advisories": advisories,
                "ticks": ticks,
                "head_oid": head.coordinate.git_oid,
            }
        )
    )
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
        return self.bin_dir / ("cruxible.exe" if sys.platform == "win32" else "cruxible")

    @property
    def python_bin(self) -> Path:
        return self.bin_dir / ("python.exe" if sys.platform == "win32" else "python")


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
    timeout: int = 240,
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

    work = tmp_path_factory.mktemp("wheel-wave3-r3-gate")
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
    directory = tmp_path_factory.mktemp("wheel-wave3-wheelhouse")
    return provision_wheelhouse(
        directory,
        providers_checkout=provider_checkout_path(),
        repo_root=REPO_ROOT,
    )


def test_installed_wheel_wave3_multitarget_baseline_reuse_and_crash_gates(
    installed_wheel_env: InstalledWheelEnv,
    wheel_offline_wheelhouse: ProvisionedWheelhouse,
) -> None:
    """Wave 3 Installed-Wheel Milestone Gates (F6.1 + F6.2 + F6.3 Crash Gates 1 & 2 + F6.4)."""

    scratch = short_temporary_directory("cxw3")
    state = scratch / "s"
    workspace = scratch / "w"
    owner_keys = scratch / "ko"
    reviewer_keys = scratch / "kr"
    cold_uv_cache = scratch / "uvc"
    workspace.mkdir()
    cold_uv_cache.mkdir()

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
    py_bin = str(installed_wheel_env.python_bin)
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

    def stop_daemon() -> None:
        if sock.exists():
            _run(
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
            )

    def start_daemon() -> None:
        # Running a CLI read against the workspace cleanly auto-starts the local wheel daemon.
        _run(
            [cli_bin, "orient", "--json"],
            cwd=workspace,
            env=base_env,
        )
        assert sock.exists(), "expected restarted wheel daemon socket"

    try:
        # 1. Initialize instance with independent approval.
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
        instance_id = str(init_payload["instance_id"])
        assert instance_id.startswith("inst_")
        assert sock.exists()
        reviewer_env = {**base_env, "CRUXIBLE_ENV_FILE": init_payload["reviewer_settings_path"]}

        base_kit = init_payload.get("base_kit")
        if isinstance(base_kit, dict) and base_kit.get("proposal_id"):
            approve_as_reviewer(reviewer_env, str(base_kit["proposal_id"]))

        # 2. Seed vocabulary, baseline Query, and remote Source from installed wheel.
        s1 = workspace / "s1_seed.py"
        s1.write_text(_SCRIPT_1_SEED, encoding="utf-8")
        out1 = _parse_last_json(
            _run([cli_bin, "python", str(s1)], cwd=workspace, env=base_env).stdout
        )
        assert Path(str(out1["client_file"])).resolve().is_relative_to(venv_root)
        assert Path(str(out1["core_file"])).resolve().is_relative_to(venv_root)
        assert not Path(str(out1["client_file"])).resolve().is_relative_to(repo_root)
        approve_as_reviewer(reviewer_env, str(out1["seed_proposal_id"]))

        # 3. Seed initial baseline Claim (openssl min_major=3).
        s2 = workspace / "s2_baseline.py"
        s2.write_text(_SCRIPT_2_SEED_BASELINE_AND_PIPELINE, encoding="utf-8")
        out2 = _parse_last_json(
            _run([cli_bin, "python", str(s2)], cwd=workspace, env=base_env).stdout
        )
        approve_as_reviewer(reviewer_env, str(out2["baseline_proposal_id"]))

        # 4. Author multi-target rev-77 pipeline & inspect BOTH targets in proposal review.
        s3 = workspace / "s3_pipeline.py"
        s3.write_text(_SCRIPT_3_AUTHOR_MULTI_PIPELINE, encoding="utf-8")
        out3 = _parse_last_json(
            _run([cli_bin, "python", str(s3)], cwd=workspace, env=base_env).stdout
        )
        pipe_pid = str(out3["pipeline_proposal_id"])

        review_payload = json.loads(
            _run(
                [cli_bin, "proposal", "review", pipe_pid, "--json"],
                cwd=workspace,
                env=reviewer_env,
            ).stdout
        )
        proc_defs = [
            d
            for d in review_payload.get("definitions", [])
            if d.get("kind") == "Procedure" and d.get("name") == "sec.multi_triage"
        ]
        assert len(proc_defs) == 1, review_payload
        emitted_kinds = {em["subject_kind"] for em in proc_defs[0]["detail"]["emissions"]}
        assert emitted_kinds == {"sec.advisory", "sec.tick"}, proc_defs[0]["detail"]
        approve_as_reviewer(reviewer_env, pipe_pid)

        # 5. Publish plain multi-output reducer offline against runtime 0.6.0.
        reducer_path = workspace / "multi_triage.py"
        reducer_path.write_text(_MULTI_REDUCER, encoding="utf-8")
        pub_res = _run(
            [
                cli_bin,
                "provider",
                "publish",
                str(reducer_path),
                "--pipeline",
                "sec.multi_triage",
                "--offline",
                "--runtime-wheel",
                str(wheel_offline_wheelhouse.runtime_wheel),
                *dep_flags,
                "--json",
            ],
            cwd=workspace,
            env=offline_env,
        )
        pub = json.loads(pub_res.stdout)
        assert pub["install"]["status"] == "awaiting_approval", pub
        approve_as_reviewer(reviewer_env, str(pub["install"]["proposal_id"]))

        # 6. Bind manual Line (Gate A) + capture-landing Trigger Line (Crash Gates 1 & 2).
        s4 = workspace / "s4_bind.py"
        s4.write_text(_SCRIPT_4_BIND_LINES, encoding="utf-8")
        out4 = _parse_last_json(
            _run(
                [cli_bin, "python", str(s4), str(pub["install"]["build"])],
                cwd=workspace,
                env=base_env,
            ).stdout
        )
        approve_as_reviewer(reviewer_env, str(out4["manual_line_proposal_id"]))
        approve_as_reviewer(reviewer_env, str(out4["trig_line_proposal_id"]))

        # 7. GATE A: Run 1 settles both targets, declared refusal returns review_required,
        # data-only baseline update (3 -> 4), Run 2 settles both targets without rebuild/reapproval.
        s5 = workspace / "s5_gate_a1.py"
        s5.write_text(_SCRIPT_5_GATE_A_RUN1_DECLINE_BASELINE_RUN2, encoding="utf-8")
        out5 = _parse_last_json(
            _run([cli_bin, "python", str(s5)], cwd=workspace, env=base_env).stdout
        )
        approve_as_reviewer(reviewer_env, str(out5["baseline_update_proposal_id"]))

        s6 = workspace / "s6_gate_a2.py"
        s6.write_text(_SCRIPT_6_GATE_A_RUN2, encoding="utf-8")
        _run([cli_bin, "python", str(s6)], cwd=workspace, env=base_env)
        open_after_a = json.loads(
            _run(
                [cli_bin, "proposal", "list", "--status", "open", "--json"],
                cwd=workspace,
                env=base_env,
            ).stdout
        )
        assert open_after_a["entries"] == [], open_after_a

        def _iso(dt: datetime) -> str:
            return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

        # 8. GATE B (F6.3 Crash Gate 1): crash/stop real wheel daemon AFTER durable arrival,
        # BEFORE processing -> restart -> next discovers exact obligation -> dispatch settles once.
        s7 = workspace / "s7_admit.py"
        s7.write_text(_SCRIPT_7_ADMIT_CRASH_EVENT, encoding="utf-8")
        t_gate1_before = datetime.now(UTC) - timedelta(seconds=1)
        _run([cli_bin, "python", str(s7), "ADV-CRASH1", "T-CRASH1"], cwd=workspace, env=base_env)
        t_gate1_after = datetime.now(UTC) + timedelta(seconds=2)
        eval1 = json.loads(
            _run(
                [
                    cli_bin,
                    "line",
                    "evaluate",
                    "sec.trig_line",
                    "--since",
                    _iso(t_gate1_before),
                    "--until",
                    _iso(t_gate1_after),
                    "--json",
                ],
                cwd=workspace,
                env=base_env,
            ).stdout
        )
        pending_occs_1 = [
            o for o in eval1.get("occurrences", []) if o.get("obligation_state") == "pending"
        ]
        assert len(pending_occs_1) == 1, eval1
        occ_gate1 = str(pending_occs_1[0]["occurrence_id"])

        # Stop and restart the real installed-wheel daemon BEFORE processing!
        stop_daemon()
        start_daemon()

        next_gate1 = json.loads(
            _run([cli_bin, "next", "--json"], cwd=workspace, env=base_env).stdout
        )
        pending_next_1 = [
            item
            for item in next_gate1.get("items", [])
            if item.get("reason") == "line_work_pending"
        ]
        assert len(pending_next_1) == 1, next_gate1
        assert pending_next_1[0]["detail"]["oldest_obligations"][0]["occurrence_id"] == occ_gate1

        disp1 = json.loads(
            _run(
                [cli_bin, "line", "dispatch", "sec.trig_line", "--json"],
                cwd=workspace,
                env=base_env,
            ).stdout
        )
        assert len(disp1["items"]) == 1, disp1
        assert disp1["items"][0]["occurrence_id"] == occ_gate1
        assert disp1["items"][0]["obligation_state"] == "settled", disp1

        next_after_gate1 = json.loads(
            _run([cli_bin, "next", "--json"], cwd=workspace, env=base_env).stdout
        )
        assert not [
            i for i in next_after_gate1.get("items", []) if i.get("reason") == "line_work_pending"
        ], next_after_gate1

        # 9. GATE C (F6.3 Crash Gate 2): commit to ledger -> crash BEFORE dispatch ack ->
        # restart real wheel daemon -> redeliver exact occurrence -> recovers original receipt,
        # ZERO second commit/proposal, clears obligation!
        t_gate2_before = datetime.now(UTC)
        _run([cli_bin, "python", str(s7), "ADV-CRASH2", "T-CRASH2"], cwd=workspace, env=base_env)
        t_gate2_after = datetime.now(UTC) + timedelta(seconds=2)
        eval2 = json.loads(
            _run(
                [
                    cli_bin,
                    "line",
                    "evaluate",
                    "sec.trig_line",
                    "--since",
                    _iso(t_gate2_before),
                    "--until",
                    _iso(t_gate2_after),
                    "--json",
                ],
                cwd=workspace,
                env=base_env,
            ).stdout
        )
        pending_occs_2 = [
            o for o in eval2.get("occurrences", []) if o.get("obligation_state") == "pending"
        ]
        assert len(pending_occs_2) == 1, eval2
        occ_gate2 = str(pending_occs_2[0]["occurrence_id"])

        stop_daemon()

        s8 = workspace / "s8_crash_gate2.py"
        s8.write_text(_SCRIPT_8_CRASH_GATE2_COMMIT_WITHOUT_ACK, encoding="utf-8")
        out8 = _parse_last_json(
            _run(
                [py_bin, str(s8), str(state), instance_id, occ_gate2],
                cwd=installed_wheel_env.outside_cwd,
                env=base_env,
            ).stdout
        )
        committed_oid = str(out8["committed_oid"])

        # Restart real wheel daemon after post-commit pre-ack crash.
        start_daemon()

        next_gate2 = json.loads(
            _run([cli_bin, "next", "--json"], cwd=workspace, env=base_env).stdout
        )
        pending_next_2 = [
            item
            for item in next_gate2.get("items", [])
            if item.get("reason") == "line_work_pending"
        ]
        assert len(pending_next_2) == 1, next_gate2
        assert pending_next_2[0]["detail"]["oldest_obligations"][0]["occurrence_id"] == occ_gate2

        disp2 = json.loads(
            _run(
                [cli_bin, "line", "dispatch", "sec.trig_line", "--json"],
                cwd=workspace,
                env=base_env,
            ).stdout
        )
        assert len(disp2["items"]) == 1, disp2
        assert disp2["items"][0]["occurrence_id"] == occ_gate2
        assert disp2["items"][0]["status"] == "admitted"
        assert disp2["items"][0]["obligation_state"] == "settled", disp2
        assert disp2["items"][0]["written_coordinate"] == committed_oid

        # Verify ZERO second commit, ZERO open proposals, ZERO pending obligations!
        s9 = workspace / "s9_verify.py"
        s9.write_text(_SCRIPT_9_VERIFY_FINAL_STATE, encoding="utf-8")
        out9 = _parse_last_json(
            _run([cli_bin, "python", str(s9)], cwd=workspace, env=base_env).stdout
        )
        assert out9["head_oid"] == committed_oid, out9
        assert out9["advisories"] == {
            "ADV-W3-1": "not_affected",
            "ADV-W3-2": "affected",
            "ADV-CRASH1": "affected",
            "ADV-CRASH2": "affected",
        }, out9
        assert out9["ticks"] == {
            "T1": 1,
            "T2": 1,
            "T-CRASH1": 1,
            "T-CRASH2": 1,
        }, out9

        open_final = json.loads(
            _run(
                [cli_bin, "proposal", "list", "--status", "open", "--json"],
                cwd=workspace,
                env=base_env,
            ).stdout
        )
        assert open_final["entries"] == [], open_final
        next_final = json.loads(
            _run([cli_bin, "next", "--json"], cwd=workspace, env=base_env).stdout
        )
        assert not [
            i for i in next_final.get("items", []) if i.get("reason") == "line_work_pending"
        ], next_final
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
