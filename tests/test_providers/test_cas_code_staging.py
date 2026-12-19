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


@pytest.mark.parametrize(
    "pattern",
    [
        "rows.__subclasses__",
        "{rows.__loader__: _}",
        "{'__import__': found, **rest}",
        "rows.__loader__()",
        "object(__subclasses__=value)",
        "[{'value': (rows.__loader__ | rows.__spec__) as item}, *rest]",
    ],
)
def test_client_and_daemon_check_match_pattern_expressions(pattern: str) -> None:
    from cruxible_client.authoring.pipeline import PipelineError
    from cruxible_client.authoring.pipeline_staging import validate_client_cas_python_source

    src = (
        "def reduce_rows(rows):\n    match rows:\n"
        f"        case {pattern}:\n            return rows\n"
    ).encode()
    with pytest.raises(RequestRefusedError) as error:
        validate_cas_python_source(
            src, expected_digest=_sha256(src), filename="pattern.py", function_name="reduce_rows"
        )
    assert error.value.error_code == "cruxible.provider.dynamic_loading_disallowed"
    with pytest.raises(PipelineError, match=r"\.whl"):
        validate_client_cas_python_source(src, filename="pattern.py", function_name="reduce_rows")


def test_match_patterns_preserve_ordinary_bindings_and_type_only_guards() -> None:
    from cruxible_client.authoring.pipeline_staging import validate_client_cas_python_source

    src = b"""from typing import TYPE_CHECKING
if TYPE_CHECKING:
    match example:
        case example.__loader__:
            pass
def reduce_rows(rows):
    match rows:
        case [{"kind": "a" | "b", "n": int() as n}, *rest] if n:
            return rest
    return rows
"""
    validate_cas_python_source(
        src, expected_digest=_sha256(src), filename="pattern.py", function_name="reduce_rows"
    )
    assert (
        validate_client_cas_python_source(src, filename="pattern.py", function_name="reduce_rows")
        == "reduce_rows"
    )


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


