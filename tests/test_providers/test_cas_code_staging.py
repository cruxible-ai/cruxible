"""Unit and runtime tests for single-proposal CAS provider code staging (W3C-1)."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts._provider_shared import (
    CAS_PYTHON_ENVIRONMENT_PIN_KEY,
    PipelineCasBindingMeta,
    ProviderCasSourcePin,
)
from cruxible_client.contracts.authoring.models import ProviderCodeAuthoringPayload
from cruxible_client.contracts.capture_contract_inputs import (
    CaptureContractInputRecord,
    lower_capture_contract_input,
)
from cruxible_client.contracts.captures import (
    capture_contract_path,
    render_capture_contract,
)
from cruxible_client.contracts.procedures.extract import (
    CaptureDecoding,
    CaptureLayout,
    ExtractField,
    LayoutRecordSet,
)
from cruxible_client.contracts.provider_execution import ProviderSecretResolutionPlan
from cruxible_client.contracts.providers import AcceptedProvider, provider_digest, provider_path
from cruxible_client.contracts.shapes import (
    CaptureType,
    Contract,
    ContractField,
    ContractRef,
    ListType,
    RecordType,
    StringType,
    contract_digest,
    contract_path,
    render_contract,
)
from cruxible_core.errors import RequestRefusedError
from cruxible_core.providers.cas_code import (
    CAS_PYTHON_MAX_BYTES,
    bind_cas_python_provider,
    build_cas_python_provider,
    cas_python_provider_binding,
    validate_cas_python_source,
)
from cruxible_core.providers.provider_local_runtime import (
    LocalProviderExecutionDriver,
    ProviderSecretResolverRegistry,
)
from cruxible_core.providers.provider_process_leases import ProviderProcessLeaseStore
from cruxible_core.providers.provider_runtime_contract import (
    PROVIDER_RUNTIME_PROTOCOL,
    ProviderRuntimeBudgets,
    ProviderRuntimeRunContext,
)
from cruxible_core.storage.cas import BodyAccessContext, ContentAddressedBodyStore


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def test_validate_cas_python_allows_stdlib_and_type_checking_imports() -> None:
    source = b"""\
from __future__ import annotations

import json
import math
import typing
from collections import Counter
from typing import TYPE_CHECKING

import cruxible_provider_runtime

if TYPE_CHECKING:
    import gate_types
    from gate_types import Ticket
    from .local_helper import Something

if typing.TYPE_CHECKING:
    import pandas as pd


def score_items(items: list[dict[str, object]]) -> list[dict[str, object]]:
    counts = Counter(str(item.get("id", "")) for item in items)
    return [{"id": k, "total": int(math.floor(v))} for k, v in sorted(counts.items())]
