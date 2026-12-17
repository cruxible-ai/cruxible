"""W3C-2 Deliverable B tests: local/isolated testing, file defaults, validation, parity, outcomes.

Covers:
1. Reusable side-effect-free ``Pipeline(...)`` declarations at module scope (zero HTTP/daemon I/O).
2. ``sdk-file-binding-defaults``: stable ``Read.file("...")`` and ``Read.file(glob=...)`` defaults
   without repetitive ``bindings={...}`` or ``capture_contract``/``logical_source`` boilerplate.
3. ``sdk-file-input-model-validation``: ``Read.file(..., model=...)`` (Pydantic ``BaseModel`` and
   ``TypedDict``) enforced identically locally in ``pipe.test(...)`` and in live ``line.run()``.
4. ``sdk-pipeline-test-inputs`` & ``dev.law/pipeline-test-input-isolation``:
   - Default ``pipe.test(cx, ...)`` hydrating workspace files + accepted state with individual
     ``inputs={...}`` overrides (mappings, ``bytes``, ``CaptureView``, and ``CaptureRef``).
   - ``isolated=True`` executing purely locally with ZERO SDK/HTTP/workspace calls (enforced by a
     mechanical HTTP request spy, including on missing required inputs).
5. ``dev.law/model-pipeline-state-symmetry``: local ``pipe.test(cx, evaluation_time=...)`` vs live
   ``line.run()`` parity over authored keys, canonical identities, declared refusals, and the T32
   attestation-expiry case.
6. ``sdk-pipeline-test-outcomes``: local simulation NEVER reports ``"settled"``, always sets
   ``settled=False``, returns explicit simulation statuses (``would_write``, ``no_changes``,
   ``held``, ``refused``), and leaves accepted state untouched.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import (
    Annotated,
    Any,
    ClassVar,
    Generic,
    Literal,
    NotRequired,
    Required,
    TypedDict,
    TypeVar,
)

import pytest
from cruxible_provider_runtime import Declined
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict
from pydantic import Field as PydanticField

from cruxible_client import (
    ClaimPolicy,
    Cruxible,
    CruxibleClient,
    Emit,
    Field,
    Pipeline,
    PipelineTestResult,
    Read,
    Ref,
    Refusals,
    Subject,
    cite,
)
from cruxible_client.authoring.pipeline import PipelineError
from cruxible_core.governance.keys import generate_client_principal_key
from cruxible_core.runtime import host_api
from cruxible_core.runtime.permissions import reset_permissions
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.server.app import create_app
from cruxible_core.server.credentials import reset_runtime_credential_store
from cruxible_core.server.registry import get_registry, reset_registry
from tests.test_server.conftest import playbill_http  # noqa: F401


class ReleaseArtifact(Subject):
    kind: ClassVar[str] = "w3c2b.release_artifact"
    slug: Annotated[str, Field(key=True, description="Authored release slug")]
    status: Annotated[
        Literal["pending", "approved", "blocked"],
        Field(
            role="normative",
            permitted_roles=("normative", "observation"),
            description="Release status",
        ),
    ]
    note: Annotated[
        str | None,
        Field(
            role="normative",
            permitted_roles=("normative", "observation"),
            description="Optional note",
        ),
    ] = None


class ReleaseBuild(Subject):
    kind: ClassVar[str] = "w3c2b.release_build"
    subject: Annotated[str, Field(key=True)]
    revision: Annotated[int, Field(key=True)]
    ready: bool


class AttestedWaiver(Subject):
    kind: ClassVar[str] = "w3c2b.waiver"
    decision: Annotated[
        Literal["allow", "deny"],
        Field(
            role="normative",
            policy=ClaimPolicy(
                evidence_requirement="self",
                evidence_stale_after="PT1H",
            ),
            description="Attested waiver decision",
        ),
    ]


class ContestedWaiver(Subject):
    kind: ClassVar[str] = "w3c2b.contested_waiver"
    decision: Annotated[
        Literal["allow", "deny"],
        Field(
            role="normative",
            policy=ClaimPolicy(
                evidence_requirement="self",
                evidence_stale_after="PT30M",
            ),
            description="Short-window waiver that expires ahead of the 1h waiver",
        ),
    ]


class AuditResult(Subject):
    kind: ClassVar[str] = "w3c2b.audit_result"
    verdict: Annotated[
        Literal["clear", "blocked"],
        Field(
            role="normative",
            permitted_roles=("normative", "observation"),
            description="Computed audit verdict",
        ),
    ]
    seen_json: Annotated[
        str,
        Field(
            role="normative",
            permitted_roles=("normative", "observation"),
            description="Canonical JSON of observed inputs",
        ),
    ]


class ReleaseFeedEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    slug: str = PydanticField(min_length=1)
    ready: bool
    note: str | None = None


class ReleaseFeedModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = PydanticField(ge=1)
    entries: list[ReleaseFeedEntry]


class GlobItemDict(TypedDict):
    id: str
    verdict: Literal["clear", "blocked"]


# Module-scope reusable declaration: MUST perform zero network/daemon I/O on import/construction.
def _module_scope_noop(feed: Any) -> list[dict[str, Any]]:
    raw = feed.json() if hasattr(feed, "json") else feed
    return [
        {"slug": item["slug"], "status": "approved" if item["ready"] else "blocked"}
        for item in raw.get("entries", [])
    ]


MODULE_SCOPE_MODEL_PIPE = Pipeline(
    "w3c2b.module_scope_model",
    inputs={"feed": Read.file("docs/release.json", model=ReleaseFeedModel)},
    output=Emit(ReleaseArtifact),
    fn=_module_scope_noop,
)

MODULE_SCOPE_STRING_PIPE = Pipeline(
    "w3c2b.module_scope_string",
    inputs={"feed": Read.file("docs/release.json")},
    output=Emit("w3c2b.audit_result", fields=("verdict", "seen_json")),
    fn=lambda feed: [{"id": "a1", "verdict": "clear", "seen_json": "{}"}],
)


def _make_sdk(
    client: TestClient,
    instance_id: str,
    workspace: Path,
    *,
    clock_fn: Any | None = None,
) -> Cruxible:
    workspace.mkdir(parents=True, exist_ok=True)
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=clock_fn or (lambda: datetime.now(UTC)),
    )


def _load_module(path: Path, name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_reusable_module_scope_declarations_and_isolated_zero_http_law(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Module-scope Pipeline is side-effect-free; isolated=True makes ZERO HTTP/workspace calls."""
    # Module-scope declarations already constructed without any daemon or client.
    assert MODULE_SCOPE_MODEL_PIPE.name == "w3c2b.module_scope_model"
    assert MODULE_SCOPE_STRING_PIPE.name == "w3c2b.module_scope_string"
    assert MODULE_SCOPE_STRING_PIPE._has_deferred_string_targets is True  # noqa: SLF001

    client, instance_id, _key = playbill_http
    workspace = tmp_path / "ws_iso"
    cx = _make_sdk(client, instance_id, workspace)
    with cx.tx(because="Seed ReleaseArtifact schema") as tx:
        tx.schema(ReleaseArtifact, AuditResult)
    cx.refresh()
    head_before = cx.coordinate

    # Write a workspace file that isolated=True MUST NOT read.
    (workspace / "docs").mkdir(parents=True, exist_ok=True)
    (workspace / "docs" / "release.json").write_text(
        json.dumps({"version": 1, "entries": [{"slug": "ws-leak", "ready": True}]}),
        encoding="utf-8",
    )

    # Mechanical spy enforcing dev.law/pipeline-test-input-isolation: ZERO HTTP calls!
    http_calls: list[tuple[str, str]] = []
    orig_request = client.request

    def _spy_request(method: str, url: Any, *args: Any, **kwargs: Any) -> Any:
        http_calls.append((method, str(url)))
        return orig_request(method, url, *args, **kwargs)

    monkeypatch.setattr(client, "request", _spy_request)

    # 1. isolated=True with explicit fixture bytes executes cleanly with ZERO HTTP calls.
    res_ok = MODULE_SCOPE_MODEL_PIPE.test(
        cx,
        isolated=True,
        inputs={
            "feed": json.dumps(
                {"version": 2, "entries": [{"slug": "rel-1", "ready": True}]}
            ).encode("utf-8")
        },
    )
    assert isinstance(res_ok, PipelineTestResult)
    assert http_calls == []
    assert res_ok.settled is False
    assert res_ok.isolated is True
    assert res_ok.status == "would_write"
    assert res_ok.status != "settled"
    assert res_ok.writes == {"release_artifact": [{"slug": "rel-1", "status": "approved"}]}
    assert res_ok.rows == res_ok.writes

    # 2. isolated=True with missing required input refuses locally with ZERO HTTP/workspace fetches!
    with pytest.raises(PipelineError, match=r"missing required test input"):
        MODULE_SCOPE_MODEL_PIPE.test(cx, isolated=True)
    assert http_calls == []

    # 3. isolated=True with state input + missing input also makes ZERO HTTP calls!
    pipe_with_state = Pipeline(
        "w3c2b.iso_state",
        inputs={
            "feed": Read.file("docs/release.json", model=ReleaseFeedModel),
            "existing": Read(ReleaseArtifact),
        },
        output=Emit(AuditResult),
        fn=lambda feed, existing: [
            {
                "id": "audit-1",
                "verdict": "clear",
                "seen_json": json.dumps(
                    {"feed_ver": feed.json()["version"], "existing_n": len(existing)},
                    sort_keys=True,
                ),
            }
        ],
    )
    with pytest.raises(PipelineError, match=r"missing required test input"):
        pipe_with_state.test(
            cx,
            isolated=True,
            inputs={"feed": {"version": 1, "entries": []}},
        )
    assert http_calls == []

    # Supplying both isolated fixtures works with ZERO HTTP calls and never mutates state.
    res_state = pipe_with_state.test(
        isolated=True,
        inputs={
            "feed": {"version": 3, "entries": []},
            "existing": [ReleaseArtifact(slug="rel-0", status="approved")],
        },
    )
    assert http_calls == []
    assert res_state.settled is False
    assert res_state.status == "would_write"
    assert json.loads(res_state.writes["audit_result"][0]["seen_json"]) == {
        "existing_n": 1,
        "feed_ver": 3,
    }

    # 4. All 4 explicit simulation outcomes (would_write, no_changes, held, refused), never settled.
    def _outcome_reducer(feed: Any) -> Any:
        mode = feed.json()["mode"]
        if mode == "empty":
            return []
        if mode == "hold":
            return {
                "audit_result": [],
                "holds": [{"target": "w3c2b.audit_result/a1", "reason": "r"}],
            }
        if mode == "refuse":
            raise Declined("blocked_mode", "Mode refused", repair="Pick another mode.")
        return [{"id": "a1", "verdict": "clear", "seen_json": "{}"}]

    outcome_pipe = Pipeline(
        "w3c2b.outcomes",
        inputs={"feed": Read.file("mode.json")},
        output=Emit(AuditResult),
        fn=_outcome_reducer,
        refusals={"blocked_mode": "Blocked test mode."},
    )
    r_write = outcome_pipe.test(isolated=True, inputs={"feed": {"mode": "write"}})
    r_empty = outcome_pipe.test(isolated=True, inputs={"feed": {"mode": "empty"}})
    r_held = outcome_pipe.test(isolated=True, inputs={"feed": {"mode": "hold"}})
    r_ref = outcome_pipe.test(isolated=True, inputs={"feed": {"mode": "refuse"}})
    for r in (r_write, r_empty, r_held, r_ref):
        assert r.settled is False
        assert r.status != "settled"
    assert r_write.status == "would_write" and len(r_write.writes["audit_result"]) == 1
    assert r_empty.status == "no_changes" and r_empty.writes == {"audit_result": []}
    assert r_held.status == "held" and len(r_held.holds) == 1
    assert r_ref.status == "refused" and r_ref.refusal is not None
    assert r_ref.refusal.code == "blocked_mode"
    assert r_ref.rows is None

    # Restore spy and verify accepted head is untouched.
    monkeypatch.setattr(client, "request", orig_request)
    cx.refresh()
    assert cx.coordinate == head_before