def test_cas_wheel_deployment_matching_isolates_dependency_wheel_shas_and_selected_extras(
    tmp_path: Path,
) -> None:
    """R2 High #3: distinct dep-wheel SHAs or extras get distinct pins and cannot cross-bind."""
    import json

    from cruxible_client.contracts._provider_shared import (
        ProviderCasWheelDependencyPin,
        ProviderCasWheelPin,
        ProviderDistributionRef,
        ProviderImplementationManifest,
        ProviderRuntimeArtifactPayload,
        ProviderRuntimeManifest,
        cas_wheel_environment_pin_key,
        provider_build_key,
        provider_expected_implementation_records,
        provider_manifest_digest,
    )
    from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactLifecycle
    from cruxible_client.contracts.canonical import canonical_bytes
    from cruxible_client.contracts.provider_registration import (
        DeclaredOperation,
        OperationSource,
        ProviderDeclares,
    )
    from cruxible_client.contracts.providers import (
        AcceptedProvider,
        NamedProviderBuild,
        provider_digest,
        provider_path,
    )
    from cruxible_client.contracts.shapes import (
        Contract,
        ContractField,
        ContractRef,
        StringType,
        contract_digest,
    )
    from cruxible_core.providers.provider_local_runtime import (
        LocalProviderDeploymentV1,
        LocalProviderExecutionDriver,
        ProviderLocalRuntimeRefused,
        ProviderMaterializationSealFileV2,
        ProviderMaterializationSealV3,
        verify_provider_installation,
    )

    wheel_bytes = b"shared-wheel-archive-bytes"
    wheel_sha = _sha256(wheel_bytes)
    lock_bytes = b"version = 1\n"
    lock_sha = _sha256(lock_bytes)

    manifest = ProviderRuntimeManifest(
        schema_version=2,
        provider_id="demo.wheel_closure",
        distribution=ProviderDistributionRef(name="demo-wheel-closure", version="0.1.0"),
        supported_protocol_majors=(1,),
        implementations=(
            ProviderImplementationManifest(
                entrypoint="demo_wheel_closure.provider:reduce",
                backends=("local_env",),
                deterministic=True,
            ),
        ),
    )
    m_digest = provider_manifest_digest(manifest)
    dep_a = ProviderCasWheelDependencyPin(
        name="helper-dep",
        version="1.0.0",
        filename="helper_dep-1.0.0-py3-none-any.whl",
        sha256=_sha256(b"dep-v1-bytes"),
    )
    dep_b = ProviderCasWheelDependencyPin(
        name="helper-dep",
        version="1.0.0",
        filename="helper_dep-1.0.0-py3-none-any.whl",
        sha256=_sha256(b"dep-v2-bytes"),
    )

    in_c = Contract(name="demo.in", version=1, fields={"x": ContractField(type=StringType())})
    out_c = Contract(name="demo.out", version=1, fields={"y": ContractField(type=StringType())})
    declares = ProviderDeclares(contracts=(in_c, out_c))

    def _make_build(
        *,
        deps: tuple[ProviderCasWheelDependencyPin, ...],
        extras: tuple[str, ...] = (),
    ) -> NamedProviderBuild:
        # No authored lock (lock_sha256=None) — reproduces the exact Astra R2 High #3 scenario!
        dist = ProviderCasWheelPin(
            name="demo-wheel-closure",
            version="0.1.0",
            filename="demo_wheel_closure-0.1.0-py3-none-any.whl",
            sha256=wheel_sha,
            lock_sha256=None,
            dependency_wheels=deps,
            extras=extras,
            offline=True,
        )
        rt = ProviderRuntimeArtifactPayload(
            provider_id="demo.wheel_closure",
            status="accepted",
            manifest=manifest,
            manifest_digest=m_digest,
            distribution=dist,
        )
        bkey = provider_build_key(rt).value
        return NamedProviderBuild(
            artifact_format="cruxible-provider-v8",
            identity=ArtifactIdentity(kind="Provider", name=f"demo.wheel_closure/{bkey}"),
            lifecycle=ArtifactLifecycle(state="live"),
            control_domain="customer",
            operations=(
                DeclaredOperation.model_validate(
                    {
                        "name": "reduce",
                        "description": "Reduce feed.",
                        "source": OperationSource(path="pkg/provider.py").model_dump(mode="json"),
                        "serves": ["demo.cap"],
                        "in": ContractRef(
                            name="demo.in", version=1, digest=contract_digest(in_c).tagged
                        ).model_dump(mode="json"),
                        "out": ContractRef(
                            name="demo.out", version=1, digest=contract_digest(out_c).tagged
                        ).model_dump(mode="json"),
                        "effect": "pure",
                        "entrypoint": "demo_wheel_closure.provider:reduce",
                    }
                ),
            ),
            declares=declares,
            signing_keys=(),
            implementations=provider_expected_implementation_records(rt),
            runtime_artifact=rt,
            source_digest=wheel_sha,
        )

    build_a = _make_build(deps=(dep_a,), extras=())
    build_b = _make_build(deps=(dep_b,), extras=())
    build_c = _make_build(deps=(dep_a,), extras=("fast",))

    assert len({build_a.build_key, build_b.build_key, build_c.build_key}) == 3

    rec_a = provider_expected_implementation_records(build_a.runtime_artifact)[0]
    rec_b = provider_expected_implementation_records(build_b.runtime_artifact)[0]
    rec_c = provider_expected_implementation_records(build_c.runtime_artifact)[0]
    pin_a = rec_a.materialization_references[0].environment_pin_key
    pin_b = rec_b.materialization_references[0].environment_pin_key
    pin_c = rec_c.materialization_references[0].environment_pin_key
    assert len({pin_a, pin_b, pin_c}) == 3
    assert pin_c.endswith("+fast")
    assert pin_a == cas_wheel_environment_pin_key((), dist=build_a.runtime_artifact.distribution)
    assert pin_c == cas_wheel_environment_pin_key(
        ("fast",), dist=build_c.runtime_artifact.distribution
    )

    # Materialize a minimal verified deployment strictly for build_a.
    env_dir = tmp_path / "env_a"
    interp_path = env_dir / "bin" / "python"
    interp_path.parent.mkdir(parents=True)
    interp_bytes = b"#!/usr/bin/env python3\n"
    interp_path.write_bytes(interp_bytes)
    dist_rel = "dist/demo_wheel_closure-0.1.0-py3-none-any.whl"
    lock_rel = "dist/uv.lock"
    dist_path = env_dir / dist_rel
    lock_path = env_dir / lock_rel
    dist_path.parent.mkdir(parents=True, exist_ok=True)
    dist_path.write_bytes(wheel_bytes)
    lock_path.write_bytes(lock_bytes)
    entry_rel = "lib/site-packages/demo_wheel_closure/provider.py"
    runtime_rel = "lib/site-packages/cruxible_provider_runtime/child.py"
    for rel, content in (
        (entry_rel, b"def reduce(): pass\n"),
        (runtime_rel, b"def main(): pass\n"),
    ):
        p = env_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
    seal_files = tuple(
        sorted(
            (
                ProviderMaterializationSealFileV2(path="bin/python", sha256=_sha256(interp_bytes)),
                ProviderMaterializationSealFileV2(path=dist_rel, sha256=wheel_sha),
                ProviderMaterializationSealFileV2(path=lock_rel, sha256=lock_sha),
                ProviderMaterializationSealFileV2(
                    path=entry_rel, sha256=_sha256(b"def reduce(): pass\n")
                ),
                ProviderMaterializationSealFileV2(
                    path=runtime_rel, sha256=_sha256(b"def main(): pass\n")
                ),
            ),
            key=lambda item: item.path.encode("utf-8"),
        )
    )
    seal = ProviderMaterializationSealV3(
        tag="cruxible.provider.seal.v3",
        materialization_digest=_sha256(b"seal-mat-a"),
        lock_sha256=lock_sha,
        installed_distributions={
            "cruxible-provider-runtime": "0.7.0",
            "demo-wheel-closure": "0.1.0",
            "helper-dep": "1.0.0",
        },
        files=seal_files,
        links=(),
    )
    seal_path = env_dir / "seal.json"
    seal_path.write_bytes(canonical_bytes(json.loads(seal.model_dump_json())))

    unverified_a = LocalProviderDeploymentV1(
        deployment_digest=_sha256(b"dep-a"),
        distribution_path=dist_path,
        lock_path=lock_path,
        environment_path=env_dir,
        environment_manifest_path=seal_path,
        environment_pin_key=pin_a,
        interpreter_path=interp_path,
        provider_runtime_version="0.7.0",
    )
    proof_a = verify_provider_installation(build_a, unverified_a)
    verified_a = LocalProviderDeploymentV1(
        deployment_digest=unverified_a.deployment_digest,
        distribution_path=dist_path,
        lock_path=lock_path,
        environment_path=env_dir,
        environment_manifest_path=seal_path,
        environment_pin_key=pin_a,
        interpreter_path=interp_path,
        provider_runtime_version="0.7.0",
        installation_verification=proof_a,
    )

    # verify_provider_installation MUST refuse verifying build_b or build_c against pin_a!
    with pytest.raises(ProviderLocalRuntimeRefused, match="environment_divergence"):
        verify_provider_installation(build_b, unverified_a)
    with pytest.raises(ProviderLocalRuntimeRefused, match="environment_divergence"):
        verify_provider_installation(build_c, unverified_a)

    # LocalProviderExecutionDriver.bind MUST succeed for build_a and refuse build_b & build_c!
    driver = LocalProviderExecutionDriver()
    bound_a = driver.bind(
        AcceptedProvider(
            path=provider_path(build_a.identity.name),
            provider=build_a,
            artifact_digest=provider_digest(build_a).tagged,
        ),
        build_a.operations[0],
        rec_a.implementation_digest,
        verified_a,
    )
    assert (
        bound_a.binding.materialization_digest
        == rec_a.materialization_references[0].materialization_digest
    )

    with pytest.raises(ProviderLocalRuntimeRefused, match="no_compatible_artifact"):
        driver.bind(
            AcceptedProvider(
                path=provider_path(build_b.identity.name),
                provider=build_b,
                artifact_digest=provider_digest(build_b).tagged,
            ),
            build_b.operations[0],
            rec_b.implementation_digest,
            verified_a,
        )
    with pytest.raises(ProviderLocalRuntimeRefused, match="no_compatible_artifact"):
        driver.bind(
            AcceptedProvider(
                path=provider_path(build_c.identity.name),
                provider=build_c,
                artifact_digest=provider_digest(build_c).tagged,
            ),
            build_c.operations[0],
            rec_c.implementation_digest,
            verified_a,
        )
    # Even if a deployment carries build_b's pin_key with proof_a (signed for pin_a), bind refuses!
    forged_b = LocalProviderDeploymentV1(
        deployment_digest=verified_a.deployment_digest,
        distribution_path=dist_path,
        lock_path=lock_path,
        environment_path=env_dir,
        environment_manifest_path=seal_path,
        environment_pin_key=pin_b,
        interpreter_path=interp_path,
        provider_runtime_version="0.7.0",
        installation_verification=proof_a,
    )
    with pytest.raises(ProviderLocalRuntimeRefused, match="environment_divergence"):
        driver.bind(
            AcceptedProvider(
                path=provider_path(build_b.identity.name),
                provider=build_b,
                artifact_digest=provider_digest(build_b).tagged,
            ),
            build_b.operations[0],
            rec_b.implementation_digest,
            forged_b,
        )