"""
    validate_cas_python_source(
        source,
        expected_digest=_sha256(source),
        filename="scorer.py",
        function_name="score_items",
    )


def test_validate_cas_python_refuses_non_stdlib_and_relative_imports() -> None:
    non_stdlib = b"import requests\n\ndef reduce_items(items):\n    return []\n"
    with pytest.raises(RequestRefusedError) as exc_info:
        validate_cas_python_source(
            non_stdlib,
            expected_digest=_sha256(non_stdlib),
            filename="bad.py",
            function_name="reduce_items",
        )
    assert exc_info.value.error_code == "cruxible.provider.non_stdlib_import"
    assert ".whl" in str(exc_info.value.repair)

    # An else branch on TYPE_CHECKING executes at runtime and must still be refused!
    else_branch = (
        b"from typing import TYPE_CHECKING\n"
        b"if TYPE_CHECKING:\n"
        b"    import gate_types\n"
        b"else:\n"
        b"    import third_party_lib\n\n"
        b"def reduce_items(items):\n"
        b"    return []\n"
    )
    with pytest.raises(RequestRefusedError) as else_exc:
        validate_cas_python_source(
            else_branch,
            expected_digest=_sha256(else_branch),
            filename="else_bad.py",
            function_name="reduce_items",
        )
    assert else_exc.value.error_code == "cruxible.provider.non_stdlib_import"

    relative = b"from .helpers import clean\n\ndef reduce_items(items):\n    return []\n"
    with pytest.raises(RequestRefusedError) as rel_exc:
        validate_cas_python_source(
            relative,
            expected_digest=_sha256(relative),
            filename="rel.py",
            function_name="reduce_items",
        )
    assert rel_exc.value.error_code == "cruxible.provider.relative_import_disallowed"


def test_validate_cas_python_refuses_bad_functions_size_and_digest() -> None:
    async_src = b"async def run(items):\n    return []\n"
    with pytest.raises(RequestRefusedError) as exc1:
        validate_cas_python_source(
            async_src, expected_digest=_sha256(async_src), filename="a.py", function_name="run"
        )
    assert exc1.value.error_code == "cruxible.provider.reducer_async_disallowed"

    gen_src = b"def run(items):\n    yield {'a': 1}\n"
    with pytest.raises(RequestRefusedError) as exc2:
        validate_cas_python_source(
            gen_src, expected_digest=_sha256(gen_src), filename="g.py", function_name="run"
        )
    assert exc2.value.error_code == "cruxible.provider.reducer_generator_disallowed"

    missing_src = b"def other(items):\n    return []\n"
    with pytest.raises(RequestRefusedError) as exc3:
        validate_cas_python_source(
            missing_src,
            expected_digest=_sha256(missing_src),
            filename="m.py",
            function_name="run",
        )
    assert exc3.value.error_code == "cruxible.provider.reducer_function_missing"

    oversized = b"x = 1\n" * (CAS_PYTHON_MAX_BYTES // 5 + 10)
    with pytest.raises(RequestRefusedError) as exc4:
        validate_cas_python_source(
            oversized, expected_digest=_sha256(oversized), filename="big.py", function_name="run"
        )
    assert exc4.value.error_code == "cruxible.provider.source_too_large"

    good = b"def run(items):\n    return []\n"
    with pytest.raises(RequestRefusedError) as exc5:
        validate_cas_python_source(
            good, expected_digest="sha256:" + "0" * 64, filename="good.py", function_name="run"
        )
    assert exc5.value.error_code == "cruxible.provider.source_digest_mismatch"


def test_cas_python_zero_pre_approval_execution_and_shared_runtime_invocation(
    tmp_path: Path,
) -> None:
    marker = tmp_path / "executed_marker.txt"
    # Even if a module writes a marker at top-level import, validation/build MUST NOT run it.
    probe_source = (
        f"from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('ran')\n"
        f"def reduce_rows(rows):\n"
        f"    return [{{'id': r['id'], 'label': r['label'].upper()}} for r in rows]\n"
    ).encode("utf-8")
    probe_digest = _sha256(probe_source)
    cas_dir = tmp_path / "cas"
    cas_dir.mkdir()
    bodies = ContentAddressedBodyStore(cas_dir)
    bodies.store(probe_source)

    # Build minimal Contracts + CaptureContract in a staged tree.
    row_contract = Contract(
        name="demo.row",
        version=1,
        fields={
            "id": ContractField(type=StringType()),
            "label": ContractField(type=StringType()),
        },
    )
    row_digest = contract_digest(row_contract).tagged
    cap_contract = lower_capture_contract_input(
        CaptureContractInputRecord(
            name="demo.reduced",
            shape="procedure_output",
            grade="derived",
            decoding=CaptureDecoding.model_validate(
                {
                    "format": "json",
                    "limits": {"decoded_bytes": 1048576, "depth": 16, "records": 1000},
                }
            ),
            layout=CaptureLayout(
                records={
                    "rows": LayoutRecordSet(
                        at="rows",
                        row=ContractRef(
                            name="demo.row",
                            version=1,
                            digest=row_digest,
                        ),
                        fields={
                            "id": ExtractField(at="id", type="string"),
                            "label": ExtractField(at="label", type="string"),
                        },
                    )
                }
            ),
        ),
        named=True,
    )
    in_contract = Contract(
        name="demo.in",
        version=1,
        fields={
            "rows": ContractField(
                type=ListType(
                    item=RecordType(
                        contract=ContractRef(name="demo.row", version=1, digest=row_digest)
                    ),
                    max_items=50,
                )
            ),
            "observed_at": ContractField(type=StringType(), optional=True),
        },
    )
    out_contract = Contract(
        name="demo.out",
        version=1,
        fields={"reduced": ContractField(type=CaptureType(capture_kind="demo.reduced"))},
    )
    tree: dict[str, bytes] = {
        contract_path("demo.row", 1): render_contract(row_contract),
        contract_path("demo.in", 1): render_contract(in_contract),
        contract_path("demo.out", 1): render_contract(out_contract),
        capture_contract_path("demo.reduced"): render_capture_contract(cap_contract),
    }

    binding = PipelineCasBindingMeta(
        function_name="reduce_rows",
        operation_name="reduce",
        serves=("demo.cap",),
        input_contract="demo.in@1",
        output_contract="demo.out@1",
        out_capture_field="reduced",
        record_sets=("rows",),
        capture_inputs=(),
        observed_at_field="observed_at",
        description="Uppercase row labels",
    )
    probe_payload = ProviderCodeAuthoringPayload(
        provider_name="demo.probe",
        artifact_kind="cas_python",
        source_digest=probe_digest,
        filename="probe.py",
        pipeline_binding=binding,
    )
    probe_provider = build_cas_python_provider(probe_payload, bodies=bodies, tree=tree)
    assert probe_provider.artifact_format == "cruxible-provider-v8"
    assert probe_provider.source_digest == probe_digest
    assert isinstance(probe_provider.runtime_artifact.distribution, ProviderCasSourcePin)
    assert (
        probe_provider.implementations[0].materialization_references[0].environment_pin_key
        == CAS_PYTHON_ENVIRONMENT_PIN_KEY
    )
    # CRITICAL: zero code executed during propose-time lowering!
    assert not marker.exists()

    # Now build a clean reducer and execute it in the shared cruxible-provider-runtime venv!
    clean_source = (
        b"from typing import TYPE_CHECKING\n"
        b"if TYPE_CHECKING:\n"
        b"    import nonexistent_generated_types\n\n"
        b"def reduce_rows(rows):\n"
        b"    return [{'id': r['id'], 'label': str(r['label']).upper()} for r in rows]\n"
    )
    clean_digest = _sha256(clean_source)
    bodies.store(clean_source)
    clean_payload = ProviderCodeAuthoringPayload(
        provider_name="demo.clean",
        artifact_kind="cas_python",
        source_digest=clean_digest,
        filename="clean.py",
        pipeline_binding=binding,
    )
    provider = build_cas_python_provider(clean_payload, bodies=bodies, tree=tree)
    accepted = AcceptedProvider(
        path=provider_path(provider.identity.name),
        provider=provider,
        artifact_digest=provider_digest(provider).tagged,
    )
    op = provider.operations[0]
    impl = provider.implementations[0]
    verified_binding = cas_python_provider_binding(accepted, op, impl.implementation_digest)
    assert verified_binding is not None
    assert verified_binding.materialization_digest == clean_digest

    state_root = tmp_path / "state"
    state_root.mkdir()
    bound = bind_cas_python_provider(
        accepted,
        op,
        impl.implementation_digest,
        bodies=bodies,
        state_root=state_root,
    )
    assert bound.binding == verified_binding
    assert bound.extra_pythonpath is not None and bound.extra_pythonpath.is_dir()

    leases = ProviderProcessLeaseStore(
        state_root / "daemon" / "provider-process-leases",
        control_root=state_root / "daemon" / "provider-process-control",
    )
    driver = LocalProviderExecutionDriver()
    ctx = ProviderRuntimeRunContext(
        protocol_version=PROVIDER_RUNTIME_PROTOCOL,
        run_id="run-cas-py-1",
        operation=op.name,
        operation_signature_digest=verified_binding.operation_signature_digest,
        build_digest=accepted.artifact_digest,
        entrypoint=verified_binding.entrypoint,
        implementation_digest=impl.implementation_digest,
        input={
            "rows": [{"id": "t1", "label": "hello"}],
            "observed_at": "2026-12-14T00:00:00Z",
        },
        coordinates={"evaluation_time": "2026-12-14T00:00:00Z"},
        budgets=ProviderRuntimeBudgets(wall_clock_seconds=30.0, output_bytes=1024 * 1024),
    )
    outcome = driver.invoke(
        bound,
        ctx,
        secret_plan=ProviderSecretResolutionPlan(),
        secret_resolvers=ProviderSecretResolverRegistry({}),
        invocation_id="inv-cas-py-1",
        process_leases=leases,
    )
    assert outcome.envelope.status == "ok"
    assert outcome.envelope.output is not None
    assert "reduced" in outcome.envelope.output
    reduced_cap: dict[str, Any] = outcome.envelope.output["reduced"]
    assert "content_base64" in reduced_cap
    decoded = json.loads(base64.b64decode(reduced_cap["content_base64"]))
    assert decoded == {"rows": [{"id": "t1", "label": "HELLO"}]}
    assert (
        bodies.read(clean_digest, access=BodyAccessContext(principal_id="test", can_read_body=True))
        == clean_source
    )


def test_v8_build_key_distinguishes_bindings_and_wheel_deps_while_preserving_v1_v7(
    tmp_path: Path,
) -> None:
    """Finding #5: v8 build keys cover Python binding metadata & wheel dep selections."""

    from cruxible_client.contracts._provider_shared import (
        ProviderCasWheelDependencyPin,
        ProviderCasWheelPin,
        ProviderLocalDistributionPin,
        ProviderLocalEnvBackendPin,
        ProviderRuntimeArtifactPayload,
        provider_build_key,
        provider_build_key_of,
        provider_manifest_digest,
    )
    from cruxible_client.contracts.providers import evaluate_provider_law
    from cruxible_core.providers.cas_code import build_cas_python_provider

    cas_dir = tmp_path / "cas"
    cas_dir.mkdir()
    bodies = ContentAddressedBodyStore(cas_dir)
    shared_src = (
        b"def fn_a(rows):\n"
        b"    return [{'id': r['id'], 'label': 'A'} for r in rows]\n\n"
        b"def fn_b(rows):\n"
        b"    return [{'id': r['id'], 'label': 'B'} for r in rows]\n"
    )
    shared_digest = _sha256(shared_src)
    bodies.store(shared_src)

    row_contract = Contract(
        name="demo.row",
        version=1,
        fields={
            "id": ContractField(type=StringType()),
            "label": ContractField(type=StringType()),
        },
    )
    row_digest = contract_digest(row_contract).tagged
    cap_contract = lower_capture_contract_input(
        CaptureContractInputRecord(
            name="demo.reduced",
            shape="procedure_output",
            grade="derived",
            decoding=CaptureDecoding.model_validate(
                {
                    "format": "json",
                    "limits": {"decoded_bytes": 1048576, "depth": 16, "records": 1000},
                }
            ),
            layout=CaptureLayout(
                records={
                    "rows": LayoutRecordSet(
                        at="rows",
                        row=ContractRef(
                            name="demo.row",
                            version=1,
                            digest=row_digest,
                        ),
                        fields={
                            "id": ExtractField(at="id", type="string"),
                            "label": ExtractField(at="label", type="string"),
                        },
                    )
                }
            ),
        ),
        named=True,
    )
    in_contract = Contract(
        name="demo.in",
        version=1,
        fields={
            "rows": ContractField(
                type=ListType(
                    item=RecordType(
                        contract=ContractRef(name="demo.row", version=1, digest=row_digest)
                    ),
                    max_items=50,
                )
            ),
        },
    )
    out_contract = Contract(
        name="demo.out",
        version=1,
        fields={"reduced": ContractField(type=CaptureType(capture_kind="demo.reduced"))},
    )
    tree: dict[str, bytes] = {
        contract_path("demo.row", 1): render_contract(row_contract),
        contract_path("demo.in", 1): render_contract(in_contract),
        contract_path("demo.out", 1): render_contract(out_contract),
        capture_contract_path("demo.reduced"): render_capture_contract(cap_contract),
    }

    binding_a = PipelineCasBindingMeta(
        function_name="fn_a",
        operation_name="reduce",
        serves=("demo.cap",),
        input_contract="demo.in@1",
        output_contract="demo.out@1",
        out_capture_field="reduced",
        record_sets=("rows",),
    )
    binding_b = binding_a.model_copy(update={"function_name": "fn_b"})

    prov_a = build_cas_python_provider(
        ProviderCodeAuthoringPayload(
            provider_name="demo.shared",
            artifact_kind="cas_python",
            source_digest=shared_digest,
            filename="shared.py",
            pipeline_binding=binding_a,
        ),
        bodies=bodies,
        tree=tree,
    )
    prov_b = build_cas_python_provider(
        ProviderCodeAuthoringPayload(
            provider_name="demo.shared",
            artifact_kind="cas_python",
            source_digest=shared_digest,
            filename="shared.py",
            pipeline_binding=binding_b,
        ),
        bodies=bodies,
        tree=tree,
    )
    # Distinct functions in the SAME file MUST get distinct build keys and coexist cleanly.
    assert prov_a.source_digest == prov_b.source_digest == shared_digest
    assert prov_a.build_key != prov_b.build_key
    assert prov_a.identity != prov_b.identity
    law_a = evaluate_provider_law(
        prov_a, path=provider_path(prov_a.identity.name), predecessor=None
    )
    law_b = evaluate_provider_law(
        prov_b,
        path=provider_path(prov_b.identity.name),
        predecessor=None,
        sibling_control_domains=frozenset({prov_a.control_domain}),
    )
    assert law_a.verdict == "accepted"
    assert law_b.verdict == "accepted"

    # Distinct wheel dependency selections / extras / offline flags MUST get distinct build keys.
    manifest = prov_a.runtime_artifact.manifest.model_copy(update={"provider_id": "demo.wheel"})
    m_digest = provider_manifest_digest(manifest)
    wheel_sha = _sha256(b"wheel-bytes")
    dep1 = ProviderCasWheelDependencyPin(
        name="dep-a",
        version="1.0.0",
        filename="dep_a-1.0.0-py3-none-any.whl",
        sha256=_sha256(b"dep1"),
    )
    dep2 = ProviderCasWheelDependencyPin(
        name="dep-b",
        version="2.0.0",
        filename="dep_b-2.0.0-py3-none-any.whl",
        sha256=_sha256(b"dep2"),
    )
    rt_wheel_a = ProviderRuntimeArtifactPayload(
        provider_id="demo.wheel",
        manifest=manifest,
        manifest_digest=m_digest,
        distribution=ProviderCasWheelPin(
            name="demo-wheel",
            version="0.1.0",
            filename="demo_wheel-0.1.0-py3-none-any.whl",
            sha256=wheel_sha,
            dependency_wheels=(dep1,),
            extras=("fast",),
            offline=True,
        ),
    )
    rt_wheel_b = rt_wheel_a.model_copy(
        update={
            "distribution": rt_wheel_a.distribution.model_copy(
                update={"dependency_wheels": (dep1, dep2)}
            )
        }
    )
    rt_wheel_c = rt_wheel_a.model_copy(
        update={
            "distribution": rt_wheel_a.distribution.model_copy(update={"extras": ("fast", "gpu")})
        }
    )
    rt_wheel_d = rt_wheel_a.model_copy(
        update={"distribution": rt_wheel_a.distribution.model_copy(update={"offline": False})}
    )
    keys = {
        provider_build_key(rt_wheel_a).value,
        provider_build_key(rt_wheel_b).value,
        provider_build_key(rt_wheel_c).value,
        provider_build_key(rt_wheel_d).value,
    }
    assert len(keys) == 4

    # Historical pre-v8 build keys stay byte-for-byte identical to frozen v1 formula.
    lock_sha = _sha256(b"lock-bytes")
    mat_sha = _sha256(b"mat-bytes")
    legacy_manifest = prov_a.runtime_artifact.manifest.model_copy(
        update={"provider_id": "demo.legacy"}
    )
    legacy_rt = ProviderRuntimeArtifactPayload(
        provider_id="demo.legacy",
        manifest=legacy_manifest,
        manifest_digest=provider_manifest_digest(legacy_manifest),
        distribution=ProviderLocalDistributionPin(
            name="demo-legacy",
            version="1.2.3",
            filename="demo_legacy-1.2.3-py3-none-any.whl",
            sha256=wheel_sha,
        ),
        local_env=ProviderLocalEnvBackendPin(
            lock_sha256=lock_sha,
            materialization_digests={"linux-cp312": mat_sha},
        ),
    )
    expected_v1 = provider_build_key_of(
        provider_id="demo.legacy",
        distribution_name="demo-legacy",
        distribution_version="1.2.3",
        distribution_sha256=wheel_sha,
        lock_sha256=lock_sha,
        image_digest=None,
    )
    assert provider_build_key(legacy_rt) == expected_v1