def test_file_binding_defaults_model_validation_and_capture_overrides_local_and_live(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """File binding defaults, Pydantic/TypedDict validation, CaptureView/Ref overrides, live run."""
    client, instance_id, _key = playbill_http
    workspace = tmp_path / "ws_file_val"
    workspace.mkdir(parents=True)
    host_api.attach_workspace(instance_id, str(workspace))
    manager = get_playbill_manager()
    operator = manager.provider_runtime_operator()
    monkeypatch.setattr(
        operator,
        "config",
        operator.config.model_copy(update={"workspace_allowed_roots": (str(workspace.resolve()),)}),
    )

    cx = _make_sdk(client, instance_id, workspace)
    with cx.tx(because="Seed schemas for file defaults and model validation") as tx:
        tx.schema(ReleaseArtifact, AuditResult)
    cx.refresh()

    # 1. File binding defaults: stable workspace path requires NO capture_contract/logical_source
    #    or bindings={...}, and cx.file_input defaults them too.
    default_cx_inp = cx.file_input("cfg", path="docs/cfg.json", model=ReleaseFeedModel)
    assert default_cx_inp.capture_contract == "cfg.raw"
    assert default_cx_inp.logical_source == "cfg.raw"
    assert default_cx_inp.file_input_schema is not None

    docs_dir = workspace / "docs"
    docs_dir.mkdir(parents=True)
    release_file = docs_dir / "release.json"
    valid_payload = {
        "version": 1,
        "entries": [
            {"slug": "core-080", "ready": True, "note": "green"},
            {"slug": "docs-080", "ready": False},
        ],
    }
    release_file.write_text(json.dumps(valid_payload), encoding="utf-8")

    # Reducer file (uses the same logic locally and inside live cas_python!)
    reducer_file = tmp_path / "release_reducer.py"
    reducer_file.write_text(
        "def reduce_release(feed):\n"
        "    data = feed.json()\n"
        "    out = []\n"
        "    for item in data['entries']:\n"
        "        row = {\n"
        "            'slug': item['slug'],\n"
        "            'status': 'approved' if item['ready'] else 'blocked',\n"
        "        }\n"
        "        if item.get('note') is not None:\n"
        "            row['note'] = item['note']\n"
        "        out.append(row)\n"
        "    return out\n",
        encoding="utf-8",
    )
    mod_name = "w3c2b_release_reducer_mod"
    mod = _load_module(reducer_file, mod_name)
    try:
        pipe = Pipeline(
            "w3c2b.release_sync",
            inputs={"feed": Read.file("docs/release.json", model=ReleaseFeedModel)},
            output=Emit(ReleaseArtifact),
            fn=mod.reduce_release,
        )

        # Default pipe.test(cx) hydrates omitted workspace file automatically!
        head_before_test = cx.coordinate
        res_hydrated = pipe.test(cx)
        assert res_hydrated.settled is False
        assert res_hydrated.status == "would_write"
        assert res_hydrated.writes == {
            "release_artifact": [
                {"slug": "core-080", "status": "approved", "note": "green"},
                {"slug": "docs-080", "status": "blocked"},
            ]
        }

        # Override with invalid bytes -> refused locally BEFORE reducer runs!
        bad_payload = {"version": 0, "entries": [{"slug": "", "ready": "yes", "extra_key": 1}]}
        res_bad_local = pipe.test(cx, inputs={"feed": json.dumps(bad_payload).encode("utf-8")})
        assert res_bad_local.status == "refused"
        assert res_bad_local.settled is False
        assert res_bad_local.refusal is not None
        assert res_bad_local.refusal.code == "file_input_validation_failed"
        assert (
            "version" in res_bad_local.refusal.message or "extra" in res_bad_local.refusal.message
        )
        cx.refresh()
        assert cx.coordinate == head_before_test

        # Override with real CaptureView AND CaptureRef from daemon!
        alt_file = docs_dir / "alt.json"
        alt_file.write_text(
            json.dumps({"version": 2, "entries": [{"slug": "cap-slug", "ready": True}]}),
            encoding="utf-8",
        )
        with cx.tx(because="Record an accepted Capture for docs/alt.json") as tx_cap:
            tx_cap.put(
                AuditResult(id="cap-seed", verdict="clear", seen_json="{}"),
                cite=cite(alt_file, whole=True),
            )
        assert tx_cap.receipt is not None and tx_cap.receipt.status == "accepted"
        cx.refresh()
        head_before_capture_tests = cx.coordinate
        cap_claims = cx.get("Subject:w3c2b.audit_result/cap-seed").claims(
            "w3c2b.audit_result.verdict"
        )
        cap_ref = cap_claims[0].captures[0]
        cap_view = cx.capture(cap_ref)

        res_from_view = pipe.test(cx, inputs={"feed": cap_view})
        assert res_from_view.status == "would_write"
        assert res_from_view.writes == {
            "release_artifact": [{"slug": "cap-slug", "status": "approved"}]
        }

        res_from_ref = pipe.test(cx, inputs={"feed": cap_ref})
        assert res_from_ref.writes == res_from_view.writes

        # isolated=True refuses CaptureRef without making HTTP calls.
        with pytest.raises(PipelineError, match=r"isolated=True"):
            pipe.test(cx, isolated=True, inputs={"feed": cap_ref})

        # Testing with CaptureView + CaptureRef left accepted head unchanged!
        cx.refresh()
        assert cx.coordinate == head_before_capture_tests

        # Stage and enable WITHOUT passing redundant bindings={...} (derived from Read.file!).
        with cx.tx(because="Stage release_sync with Read.file default bindings") as tx:
            tx.stage(pipe, line_name="w3c2b.release_sync", mandate="settle", expires="P30D")
        assert tx.receipt is not None and tx.receipt.status == "accepted"
        cx.refresh()
        cx.line("w3c2b.release_sync").enable()

        # Live run with valid workspace file settles matching local pipe.test() rows!
        run_ok = cx.line("w3c2b.release_sync").run()
        assert run_ok.status == "succeeded", (run_ok.status, run_ok.outcome.terminal)
        cx.refresh()
        live_items = {item.slug: (item.status, item.note) for item in cx.list(ReleaseArtifact)}
        assert live_items == {
            "core-080": ("approved", "green"),
            "docs-080": ("blocked", None),
        }

        # Now corrupt workspace file to violate ReleaseFeedModel: live provider MUST refuse with
        # the EXACT same `file_input_validation_failed` code BEFORE invoking reducer!
        release_file.write_text(json.dumps(bad_payload), encoding="utf-8")
        run_bad = cx.line("w3c2b.release_sync").run()
        assert run_bad.status == "node_refused", (run_bad.status, run_bad.outcome.terminal)
        assert run_bad.gate_outcome is not None
        assert run_bad.gate_outcome.code == "file_input_validation_failed"
        assert run_bad.gate_outcome.code == res_bad_local.refusal.code

        # Also verify TypedDict model validation on Read.file(glob=..., model=GlobItemDict).
        glob_pipe = Pipeline(
            "w3c2b.glob_typeddict",
            inputs={"items": Read.file(glob="items/*.json", model=GlobItemDict)},
            output=Emit(AuditResult),
            fn=lambda items: [
                {"id": v.json()["id"], "verdict": v.json()["verdict"], "seen_json": "{}"}
                for v in items
            ],
        )
        g_ok = glob_pipe.test(
            isolated=True,
            inputs={"items": [{"id": "g1", "verdict": "clear"}]},
        )
        assert g_ok.status == "would_write"
        g_bad = glob_pipe.test(
            isolated=True,
            inputs={"items": [{"id": "g1", "verdict": "invalid_enum"}]},
        )
        assert g_bad.status == "refused"
        assert g_bad.refusal is not None
        assert g_bad.refusal.code == "file_input_validation_failed"
    finally:
        sys.modules.pop(mod_name, None)


def test_local_to_live_parity_authored_keys_canonical_ids_and_t32_attestation_expiry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """dev.law/model-pipeline-state-symmetry: local pipe.test vs live line.run including T32."""
    state = tmp_path / "server-state"
    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(state))
    monkeypatch.delenv("CRUXIBLE_SERVER_AUTH", raising=False)
    monkeypatch.delenv("CRUXIBLE_SERVER_TOKEN", raising=False)
    monkeypatch.delenv("CRUXIBLE_PRINCIPAL_KEY", raising=False)
    monkeypatch.delenv("CRUXIBLE_PRINCIPAL_ID", raising=False)
    reset_permissions()
    reset_registry()
    reset_runtime_credential_store()
    get_playbill_manager().clear()

    registered = get_registry().create_governed_instance_with_id("inst_w3c2b_t32")
    instance_id = registered.record.instance_id
    managed = Path(registered.record.location)
    owner = generate_client_principal_key(
        tmp_path / "owner-custody",
        principal_id="operator",
        kind="ordinary",
        forbidden_roots=(managed, state),
    )
    workspace = tmp_path / "ws_t32"
    workspace.mkdir(parents=True, exist_ok=True)
    host_api.attach_workspace(instance_id, str(workspace))

    t_now = datetime.now(UTC).replace(microsecond=0)
    t_before = t_now + timedelta(seconds=30)
    t_mid = t_now + timedelta(minutes=45)
    t_expire = t_now + timedelta(hours=1)
    t_after_expiry = t_now + timedelta(hours=2)
    current_clock = [t_now]

    mod_name = "w3c2b_t32_parity_reducer_mod"
    try:
        with TestClient(create_app()) as http_client:
            init_resp = http_client.post(
                f"/api/v1/{instance_id}/init",
                json={
                    "require_independent_approval": False,
                    "principals": [owner.principal.model_dump(mode="json")],
                },
            )
            assert init_resp.status_code == 200, init_resp.text

            manager = get_playbill_manager()
            operator = manager.provider_runtime_operator()
            monkeypatch.setattr(
                operator,
                "config",
                operator.config.model_copy(
                    update={"workspace_allowed_roots": (str(workspace.resolve()),)}
                ),
            )

            cx = _make_sdk(
                http_client,
                instance_id,
                workspace,
                clock_fn=lambda: current_clock[0],
            )
            waiver_file = workspace / "waiver_evidence.txt"
            waiver_file.write_text("signed waiver approval\n", encoding="utf-8")
            with cx.tx(because="Seed T32 schemas and authored-key subject") as tx:
                tx.schema(
                    ReleaseArtifact, ReleaseBuild, AttestedWaiver, ContestedWaiver, AuditResult
                )
                tx.put(ReleaseBuild(subject="Fast API", revision=0, ready=False))
                tx.put(ReleaseArtifact(slug="Svc Alpha", status="approved"))
            assert tx.receipt is not None and tx.receipt.status == "accepted"
            cx.refresh()

            with cx.tx(because="Record expiring and contested waivers at t_now") as tx_w:
                tx_w.put(
                    AttestedWaiver(key="FastAPI/v1", decision="allow"),
                    cite=cite(waiver_file, whole=True),
                )
                tx_w.put(
                    ContestedWaiver(id="waiver-contested", decision="allow"),
                    cite=cite(waiver_file, whole=True),
                )
            assert tx_w.receipt is not None and tx_w.receipt.status == "accepted"
            cx.refresh()

            # Attest waiver-expiring (support until t_expire) and waiver-contested
            # (temporary contradict until t_expire) using real Ed25519 signing.
            signer = cx.attestation_signer("operator", key=owner.private_key_path)
            cx.attest(
                Ref(AttestedWaiver, "fastapi-v1"),
                field="decision",
                stance="support",
                signer=signer,
                valid_until=t_expire,
            )
            cx.attest(
                Ref(ContestedWaiver, "waiver-contested"),
                field="decision",
                stance="contradict",
                signer=signer,
                valid_until=t_expire,
            )

            (workspace / "check.json").write_text(
                json.dumps({"refuse": False}),
                encoding="utf-8",
            )
            reducer_file = tmp_path / "t32_parity_reducer.py"
            reducer_file.write_text(
                "import json\n"
                "from enum import StrEnum\n"
                "from cruxible_provider_runtime import decline\n\n"
                "class Codes(StrEnum):\n"
                "    BLOCKED = 'audit_blocked'\n\n"
                "def evaluate(trigger, releases, builds, waivers, contested):\n"
                "    cfg = trigger.json()\n"
                "    if cfg.get('refuse'):\n"
                "        raise decline(Codes.BLOCKED, 'Refused by trigger flag.')\n"
                "    snapshot = {\n"
                "        'builds': builds,\n"
                "        'releases': sorted(releases, key=lambda r: r['subject_id']),\n"
                "        'waivers': sorted(waivers, key=lambda r: r['subject_id']),\n"
                "        'contested': sorted(contested, key=lambda r: r['subject_id']),\n"
                "    }\n"
                "    expiring_ok = any(\n"
                "        w.get('decision') == 'allow' for w in snapshot['waivers']\n"
                "    )\n"
                "    verdict = 'clear' if expiring_ok else 'blocked'\n"
                "    seen = json.dumps(snapshot, sort_keys=True)\n"
                "    return [{'id': 't32-echo', 'verdict': verdict, 'seen_json': seen}]\n",
                encoding="utf-8",
            )
            mod = _load_module(reducer_file, mod_name)
            codes = Refusals.from_enum(mod.Codes)
            pipe = Pipeline(
                "w3c2b.t32_parity",
                inputs={
                    "trigger": Read.file("check.json"),
                    "releases": Read(ReleaseArtifact, fields=["status"]),
                    "builds": Read(ReleaseBuild, fields=["ready"]),
                    "waivers": Read(AttestedWaiver),
                    "contested": Read(ContestedWaiver),
                },
                output=Emit(AuditResult),
                fn=mod.evaluate,
                refusals=codes,
            )

            # Patch daemon clock to current_clock[0] so live execution uses the exact same instant.
            from cruxible_core.procedures.execution import SystemProcedureClock

            monkeypatch.setattr(SystemProcedureClock, "now", lambda _self: current_clock[0])

            # Stage & enable pipeline under t_now clock.
            with cx.tx(because="Stage T32 parity pipeline") as tx_stage:
                tx_stage.stage(
                    pipe,
                    line_name="w3c2b.t32_parity",
                    mandate="settle",
                    valid_from=t_now - timedelta(minutes=1),
                    expires="P30D",
                )
            assert tx_stage.receipt is not None and tx_stage.receipt.status == "accepted"
            cx.refresh()
            cx.line("w3c2b.t32_parity").enable()

            # A. Before expiry (t_before): BOTH waiver-expiring (1h) and waiver-contested (30m)
            #    are current (visible) -> verdict == 'clear' identically in local and live!
            current_clock[0] = t_before
            local_before = pipe.test(cx, evaluation_time=t_before)
            assert local_before.status == "would_write" and local_before.settled is False
            local_before_row = local_before.writes["audit_result"][0]
            assert local_before_row["verdict"] == "clear"
            before_snap = json.loads(local_before_row["seen_json"])
            assert before_snap["waivers"] == [
                {"decision": "allow", "id": "FastAPI/v1", "subject_id": "fastapi-v1"}
            ]
            assert before_snap["contested"] == [
                {"decision": "allow", "id": "waiver-contested", "subject_id": "waiver-contested"}
            ]

            assert before_snap["builds"] == [
                {"subject": "Fast API", "revision": 0, "ready": False, "subject_id": "fast-api--0"}
            ]
            assert before_snap["releases"] == [
                {"slug": "Svc Alpha", "subject_id": "svc-alpha", "status": "approved"}
            ]
            fixtures = {
                "trigger": {"refuse": False},
                "builds": [ReleaseBuild(subject="Fast API", revision=0, ready=False)],
                "releases": [ReleaseArtifact(slug="Svc Alpha", status="approved")],
                "waivers": [AttestedWaiver(key="FastAPI/v1", decision="allow")],
                "contested": [ContestedWaiver(id="waiver-contested", decision="allow")],
            }
            fixture = pipe.test(isolated=True, inputs=fixtures)
            assert fixture.writes == local_before.writes

            live_before = cx.line("w3c2b.t32_parity").run()
            assert live_before.status == "succeeded", (
                live_before.status,
                live_before.outcome.terminal,
            )
            cx.refresh()
            live_before_audit = cx.get(AuditResult, "t32-echo")
            assert live_before_audit.seen_json == local_before_row["seen_json"]
            assert live_before_audit.verdict == local_before_row["verdict"] == "clear"

            # Live acceptance refuses key_contended. Supply two distinct visible
            # values at the query boundary to exercise surface_conflicts, and
            # simulate an absent single key. Conflicts refuse the whole read.
            from cruxible_core.query.backends import DirectClaimFactIndex

            claims_on = DirectClaimFactIndex.claims_on

            conflicts: dict[str, str] = {}

            def competing_values(index: Any, path: str, predicate: str) -> tuple[Any, ...]:
                if predicate == "w3c2b.release_artifact.slug":
                    return ()
                values = claims_on(index, path, predicate)
                other = conflicts.get(predicate)
                return values if other is None else values + claims_on(index, path, other)

            with monkeypatch.context() as competing:
                competing.setattr(DirectClaimFactIndex, "claims_on", competing_values)
                current_clock[0] += timedelta(seconds=1)
                missing = ReleaseArtifact._from_read(  # noqa: SLF001
                    subject_id="svc-alpha",
                    values={"status": "approved"},
                    claims_by_field={},
                    conflicts_by_field={},
                )
                absent = pipe.test(cx, evaluation_time=current_clock[0])
                missing_inputs = {**fixtures, "releases": [missing]}
                assert pipe.test(isolated=True, inputs=missing_inputs).writes == absent.writes
                snapshot = json.loads(absent.writes["audit_result"][0]["seen_json"])
                assert snapshot["releases"] == [{"subject_id": "svc-alpha", "status": "approved"}]
                assert cx.line("w3c2b.t32_parity").run().status == "succeeded"
                cx.refresh()
                assert json.loads(cx.get(AuditResult, "t32-echo").seen_json) == snapshot

                waiver = AttestedWaiver._from_read(  # noqa: SLF001
                    subject_id="fastapi-v1",
                    values={"decision": "allow"},
                    claims_by_field={},
                    conflicts_by_field={},
                    default_key_conflict=("first", "second"),
                )
                build = ReleaseBuild._from_read(  # noqa: SLF001
                    subject_id="fast-api--0",
                    values={"revision": 0, "ready": False},
                    claims_by_field={},
                    conflicts_by_field={"subject": ("first", "second")},
                )
                for name, row, slot, other_slot in (
                    ("waivers", waiver, "waiver.id", "waiver.decision"),
                    ("builds", build, "release_build.subject", "release_build.ready"),
                ):
                    conflicts.clear()
                    conflicts[f"w3c2b.{slot}"] = f"w3c2b.{other_slot}"
                    current_clock[0] += timedelta(seconds=1)
                    conflicted = pipe.test(cx, evaluation_time=current_clock[0])
                    conflict_fixture = pipe.test(
                        isolated=True,
                        inputs={**missing_inputs, name: [row]},
                    )
                    for simulation in (conflicted, conflict_fixture):
                        assert simulation.status == "refused"
                        assert simulation.refusal is not None
                        assert simulation.refusal.code == "query_contract_violated"
                        assert simulation.writes == {}
                    run = cx.line("w3c2b.t32_parity").run()
                    assert run.status == "admission_refused", run.outcome.terminal
                    assert run.outcome.terminal.code == "query_contract_violated"

            # B1. Mid window (t_mid = t_now + 45m): 30m waiver expired (hidden) while 1h waiver
            #     remains current (visible) -> IDENTICAL rows locally and live!
            current_clock[0] = t_mid
            local_mid = pipe.test(cx, evaluation_time=t_mid)
            assert local_mid.status == "would_write" and local_mid.settled is False
            local_mid_row = local_mid.writes["audit_result"][0]
            mid_snap = json.loads(local_mid_row["seen_json"])
            assert mid_snap["waivers"] == [
                {"decision": "allow", "id": "FastAPI/v1", "subject_id": "fastapi-v1"}
            ]
            assert mid_snap["contested"] == [
                {"id": "waiver-contested", "subject_id": "waiver-contested"}
            ]

            live_mid = cx.line("w3c2b.t32_parity").run()
            assert live_mid.status == "succeeded", (
                live_mid.status,
                live_mid.outcome.terminal,
            )
            cx.refresh()
            live_mid_audit = cx.get(AuditResult, "t32-echo")
            assert live_mid_audit.seen_json == local_mid_row["seen_json"]
            assert live_mid_audit.verdict == local_mid_row["verdict"] == "clear"

            # B2. After T32 expiry (t_after_expiry = t_now + 2h): BOTH waivers expired (hidden)
            #     -> verdict == 'blocked' and IDENTICAL rows in local pipe.test AND live line.run()!
            current_clock[0] = t_after_expiry
            local_after = pipe.test(cx, evaluation_time=t_after_expiry)
            assert local_after.status == "would_write" and local_after.settled is False
            local_after_row = local_after.writes["audit_result"][0]
            assert local_after_row["verdict"] == "blocked"
            after_snap = json.loads(local_after_row["seen_json"])
            assert after_snap["waivers"] == [{"id": "FastAPI/v1", "subject_id": "fastapi-v1"}]
            assert after_snap["contested"] == [
                {"id": "waiver-contested", "subject_id": "waiver-contested"}
            ]
            # Authored key field `slug` + canonical `subject_id` both present identically!
            assert len(after_snap["releases"]) == 1
            assert after_snap["releases"][0]["slug"] == "Svc Alpha"
            assert after_snap["releases"][0]["subject_id"]

            live_after = cx.line("w3c2b.t32_parity").run()
            assert live_after.status == "succeeded", (
                live_after.status,
                live_after.outcome.terminal,
            )
            cx.refresh()
            live_after_audit = cx.get(AuditResult, "t32-echo")
            assert live_after_audit.seen_json == local_after_row["seen_json"]
            assert live_after_audit.verdict == local_after_row["verdict"] == "blocked"

            # C. Declared refusal parity: same refusal code locally and live!
            t_refuse = t_after_expiry + timedelta(seconds=5)
            current_clock[0] = t_refuse
            (workspace / "check.json").write_text(json.dumps({"refuse": True}), encoding="utf-8")
            local_ref = pipe.test(cx, evaluation_time=t_refuse)
            assert local_ref.status == "refused" and local_ref.refusal is not None
            assert local_ref.refusal.code == "audit_blocked"

            live_ref = cx.line("w3c2b.t32_parity").run()
            assert live_ref.status == "node_refused", (live_ref.status, live_ref.outcome.terminal)
            assert live_ref.gate_outcome is not None
            assert live_ref.gate_outcome.code == local_ref.refusal.code == "audit_blocked"
            assert live_ref.gate_outcome.code in codes and codes.matches(live_ref.gate_outcome)
    finally:
        sys.modules.pop(mod_name, None)
        get_playbill_manager().clear()
        reset_runtime_credential_store()
        reset_registry()
        reset_permissions()


class EvenBatchModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    count: Annotated[int, PydanticField(multiple_of=2)]
    step: Annotated[float, PydanticField(multiple_of=0.1)] = 0.3


def test_file_model_multiple_of_local_and_live_and_query_pagination(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Findings #7B & #8: multipleOf validation local+live AND Read.query pagination <= 500."""
    import cruxible_client.contracts._read_limits as read_limits
    from cruxible_client.contracts.artifacts import ArtifactIdentity
    from cruxible_client.contracts.authoring.inputs import (
        ContractFieldInput,
        ContractInput,
        QueryDefinitionInput,
    )
    from cruxible_client.contracts.query.definitions import (
        QueryDefinitionSpec,
        QueryEvaluationPolicy,
    )
    from cruxible_client.contracts.query.grammar import (
        QueryBudgets,
        QueryClaimValueRef,
        QueryEntry,
        QueryOrdering,
        QueryProjection,
        QueryProjectionField,
        QuerySubjectFieldRef,
    )

    client, instance_id, _key = playbill_http
    workspace = tmp_path / "ws_mof_qpage"
    workspace.mkdir(parents=True, exist_ok=True)
    host_api.attach_workspace(instance_id, str(workspace))
    manager = get_playbill_manager()
    operator = manager.provider_runtime_operator()
    monkeypatch.setattr(
        operator,
        "config",
        operator.config.model_copy(update={"workspace_allowed_roots": (str(workspace.resolve()),)}),
    )

    cx = _make_sdk(client, instance_id, workspace)
    row_contract_name = "w3c2b.approved_release_row"
    query_name = "w3c2b.approved_releases"
    query_spec = QueryDefinitionSpec(
        identity=ArtifactIdentity(kind="QueryDefinition", name=query_name),
        description="Approved releases for paginated Read.query test",
        entry=QueryEntry(
            binding="s",
            subject_kinds=(ReleaseArtifact.subject_kind(),),
            live_subjects_only=True,
        ),
        result_binding="s",
        result_shape="subject",
        result_cardinality="many",
        dedupe="subject",
        projection=QueryProjection(
            fields=(
                QueryProjectionField(
                    name="slug",
                    value=QueryClaimValueRef(
                        binding="s", predicate=f"{ReleaseArtifact.subject_kind()}.slug"
                    ),
                ),
                QueryProjectionField(
                    name="subject_id",
                    value=QuerySubjectFieldRef(binding="s", field="subject_id"),
                ),
            )
        ),
        orderings=(
            QueryOrdering(
                key=QuerySubjectFieldRef(binding="s", field="subject_id"),
                direction="ascending",
                value_type="string",
            ),
        ),
        row_contract=f"{row_contract_name}@1",  # type: ignore[arg-type]
        evaluation_policy=QueryEvaluationPolicy(
            visible_verdicts=("supported",),
            visible_currency=("current",),
            conflict_behavior="surface_conflicts",
        ),
        default_budgets=QueryBudgets(max_results=500, max_traversal_depth=0),
        maximum_budgets=QueryBudgets(max_results=500, max_traversal_depth=0),
    )
    with cx.tx(because="Seed ReleaseArtifact, AuditResult, and named query") as tx:
        tx.schema(ReleaseArtifact, AuditResult)
        tx.add_definitions(
            ContractInput(
                kind="contract",
                name=row_contract_name,
                version=1,
                fields={
                    "subject_id": ContractFieldInput(type="string"),
                    "slug": ContractFieldInput(type="string?"),
                },
            ),
            QueryDefinitionInput(
                kind="query_definition",
                query_definition=query_spec,
            ),
        )
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    cx.refresh()
    with cx.tx(because="Seed 5 approved ReleaseArtifact subjects") as tx_seed:
        for i in range(5):
            tx_seed.put(ReleaseArtifact(slug=f"svc-{i:02d}", status="approved"))
    assert tx_seed.receipt is not None and tx_seed.receipt.status == "accepted"
    cx.refresh()

    mod_name = "w3c2b_mof_query_mod"
    try:
        reducer_file = tmp_path / "mof_query_reducer.py"
        reducer_file.write_text(
            "import json\n\n"
            "def reduce(batch, approved):\n"
            "    doc = batch.json()\n"
            "    slugs = sorted(str(r.get('slug', '')) for r in approved)\n"
            "    payload = {'count': doc['count'], 'slugs': slugs}\n"
            "    return [{\n"
            "        'id': 'mof-1',\n"
            "        'verdict': 'clear',\n"
            "        'seen_json': json.dumps(payload, sort_keys=True),\n"
            "    }]\n",
            encoding="utf-8",
        )
        mod = _load_module(reducer_file, mod_name)
        pipe = Pipeline(
            "w3c2b.mof_query_gate",
            inputs={
                "batch": Read.file("batch.json", model=EvenBatchModel),
                "approved": Read.query("w3c2b.approved_releases"),
            },
            output=Emit(AuditResult),
            fn=mod.reduce,
        )

        # Finding #7B: multiple_of=2 rejects count=3, accepts count=4 & step=0.3 locally!
        bad_local = pipe.test(
            isolated=True,
            inputs={"batch": {"count": 3, "step": 0.3}, "approved": []},
        )
        assert bad_local.status == "refused" and bad_local.refusal is not None
        assert bad_local.refusal.code == "file_input_validation_failed"
        assert "multiple of 2" in bad_local.refusal.message

        # Finding #8: Default pipe.test(cx) on Read.query respects QUERY_MAX_LIMIT & paginates!
        (workspace / "batch.json").write_text(
            json.dumps({"count": 4, "step": 0.3}), encoding="utf-8"
        )
        # First test default QUERY_MAX_LIMIT == 500 (never sends limit=10_000!)
        res_default = pipe.test(cx)
        assert res_default.status == "would_write" and res_default.settled is False
        seen_default = json.loads(res_default.writes["audit_result"][0]["seen_json"])
        assert seen_default["count"] == 4
        assert seen_default["slugs"] == [f"svc-{i:02d}" for i in range(5)]

        # Now force multi-page pagination with page size 2 across 5 rows (3 pages via next_cursor)!
        observed_limits: list[int] = []
        orig_query = cx.query

        def _spy_query(*args: Any, **kwargs: Any) -> Any:
            if "limit" in kwargs:
                observed_limits.append(int(kwargs["limit"]))
            return orig_query(*args, **kwargs)

        monkeypatch.setattr(read_limits, "QUERY_MAX_LIMIT", 2)
        monkeypatch.setattr(cx, "query", _spy_query)
        res_paged = pipe.test(cx)
        assert res_paged.status == "would_write" and res_paged.settled is False
        seen_paged = json.loads(res_paged.writes["audit_result"][0]["seen_json"])
        assert seen_paged["slugs"] == [f"svc-{i:02d}" for i in range(5)]
        assert len(observed_limits) >= 3
        assert all(lim <= 2 for lim in observed_limits)
        monkeypatch.setattr(cx, "query", orig_query)
        monkeypatch.setattr(read_limits, "QUERY_MAX_LIMIT", 500)

        # Stage and verify live multiple_of=2 parity (count=4 succeeds, count=3 refuses)!
        with cx.tx(because="Stage multiple_of + query pipeline") as tx_p:
            tx_p.stage(
                pipe,
                line_name="w3c2b.mof_query_gate",
                mandate="settle",
                expires="P7D",
            )
        assert tx_p.receipt is not None and tx_p.receipt.status == "accepted"
        cx.refresh()
        cx.line("w3c2b.mof_query_gate").enable()

        live_ok = cx.line("w3c2b.mof_query_gate").run()
        assert live_ok.status == "succeeded", (live_ok.status, live_ok.outcome.terminal)
        cx.refresh()
        assert json.loads(cx.get(AuditResult, "mof-1").seen_json) == seen_default

        (workspace / "batch.json").write_text(
            json.dumps({"count": 3, "step": 0.3}), encoding="utf-8"
        )
        live_bad = cx.line("w3c2b.mof_query_gate").run()
        assert live_bad.status == "node_refused", (live_bad.status, live_bad.outcome.terminal)
        assert live_bad.gate_outcome is not None
        assert live_bad.gate_outcome.code == "file_input_validation_failed"
    finally:
        sys.modules.pop(mod_name, None)


def test_file_model_title_description_numeric_enums_and_neg_huge_multiple_of_parity(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 Medium #6: File-model schema preserves real title/description fields under extra=forbid,
    numeric enum types, and negative/zero/10**30 multipleOf identically local and live.
    """
    from enum import Enum, IntEnum

    from pydantic import BaseModel, ConfigDict
    from pydantic import Field as PydanticField

    from cruxible_client.contracts._file_model_schema import (
        compile_file_input_model_schema,
        validate_json_against_schema,
    )

    class Priority(IntEnum):
        LOW = 1
        HIGH = 2

    class Factor(float, Enum):
        HALF = 0.5
        FULL = 1.0

    class ReleaseDoc(BaseModel):
        model_config = ConfigDict(extra="forbid")

        title: str
        description: str
        priority: Priority
        factor: Factor
        neg_even: int = PydanticField(multiple_of=-2)
        huge_even: int = PydanticField(multiple_of=2)

    # Zero multipleOf must NEVER silently disable validation!
    assert validate_json_against_schema(4, {"type": "integer", "multipleOf": 0})
    compiled = compile_file_input_model_schema(ReleaseDoc, label="release_doc")
    assert "title" in compiled["properties"]
    assert "description" in compiled["properties"]
    assert compiled["properties"]["priority"]["enum"] == [1, 2]

    client, instance_id, _key = playbill_http
    workspace = tmp_path / "ws_r2_m6"
    workspace.mkdir(parents=True, exist_ok=True)
    host_api.attach_workspace(instance_id, str(workspace))
    manager = get_playbill_manager()
    operator = manager.provider_runtime_operator()
    monkeypatch.setattr(
        operator,
        "config",
        operator.config.model_copy(update={"workspace_allowed_roots": (str(workspace.resolve()),)}),
    )
    cx = _make_sdk(client, instance_id, workspace)

    mod_name = "w3c2b_r2_m6_file_model_mod"
    reducer_file = tmp_path / "r2_m6_reducer.py"
    reducer_file.write_text(
        "import json\n\n"
        "def reduce_doc(doc):\n"
        "    d = doc.json()\n"
        "    return [{\n"
        "        'id': 'm6-1',\n"
        "        'verdict': 'clear',\n"
        "        'seen_json': json.dumps({\n"
        "            'title': d['title'],\n"
        "            'description': d['description'],\n"
        "            'priority': d['priority'],\n"
        "            'factor': d['factor'],\n"
        "            'neg_even': d['neg_even'],\n"
        "            'huge_even': d['huge_even'],\n"
        "        }, sort_keys=True),\n"
        "    }]\n",
        encoding="utf-8",
    )
    mod = _load_module(reducer_file, mod_name)

    try:
        with cx.tx(because="Seed AuditResult for R2 Medium #6") as tx:
            tx.schema(AuditResult)
        assert tx.receipt is not None and tx.receipt.status == "accepted"
        cx.refresh()

        pipe = Pipeline(
            "w3c2b.r2_m6_file_model",
            inputs={"doc": Read.file("release.json", model=ReleaseDoc)},
            output=Emit(AuditResult),
            fn=mod.reduce_doc,
        )

        valid_payload = {
            "title": "v0.8.0",
            "description": "Production release",
            "priority": 2,
            "factor": 0.5,
            "neg_even": 4,
            "huge_even": 10**30,
        }
        # Local valid payload succeeds with exact title, description, enums, neg_even, 10**30!
        ok_local = pipe.test(isolated=True, inputs={"doc": valid_payload})
        assert ok_local.status == "would_write" and ok_local.settled is False
        assert json.loads(ok_local.writes["audit_result"][0]["seen_json"]) == valid_payload

        # Local invalid payloads MUST all refuse with file_input_validation_failed!
        invalid_cases = [
            ("neg_even_odd", {**valid_payload, "neg_even": 3}),
            ("huge_even_odd", {**valid_payload, "huge_even": 10**30 + 1}),
            ("int_enum_stringified", {**valid_payload, "priority": "2"}),
            ("float_enum_stringified", {**valid_payload, "factor": "0.5"}),
            ("bool_as_int_enum", {**valid_payload, "priority": True}),
            ("extra_field_forbid", {**valid_payload, "extra": 1}),
            ("missing_title", {k: v for k, v in valid_payload.items() if k != "title"}),
        ]
        for label, bad_doc in invalid_cases:
            res_bad = pipe.test(isolated=True, inputs={"doc": bad_doc})
            assert res_bad.status == "refused", (label, res_bad)
            assert res_bad.refusal is not None
            assert res_bad.refusal.code == "file_input_validation_failed", (
                label,
                res_bad.refusal,
            )

        # Stage and verify IDENTICAL live behavior (valid passes, neg_even=3 & 10**30+1 refuse)!
        with cx.tx(because="Stage R2 Medium #6 pipeline") as tx_p:
            tx_p.stage(
                pipe,
                line_name="w3c2b.r2_m6_file_model",
                mandate="settle",
                expires="P7D",
            )
        assert tx_p.receipt is not None and tx_p.receipt.status == "accepted"
        cx.refresh()
        cx.line("w3c2b.r2_m6_file_model").enable()

        (workspace / "release.json").write_text(json.dumps(valid_payload), encoding="utf-8")
        live_ok = cx.line("w3c2b.r2_m6_file_model").run()
        assert live_ok.status == "succeeded", (live_ok.status, live_ok.outcome.terminal)
        cx.refresh()
        assert json.loads(cx.get(AuditResult, "m6-1").seen_json) == valid_payload

        for bad_doc in (
            {**valid_payload, "neg_even": 3},
            {**valid_payload, "huge_even": 10**30 + 1},
            {**valid_payload, "priority": "2"},
            {**valid_payload, "factor": "0.5"},
        ):
            (workspace / "release.json").write_text(json.dumps(bad_doc), encoding="utf-8")
            live_bad = cx.line("w3c2b.r2_m6_file_model").run()
            assert live_bad.status == "node_refused", (bad_doc, live_bad.status)
            assert live_bad.gate_outcome is not None
            assert live_bad.gate_outcome.code == "file_input_validation_failed"
    finally:
        sys.modules.pop(mod_name, None)


_T_TD = TypeVar("_T_TD")


class _TDTotalTrueNotReq(TypedDict):
    a: NotRequired[str]
    b: int
    c: Annotated[NotRequired[int], PydanticField(ge=0)]


class _TDTotalFalseReq(TypedDict, total=False):
    a: Required[str]
    b: int


class _TDInheritsOptBase(TypedDict, total=False):
    opt_field: str
    forced_req: Required[int]


class _TDInheritsReqChild(_TDInheritsOptBase):
    child_req: str


class _TDInheritsReqBase(TypedDict):
    req_field: int
    forced_opt: NotRequired[str]


class _TDInheritsOptChild(_TDInheritsReqBase, total=False):
    child_opt: str


class _TDGenericBox(TypedDict, Generic[_T_TD]):
    value: _T_TD
    extra: NotRequired[list[_T_TD]]


class _TDInheritedIntBox(_TDGenericBox[int]):
    pass


class _TDInheritedListBox(_TDGenericBox[list[_T_TD]], Generic[_T_TD]):
    raw: _T_TD


class _TDAnnotatedMetaBox(TypedDict, Generic[_T_TD]):
    value: Annotated[_T_TD, {"note": "x"}]


class _TDInheritedAnnotatedMetaBox(_TDAnnotatedMetaBox[int]):
    pass


class _TDGenericOuter(TypedDict, Generic[_T_TD]):
    items: list[_TDGenericBox[_T_TD]]
    nested: dict[str, _TDTotalTrueNotReq]


class _TDRecursiveNode(TypedDict):
    name: str
    child: NotRequired[_TDRecursiveNode]


def test_typeddict_postponed_requiredness_inheritance_generics_and_recursion_parity() -> None:
    """TypedDict schema compilation matches identically across Python 3.11, 3.12, and 3.13."""
    from cruxible_client.contracts._file_model_schema import (
        compile_file_input_model_schema,
        validate_json_against_schema,
    )

    s_true = compile_file_input_model_schema(_TDTotalTrueNotReq)
    assert s_true["required"] == ["b"]
    assert s_true["properties"]["c"] == {"minimum": 0, "type": "integer"}

    s_false = compile_file_input_model_schema(_TDTotalFalseReq)
    assert s_false["required"] == ["a"]

    s_child_req = compile_file_input_model_schema(_TDInheritsReqChild)
    assert sorted(s_child_req["required"]) == ["child_req", "forced_req"]

    s_child_opt = compile_file_input_model_schema(_TDInheritsOptChild)
    assert s_child_opt["required"] == ["req_field"]

    s_gen = compile_file_input_model_schema(_TDGenericBox[int])
    assert s_gen["required"] == ["value"]
    assert s_gen["properties"]["value"] == {"type": "integer"}
    assert s_gen["properties"]["extra"] == {"items": {"type": "integer"}, "type": "array"}

    # Concrete subclass of generic TypedDict enforces inherited generic constraints
    # across Python 3.11, 3.12, and 3.13 (rejects {"value": "wrong"}).
    s_inherited_int = compile_file_input_model_schema(_TDInheritedIntBox)
    assert s_inherited_int == s_gen
    assert validate_json_against_schema({"value": 42}, s_inherited_int) == []
    assert validate_json_against_schema({"value": "wrong"}, s_inherited_int)

    # Multi-level generic inheritance reusing the same TypeVar resolves each class's scope.
    s_list_box = compile_file_input_model_schema(_TDInheritedListBox[int])
    assert sorted(s_list_box["required"]) == ["raw", "value"]
    assert s_list_box["properties"]["value"] == {"items": {"type": "integer"}, "type": "array"}
    assert s_list_box["properties"]["raw"] == {"type": "integer"}
    assert validate_json_against_schema({"value": [1, 2], "raw": 3}, s_list_box) == []
    assert validate_json_against_schema({"value": ["bad"], "raw": 3}, s_list_box)

    # Unhashable Annotated metadata (e.g. dict) compiles cleanly inside generic fields,
    # concrete subclasses, and generic type arguments.
    s_meta = compile_file_input_model_schema(_TDAnnotatedMetaBox[int])
    assert s_meta["properties"]["value"] == {"type": "integer"}
    assert validate_json_against_schema({"value": 7}, s_meta) == []
    assert validate_json_against_schema({"value": "wrong"}, s_meta)

    s_meta_sub = compile_file_input_model_schema(_TDInheritedAnnotatedMetaBox)
    assert s_meta_sub == s_meta

    s_meta_arg = compile_file_input_model_schema(_TDGenericBox[Annotated[int, {"note": "x"}]])
    assert s_meta_arg == s_gen

    s_outer = compile_file_input_model_schema(_TDGenericOuter[str])
    assert sorted(s_outer["required"]) == ["items", "nested"]
    assert s_outer["properties"]["items"]["items"]["properties"]["value"] == {"type": "string"}
    assert s_outer["properties"]["nested"]["additionalProperties"]["required"] == ["b"]

    with pytest.raises(ValueError, match="recursive file-input model reference"):
        compile_file_input_model_schema(_TDRecursiveNode)


def test_s2_bug2_bug3_allof_anyof_oneof_siblings_fail_fast_and_single_source_shim_parity() -> None:
    """S2 BUG-2/3 (Option A): allOf evaluated, anyOf/oneOf never short-circuit sibling keywords,
    unsupported JSON Schema keywords fail fast at compile time, and local validation and the
    packaged cas_python shim source execute the exact same single-source runtime.
    """
    import ast
    import importlib.resources
    from types import SimpleNamespace

    from cruxible_client.contracts._cas_python_ast import inspect_cas_python_dependencies
    from cruxible_client.contracts._file_model_schema import (
        FILE_MODEL_VALIDATOR_RUNTIME_SOURCE,
        compile_file_input_model_schema,
        validate_file_input_payload,
        validate_json_against_schema,
    )

    # 1. Packaged single-source resource exists, is pure-stdlib, and has no __future__ import.
    resource = importlib.resources.files("cruxible_client.contracts").joinpath(
        "_file_model_validator_runtime.py"
    )
    assert resource.is_file()
    assert "from __future__" not in FILE_MODEL_VALIDATOR_RUNTIME_SOURCE
    dep_check = inspect_cas_python_dependencies(ast.parse(FILE_MODEL_VALIDATOR_RUNTIME_SOURCE))
    assert dep_check.relative_imports == ()
    assert dep_check.non_stdlib_imports == ()
    assert dep_check.dynamic_loading == ()

    # Execute the embedded runtime source in a clean namespace (exactly as a cas_python shim does).
    shim_ns: dict[str, Any] = {}
    exec(compile(FILE_MODEL_VALIDATOR_RUNTIME_SOURCE, "<shim_validator>", "exec"), shim_ns)
    shim_validate_json = shim_ns["__cruxible_validate_json_schema__"]
    shim_validate_view = shim_ns["__cruxible_validate_file_view__"]

    def _assert_parity(schema: dict[str, Any], value: Any, *, expect_valid: bool) -> None:
        local_errs = validate_json_against_schema(value, schema)
        shim_errs = shim_validate_json(value, schema)
        assert local_errs == shim_errs
        assert (local_errs == []) is expect_valid, (value, schema, local_errs)

        raw = json.dumps(value).encode("utf-8")
        ok_local, err_local = validate_file_input_payload(
            raw, schema, input_name="feed", path_label="feed.json"
        )
        err_shim = shim_validate_view(
            SimpleNamespace(raw_bytes=raw, coordinate={"relative_path": "feed.json"}),
            schema,
            "feed",
        )
        assert ok_local is expect_valid
        assert err_local == err_shim

    # 2. allOf enforcement (compile + local + shim parity).
    allof_schema = compile_file_input_model_schema(
        {
            "type": "object",
            "allOf": [
                {"required": ["a"], "properties": {"a": {"type": "integer", "minimum": 1}}},
                {"required": ["b"], "properties": {"b": {"type": "string", "minLength": 2}}},
            ],
        },
        label="allof_test",
    )
    _assert_parity(allof_schema, {"a": 1, "b": "ok"}, expect_valid=True)
    _assert_parity(allof_schema, {"a": 1}, expect_valid=False)
    _assert_parity(allof_schema, {"a": 0, "b": "ok"}, expect_valid=False)
    _assert_parity(allof_schema, {"a": 1, "b": "x"}, expect_valid=False)

    # 3. anyOf + sibling keywords MUST evaluate siblings even when an anyOf branch matches!
    anyof_sibling_obj = compile_file_input_model_schema(
        {
            "type": "object",
            "anyOf": [{"required": ["a"]}, {"required": ["b"]}],
            "required": ["always"],
            "properties": {"always": {"type": "string", "minLength": 3}},
        },
        label="anyof_sibling_obj",
    )
    _assert_parity(anyof_sibling_obj, {"a": 1, "always": "yes"}, expect_valid=True)
    _assert_parity(anyof_sibling_obj, {"a": 1}, expect_valid=False)
    _assert_parity(anyof_sibling_obj, {"a": 1, "always": "no"}, expect_valid=False)
    _assert_parity(anyof_sibling_obj, {"always": "yes"}, expect_valid=False)

    anyof_sibling_scalar = compile_file_input_model_schema(
        {"anyOf": [{"type": "string"}, {"type": "null"}], "minLength": 3},
        label="anyof_sibling_scalar",
    )
    _assert_parity(anyof_sibling_scalar, None, expect_valid=True)
    _assert_parity(anyof_sibling_scalar, "abc", expect_valid=True)
    _assert_parity(anyof_sibling_scalar, "ab", expect_valid=False)

    # 4. oneOf + sibling keywords MUST evaluate siblings even when exactly one branch matches!
    oneof_sibling = compile_file_input_model_schema(
        {
            "type": "object",
            "oneOf": [
                {"properties": {"kind": {"const": "x"}}, "required": ["kind", "x"]},
                {"properties": {"kind": {"const": "y"}}, "required": ["kind", "y"]},
            ],
            "required": ["common"],
            "properties": {"common": {"type": "integer", "minimum": 10}},
        },
        label="oneof_sibling",
    )
    _assert_parity(oneof_sibling, {"kind": "x", "x": 1, "common": 10}, expect_valid=True)
    _assert_parity(oneof_sibling, {"kind": "x", "x": 1}, expect_valid=False)
    _assert_parity(oneof_sibling, {"kind": "x", "x": 1, "common": 5}, expect_valid=False)

    # 5. items=False after prefixItems rejects trailing extra elements.
    tuple_schema = compile_file_input_model_schema(
        {
            "type": "array",
            "prefixItems": [{"type": "integer"}, {"type": "string"}],
            "items": False,
        },
        label="tuple_strict",
    )
    _assert_parity(tuple_schema, [1, "a"], expect_valid=True)
    _assert_parity(tuple_schema, [1, "a", "extra"], expect_valid=False)

    # 6. Fail fast at compile time on unsupported JSON Schema keywords and formats.
    unsupported_schemas: list[dict[str, Any]] = [
        {"not": {"type": "null"}},
        {"if": {"type": "integer"}, "then": {"minimum": 0}, "else": {"type": "string"}},
        {"type": "object", "patternProperties": {"^x_": {"type": "string"}}},
        {"type": "object", "dependentSchemas": {"a": {"required": ["b"]}}},
        {"type": "object", "dependentRequired": {"a": ["b"]}},
        {"type": "array", "contains": {"type": "integer"}},
        {"type": "object", "propertyNames": {"minLength": 2}},
        {"type": "array", "uniqueItems": True},
        {"type": "object", "minProperties": 1},
        {"type": "object", "maxProperties": 2},
        {"type": "object", "unevaluatedProperties": False},
        {"type": "array", "additionalItems": False},
        {"type": "string", "format": "email"},
        {"type": "string", "format": "uuid"},
        {"type": "integer", "multipleOf": 0},
        {"type": "bogus"},
    ]
    for bad_schema in unsupported_schemas:
        with pytest.raises(ValueError, match="unsupported|non-zero"):
            compile_file_input_model_schema(bad_schema, label="bad_kw")

    # 7. Object properties literally named 'not'/'if'/'contains'/'title' are allowed, AND
    # Pydantic discriminated unions still compile and validate cleanly!
    literal_prop_schema = compile_file_input_model_schema(
        {
            "type": "object",
            "required": ["not", "if", "contains"],
            "properties": {
                "not": {"type": "string"},
                "if": {"type": "integer"},
                "contains": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        label="literal_props",
    )
    _assert_parity(literal_prop_schema, {"not": "ok", "if": 1, "contains": True}, expect_valid=True)
    _assert_parity(literal_prop_schema, {"not": "ok", "if": 1}, expect_valid=False)

    class _VarA(BaseModel):
        kind: Literal["a"]
        count: int

    class _VarB(BaseModel):
        kind: Literal["b"]
        name: str

    class _DiscRoot(BaseModel):
        item: Annotated[_VarA | _VarB, PydanticField(discriminator="kind")]

    _DiscRoot.model_rebuild(_types_namespace={"_VarA": _VarA, "_VarB": _VarB})
    disc_schema = compile_file_input_model_schema(_DiscRoot, label="disc_root")
    _assert_parity(disc_schema, {"item": {"kind": "a", "count": 3}}, expect_valid=True)
    _assert_parity(disc_schema, {"item": {"kind": "b", "name": "ok"}}, expect_valid=True)
    _assert_parity(disc_schema, {"item": {"kind": "a", "name": "wrong"}}, expect_valid=False)

    # 8. Astra R1 #6: $ref with sibling constraints composes conjunctively (never overwrites
    #    stricter target constraints), and root $ref alongside $defs compiles cleanly.
    ref_sibling_schema = compile_file_input_model_schema(
        {
            "$defs": {"AtLeastTen": {"type": "integer", "minimum": 10}},
            "type": "object",
            "properties": {"n": {"$ref": "#/$defs/AtLeastTen", "minimum": 1, "maximum": 20}},
            "required": ["n"],
        },
        label="ref_sibling",
    )
    _assert_parity(ref_sibling_schema, {"n": 10}, expect_valid=True)
    _assert_parity(ref_sibling_schema, {"n": 20}, expect_valid=True)
    _assert_parity(ref_sibling_schema, {"n": 2}, expect_valid=False)
    _assert_parity(ref_sibling_schema, {"n": 25}, expect_valid=False)

    root_ref_schema = compile_file_input_model_schema(
        {
            "$defs": {
                "Item": {
                    "type": "object",
                    "properties": {"x": {"type": "integer", "minimum": 10}},
                    "required": ["x"],
                }
            },
            "$ref": "#/$defs/Item",
        },
        label="root_ref",
    )
    _assert_parity(root_ref_schema, {"x": 12}, expect_valid=True)
    _assert_parity(root_ref_schema, {"x": 5}, expect_valid=False)

    root_ref_with_sibling = compile_file_input_model_schema(
        {
            "$defs": {"Num": {"type": "integer", "minimum": 10}},
            "$ref": "#/$defs/Num",
            "maximum": 15,
        },
        label="root_ref_sibling",
    )
    _assert_parity(root_ref_with_sibling, 12, expect_valid=True)
    _assert_parity(root_ref_with_sibling, 5, expect_valid=False)
    _assert_parity(root_ref_with_sibling, 20, expect_valid=False)


@pytest.mark.parametrize("many", [False, True])
@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("logical_source", "feeds-POLICY.md"),
        ("logical_source", "feed/path"),
        ("logical_source", ""),
        ("logical_source", "a" * 257),
        ("capture_contract", ""),
        ("capture_contract", "bad name"),
        ("capture_contract", "BAD"),
        ("capture_contract", "bad//name"),
        ("capture_contract", "CaptureContract:"),
    ],
)
def test_file_input_names_refuse_before_http(
    monkeypatch: pytest.MonkeyPatch, many: bool, field: str, bad: str
) -> None:
    import httpx

    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("file input construction must not contact the daemon")

    monkeypatch.setattr(httpx.Client, "send", unexpected)
    declare = Cruxible.files_input if many else Cruxible.file_input
    options: dict[str, Any] = {"glob": "*.txt"} if many else {}
    with pytest.raises(PipelineError) as refusal:
        declare("policy", **options, **{field: bad})
    detail = str(refusal.value)
    assert "policy" in detail and repr(bad) in detail and f"omit `{field}=`" in detail
    if field == "logical_source":
        assert "^[a-z][a-z0-9_.-]{0,255}$" in detail
    assert declare("policy", logical_source="a" * 256, **options).logical_source == "a" * 256


def test_refusal_vocabulary_and_dispatch(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    from cruxible_provider_runtime import decline

    from cruxible_client import GateOutcome, Tx, TxReceipt, authoring

    assert (authoring.Refusals, authoring.Tx, authoring.TxReceipt) == (Refusals, Tx, TxReceipt)

    class Codes(Refusals):
        BLOCKED = "blocked_mode"

    def reducer(feed: Any) -> None:
        mode = feed.json()["mode"]
        if mode == "unknown":
            raise decline("other_code", "Undeclared")
        if mode == "crash":
            raise RuntimeError("Operational failure")
        raise decline(Codes.BLOCKED, "Pending review")

    cx = _make_sdk(*playbill_http[:2], tmp_path / "refusals")
    with cx.tx(because="Define audit model") as tx:
        tx.schema(AuditResult)
    pipe = cx.pipeline(
        "w3c2b.refuse",
        inputs={"feed": Read.file("mode.json")},
        output=Emit(AuditResult),
        fn=reducer,
        refusals=Codes,
    )
    result = pipe.test(isolated=True, inputs={"feed": {"mode": "block"}})
    assert result.status == "refused" and result.refusal is not None
    gate = GateOutcome(
        status="review_required", cause="declared_domain_refusal", code=result.refusal.code
    )
    assert gate.code in Codes and Codes.matches(gate)
    assert not Codes.matches(gate.model_copy(update={"code": "other_code"}))
    assert not Codes.matches(
        GateOutcome(status="operational_failure", cause="operational_failure", code=gate.code)
    )
    assert None not in Codes
    with pytest.raises(PipelineError, match="undeclared code"):
        pipe.test(isolated=True, inputs={"feed": {"mode": "unknown"}})
    with pytest.raises(RuntimeError, match="Operational failure"):
        pipe.test(isolated=True, inputs={"feed": {"mode": "crash"}})


def test_state_fixture_preserves_falsy_keys_assigned_ids_and_missing_keys() -> None:
    pipe = Pipeline(
        "w3c2b.key_fixture",
        inputs={"rows": Read(AttestedWaiver, fields=[])},
        output=Emit(AuditResult),
        fn=lambda rows: [{"id": "echo", "verdict": "clear", "seen_json": json.dumps(rows)}],
    )
    missing = AttestedWaiver._from_read(  # noqa: SLF001
        subject_id="missing", values={}, claims_by_field={}, conflicts_by_field={}
    )
    from_read_underscored = AttestedWaiver._from_read(  # noqa: SLF001
        subject_id="item_a",
        values={"decision": "allow"},
        claims_by_field={},
        conflicts_by_field={},
        default_key="item_a",
        coordinate="deadbeef",
    )
    result = pipe.test(
        isolated=True,
        inputs={
            "rows": [
                AttestedWaiver(key=False, decision="allow"),
                AttestedWaiver(key=0, decision="allow"),
                AttestedWaiver(id="FastAPI/v1", decision="allow"),
                AttestedWaiver(id="fastapi-v1-12345678", key="FastAPI/v1", decision="allow"),
                from_read_underscored,
                missing,
            ]
        },
    )
    rows = json.loads(result.writes["audit_result"][0]["seen_json"])
    assert rows == [
        {"id": False, "subject_id": "false"},
        {"id": 0, "subject_id": "x0"},
        {"id": "FastAPI/v1", "subject_id": "fastapi-v1"},
        {"id": "FastAPI/v1", "subject_id": "fastapi-v1-12345678"},
        {"id": "item_a", "subject_id": "item_a"},
        {"subject_id": "missing"},
    ]
    assert [list(r.keys()) for r in rows] == [sorted(r.keys()) for r in rows]
    assert rows[0]["id"] is False and type(rows[1]["id"]) is int


def test_minted_model_omits_id_and_unrelated_contested_flag_does_not_refuse() -> None:
    from unittest.mock import MagicMock

    from cruxible_client.authoring.pipeline import _hydrate_model_state_input

    class MintedEvent(Subject):
        kind: ClassVar[str] = "w3c2b.minted_event"
        minted: ClassVar[bool] = True
        label: str
        note: str | None = None

    pipe = Pipeline(
        "w3c2b.minted_fixture",
        inputs={"rows": Read(MintedEvent)},
        output=Emit(AuditResult),
        fn=lambda rows: [{"id": "echo", "verdict": "clear", "seen_json": json.dumps(rows)}],
    )
    fix = pipe.test(
        isolated=True,
        inputs={"rows": [MintedEvent(id="evt-01", label="ok")]},
    )
    assert json.loads(fix.writes["audit_result"][0]["seen_json"]) == [
        {"label": "ok", "subject_id": "evt-01"}
    ]

    # Row carries wider-slot "contested" flag and absent optional "note", but the
    # projected columns have no conflict -> _hydrate_model_state_input must NOT refuse.
    page = MagicMock()
    page.rows = [{"subject_id": "evt-01", "label": "ok", "note": None, "flags": ["contested"]}]
    page.truncated = False
    page.next_cursor = None
    page.receipt.coordinate = "coord-1"
    page.receipt.evaluation_time = None
    cx_mock = MagicMock()
    cx_mock.query.return_value = page
    cx_mock._client.query.return_value.rows = [
        MagicMock(
            fields=(
                MagicMock(
                    name="subject_id",
                    value=MagicMock(kind="value", value="evt-01"),
                ),
                MagicMock(
                    name="label",
                    value=MagicMock(kind="value", value="ok"),
                ),
                MagicMock(
                    name="note",
                    value=MagicMock(kind="missing"),
                ),
            )
        )
    ]
    hydrated = _hydrate_model_state_input(
        cx_mock,
        Read(MintedEvent),
        default_limit=50,
    )
    assert hydrated == [{"label": "ok", "subject_id": "evt-01"}]
    assert list(hydrated[0].keys()) == ["label", "subject_id"]


def test_state_key_cannot_shadow_identity_even_when_fields_omits_it() -> None:
    class BadKey(Subject):
        subject_id: Annotated[str, Field(key=True)]
        label: str

    pipe = Pipeline(
        "w3c2b.bad_key",
        inputs={"rows": Read(BadKey, fields=["label"])},
        output=Emit(AuditResult),
        fn=lambda rows: [],
    )
    with pytest.raises(PipelineError, match="collides.*subject_id"):
        pipe.test(isolated=True, inputs={"rows": []})