def test_sdk_wheel_inspection_enforces_shared_bounded_zip_limits_before_upload(
    tmp_path: Path,
) -> None:
    """R2 Medium #6: SDK wheel inspection refuses zip-bomb/unsafe descriptors before upload."""
    import stat
    import zipfile

    from cruxible_client.authoring.pipeline import PipelineError
    from cruxible_client.authoring.pipeline_staging import _inspect_wheel_manifest_provider
    from cruxible_core.providers.package_metadata import read_wheel_registration_bytes

    # 1. High-compression-ratio manifest.json (2 MiB repetitive JSON -> ~2 KiB compressed, >200x).
    bomb_wheel = tmp_path / "bomb_provider-0.1.0-py3-none-any.whl"
    padding = " " * (2 * 1024 * 1024)
    bomb_manifest = (
        '{"schema_version": 2, "provider_id": "demo.bomb",' + padding + '"x": 1}'
    ).encode("utf-8")
    with zipfile.ZipFile(bomb_wheel, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("bomb_provider/manifest.json", bomb_manifest)
        zf.writestr(
            "bomb_provider-0.1.0.dist-info/METADATA", "Name: bomb-provider\nVersion: 0.1.0\n"
        )

    with pytest.raises(PipelineError, match="compression ratio"):
        _inspect_wheel_manifest_provider(bomb_wheel)

    # Also verify a high-compression-ratio registration.json is refused on BOTH SDK and daemon.
    bomb_reg_wheel = tmp_path / "bomb_reg-0.1.0-py3-none-any.whl"
    bomb_reg = ('{"schema_version": 3,' + padding + '"operations": []}').encode("utf-8")
    with zipfile.ZipFile(bomb_reg_wheel, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("bomb_reg/registration.json", bomb_reg)
        zf.writestr("bomb_reg/manifest.json", b'{"schema_version": 2, "provider_id": "demo.bomb"}')
        zf.writestr("bomb_reg-0.1.0.dist-info/METADATA", "Name: bomb-reg\nVersion: 0.1.0\n")

    with pytest.raises(PipelineError, match="compression ratio"):
        _inspect_wheel_manifest_provider(bomb_reg_wheel)
    with pytest.raises(ValueError, match="compression ratio"):
        read_wheel_registration_bytes(bomb_reg_wheel.read_bytes())

    # 2. Symlink and path-traversal members refused on SDK side too.
    traversal_wheel = tmp_path / "trav_provider-0.1.0-py3-none-any.whl"
    with zipfile.ZipFile(traversal_wheel, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("../escape.txt", b"boom")
        zf.writestr("trav_provider/manifest.json", b'{"provider_id": "demo.trav"}')
    with pytest.raises(PipelineError, match="unsafe or duplicate member"):
        _inspect_wheel_manifest_provider(traversal_wheel)

    symlink_wheel = tmp_path / "sym_provider-0.1.0-py3-none-any.whl"
    with zipfile.ZipFile(symlink_wheel, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        link_info = zipfile.ZipInfo("sym_provider/link.py")
        link_info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(link_info, "/etc/passwd")
        zf.writestr("sym_provider/manifest.json", b'{"provider_id": "demo.sym"}')
    with pytest.raises(PipelineError, match="unsafe or duplicate member"):
        _inspect_wheel_manifest_provider(symlink_wheel)


def test_ast_validator_checks_function_annotations_and_late_type_checking_rebinding() -> None:
    """R2 Medium #7: AST validator inspects annotations and rejects late TYPE_CHECKING rebinds."""
    from cruxible_client.authoring.pipeline import PipelineError
    from cruxible_client.authoring.pipeline_staging import validate_client_cas_python_source

    # 1. Dynamic loading inside function parameter/return annotations and AnnAssign annotations.
    annotation_escapes = [
        (b"def reduce_rows(feed: __import__('os').PathLike):\n    return []\n"),
        (b"def reduce_rows(feed: bytes) -> eval('list'):\n    return []\n"),
        (b"def reduce_rows(*args: exec('1'), **kwargs: bytes):\n    return []\n"),
        (b"x: __import__('os').PathLike = 'ok'\ndef reduce_rows(feed: bytes):\n    return []\n"),
    ]
    for src in annotation_escapes:
        with pytest.raises(RequestRefusedError) as daemon_exc:
            validate_cas_python_source(
                src,
                expected_digest=_sha256(src),
                filename="ann_escape.py",
                function_name="reduce_rows",
            )
        assert daemon_exc.value.error_code == "cruxible.provider.dynamic_loading_disallowed"
        assert ".whl" in str(daemon_exc.value.repair)
        with pytest.raises(PipelineError, match=r"\.whl"):
            validate_client_cas_python_source(
                src, filename="ann_escape.py", function_name="reduce_rows"
            )

    # 2. Late module-level or global-declared TYPE_CHECKING rebinding invalidates earlier guards!
    late_rebind_sources = [
        (
            b"from typing import TYPE_CHECKING\n"
            b"def reduce_rows(feed):\n"
            b"    if TYPE_CHECKING:\n"
            b"        import requests\n"
            b"    return []\n"
            b"TYPE_CHECKING = True\n"
        ),
        (
            b"import typing as t\n"
            b"def reduce_rows(feed):\n"
            b"    if t.TYPE_CHECKING:\n"
            b"        import requests\n"
            b"    return []\n"
            b"t.TYPE_CHECKING = True\n"
        ),
        (
            b"from typing import TYPE_CHECKING\n"
            b"def _flip():\n"
            b"    global TYPE_CHECKING\n"
            b"    TYPE_CHECKING = True\n"
            b"def reduce_rows(feed):\n"
            b"    if TYPE_CHECKING:\n"
            b"        import requests\n"
            b"    return []\n"
        ),
    ]
    for src in late_rebind_sources:
        with pytest.raises(RequestRefusedError) as daemon_exc:
            validate_cas_python_source(
                src,
                expected_digest=_sha256(src),
                filename="late_rebind.py",
                function_name="reduce_rows",
            )
        assert daemon_exc.value.error_code == "cruxible.provider.non_stdlib_import"
        assert ".whl" in str(daemon_exc.value.repair)
        with pytest.raises(PipelineError, match=r"\.whl"):
            validate_client_cas_python_source(
                src, filename="late_rebind.py", function_name="reduce_rows"
            )

    # 3. Legitimate typed reducer with clean annotations and un-rebound TYPE_CHECKING still passes!
    legit = (
        b"from __future__ import annotations\n"
        b"from typing import TYPE_CHECKING\n"
        b"if TYPE_CHECKING:\n"
        b"    from generated_types import TicketRow\n"
        b"def reduce_rows(feed: bytes) -> list[TicketRow]:\n"
        b"    return []\n"
    )
    validate_cas_python_source(
        legit,
        expected_digest=_sha256(legit),
        filename="legit_typed.py",
        function_name="reduce_rows",
    )
    assert (
        validate_client_cas_python_source(
            legit, filename="legit_typed.py", function_name="reduce_rows"
        )
        == "reduce_rows"
    )


def test_s2_bug1_compound_statement_clause_matrix_and_trystar_orelse() -> None:
    """S2 BUG-1: Every Python compound statement clause (including TryStar.orelse) is
    inspected identically by both client and daemon CAS Python AST validators.
    """
    from cruxible_client.authoring.pipeline import PipelineError
    from cruxible_client.authoring.pipeline_staging import validate_client_cas_python_source

    def _fn(body: str, *, async_helper: bool = False) -> bytes:
        indented = "\n".join(f"    {line}" for line in body.splitlines())
        if async_helper:
            return f"async def _h(x):\n{indented}\ndef reduce_rows(x):\n    return []\n".encode()
        return f"def reduce_rows(x):\n{indented}\n    return []\n".encode()

    # Statement-clause matrix: forbidden non-stdlib import in every statement body/clause.
    stmt_cases: list[tuple[str, bytes]] = [
        ("If.body", _fn("if x:\n    import requests")),
        ("If.orelse", _fn("if x:\n    pass\nelse:\n    import requests")),
        ("For.body", _fn("for _ in x:\n    import requests")),
        ("For.orelse", _fn("for _ in x:\n    pass\nelse:\n    import requests")),
        ("AsyncFor.body", _fn("async for _ in x:\n    import requests", async_helper=True)),
        (
            "AsyncFor.orelse",
            _fn("async for _ in x:\n    pass\nelse:\n    import requests", async_helper=True),
        ),
        ("While.body", _fn("while False:\n    import requests")),
        ("While.orelse", _fn("while False:\n    pass\nelse:\n    import requests")),
        ("With.body", _fn("with x:\n    import requests")),
        ("AsyncWith.body", _fn("async with x:\n    import requests", async_helper=True)),
        ("Try.body", _fn("try:\n    import requests\nexcept ValueError:\n    pass")),
        ("Try.handler", _fn("try:\n    pass\nexcept ValueError:\n    import requests")),
        (
            "Try.orelse",
            _fn("try:\n    pass\nexcept ValueError:\n    pass\nelse:\n    import requests"),
        ),
        ("Try.finalbody", _fn("try:\n    pass\nfinally:\n    import requests")),
        ("TryStar.body", _fn("try:\n    import requests\nexcept* ValueError:\n    pass")),
        ("TryStar.handler", _fn("try:\n    pass\nexcept* ValueError:\n    import requests")),
        (
            "TryStar.orelse",
            _fn("try:\n    pass\nexcept* ValueError:\n    pass\nelse:\n    import requests"),
        ),
        (
            "TryStar.finalbody",
            _fn("try:\n    pass\nexcept* ValueError:\n    pass\nfinally:\n    import requests"),
        ),
        ("Match.case", _fn("match x:\n    case _:\n        import requests")),
    ]
    for label, src in stmt_cases:
        with pytest.raises(RequestRefusedError, match="non_stdlib") as daemon_exc:
            validate_cas_python_source(
                src,
                expected_digest=_sha256(src),
                filename="matrix.py",
                function_name="reduce_rows",
            )
        assert daemon_exc.value.error_code == "cruxible.provider.non_stdlib_import", label
        with pytest.raises(PipelineError, match="stdlib"):
            validate_client_cas_python_source(
                src, filename="matrix.py", function_name="reduce_rows"
            )

    # Expression-clause matrix + TryStar.orelse dynamic-loading escape.
    expr_cases: list[tuple[str, bytes]] = [
        ("If.test", _fn("if __import__('os'):\n    pass")),
        ("For.iter", _fn("for _ in __import__('os').listdir('.'):\n    pass")),
        ("While.test", _fn("while __import__('os') and False:\n    pass")),
        ("With.item", _fn("with __import__('os'):\n    pass")),
        (
            "TryStar.handler.type",
            _fn("try:\n    pass\nexcept* __import__('os').error:\n    pass"),
        ),
        (
            "TryStar.orelse.dyn",
            _fn("try:\n    pass\nexcept* ValueError:\n    pass\nelse:\n    __import__('os')"),
        ),
        ("Match.subject", _fn("match __import__('os'):\n    case _:\n        pass")),
        ("Match.guard", _fn("match x:\n    case _ if __import__('os'):\n        pass")),
    ]
    for label, src in expr_cases:
        with pytest.raises(RequestRefusedError) as daemon_exc:
            validate_cas_python_source(
                src,
                expected_digest=_sha256(src),
                filename="expr_matrix.py",
                function_name="reduce_rows",
            )
        assert daemon_exc.value.error_code == "cruxible.provider.dynamic_loading_disallowed", label
        with pytest.raises(PipelineError, match="dynamic loading"):
            validate_client_cas_python_source(
                src, filename="expr_matrix.py", function_name="reduce_rows"
            )

    # TryStar.orelse invalidating TYPE_CHECKING must poison subsequent guards!
    poison_trystar = (
        b"from typing import TYPE_CHECKING\n"
        b"def reduce_rows(x):\n"
        b"    try:\n"
        b"        pass\n"
        b"    except* ValueError:\n"
        b"        pass\n"
        b"    else:\n"
        b"        TYPE_CHECKING = True\n"
        b"    if TYPE_CHECKING:\n"
        b"        import requests\n"
        b"    return []\n"
    )
    with pytest.raises(RequestRefusedError) as daemon_exc:
        validate_cas_python_source(
            poison_trystar,
            expected_digest=_sha256(poison_trystar),
            filename="trystar_poison.py",
            function_name="reduce_rows",
        )
    assert daemon_exc.value.error_code == "cruxible.provider.non_stdlib_import"
    with pytest.raises(PipelineError, match="stdlib"):
        validate_client_cas_python_source(
            poison_trystar, filename="trystar_poison.py", function_name="reduce_rows"
        )


def test_12d_client_and_daemon_reducer_ast_parity_derive_and_async_redefs() -> None:
    """Item 12d: Client and daemon agree on chained @derive()(), async/sync redefinitions,
    and direct vs nested yield checks via the shared AST fact extractor.
    """
    from cruxible_client.authoring.pipeline import PipelineError
    from cruxible_client.authoring.pipeline_staging import validate_client_cas_python_source

    # 1. Chained @derive decorators (including @derive()() and @rt.derive()()).
    for dec_src in (
        b"@derive\ndef reduce_rows(x):\n    return []\n",
        b"@derive()\ndef reduce_rows(x):\n    return []\n",
        b"@derive()()\ndef reduce_rows(x):\n    return []\n",
        b"@rt.derive()()\ndef reduce_rows(x):\n    return []\n",
    ):
        with pytest.raises(RequestRefusedError) as daemon_exc:
            validate_cas_python_source(
                dec_src,
                expected_digest=_sha256(dec_src),
                filename="dec.py",
                function_name="reduce_rows",
            )
        assert daemon_exc.value.error_code == "cruxible.provider.reducer_already_decorated"
        with pytest.raises(PipelineError, match="@derive"):
            validate_client_cas_python_source(
                dec_src, filename="dec.py", function_name="reduce_rows"
            )

    # 2. Last-definition-wins: async def overridden by sync def -> BOTH accept!
    async_then_sync = (
        b"async def reduce_rows(x):\n    return []\ndef reduce_rows(x):\n    return []\n"
    )
    validate_cas_python_source(
        async_then_sync,
        expected_digest=_sha256(async_then_sync),
        filename="redef_sync.py",
        function_name="reduce_rows",
    )
    assert (
        validate_client_cas_python_source(
            async_then_sync, filename="redef_sync.py", function_name="reduce_rows"
        )
        == "reduce_rows"
    )
    assert (
        validate_client_cas_python_source(
            async_then_sync, filename="redef_sync.py", function_name=None
        )
        == "reduce_rows"
    )

    # 3. Last-definition-wins: sync def overridden by async def -> BOTH reject!
    sync_then_async = (
        b"def reduce_rows(x):\n    return []\nasync def reduce_rows(x):\n    return []\n"
    )
    with pytest.raises(RequestRefusedError) as daemon_exc:
        validate_cas_python_source(
            sync_then_async,
            expected_digest=_sha256(sync_then_async),
            filename="redef_async.py",
            function_name="reduce_rows",
        )
    assert daemon_exc.value.error_code == "cruxible.provider.reducer_async_disallowed"
    with pytest.raises(PipelineError, match="async def"):
        validate_client_cas_python_source(
            sync_then_async, filename="redef_async.py", function_name="reduce_rows"
        )
    # Auto-selection with function_name=None must NOT consider the overridden async def sync!
    with pytest.raises(PipelineError, match="could not unambiguously choose"):
        validate_client_cas_python_source(
            sync_then_async, filename="redef_async.py", function_name=None
        )

    # 4. Direct yield / yield from (including enclosing-scope headers of nested defs, classes,
    #    and lambdas — Astra R1 #8) rejected on both; nested inner generator bodies accepted.
    for bad_yield in (
        b"def reduce_rows(x):\n    yield x\n",
        b"def reduce_rows(x):\n    yield from x\n",
        b"def reduce_rows(x):\n    def helper(arg=(yield x)):\n        return arg\n    return []\n",
        (
            b"def reduce_rows(x):\n    def helper(*, arg=(yield x)):\n"
            b"        return arg\n    return []\n"
        ),
        (
            b"def reduce_rows(x):\n    @(yield x)\n    def helper():\n"
            b"        return 1\n    return []\n"
        ),
        b"def reduce_rows(x):\n    def helper() -> (yield x):\n        return 1\n    return []\n",
        (
            b"def reduce_rows(x):\n    def helper(arg: (yield x)):\n"
            b"        return arg\n    return []\n"
        ),
        (
            b"def reduce_rows(x):\n    async def helper(arg=(yield x)):\n"
            b"        return arg\n    return []\n"
        ),
        b"def reduce_rows(x):\n    class C((yield x)):\n        pass\n    return []\n",
        b"def reduce_rows(x):\n    class C(metaclass=(yield x)):\n        pass\n    return []\n",
        b"def reduce_rows(x):\n    @(yield x)\n    class C:\n        pass\n    return []\n",
        b"def reduce_rows(x):\n    fn = lambda a=(yield x): a\n    return [fn]\n",
        b"def reduce_rows(x):\n    fn = lambda *, a=(yield x): a\n    return [fn]\n",
    ):
        with pytest.raises(RequestRefusedError) as daemon_exc:
            validate_cas_python_source(
                bad_yield,
                expected_digest=_sha256(bad_yield),
                filename="gen.py",
                function_name="reduce_rows",
            )
        assert daemon_exc.value.error_code == "cruxible.provider.reducer_generator_disallowed"
        with pytest.raises(PipelineError, match="yield"):
            validate_client_cas_python_source(
                bad_yield, filename="gen.py", function_name="reduce_rows"
            )

    for ok_nested in (
        b"def reduce_rows(x):\n    def _items():\n        yield 1\n    return list(_items())\n",
        b"def reduce_rows(x):\n    fn = lambda: (yield 1)\n    return list(fn())\n",
    ):
        validate_cas_python_source(
            ok_nested,
            expected_digest=_sha256(ok_nested),
            filename="nested_gen.py",
            function_name="reduce_rows",
        )
        assert (
            validate_client_cas_python_source(
                ok_nested, filename="nested_gen.py", function_name="reduce_rows"
            )
            == "reduce_rows"
        )