def test_shared_ast_validator_resolves_type_checking_and_refuses_dynamic_loading() -> None:
    """Finding #7: client and daemon share TYPE_CHECKING & dynamic-loading AST rules."""

    from cruxible_client.authoring.pipeline import PipelineError
    from cruxible_client.authoring.pipeline_staging import validate_client_cas_python_source

    # Verified TYPE_CHECKING aliases (typing & typing_extensions) pass on BOTH client & daemon.
    allowed_sources = [
        (
            b"from typing import TYPE_CHECKING as TC\n"
            b"if TC:\n"
            b"    import generated_types\n"
            b"def reduce_rows(rows):\n"
            b"    return rows\n"
        ),
        (
            b"import typing as t\n"
            b"if t.TYPE_CHECKING:\n"
            b"    from local_pkg import RowType\n"
            b"def reduce_rows(rows):\n"
            b"    return rows\n"
        ),
        (
            b"from typing_extensions import TYPE_CHECKING\n"
            b"if TYPE_CHECKING:\n"
            b"    import third_party_stub\n"
            b"def reduce_rows(rows):\n"
            b"    return rows\n"
        ),
    ]
    for src in allowed_sources:
        validate_cas_python_source(
            src,
            expected_digest=_sha256(src),
            filename="ok.py",
            function_name="reduce_rows",
        )
        assert (
            validate_client_cas_python_source(src, filename="ok.py", function_name="reduce_rows")
            == "reduce_rows"
        )

    # Spoofed/rebound TYPE_CHECKING and else-branch non-stdlib imports refuse on BOTH sides.
    spoofed_sources = [
        (
            b"TYPE_CHECKING = True\n"
            b"if TYPE_CHECKING:\n"
            b"    import requests\n"
            b"def reduce_rows(rows):\n"
            b"    return rows\n"
        ),
        (
            b"from typing import TYPE_CHECKING\n"
            b"TYPE_CHECKING = True\n"
            b"if TYPE_CHECKING:\n"
            b"    import requests\n"
            b"def reduce_rows(rows):\n"
            b"    return rows\n"
        ),
        (
            b"from typing import TYPE_CHECKING\n"
            b"for _ in range(2):\n"
            b"    if TYPE_CHECKING:\n"
            b"        import requests\n"
            b"    TYPE_CHECKING = True\n"
            b"def reduce_rows(rows):\n"
            b"    return rows\n"
        ),
        (
            b"from typing import TYPE_CHECKING\n"
            b"if TYPE_CHECKING:\n"
            b"    pass\n"
            b"else:\n"
            b"    import requests\n"
            b"def reduce_rows(rows):\n"
            b"    return rows\n"
        ),
    ]
    for src in spoofed_sources:
        with pytest.raises(RequestRefusedError) as daemon_exc:
            validate_cas_python_source(
                src,
                expected_digest=_sha256(src),
                filename="spoof.py",
                function_name="reduce_rows",
            )
        assert daemon_exc.value.error_code == "cruxible.provider.non_stdlib_import"
        assert ".whl" in str(daemon_exc.value.repair)
        with pytest.raises(PipelineError, match=r"\.whl"):
            validate_client_cas_python_source(src, filename="spoof.py", function_name="reduce_rows")

    # Dynamic loading / code execution refuses identically on BOTH client & daemon with .whl repair.
    dynamic_sources = [
        b"def reduce_rows(rows):\n    __import__('requests')\n    return rows\n",
        (
            b"import importlib\n"
            b"def reduce_rows(rows):\n"
            b"    importlib.import_module('requests')\n"
            b"    return rows\n"
        ),
        (
            b"from importlib.util import spec_from_file_location\n"
            b"def reduce_rows(rows):\n"
            b"    return rows\n"
        ),
        b"def reduce_rows(rows):\n    exec('import requests')\n    return rows\n",
        b"def reduce_rows(rows):\n    eval('1 + 1')\n    return rows\n",
        b"def reduce_rows(rows):\n    compile('1 + 1', '<x>', 'eval')\n    return rows\n",
        b"import builtins\ndef reduce_rows(rows):\n    return rows\n",
        b"import runpy\ndef reduce_rows(rows):\n    return rows\n",
        b"def reduce_rows(rows):\n    fn = getattr(rows, '__import__', None)\n    return rows\n",
    ]
    for src in dynamic_sources:
        with pytest.raises(RequestRefusedError) as daemon_exc:
            validate_cas_python_source(
                src,
                expected_digest=_sha256(src),
                filename="dyn.py",
                function_name="reduce_rows",
            )
        assert daemon_exc.value.error_code == "cruxible.provider.dynamic_loading_disallowed"
        assert ".whl" in str(daemon_exc.value.repair)
        with pytest.raises(PipelineError, match=r"\.whl"):
            validate_client_cas_python_source(src, filename="dyn.py", function_name="reduce_rows")


def test_in_memory_wheel_inspection_performs_zero_disk_extraction_and_enforces_bounds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #1: wheel metadata inspection reads strictly in memory with zero disk writes."""

    import io
    import zipfile

    from cruxible_core.providers import cas_code, package_metadata

    # Fail loudly if ANY code attempts disk unpacking or TemporaryDirectory during inspection.
    def _forbid(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("disk extraction/TemporaryDirectory must never run before approval")

    monkeypatch.setattr(package_metadata, "_unpacked", _forbid)
    monkeypatch.setattr(package_metadata, "TemporaryDirectory", _forbid)
    monkeypatch.setattr(cas_code.tempfile, "TemporaryDirectory", _forbid)

    # 1. Path traversal / unsafe member is refused purely in memory.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../escape.txt", b"bad")
    with pytest.raises(ValueError, match="unsafe or duplicate"):
        package_metadata.read_wheel_registration_bytes(buf.getvalue())

    # 2. Entry count flood beyond MAX_WHEEL_ZIP_ENTRIES is refused purely in memory.
    monkeypatch.setattr(package_metadata, "MAX_WHEEL_ZIP_ENTRIES", 3)
    buf2 = io.BytesIO()
    with zipfile.ZipFile(buf2, "w") as zf:
        for i in range(5):
            zf.writestr(f"pkg/f{i}.txt", b"x")
    with pytest.raises(ValueError, match="exceeding"):
        package_metadata.read_wheel_registration_bytes(buf2.getvalue())

    # 3. Compression-ratio zip-bomb on metadata member is refused purely in memory.
    monkeypatch.setattr(package_metadata, "MAX_WHEEL_ZIP_ENTRIES", 4096)
    buf3 = io.BytesIO()
    with zipfile.ZipFile(buf3, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("demo-0.1.0.dist-info/METADATA", b"Name: demo\nVersion: 0.1.0\n")
        zf.writestr("demo/registration.json", b" " * (512 * 1024))
    with pytest.raises(ValueError, match="compression ratio"):
        package_metadata.read_wheel_registration_bytes(buf3.getvalue())


def test_configured_symlinked_venv_interpreter_path_is_preserved_for_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #4: resolve_shared_cas_runtime_interpreter preserves symlinked venv python path."""

    import os
    import sys

    from cruxible_core.providers import cas_code
    from cruxible_core.providers.cas_code import (
        CAS_RUNTIME_PYTHON_ENV,
        resolve_shared_cas_runtime_interpreter,
    )

    # Create a fake venv directory whose bin/python is a symlink to the real sys.executable.
    venv_bin = tmp_path / "custom-venv" / "bin"
    venv_bin.mkdir(parents=True)
    symlink_python = venv_bin / "python"
    real_target = Path(sys.executable).resolve()
    os.symlink(real_target, symlink_python)

    probed_argv0: list[str] = []

    class _FakeCompleted:
        returncode = 0
        stdout = "0.7.0\n"

    def _fake_run(cmd: list[str], **_kwargs: Any) -> _FakeCompleted:
        probed_argv0.append(cmd[0])
        return _FakeCompleted()

    monkeypatch.setenv(CAS_RUNTIME_PYTHON_ENV, str(symlink_python))
    monkeypatch.setattr(cas_code.subprocess, "run", _fake_run)

    resolved_path, runtime_ver = resolve_shared_cas_runtime_interpreter()
    assert runtime_ver == "0.7.0"
    expected_preserved = venv_bin.resolve() / "python"
    # MUST keep the symlinked venv path, NOT dereference to real_target!
    assert resolved_path == expected_preserved
    assert resolved_path.is_symlink()
    assert resolved_path != real_target
    assert probed_argv0 == [str(expected_preserved)]
