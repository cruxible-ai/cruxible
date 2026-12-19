"""Single-proposal CAS executable Provider staging, validation, execution, and GC.

Two executable artifact paths share one governed ``cruxible-provider-v8`` build format:

1. **Pure-Python stdlib fast path (``cas_python``):** a single ``.py`` file stored in
   the instance CAS and pinned by ``source_digest`` on the Provider JSON in
   ``ledger.git``. At propose time only deterministic static checks run (size,
   SHA-256, strict UTF-8, AST parse, ``TYPE_CHECKING``-aware stdlib import check,
   and top-level sync function verification — ZERO execution, ZERO import, ZERO
   subprocess). Once activated by ADMIN, runs execute inside the daemon's shared
   ``cruxible-provider-runtime`` interpreter through the existing process-fenced
   child harness (``_run_child``) with zero wheel build and zero ``--wheelhouse``.
2. **Wheel staging path (``cas_wheel``):** inert ``.whl`` bytes (plus optional lock
   and dependency wheels) staged in the instance CAS at propose time with metadata-only
   inspection (``read_wheel_registration`` — ZERO execution, ZERO install). The
   isolated venv is built, verified, and registered ONLY atomically at ADMIN
   activation before ``main`` advances.
"""

from __future__ import annotations

import ast
import difflib
import hashlib
import importlib.metadata
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import weakref
from collections import deque
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from packaging.utils import InvalidWheelFilename, canonicalize_name, parse_wheel_filename

from cruxible_client.contracts._cas_python_ast import (
    ALLOWED_CAS_PYTHON_ROOT_MODULES,
    CAS_PYTHON_MAX_BYTES,
    CAS_WHEEL_MAX_BYTES,
    inspect_cas_python_dependencies,
    inspect_cas_python_top_level_functions,
    wheel_staging_repair_hint,
)
from cruxible_client.contracts._file_model_schema import (
    FILE_INPUT_VALIDATION_REFUSAL_CODE,
    FILE_MODEL_VALIDATOR_RUNTIME_SOURCE,
)
from cruxible_client.contracts._provider_shared import (
    CAS_PYTHON_ENVIRONMENT_PIN_KEY,
    PipelineCasBindingMeta,
    ProviderCasSourcePin,
    ProviderCasWheelDependencyPin,
    ProviderCasWheelPin,
    cas_wheel_effective_extras,
    cas_wheel_environment_pin_key,
)
from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.authoring.models import ProviderCodeAuthoringPayload
from cruxible_client.contracts.canonical import canonical_digest
from cruxible_client.contracts.captures import capture_contract_path, parse_capture_contract
from cruxible_client.contracts.errors import CasError
from cruxible_client.contracts.isolated_execution import ExecutionInput
from cruxible_client.contracts.procedures.extract import (
    DeclaredCaptureKind,
    capture_kinds_of,
    layout_rule_types,
)
from cruxible_client.contracts.procedures.line_specs import declared_kind
from cruxible_client.contracts.proposal_summary import ReviewedProviderCodeDiff
from cruxible_client.contracts.provider_execution import VerifiedProviderBinding
from cruxible_client.contracts.provider_operations import (
    OperationRefusal,
    operation_signature_digest,
)
from cruxible_client.contracts.provider_registration import (
    DeclaredOperation,
    OperationSource,
    ProviderDeclares,
    evaluate_declared_operations,
)
from cruxible_client.contracts.providers import (
    AcceptedProvider,
    NamedProviderBuild,
    ProviderAny,
    ProviderDistributionRef,
    ProviderImplementationManifest,
    ProviderRuntimeArtifactPayload,
    ProviderRuntimeManifest,
    normalized_distribution_name,
    parse_provider,
    provider_build_key,
    provider_expected_implementation_records,
    provider_manifest_digest,
)
from cruxible_client.contracts.repairs import HandEditInstruction, HandEditRepair
from cruxible_client.contracts.shapes import (
    Contract,
    ContractRef,
    all_field_refs,
    contract_digest,
    contract_path,
    parse_contract,
    parse_contract_ref,
    type_refs,
)
from cruxible_core.errors import RequestRefusedError
from cruxible_core.providers.package_materialization import (
    package_preparation_errors,
    prepare_provider_package,
    uv_executable,
)
from cruxible_core.providers.package_metadata import read_wheel_registration_bytes
from cruxible_core.providers.package_registration import PackageRegistrationDocumentV1
from cruxible_core.providers.provider_local_runtime import (
    AllowedProviderBuildKey,
    BoundLocalProviderV1,
    LocalProviderDeploymentV1,
    require_provider_build_allowed_for_runtime,
    verify_provider_installation,
)
from cruxible_core.providers.provider_process_leases import ProviderLocalRuntimeRefused
from cruxible_core.runtime.execution_policy import (
    effective_allowed_provider_builds,
    enforce_customer_code_execution_supported,
    hosted_build_class,
    hosted_server_profile,
    refuse_hosted_local_code,
)
from cruxible_core.storage.cas import BodyAccessContext

if TYPE_CHECKING:
    from cruxible_core.runtime.instance import PlaybillInstance
    from cruxible_core.runtime.provider_runtime import ProviderRuntimeOperator

#: Maximum raw size of one staged lockfile (8 MiB).
CAS_LOCK_MAX_BYTES = 8 * 1024 * 1024
#: Environment variable selecting the shared cruxible-provider-runtime interpreter.
CAS_RUNTIME_PYTHON_ENV = "CRUXIBLE_PROVIDER_RUNTIME_PYTHON"


def _sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _refuse(code: str, message: str, *, target: str, repair: str) -> RequestRefusedError:
    return RequestRefusedError(
        code,
        message,
        repair=HandEditRepair(hand_edit=HandEditInstruction(target=target, required_change=repair)),
    )


def validate_cas_python_source(
    content: bytes,
    *,
    expected_digest: str,
    filename: str,
    function_name: str,
    step_functions: Sequence[str] = (),
) -> None:
    """Deterministically validate a single-file stdlib CAS Python reducer.

    Performs static size, SHA-256, UTF-8, and AST checks ONLY — ZERO code
    execution, ZERO module import, and ZERO subprocess invocation.
    """

    if not filename or not filename.endswith(".py") or "/" in filename or "\\" in filename:
        raise _refuse(
            "cruxible.provider.invalid_source_filename",
            f"CAS Python provider filename {filename!r} must be a plain '.py' filename.",
            target="provider_code.filename",
            repair="Provide a plain '.py' filename such as 'reducer.py'.",
        )
    if not content:
        raise _refuse(
            "cruxible.provider.source_empty",
            f"CAS Python source {filename!r} is empty.",
            target=filename,
            repair="Provide a non-empty Python source file defining the pipeline reducer.",
        )
    if len(content) > CAS_PYTHON_MAX_BYTES:
        raise _refuse(
            "cruxible.provider.source_too_large",
            f"CAS Python source {filename!r} is {len(content)} bytes, exceeding the "
            f"{CAS_PYTHON_MAX_BYTES}-byte limit.",
            target=filename,
            repair="Reduce the single-file source below 1 MiB or package it as a '.whl'.",
        )
    actual_digest = _sha256_bytes(content)
    if actual_digest != expected_digest:
        raise _refuse(
            "cruxible.provider.source_digest_mismatch",
            f"CAS Python source {filename!r} digest {actual_digest} does not match pinned "
            f"source_digest {expected_digest}.",
            target=filename,
            repair="Re-upload the exact file bytes to CAS and re-stage with the matching digest.",
        )
    try:
        source_text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _refuse(
            "cruxible.provider.source_not_utf8",
            f"CAS Python source {filename!r} is not valid UTF-8: {exc}.",
            target=filename,
            repair="Save the reducer source as UTF-8 encoded Python.",
        ) from exc
    try:
        parsed = ast.parse(source_text, filename=filename)
    except SyntaxError as exc:
        raise _refuse(
            "cruxible.provider.source_syntax_error",
            f"CAS Python source {filename!r} failed syntax check at line {exc.lineno}: {exc.msg}.",
            target=filename,
            repair="Fix the Python syntax error and re-stage the pipeline.",
        ) from exc

    dep_check = inspect_cas_python_dependencies(parsed)
    if dep_check.relative_imports:
        rendered = ", ".join(
            f"{issue.symbol!r} (line {issue.lineno})" for issue in dep_check.relative_imports[:5]
        )
        raise _refuse(
            "cruxible.provider.relative_import_disallowed",
            f"CAS single-file Python source {filename!r} uses relative import(s) {rendered}; "
            "multi-file local helper imports are not permitted on the single-file fast path.",
            target=filename,
            repair=wheel_staging_repair_hint(),
        )
    if dep_check.non_stdlib_imports:
        rendered = ", ".join(
            f"{issue.symbol!r} (line {issue.lineno})" for issue in dep_check.non_stdlib_imports[:5]
        )
        raise _refuse(
            "cruxible.provider.non_stdlib_import",
            f"CAS single-file Python source {filename!r} imports non-stdlib runtime module(s) "
            f"{rendered}; the single-file fast path allows only Python stdlib and "
            "cruxible_provider_runtime (plus type-only imports inside a verified "
            "'if TYPE_CHECKING:' block).",
            target=filename,
            repair=wheel_staging_repair_hint(),
        )
    if dep_check.dynamic_loading:
        rendered = ", ".join(
            f"{issue.symbol!r} (line {issue.lineno})" for issue in dep_check.dynamic_loading[:5]
        )
        raise _refuse(
            "cruxible.provider.dynamic_loading_disallowed",
            f"CAS single-file Python source {filename!r} uses unsupported dynamic loading or "
            f"runtime code execution ({rendered}); single-file CAS Python requires static "
            "stdlib imports only.",
            target=filename,
            repair=wheel_staging_repair_hint(),
        )

    top_funcs = inspect_cas_python_top_level_functions(parsed)

    required_names = tuple(dict.fromkeys((function_name, *step_functions)))
    for fn_name in required_names:
        fn_info = top_funcs.get(fn_name)
        if fn_info is None:
            raise _refuse(
                "cruxible.provider.reducer_function_missing",
                f"CAS Python source {filename!r} does not define top-level function {fn_name!r}.",
                target=filename,
                repair=f"Define top-level `def {fn_name}(...):` in {filename}.",
            )
        if fn_info.is_async:
            raise _refuse(
                "cruxible.provider.reducer_async_disallowed",
                f"CAS Python reducer {fn_name!r} in {filename!r} must be a synchronous function.",
                target=filename,
                repair=f"Change `async def {fn_name}` to synchronous `def {fn_name}`.",
            )
        if fn_info.has_derive_decorator:
            raise _refuse(
                "cruxible.provider.reducer_already_decorated",
                f"{filename!r} function {fn_name!r} already carries an explicit @derive decorator; "
                "remove @derive to stage it via tx.stage(pipe, code=...).",
                target=filename,
                repair=f"Remove @derive from {fn_name!r} or install it as a wheel package.",
            )
        if fn_info.contains_direct_yield:
            raise _refuse(
                "cruxible.provider.reducer_generator_disallowed",
                f"CAS Python reducer {fn_name!r} in {filename!r} must return a value, not yield.",
                target=filename,
                repair=f"Return a list or dict directly from {fn_name!r} instead of yielding.",
            )


def validate_cas_wheel_bytes(
    wheel_bytes: bytes,
    *,
    expected_digest: str,
    filename: str,
    provider_name: str,
    lock_bytes: bytes | None = None,
    expected_lock_digest: str | None = None,
    dependency_wheels: Sequence[tuple[ProviderCasWheelDependencyPin, bytes]] = (),
) -> PackageRegistrationDocumentV1:
    """Statically validate an inert CAS wheel and read its registration metadata.

    Inspects ZIP metadata ONLY via ``read_wheel_registration`` — ZERO code
    execution, ZERO wheel installation, ZERO subprocess.
    """

    if not filename or not filename.endswith(".whl") or "/" in filename or "\\" in filename:
        raise _refuse(
            "cruxible.provider.invalid_wheel_filename",
            f"CAS wheel filename {filename!r} must be a plain '.whl' filename.",
            target="provider_code.filename",
            repair="Provide a valid wheel filename ending with '.whl'.",
        )
    if not wheel_bytes:
        raise _refuse(
            "cruxible.provider.wheel_empty",
            f"CAS wheel {filename!r} is empty.",
            target=filename,
            repair="Build and upload a non-empty provider wheel to CAS.",
        )
    if len(wheel_bytes) > CAS_WHEEL_MAX_BYTES:
        raise _refuse(
            "cruxible.provider.wheel_too_large",
            f"CAS wheel {filename!r} is {len(wheel_bytes)} bytes, exceeding the "
            f"{CAS_WHEEL_MAX_BYTES}-byte limit.",
            target=filename,
            repair="Reduce the provider wheel below 64 MiB.",
        )
    actual_digest = _sha256_bytes(wheel_bytes)
    if actual_digest != expected_digest:
        raise _refuse(
            "cruxible.provider.wheel_digest_mismatch",
            f"CAS wheel {filename!r} digest {actual_digest} differs from pinned "
            f"source_digest {expected_digest}.",
            target=filename,
            repair="Re-upload the wheel bytes to CAS and re-stage with the exact digest.",
        )
    try:
        dist_name, dist_version, _build, _tags = parse_wheel_filename(filename)
    except InvalidWheelFilename as exc:
        raise _refuse(
            "cruxible.provider.invalid_wheel_filename",
            f"CAS wheel filename {filename!r} is not a valid wheel name: {exc}.",
            target=filename,
            repair="Use a standard PEP 427 wheel filename.",
        ) from exc

    if expected_lock_digest is not None:
        if lock_bytes is None:
            raise _refuse(
                "cruxible.provider.lock_missing_from_cas",
                f"Pinned lockfile {expected_lock_digest} is missing from CAS.",
                target="provider_code.lock_digest",
                repair="Upload the lockfile bytes to CAS before proposing.",
            )
        if len(lock_bytes) > CAS_LOCK_MAX_BYTES:
            raise _refuse(
                "cruxible.provider.lock_too_large",
                f"Pinned lockfile exceeds the {CAS_LOCK_MAX_BYTES}-byte limit.",
                target="provider_code.lock_digest",
                repair="Provide a smaller lockfile.",
            )
        if _sha256_bytes(lock_bytes) != expected_lock_digest:
            raise _refuse(
                "cruxible.provider.lock_digest_mismatch",
                f"CAS lockfile bytes do not match pinned lock_digest {expected_lock_digest}.",
                target="provider_code.lock_digest",
                repair="Re-upload the lockfile bytes to CAS.",
            )

    for dep_pin, dep_bytes in dependency_wheels:
        if not dep_bytes or len(dep_bytes) > CAS_WHEEL_MAX_BYTES:
            raise _refuse(
                "cruxible.provider.dependency_wheel_invalid",
                f"Dependency wheel {dep_pin.filename!r} has invalid size ({len(dep_bytes)} bytes).",
                target=dep_pin.filename,
                repair="Upload a valid dependency wheel to CAS.",
            )
        if _sha256_bytes(dep_bytes) != dep_pin.sha256:
            raise _refuse(
                "cruxible.provider.dependency_wheel_digest_mismatch",
                f"Dependency wheel {dep_pin.filename!r} does not match pinned digest "
                f"{dep_pin.sha256}.",
                target=dep_pin.filename,
                repair="Re-upload the dependency wheel bytes to CAS.",
            )

    try:
        document = read_wheel_registration_bytes(wheel_bytes)
    except Exception as exc:
        raise _refuse(
            "cruxible.provider.wheel_registration_invalid",
            f"CAS wheel {filename!r} failed metadata-only registration inspection: {exc}.",
            target=filename,
            repair=(
                "Build a valid schema-3 provider wheel containing registration.json and "
                "manifest.json."
            ),
        ) from exc

    if canonicalize_name(str(dist_name)) != canonicalize_name(document.manifest.distribution.name):
        raise _refuse(
            "cruxible.provider.wheel_name_mismatch",
            f"Wheel filename distribution {str(dist_name)!r} differs from manifest "
            f"{document.manifest.distribution.name!r}.",
            target=filename,
            repair="Ensure the wheel filename matches its manifest distribution name.",
        )
    if str(dist_version) != document.manifest.distribution.version:
        raise _refuse(
            "cruxible.provider.wheel_version_mismatch",
            f"Wheel filename version {str(dist_version)!r} differs from manifest "
            f"{document.manifest.distribution.version!r}.",
            target=filename,
            repair="Ensure the wheel filename version matches its manifest distribution version.",
        )
    if document.manifest.provider_id != provider_name:
        raise _refuse(
            "cruxible.provider.wheel_provider_id_mismatch",
            f"Wheel manifest provider_id {document.manifest.provider_id!r} differs from "
            f"staged provider_name {provider_name!r}.",
            target=filename,
            repair=(
                f"Set provider_name={document.manifest.provider_id!r} or rebuild the wheel "
                f"for provider_id={provider_name!r}."
            ),
        )
    # Validate operation registration laws statically (no execution).
    document.pinned_operations()
    return document


_CAS_CODE_ACCESS = BodyAccessContext(principal_id="cruxible-provider-cas", can_read_body=True)


def _read_cas_bytes(bodies: Any, digest: str, *, label: str) -> bytes:
    try:
        return bytes(bodies.read(digest, access=_CAS_CODE_ACCESS))
    except (CasError, KeyError, FileNotFoundError, OSError) as exc:
        raise _refuse(
            "cruxible.provider.cas_blob_missing",
            f"{label} ({digest}) is absent or unreadable in instance CAS.",
            target=label,
            repair="Upload the artifact bytes to instance CAS before proposing.",
        ) from exc


def collect_declares_from_tree(
    tree: Mapping[str, bytes],
    *,
    contract_refs: Sequence[str],
) -> tuple[ProviderDeclares, dict[tuple[str, int], str]]:
    """Collect the exact transitive ``ProviderDeclares`` closure from ``tree``.

    Reads Contracts and CaptureContracts directly from ``tree`` (which includes
    both accepted state and definitions lowered earlier in the same change set).
    """

    contracts: dict[tuple[str, int], Contract] = {}
    capture_kinds: dict[str, DeclaredCaptureKind] = {}
    pending: deque[ContractRef] = deque(parse_contract_ref(spec) for spec in contract_refs)

    def _reach_kind(kind_name: str) -> None:
        if kind_name in capture_kinds:
            return
        path = capture_contract_path(kind_name)
        raw = tree.get(path)
        if raw is None:
            raise _refuse(
                "cruxible.provider.declared_capture_kind_missing",
                f"Staged provider references CaptureContract {kind_name!r}, which is absent "
                "from accepted state and this change set.",
                target=path,
                repair="Include the CaptureContract in the same transaction or accept it first.",
            )
        kind = declared_kind(parse_capture_contract(raw, path=path))
        if kind is None:
            return
        capture_kinds[kind_name] = kind
        if kind.layout is not None:
            pending.extend(kind.layout.row_refs())
            for _entry, field_type in layout_rule_types(kind.layout):
                pending.extend(type_refs(field_type))
                for nested_kind in capture_kinds_of(field_type):
                    _reach_kind(nested_kind)

    while pending:
        ref = pending.popleft()
        key = (ref.name, ref.version)
        if key in contracts:
            continue
        path = contract_path(ref.name, ref.version)
        raw = tree.get(path)
        if raw is None:
            raise _refuse(
                "cruxible.provider.declared_contract_missing",
                f"Staged provider references Contract {ref.spelling!r}, which is absent from "
                "accepted state and this change set.",
                target=path,
                repair="Include the Contract in the same transaction or accept it first.",
            )
        contract = parse_contract(raw, path=path)
        contracts[key] = contract
        for nested in all_field_refs(contract):
            if (nested.name, nested.version) not in contracts:
                pending.append(nested)
        for contract_field in contract.fields.values():
            for kind_name in capture_kinds_of(contract_field.type):
                _reach_kind(kind_name)

    sorted_contracts = tuple(
        contracts[key] for key in sorted(contracts, key=lambda item: (item[0].encode(), item[1]))
    )
    sorted_kinds = tuple(
        capture_kinds[name] for name in sorted(capture_kinds, key=lambda item: item.encode())
    )
    digests = {(item.name, item.version): contract_digest(item).tagged for item in sorted_contracts}
    return ProviderDeclares(contracts=sorted_contracts, capture_kinds=sorted_kinds), digests


def cas_python_module_name(source_digest: str) -> str:
    """Deterministic Python module identifier for one CAS Python source digest."""

    return f"cruxible_cas_{source_digest.removeprefix('sha256:')[:24]}"


def cas_python_entrypoint(source_digest: str) -> str:
    """Deterministic entrypoint string for one CAS Python source digest."""

    return f"{cas_python_module_name(source_digest)}:__cruxible_pipeline_op__"


def cas_python_step_entrypoint(source_digest: str, operation_name: str) -> str:
    """Deterministic entrypoint string for one step operation in a multi-step CAS Python build."""

    return f"{cas_python_module_name(source_digest)}:__cruxible_step_op_{operation_name}__"


_ProcedureRefusalCacheEntry = tuple[
    frozenset[str] | None,
    dict[str, tuple[str | None, bool]],
]


def _load_procedure_refusal_index(
    tree: Mapping[str, bytes],
    proc_name: str,
    cache: dict[str, _ProcedureRefusalCacheEntry | None],
) -> _ProcedureRefusalCacheEntry | None:
    """Parse and index one ``procedures/<proc_name>.json`` at most once per build."""

    if proc_name in cache:
        return cache[proc_name]
    raw = tree.get(f"procedures/{proc_name}.json")
    if raw is None:
        cache[proc_name] = None
        return None
    try:
        doc = json.loads(raw)
    except Exception:
        cache[proc_name] = None
        return None
    if not isinstance(doc, Mapping):
        cache[proc_name] = None
        return None
    defn = doc.get("definition")
    if not isinstance(defn, Mapping):
        cache[proc_name] = None
        return None
    slots = defn.get("slots")
    slot_caps: frozenset[str] | None = None
    if isinstance(slots, Mapping):
        caps: set[str] = set()
        for slot in slots.values():
            if not isinstance(slot, Mapping):
                continue
            cap_obj = slot.get("capability")
            slot_cap_name = (
                cap_obj.get("name")
                if isinstance(cap_obj, Mapping)
                else (cap_obj.split("@", 1)[0] if isinstance(cap_obj, str) else None)
            )
            if isinstance(slot_cap_name, str) and slot_cap_name:
                caps.add(slot_cap_name)
        slot_caps = frozenset(caps)
    ann = defn.get("annotations")
    if not isinstance(ann, Mapping):
        cache[proc_name] = None
        return None
    meta = ann.get("cruxible_pipeline_v1")
    if not isinstance(meta, Mapping):
        cache[proc_name] = None
        return None
    entries = meta.get("refusals")
    if not isinstance(entries, list):
        cache[proc_name] = None
        return None
    indexed: dict[str, tuple[str | None, bool]] = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        code = entry.get("code")
        raw_absorbable = entry.get("absorbable", False)
        if not isinstance(code, str) or not isinstance(raw_absorbable, bool):
            continue
        if "contract" in entry:
            raw_contract = entry["contract"]
            if not isinstance(raw_contract, str):
                continue
            ann_contract: str | None = raw_contract
        else:
            ann_contract = None
        indexed[code] = (ann_contract, raw_absorbable)
    result: _ProcedureRefusalCacheEntry = (slot_caps, indexed)
    cache[proc_name] = result
    return result


def _pipeline_absorbable_refusals(
    tree: Mapping[str, bytes],
    *,
    serves: Sequence[str],
    operation_name: str,
    refusal_specs: Mapping[str, str],
    cache: dict[str, _ProcedureRefusalCacheEntry | None],
) -> frozenset[str]:
    """Read validated absorbable refusal codes from the matching pipeline Procedure in ``tree``."""

    if not refusal_specs:
        return frozenset()
    suffix = f".{operation_name}"
    for cap_spec in serves:
        cap_base = cap_spec.split("@", 1)[0]
        if not cap_base.endswith(suffix):
            continue
        proc_name = cap_base[: -len(suffix)]
        entry = _load_procedure_refusal_index(tree, proc_name, cache)
        if entry is None:
            continue
        slot_caps, indexed = entry
        if slot_caps is not None and cap_base not in slot_caps:
            continue
        absorbable: set[str] = set()
        for code, expected_contract in refusal_specs.items():
            matched = indexed.get(code)
            if matched is None:
                continue
            ann_contract, flag = matched
            if not flag:
                continue
            if ann_contract is not None and ann_contract != expected_contract:
                continue
            absorbable.add(code)
        return frozenset(absorbable)
    return frozenset()


def build_cas_python_provider(
    payload: ProviderCodeAuthoringPayload,
    *,
    bodies: Any,
    tree: Mapping[str, bytes],
) -> NamedProviderBuild:
    """Statically lower a ``cas_python`` authoring payload into ``cruxible-provider-v8``."""

    assert payload.pipeline_binding is not None
    binding = payload.pipeline_binding
    source_bytes = _read_cas_bytes(bodies, payload.source_digest, label=payload.filename)
    extra_step_fns = tuple(
        dict.fromkeys(
            (
                *(fn for _step_id, fn in binding.steps),
                *(step.function_name for step in binding.step_bindings),
            )
        )
    )
    validate_cas_python_source(
        source_bytes,
        expected_digest=payload.source_digest,
        filename=payload.filename,
        function_name=binding.function_name,
        step_functions=extra_step_fns,
    )

    if binding.step_bindings:
        all_contract_refs: list[str] = []
        for step_b in binding.step_bindings:
            all_contract_refs.append(step_b.input_contract)
            all_contract_refs.append(step_b.output_contract)
            all_contract_refs.extend(step_b.refusals.values())
        declares, digests = collect_declares_from_tree(
            tree,
            contract_refs=tuple(dict.fromkeys(all_contract_refs)),
        )
    else:
        refusal_contract_specs = tuple(binding.refusals.values())
        declares, digests = collect_declares_from_tree(
            tree,
            contract_refs=(
                binding.input_contract,
                binding.output_contract,
                *refusal_contract_specs,
            ),
        )

    def _pin(spec: str) -> ContractRef:
        parsed = parse_contract_ref(spec)
        return parsed.model_copy(update={"digest": digests[(parsed.name, parsed.version)]})

    dist_name = normalized_distribution_name(payload.provider_name)
    operations_list: list[DeclaredOperation] = []
    impls_list: list[ProviderImplementationManifest] = []
    proc_refusal_cache: dict[str, _ProcedureRefusalCacheEntry | None] = {}
    effective_binding = binding

    if binding.step_bindings:
        effective_step_bindings = []
        for step_b in binding.step_bindings:
            step_in_ref = _pin(step_b.input_contract)
            step_out_ref = _pin(step_b.output_contract)
            step_annotated = _pipeline_absorbable_refusals(
                tree,
                serves=step_b.serves,
                operation_name=step_b.operation_name,
                refusal_specs=step_b.refusals,
                cache=proc_refusal_cache,
            )
            step_absorbable = tuple(
                sorted(
                    (set(step_b.absorbable_refusals) | set(step_annotated)) & set(step_b.refusals),
                    key=str.encode,
                )
            )
            step_absorbable_set = frozenset(step_absorbable)
            if step_absorbable != step_b.absorbable_refusals:
                effective_step_bindings.append(
                    step_b.model_copy(update={"absorbable_refusals": step_absorbable})
                )
            else:
                effective_step_bindings.append(step_b)
            step_refusals = {
                code: OperationRefusal(
                    contract=_pin(spec),
                    absorbable=code in step_absorbable_set,
                )
                for code, spec in sorted(step_b.refusals.items())
            }
            step_ep = cas_python_step_entrypoint(payload.source_digest, step_b.operation_name)
            operations_list.append(
                DeclaredOperation.model_validate(
                    {
                        "name": step_b.operation_name,
                        "description": (
                            step_b.description.strip() or f"Pipeline step {step_b.step_name}"
                        ),
                        "source": OperationSource(path=payload.filename),
                        "serves": tuple(sorted(set(step_b.serves), key=str.encode)),
                        "in": step_in_ref,
                        "out": step_out_ref,
                        "effect": "pure",
                        "refusals": step_refusals,
                        "entrypoint": step_ep,
                    }
                )
            )
            impls_list.append(
                ProviderImplementationManifest(
                    entrypoint=step_ep,
                    deterministic=True,
                    backends=("local_env",),
                )
            )
        operations_list.sort(key=lambda op: op.name.encode("utf-8"))
        impls_list.sort(key=lambda impl: impl.entrypoint.encode("utf-8"))
        top_absorbable = tuple(
            sorted(
                (
                    set(binding.absorbable_refusals)
                    | {code for sb in effective_step_bindings for code in sb.absorbable_refusals}
                )
                & set(binding.refusals),
                key=str.encode,
            )
        )
        effective_steps_tuple = tuple(effective_step_bindings)
        if (
            effective_steps_tuple != binding.step_bindings
            or top_absorbable != binding.absorbable_refusals
        ):
            effective_binding = binding.model_copy(
                update={
                    "step_bindings": effective_steps_tuple,
                    "absorbable_refusals": top_absorbable,
                }
            )
    else:
        in_ref = _pin(binding.input_contract)
        out_ref = _pin(binding.output_contract)
        annotated_absorbable = _pipeline_absorbable_refusals(
            tree,
            serves=binding.serves,
            operation_name=binding.operation_name,
            refusal_specs=binding.refusals,
            cache=proc_refusal_cache,
        )
        effective_absorbable = tuple(
            sorted(
                (set(binding.absorbable_refusals) | set(annotated_absorbable))
                & set(binding.refusals),
                key=str.encode,
            )
        )
        if effective_absorbable != binding.absorbable_refusals:
            effective_binding = binding.model_copy(
                update={"absorbable_refusals": effective_absorbable}
            )
        absorbable_set = frozenset(effective_absorbable)
        refusals = {
            code: OperationRefusal(
                contract=_pin(spec),
                absorbable=code in absorbable_set,
            )
            for code, spec in sorted(binding.refusals.items())
        }
        entrypoint = cas_python_entrypoint(payload.source_digest)
        operations_list.append(
            DeclaredOperation.model_validate(
                {
                    "name": binding.operation_name,
                    "description": (
                        binding.description.strip() or f"Pipeline reducer {binding.function_name}"
                    ),
                    "source": OperationSource(path=payload.filename),
                    "serves": tuple(sorted(set(binding.serves), key=str.encode)),
                    "in": in_ref,
                    "out": out_ref,
                    "effect": "pure",
                    "refusals": refusals,
                    "entrypoint": entrypoint,
                }
            )
        )
        impls_list.append(
            ProviderImplementationManifest(
                entrypoint=entrypoint,
                deterministic=True,
                backends=("local_env",),
            )
        )

    operations_tuple = tuple(operations_list)
    problems = evaluate_declared_operations(operations_tuple, declares)
    if problems:
        first = problems[0]
        raise _refuse(
            first.code,
            f"CAS Python provider {payload.provider_name!r} failed operation registration law: "
            f"{first.message}",
            target=payload.filename,
            repair="Check that the pipeline Contracts and CaptureContracts match the reducer.",
        )

    manifest = ProviderRuntimeManifest(
        provider_id=payload.provider_name,
        supported_protocol_majors=(2,),
        distribution=ProviderDistributionRef(name=dist_name, version=payload.version),
        implementations=tuple(impls_list),
    )
    pin = ProviderCasSourcePin(
        name=dist_name,
        version=payload.version,
        filename=payload.filename,
        sha256=payload.source_digest,
        binding=effective_binding,
    )
    runtime_artifact = ProviderRuntimeArtifactPayload(
        provider_id=payload.provider_name,
        status="accepted",
        manifest=manifest,
        manifest_digest=provider_manifest_digest(manifest),
        distribution=pin,
        local_env=None,
        container=None,
    )
    build_key = provider_build_key(runtime_artifact).value
    return NamedProviderBuild(
        artifact_format="cruxible-provider-v8",
        identity=ArtifactIdentity(kind="Provider", name=f"{payload.provider_name}/{build_key}"),
        control_domain=payload.control_domain or payload.provider_name,
        signing_keys=(),
        source_digest=payload.source_digest,
        runtime_artifact=runtime_artifact,
        implementations=provider_expected_implementation_records(runtime_artifact),
        operations=operations_tuple,
        declares=declares,
    )


def build_cas_wheel_provider(
    payload: ProviderCodeAuthoringPayload,
    *,
    bodies: Any,
) -> NamedProviderBuild:
    """Statically lower a ``cas_wheel`` authoring payload into ``cruxible-provider-v8``."""

    wheel_bytes = _read_cas_bytes(bodies, payload.source_digest, label=payload.filename)
    lock_bytes = (
        None
        if payload.lock_digest is None
        else _read_cas_bytes(bodies, payload.lock_digest, label="provider lockfile")
    )
    dep_pairs = tuple(
        (dep, _read_cas_bytes(bodies, dep.sha256, label=dep.filename))
        for dep in payload.dependency_wheels
    )
    document = validate_cas_wheel_bytes(
        wheel_bytes,
        expected_digest=payload.source_digest,
        filename=payload.filename,
        provider_name=payload.provider_name,
        lock_bytes=lock_bytes,
        expected_lock_digest=payload.lock_digest,
        dependency_wheels=dep_pairs,
    )
    pinned_ops = document.pinned_operations()
    dist_ref = document.manifest.distribution
    pin = ProviderCasWheelPin(
        name=dist_ref.name,
        version=dist_ref.version,
        filename=payload.filename,
        sha256=payload.source_digest,
        lock_sha256=payload.lock_digest,
        dependency_wheels=payload.dependency_wheels,
        offline=payload.offline,
        extras=payload.extras,
        source_sha256=payload.source_sha256,
    )
    runtime_artifact = ProviderRuntimeArtifactPayload(
        provider_id=payload.provider_name,
        status="accepted",
        manifest=document.manifest,
        manifest_digest=provider_manifest_digest(document.manifest),
        distribution=pin,
        local_env=None,
        container=None,
    )
    build_key = provider_build_key(runtime_artifact).value
    return NamedProviderBuild(
        artifact_format="cruxible-provider-v8",
        identity=ArtifactIdentity(kind="Provider", name=f"{payload.provider_name}/{build_key}"),
        control_domain=payload.control_domain or payload.provider_name,
        signing_keys=(),
        source_digest=payload.source_sha256 or payload.source_digest,
        runtime_artifact=runtime_artifact,
        implementations=provider_expected_implementation_records(runtime_artifact),
        operations=pinned_ops,
        declares=document.declares,
    )


def build_cas_provider(
    payload: ProviderCodeAuthoringPayload,
    *,
    bodies: Any,
    tree: Mapping[str, bytes],
) -> NamedProviderBuild:
    """Statically build a ``cruxible-provider-v8`` artifact from a staged code payload."""

    if payload.artifact_kind == "cas_python":
        return build_cas_python_provider(payload, bodies=bodies, tree=tree)
    return build_cas_wheel_provider(payload, bodies=bodies)


# -- shared cruxible-provider-runtime execution for cas_python -------------------------------


def _preserve_venv_interpreter_path(raw: str | Path) -> Path:
    """Return an absolute interpreter path preserving any virtual-environment symlink leaf.

    Python discovers ``pyvenv.cfg`` and venv ``site-packages`` from ``argv[0]``
    before symlink resolution; resolving the leaf symlink discards the venv and
    drops back to the base interpreter.
    """

    lexical = Path(os.path.abspath(os.fspath(raw)))
    parent = lexical.parent.resolve(strict=False)
    return parent / lexical.name


def resolve_shared_cas_runtime_interpreter() -> tuple[Path, str]:
    """Return ``(interpreter_path, cruxible_provider_runtime_version)`` for shared CAS Python."""

    configured = os.environ.get(CAS_RUNTIME_PYTHON_ENV)
    if configured:
        candidate = _preserve_venv_interpreter_path(configured)
        if not candidate.is_file():
            raise ProviderLocalRuntimeRefused(
                "provider_runtime_not_in_materialization",
                f"{CAS_RUNTIME_PYTHON_ENV}={configured!r} is not a file",
            )
        probe = subprocess.run(
            [
                str(candidate),
                "-c",
                "import importlib.metadata, cruxible_provider_runtime.child; "
                "print(importlib.metadata.version('cruxible-provider-runtime'))",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if probe.returncode != 0 or not probe.stdout.strip():
            raise ProviderLocalRuntimeRefused(
                "provider_runtime_not_in_materialization",
                f"{CAS_RUNTIME_PYTHON_ENV}={configured!r} cannot import "
                "cruxible_provider_runtime.child",
            )
        return candidate, probe.stdout.strip()

    if importlib.util.find_spec("cruxible_provider_runtime.child") is None:
        raise ProviderLocalRuntimeRefused(
            "provider_runtime_not_in_materialization",
            "Daemon environment lacks cruxible-provider-runtime for shared CAS Python execution; "
            "install cruxible-provider-runtime in the daemon environment or set "
            f"{CAS_RUNTIME_PYTHON_ENV}.",
        )
    try:
        version = importlib.metadata.version("cruxible-provider-runtime")
    except importlib.metadata.PackageNotFoundError:
        version = "0.0.0"
    return _preserve_venv_interpreter_path(sys.executable), version


def _render_cas_step_operation_block(
    *,
    entry_symbol: str,
    op_symbol: str,
    function_name: str,
    operation_name: str,
    serves: tuple[str, ...],
    input_contract: str,
    output_contract: str,
    out_capture_field: str | None,
    record_sets: tuple[str, ...],
    capture_inputs: tuple[str, ...],
    step_capture_inputs: tuple[tuple[str, str | None], ...],
    optional_files: tuple[str, ...],
    observed_at_field: str | None,
    item_holds: bool,
    is_intermediate: bool,
    refusals: Mapping[str, str],
    description: str,
    file_input_schemas: Mapping[str, Any] | None = None,
) -> str:
    refusals_literal = repr(dict(refusals)) if refusals else "None"
    safe_op = re.sub(r"[^a-zA-Z0-9_]", "_", operation_name)
    op_cls_name = f"__CruxibleDeriveOpCls_{safe_op}__"
    schema_check_code = ""
    if file_input_schemas:
        schema_dict = dict(file_input_schemas)
        schema_check_code = (
            f"    for _f_name, _f_sch in {schema_dict!r}.items():\n"
            "        _f_val = _user_kwargs.get(_f_name)\n"
            "        if _f_val is None:\n"
            "            continue\n"
            "        _f_views = _f_val if isinstance(_f_val, (list, tuple)) else [_f_val]\n"
            "        for _f_view in _f_views:\n"
            "            if _f_view is None:\n"
            "                continue\n"
            "            _f_err = __cruxible_validate_file_view__(_f_view, _f_sch, _f_name)\n"
            "            if _f_err is not None:\n"
            f"                raise _cruxible_decline(\n"
            f"                    {FILE_INPUT_VALIDATION_REFUSAL_CODE!r},\n"
            "                    _f_err[:1024],\n"
            "                    repair=(\n"
            "                        'Fix the input file to match the declared '\n"
            "                        'Read.file(..., model=...) schema.'\n"
            "                    ),\n"
            "                )\n"
        )
    return (
        f"def {entry_symbol}(**kwargs):\n"
        f"    _fn = {function_name}\n"
        f"    _obs_field = {observed_at_field!r}\n"
        "    _user_kwargs = (\n"
        "        {_k: _v for _k, _v in kwargs.items() if _k != _obs_field}\n"
        "        if _obs_field is not None\n"
        "        else kwargs\n"
        "    )\n"
        "    _user_kwargs = dict(_user_kwargs)\n"
        f"    for _name in {optional_files!r}:\n"
        "        _files = _user_kwargs[_name]\n"
        "        if len(_files) > 1:\n"
        "            raise ValueError(f'optional file {_name!r} has multiple matches')\n"
        "        _user_kwargs[_name] = _files[0] if _files else None\n"
        f"{schema_check_code}"
        f"    for _sname, _unwrap_key in {step_capture_inputs!r}:\n"
        "        if _sname in _user_kwargs and _user_kwargs[_sname] is not None:\n"
        "            _sdoc = _user_kwargs[_sname].json()\n"
        "            if (\n"
        "                _unwrap_key is not None\n"
        "                and isinstance(_sdoc, _cruxible_Mapping)\n"
        "                and set(_sdoc.keys()) == {_unwrap_key}\n"
        "            ):\n"
        "                _user_kwargs[_sname] = _sdoc[_unwrap_key]\n"
        "            else:\n"
        "                _user_kwargs[_sname] = _sdoc\n"
        "    _sig = _cruxible_inspect.signature(_fn)\n"
        "    _has_var_kw = any(\n"
        "        _p.kind is _cruxible_inspect.Parameter.VAR_KEYWORD\n"
        "        for _p in _sig.parameters.values()\n"
        "    )\n"
        "    _call_args = (\n"
        "        _user_kwargs\n"
        "        if _has_var_kw\n"
        "        else {_k: _v for _k, _v in _user_kwargs.items() if _k in _sig.parameters}\n"
        "    )\n"
        "    _returned = _fn(**_call_args)\n"
        "    if isinstance(_returned, _cruxible_ProviderResult):\n"
        "        return _returned\n"
        f"    _out_field = {out_capture_field!r}\n"
        f"    _record_sets = {record_sets!r}\n"
        f"    _is_intermediate = {is_intermediate!r}\n"
        "    if (\n"
        "        _out_field is not None\n"
        "        and isinstance(_returned, _cruxible_Mapping)\n"
        "        and _out_field in _returned\n"
        "        and isinstance(_returned[_out_field], _cruxible_Mapping)\n"
        "        and 'body_base64' in _returned[_out_field]\n"
        "    ):\n"
        "        return dict(_returned)\n"
        "    if _out_field is None:\n"
        "        return _returned\n"
        "    if _is_intermediate:\n"
        "        _doc = {'value': _returned}\n"
        "        _extra = {}\n"
        "    else:\n"
        "        if isinstance(_returned, list) and len(_record_sets) == 1:\n"
        "            _doc = {_record_sets[0]: _returned}\n"
        "        elif isinstance(_returned, _cruxible_Mapping):\n"
        "            _doc = dict(_returned)\n"
        "        else:\n"
        "            raise TypeError(\n"
        "                f'pipeline reducer {_fn.__name__!r} must return a mapping '\n"
        "                f'(or list of rows for a single-target pipeline), not '\n"
        "                f'{type(_returned).__name__}'\n"
        "            )\n"
        f"        _extra = {{'holds': _doc.get('holds', [])}} if {item_holds!r} else {{}}\n"
        "    _sources = []\n"
        f"    for _cap_name in {capture_inputs!r}:\n"
        "        if _cap_name in kwargs:\n"
        "            _sources.extend(__cruxible_pipeline_collect_captures__(kwargs[_cap_name]))\n"
        "    if _sources:\n"
        "        _capture = _cruxible_derived_capture(_doc, derived_from=_sources)\n"
        "        return {**_extra, _out_field: _capture}\n"
        "    _obs_raw = kwargs.get(_obs_field) if _obs_field is not None else None\n"
        "    if not isinstance(_obs_raw, str) or not _obs_raw:\n"
        "        raise ValueError(\n"
        "            'state-only pipeline reducer requires a canonical observation timestamp'\n"
        "        )\n"
        "    _obs_dt = _cruxible_datetime.fromisoformat(_obs_raw.replace('Z', '+00:00'))\n"
        "    if _obs_dt.tzinfo is None or _obs_dt.utcoffset() is None:\n"
        "        raise ValueError(\n"
        "            'state-only pipeline observation timestamp must be timezone-aware'\n"
        "        )\n"
        "    _obs_dt = _obs_dt.astimezone(_cruxible_timezone.utc)\n"
        "    _capture = _cruxible_derived_capture(_doc, observed_at=_obs_dt)\n"
        "    return {**_extra, _out_field: _capture}\n\n"
        f"class {op_cls_name}(_cruxible_DeriveOperation):\n"
        "    def __call__(self, context):\n"
        "        _payload = dict(context.input)\n"
        f"        _obs_field = {observed_at_field!r}\n"
        "        if _obs_field is not None and not _payload.get(_obs_field):\n"
        "            _coords = getattr(context, 'coordinates', None)\n"
        "            _eval_time = (\n"
        "                _coords.get('evaluation_time')\n"
        "                if isinstance(_coords, _cruxible_Mapping)\n"
        "                else None\n"
        "            )\n"
        "            if isinstance(_eval_time, str) and _eval_time:\n"
        "                _payload[_obs_field] = _eval_time\n"
        "        return self.run(_payload)\n\n"
        f"{op_symbol} = {op_cls_name}(\n"
        f"    {entry_symbol},\n"
        f"    name={operation_name!r},\n"
        f"    serves={serves!r},\n"
        f"    input_contract={input_contract!r},\n"
        f"    output_contract={output_contract!r},\n"
        f"    description={(description.strip() or function_name)!r},\n"
        f"    refusals={refusals_literal},\n"
        f"    capture_inputs={capture_inputs!r},\n"
        ")\n"
    )


def render_cas_python_shim(
    authored_source: bytes,
    *,
    binding: PipelineCasBindingMeta,
) -> bytes:
    """Append the deterministic ``__CruxiblePipelineDeriveOperation__`` wrapper(s)."""

    base_bytes = authored_source if authored_source.endswith(b"\n") else authored_source + b"\n"
    has_file_schemas = bool(binding.file_input_schemas) or any(
        bool(step_b.file_input_schemas) for step_b in binding.step_bindings
    )
    decline_import = "    decline as _cruxible_decline,\n" if has_file_schemas else ""
    validator_block = f"{FILE_MODEL_VALIDATOR_RUNTIME_SOURCE}\n" if has_file_schemas else ""
    header = (
        "\n\n# --- cruxible cas-python pipeline binding (generated) ---\n"
        "import inspect as _cruxible_inspect\n"
        "from collections.abc import Mapping as _cruxible_Mapping\n"
        "from datetime import datetime as _cruxible_datetime, timezone as _cruxible_timezone\n"
        "from cruxible_provider_runtime import (\n"
        "    CaptureView as _cruxible_CaptureView,\n"
        "    DeriveOperation as _cruxible_DeriveOperation,\n"
        "    ProviderResult as _cruxible_ProviderResult,\n"
        f"{decline_import}"
        "    derived_capture as _cruxible_derived_capture,\n"
        ")\n\n"
        f"{validator_block}"
        "def __cruxible_pipeline_collect_captures__(_value):\n"
        "    if isinstance(_value, _cruxible_CaptureView):\n"
        "        return [_value]\n"
        "    if isinstance(_value, (list, tuple)):\n"
        "        _out = []\n"
        "        for _item in _value:\n"
        "            _out.extend(__cruxible_pipeline_collect_captures__(_item))\n"
        "        return _out\n"
        "    return []\n\n"
    )
    if binding.step_bindings:
        blocks = [
            _render_cas_step_operation_block(
                entry_symbol=f"__cruxible_step_entry_{step_b.operation_name}__",
                op_symbol=f"__cruxible_step_op_{step_b.operation_name}__",
                function_name=step_b.function_name,
                operation_name=step_b.operation_name,
                serves=step_b.serves,
                input_contract=step_b.input_contract,
                output_contract=step_b.output_contract,
                out_capture_field=step_b.out_capture_field,
                record_sets=step_b.record_sets,
                capture_inputs=step_b.capture_inputs,
                step_capture_inputs=step_b.step_capture_inputs,
                optional_files=step_b.optional_files,
                observed_at_field=step_b.observed_at_field,
                item_holds=step_b.item_holds,
                is_intermediate=step_b.is_intermediate,
                refusals=step_b.refusals,
                description=step_b.description,
                file_input_schemas=step_b.file_input_schemas,
            )
            for step_b in binding.step_bindings
        ]
        return base_bytes + (header + "\n".join(blocks)).encode("utf-8")

    body = _render_cas_step_operation_block(
        entry_symbol="__cruxible_pipeline_entry__",
        op_symbol="__cruxible_pipeline_op__",
        function_name=binding.function_name,
        operation_name=binding.operation_name,
        serves=binding.serves,
        input_contract=binding.input_contract,
        output_contract=binding.output_contract,
        out_capture_field=binding.out_capture_field,
        record_sets=binding.record_sets,
        capture_inputs=binding.capture_inputs,
        step_capture_inputs=(),
        optional_files=binding.optional_files,
        observed_at_field=binding.observed_at_field,
        item_holds=binding.item_holds,
        is_intermediate=False,
        refusals=binding.refusals,
        description=binding.description,
        file_input_schemas=binding.file_input_schemas,
    )
    return base_bytes + (header + body).encode("utf-8")


def _cas_python_digests(
    dist: ProviderCasSourcePin,
    *,
    runtime_version: str,
) -> tuple[str, str]:
    """Deterministic ``(deployment_digest, environment_manifest_digest)`` for CAS Python."""

    deployment_digest = "sha256:" + canonical_digest(
        "cruxible-cas-python-deployment-v1",
        {
            "source_sha256": dist.sha256,
            "binding": dist.binding.model_dump(mode="json"),
            "runtime_version": runtime_version,
        },
    )
    env_manifest_digest = "sha256:" + canonical_digest(
        "cruxible-cas-python-env-v1",
        {
            "source_sha256": dist.sha256,
            "runtime_version": runtime_version,
        },
    )
    return deployment_digest, env_manifest_digest


def cas_python_provider_binding(
    accepted_provider: AcceptedProvider,
    operation: DeclaredOperation,
    implementation_digest: str,
    *,
    allowed_provider_builds: frozenset[AllowedProviderBuildKey] | None = None,
) -> VerifiedProviderBinding | None:
    """Return the verified binding for a ``cas_python`` Provider, or None for others."""

    provider = accepted_provider.provider
    if not isinstance(provider, NamedProviderBuild):
        return None
    dist = provider.runtime_artifact.distribution
    if not isinstance(dist, ProviderCasSourcePin):
        return None
    refuse_hosted_local_code()
    require_provider_build_allowed_for_runtime(provider, allowed_provider_builds)
    if provider.runtime_artifact.status != "accepted":
        raise ProviderLocalRuntimeRefused(
            "acceptance_divergence", "Provider runtime artifact is not accepted"
        )
    if operation not in provider.operations:
        raise ProviderLocalRuntimeRefused(
            "undeclared_operation", "the bound operation is not declared by this build"
        )
    record = next(
        (
            item
            for item in provider.implementations
            if item.implementation_digest == implementation_digest
        ),
        None,
    )
    if record is None or record.entrypoint != operation.entrypoint:
        raise ProviderLocalRuntimeRefused(
            "acceptance_divergence", "CAS Python implementation record does not match operation"
        )
    local_ref = next(
        (
            item
            for item in record.materialization_references
            if item.kind == "local_env"
            and item.environment_pin_key == CAS_PYTHON_ENVIRONMENT_PIN_KEY
            and item.materialization_digest == dist.sha256
        ),
        None,
    )
    if local_ref is None:
        raise ProviderLocalRuntimeRefused(
            "no_compatible_artifact", "CAS Python Provider has no matching cas-python-v1 pin"
        )
    _interp, runtime_version = resolve_shared_cas_runtime_interpreter()
    deployment_digest, env_manifest_digest = _cas_python_digests(
        dist, runtime_version=runtime_version
    )
    return VerifiedProviderBinding(
        provider_artifact_digest=accepted_provider.artifact_digest,
        operation=operation.name,
        operation_signature_digest=operation_signature_digest(operation.signature()),
        implementation_digest=implementation_digest,
        deployment_digest=deployment_digest,
        materialization_digest=dist.sha256,
        environment_manifest_digest=env_manifest_digest,
        entrypoint=operation.entrypoint,
        declared_endpoints=(),
        fence_scope="process_group+descendant_sweep",
    )


_PREVIEW_CAS_SHIM_DIRS: ContextVar[list[Path] | None] = ContextVar(
    "cruxible_preview_cas_shim_dirs", default=None
)


def cleanup_preview_cas_shim_dir(extra_pythonpath: Path | None) -> None:
    """Best-effort cleanup of one ephemeral preview CAS shim directory under tempdir."""
    if extra_pythonpath is None:
        return
    if not extra_pythonpath.name.startswith("cruxible-preview-cas-"):
        return
    try:
        extra_pythonpath.resolve().relative_to(Path(tempfile.gettempdir()).resolve())
    except ValueError:
        return
    try:
        os.chmod(extra_pythonpath, 0o700)
        shutil.rmtree(extra_pythonpath, ignore_errors=True)
    except OSError:
        pass


@contextmanager
def preview_cas_shim_scope() -> Iterator[None]:
    """Track every preview CAS shim dir materialized in scope and remove all on exit."""
    tracked: list[Path] = []
    token = _PREVIEW_CAS_SHIM_DIRS.set(tracked)
    try:
        yield
    finally:
        _PREVIEW_CAS_SHIM_DIRS.reset(token)
        for path in tracked:
            cleanup_preview_cas_shim_dir(path)


def bind_cas_python_provider(
    accepted_provider: AcceptedProvider,
    operation: DeclaredOperation,
    implementation_digest: str,
    *,
    bodies: Any,
    state_root: Path,
    allowed_provider_builds: frozenset[AllowedProviderBuildKey] | None = None,
) -> BoundLocalProviderV1:
    """Verify CAS source bytes, materialize read-only shim dir, and return bound runner."""

    binding = cas_python_provider_binding(
        accepted_provider,
        operation,
        implementation_digest,
        allowed_provider_builds=allowed_provider_builds,
    )
    if binding is None:
        raise ProviderLocalRuntimeRefused(
            "no_compatible_artifact", "Provider is not a CAS Python build"
        )
    provider = accepted_provider.provider
    assert isinstance(provider, NamedProviderBuild)
    dist = provider.runtime_artifact.distribution
    assert isinstance(dist, ProviderCasSourcePin)

    from cruxible_core.storage.preview_fence import is_previewing

    if bodies is None:
        raise ProviderLocalRuntimeRefused(
            "environment_divergence", "CAS body store is unavailable for CAS Python execution"
        )
    try:
        if is_previewing() and hasattr(bodies, "read_readonly"):
            raw = bytes(bodies.read_readonly(dist.sha256, access=_CAS_CODE_ACCESS))
        else:
            raw = bytes(bodies.read(dist.sha256, access=_CAS_CODE_ACCESS))
    except Exception as exc:
        raise ProviderLocalRuntimeRefused(
            "artifact_hash_mismatch",
            f"CAS Python source {dist.sha256} is missing or corrupt in CAS",
        ) from exc
    try:
        validate_cas_python_source(
            raw,
            expected_digest=dist.sha256,
            filename=dist.filename,
            function_name=dist.binding.function_name,
            step_functions=tuple(
                dict.fromkeys(
                    (
                        *(fn for _step_id, fn in dist.binding.steps),
                        *(step.function_name for step in dist.binding.step_bindings),
                    )
                )
            ),
        )
    except RequestRefusedError as exc:
        raise ProviderLocalRuntimeRefused(
            "artifact_hash_mismatch", f"CAS Python source failed verification: {exc}"
        ) from exc

    interpreter, _runtime_version = resolve_shared_cas_runtime_interpreter()
    staged_bytes = render_cas_python_shim(raw, binding=dist.binding)
    staged_digest = _sha256_bytes(staged_bytes)
    staged_hex = staged_digest.removeprefix("sha256:")
    module_name = cas_python_module_name(dist.sha256)
    cache_root = state_root / "daemon" / "cas-python-cache"
    target_dir = cache_root / staged_hex
    module_path = target_dir / f"{module_name}.py"

    if module_path.is_file():
        if _sha256_bytes(module_path.read_bytes()) != staged_digest:
            raise ProviderLocalRuntimeRefused(
                "cache_integrity", "cached CAS Python shim digest does not reproduce"
            )
    elif is_previewing():
        preview_dir = (
            Path(tempfile.gettempdir()) / f"cruxible-preview-cas-{os.getpid()}-{staged_hex}"
        )
        preview_module = preview_dir / f"{module_name}.py"
        if preview_module.is_file():
            if _sha256_bytes(preview_module.read_bytes()) != staged_digest:
                raise ProviderLocalRuntimeRefused(
                    "cache_integrity", "preview CAS Python shim digest does not reproduce"
                )
            target_dir = preview_dir
        else:
            tmp_dir = Path(tempfile.mkdtemp(prefix=f"cruxible-preview-cas-{staged_hex[:12]}-"))
            try:
                tmp_file = tmp_dir / f"{module_name}.py"
                tmp_file.write_bytes(staged_bytes)
                os.chmod(tmp_file, 0o400)
                os.chmod(tmp_dir, 0o500)
                try:
                    os.replace(tmp_dir, preview_dir)
                except OSError:
                    os.chmod(tmp_dir, 0o700)
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                    if (
                        not preview_module.is_file()
                        or _sha256_bytes(preview_module.read_bytes()) != staged_digest
                    ):
                        raise ProviderLocalRuntimeRefused(
                            "cache_integrity", "failed to materialize preview CAS Python shim"
                        ) from None
                target_dir = preview_dir
            except Exception:
                if tmp_dir.exists():
                    os.chmod(tmp_dir, 0o700)
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                raise
        tracked_preview = _PREVIEW_CAS_SHIM_DIRS.get()
        if tracked_preview is not None and target_dir not in tracked_preview:
            tracked_preview.append(target_dir)
    else:
        cache_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp_dir = Path(tempfile.mkdtemp(prefix=f".cas-{staged_hex[:12]}-", dir=cache_root))
        try:
            tmp_file = tmp_dir / f"{module_name}.py"
            tmp_file.write_bytes(staged_bytes)
            os.chmod(tmp_file, 0o400)
            os.chmod(tmp_dir, 0o500)
            try:
                os.replace(tmp_dir, target_dir)
            except OSError:
                # Another worker populated target_dir concurrently.
                os.chmod(tmp_dir, 0o700)
                shutil.rmtree(tmp_dir, ignore_errors=True)
                if not module_path.is_file() or _sha256_bytes(module_path.read_bytes()) != (
                    staged_digest
                ):
                    raise ProviderLocalRuntimeRefused(
                        "cache_integrity", "failed to materialize CAS Python shim"
                    ) from None
        except Exception:
            if tmp_dir.exists():
                os.chmod(tmp_dir, 0o700)
                shutil.rmtree(tmp_dir, ignore_errors=True)
            raise

    return BoundLocalProviderV1(
        binding=binding,
        interpreter_path=interpreter,
        extra_pythonpath=target_dir,
    )


# -- atomic ADMIN activation preparation (cas_wheel materialization + cas_python verify) -----


def _generate_cas_wheel_lock(
    *,
    staging_dir: Path,
    wheel_path: Path,
    dist: ProviderCasWheelPin,
    dep_wheel_paths: Sequence[Path],
    index_urls: tuple[str, ...],
    effective_extras: tuple[str, ...] | None = None,
) -> Path:
    """Generate a deterministic ``uv.lock`` for a wheel staged without an explicit lockfile."""

    refuse_hosted_local_code()
    wheels_dir = staging_dir / "wheels"
    wheels_dir.mkdir(parents=True, exist_ok=True)
    local_wheel = wheels_dir / wheel_path.name
    if not local_wheel.exists():
        shutil.copy2(wheel_path, local_wheel)
    for dep in dep_wheel_paths:
        target = wheels_dir / dep.name
        if not target.exists():
            shutil.copy2(dep, target)

    # Build a minimal wrapper project depending on the staged wheel so uv lock resolves it
    # cleanly (using local find-links when offline or dependency wheels are provided).
    project_dir = staging_dir / "lock-project"
    project_dir.mkdir(parents=True, exist_ok=True)
    eff_extras = dist.extras if effective_extras is None else effective_extras
    dep_spec = f"{dist.name}=={dist.version}"
    if eff_extras:
        dep_spec = f"{dist.name}[{','.join(eff_extras)}]=={dist.version}"
    pyproject = (
        "[project]\n"
        'name = "cruxible-cas-wheel-lock"\n'
        'version = "0.0.0"\n'
        f'requires-python = ">={sys.version_info.major}.{sys.version_info.minor}"\n'
        f"dependencies = [{dep_spec!r}]\n\n"
        "[tool.uv.sources]\n"
        f"{dist.name} = {{ path = {str(local_wheel)!r} }}\n"
    )
    (project_dir / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    cmd = [
        uv_executable(),
        "lock",
        "--project",
        str(project_dir),
        "--python",
        sys.executable,
        "--find-links",
        str(wheels_dir),
    ]
    if dist.offline:
        cmd.extend(["--offline", "--no-index"])
    else:
        for url in index_urls:
            cmd.extend(["--extra-index-url", url])
    proc = subprocess.run(
        cmd,
        cwd=project_dir,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    lock_file = project_dir / "uv.lock"
    if proc.returncode != 0 or not lock_file.is_file():
        stderr = (proc.stderr or proc.stdout or "").strip()[:1024]
        raise _refuse(
            "cruxible.provider.wheel_lock_failed",
            f"Failed to lock CAS wheel {dist.filename!r} during activation: {stderr}",
            target=dist.filename,
            repair=(
                "Supply a pinned lockfile (lock=Path('uv.lock')) and/or dependency wheels "
                "(wheelhouse=...) when staging the wheel."
            ),
        )
    out_lock = staging_dir / "uv.lock"
    shutil.copy2(lock_file, out_lock)
    return out_lock


def _cas_wheel_extra_sets(provider: NamedProviderBuild) -> tuple[tuple[str, ...], ...]:
    dist = provider.runtime_artifact.distribution
    assert isinstance(dist, ProviderCasWheelPin)
    seen: dict[tuple[str, ...], None] = {}
    for impl in provider.runtime_artifact.manifest.implementations:
        if "local_env" not in impl.backends:
            continue
        seen[cas_wheel_effective_extras(dist, required_extras=impl.requires_extras)] = None
    if not seen:
        seen[cas_wheel_effective_extras(dist)] = None
    return tuple(seen)


def prepare_cas_wheel_deployment(
    instance: PlaybillInstance,
    *,
    operator: ProviderRuntimeOperator,
    provider: NamedProviderBuild,
    env_pins: ExitStack,
    effective_extras: tuple[str, ...] | None = None,
) -> tuple[Any, LocalProviderDeploymentV1]:
    """Prepare and verify a ``cas_wheel`` deployment without registering it yet.

    Holds any materialization environment pins inside ``env_pins`` so the caller
    retains them across multi-provider batch preparation and ledger settlement.
    """

    from cruxible_core.runtime.provider_runtime import ProviderDeploymentConfigV1

    refuse_hosted_local_code()
    dist = provider.runtime_artifact.distribution
    assert isinstance(dist, ProviderCasWheelPin)
    eff_extras = (
        _cas_wheel_extra_sets(provider)[0] if effective_extras is None else effective_extras
    )
    bodies = instance.body_store()
    wheel_bytes = _read_cas_bytes(bodies, dist.sha256, label=dist.filename)
    lock_bytes = (
        None
        if dist.lock_sha256 is None
        else _read_cas_bytes(bodies, dist.lock_sha256, label="provider lockfile")
    )
    dep_pairs = tuple(
        (dep, _read_cas_bytes(bodies, dep.sha256, label=dep.filename))
        for dep in dist.dependency_wheels
    )
    # Re-validate metadata & SHA-256 defensively in memory before materializing.
    validate_cas_wheel_bytes(
        wheel_bytes,
        expected_digest=dist.sha256,
        filename=dist.filename,
        provider_name=provider.provider_name,
        lock_bytes=lock_bytes,
        expected_lock_digest=dist.lock_sha256,
        dependency_wheels=dep_pairs,
    )

    cfg = operator.require_operational_config()
    build_key = provider.build_key or dist.sha256.removeprefix("sha256:")
    custody_dir = (
        operator.state_root / "daemon" / "cas-wheel-custody" / provider.provider_name / build_key
    )
    wheels_dir = custody_dir / "wheels"
    wheels_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    wheel_path = wheels_dir / dist.filename
    if not wheel_path.exists() or _sha256_bytes(wheel_path.read_bytes()) != dist.sha256:
        wheel_path.write_bytes(wheel_bytes)
    dep_paths: list[Path] = []
    for dep_pin, dep_bytes in dep_pairs:
        dep_path = wheels_dir / dep_pin.filename
        if not dep_path.exists() or _sha256_bytes(dep_path.read_bytes()) != dep_pin.sha256:
            dep_path.write_bytes(dep_bytes)
        dep_paths.append(dep_path)

    lock_path = custody_dir / "uv.lock"
    if lock_bytes is not None:
        if not lock_path.exists() or _sha256_bytes(lock_path.read_bytes()) != dist.lock_sha256:
            lock_path.write_bytes(lock_bytes)
    else:
        with tempfile.TemporaryDirectory(prefix="cruxible-cas-lock-", dir=custody_dir) as tmp:
            generated = _generate_cas_wheel_lock(
                staging_dir=Path(tmp),
                wheel_path=wheel_path,
                dist=dist,
                dep_wheel_paths=dep_paths,
                index_urls=cfg.provider_index_urls,
                effective_extras=eff_extras,
            )
            shutil.copy2(generated, lock_path)

    cache_root = operator.state_root / "provider-environments"
    cache_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    shared_runtime_dir = cache_root / "runtimes" if sys.platform == "darwin" else None
    pin_key = cas_wheel_environment_pin_key(eff_extras, dist=dist)

    with package_preparation_errors():
        prepared = prepare_provider_package(
            wheel=wheel_path,
            lock_path=lock_path,
            dependency_wheels=tuple(dep_paths),
            cache_root=cache_root,
            extras=eff_extras,
            control_domain=provider.control_domain,
            index_urls=cfg.provider_index_urls,
            offline=dist.offline,
            env_pins=env_pins,
        )
    dep_closure = sorted(
        (item.model_dump(mode="json") for item in dist.dependency_wheels),
        key=lambda item: (
            str(item["name"]),
            str(item["version"]),
            str(item["filename"]),
            str(item["sha256"]),
        ),
    )
    deployment_digest = "sha256:" + canonical_digest(
        "cruxible-cas-wheel-deployment-v1",
        {
            "provider_name": provider.identity.name,
            "build_key": build_key,
            "wheel_sha256": dist.sha256,
            "lock_sha256": _sha256_bytes(lock_path.read_bytes()),
            "dependency_wheels": dep_closure,
            "extras": list(eff_extras),
            "offline": dist.offline,
            "environment_pin_key": pin_key,
            "base_deployment_digest": prepared.deployment.deployment_digest,
        },
    )
    cas_deployment = LocalProviderDeploymentV1(
        deployment_digest=deployment_digest,
        distribution_path=prepared.deployment.distribution_path,
        lock_path=prepared.deployment.lock_path,
        environment_path=prepared.deployment.environment_path,
        environment_manifest_path=prepared.deployment.environment_manifest_path,
        environment_pin_key=pin_key,
        interpreter_path=prepared.deployment.interpreter_path,
        provider_runtime_version=prepared.deployment.provider_runtime_version,
        installation_verification=None,
    )
    verification = verify_provider_installation(
        provider,
        cas_deployment,
        shared_runtime_dir=shared_runtime_dir,
    )
    verified_deployment = LocalProviderDeploymentV1(
        deployment_digest=deployment_digest,
        distribution_path=cas_deployment.distribution_path,
        lock_path=cas_deployment.lock_path,
        environment_path=cas_deployment.environment_path,
        environment_manifest_path=cas_deployment.environment_manifest_path,
        environment_pin_key=pin_key,
        interpreter_path=cas_deployment.interpreter_path,
        provider_runtime_version=cas_deployment.provider_runtime_version,
        installation_verification=verification,
    )

    def _rel(path: Path, *, preserve_leaf: bool = False) -> str:
        resolved_root = operator.state_root.resolve()
        lexical = Path(os.path.normpath(os.path.abspath(os.fspath(path))))
        if preserve_leaf:
            preserved = lexical.parent.resolve(strict=False) / lexical.name
            try:
                return preserved.relative_to(resolved_root).as_posix()
            except ValueError:
                pass
        try:
            return lexical.relative_to(resolved_root).as_posix()
        except ValueError:
            return path.resolve().relative_to(resolved_root).as_posix()

    config_entry = ProviderDeploymentConfigV1(
        deployment_digest=deployment_digest,
        distribution_path=_rel(verified_deployment.distribution_path),
        lock_path=_rel(verified_deployment.lock_path),
        environment_path=_rel(verified_deployment.environment_path),
        environment_manifest_path=_rel(verified_deployment.environment_manifest_path),
        environment_pin_key=pin_key,
        interpreter_path=_rel(verified_deployment.interpreter_path, preserve_leaf=True),
        provider_runtime_version=verified_deployment.provider_runtime_version,
        installation_verification=verification,
    )
    return config_entry, verified_deployment


def materialize_cas_wheel_provider(
    instance: PlaybillInstance,
    *,
    operator: ProviderRuntimeOperator,
    provider: NamedProviderBuild,
) -> LocalProviderDeploymentV1:
    """Materialize, verify, and register one ``cas_wheel`` Provider deployment."""

    with ExitStack() as env_pins:
        config_entry, verified_deployment = prepare_cas_wheel_deployment(
            instance,
            operator=operator,
            provider=provider,
            env_pins=env_pins,
        )
        operator.register_deployment(config_entry, provider=provider)
        return verified_deployment


def candidate_executable_provider_changes(
    candidate_tree: Mapping[str, bytes],
    parent_tree: Mapping[str, bytes] | None,
    *,
    member_paths: Sequence[str],
) -> tuple[tuple[str, NamedProviderBuild], ...]:
    """Return ``(path, provider)`` for every non-retired runtime Provider added/changed."""

    found: list[tuple[str, NamedProviderBuild]] = []
    for path in member_paths:
        if not path.startswith("providers/") or not path.endswith(".json"):
            continue
        raw = candidate_tree.get(path)
        if raw is None:
            continue
        if hosted_server_profile() and len(raw) > CAS_LOCK_MAX_BYTES:
            raise ProviderLocalRuntimeRefused(
                "unsupported_backend", "Hosted Provider metadata exceeds the size limit"
            )
        provider = parse_provider(raw, path=path)
        if not isinstance(provider, NamedProviderBuild):
            continue
        if provider.lifecycle.state == "retired":
            continue
        if parent_tree is not None and parent_tree.get(path) == raw:
            continue
        found.append((path, provider))
    return tuple(found)


@dataclass
class StagedProviderActivation:
    """Handle for atomically staged Provider activation with rollback on settlement failure."""

    registered_digests: tuple[str, ...] = ()
    accepted: bool = False

    def mark_accepted(self) -> None:
        self.accepted = True


@contextmanager
def staged_provider_activation(
    instance: PlaybillInstance,
    *,
    operator: ProviderRuntimeOperator | Callable[[], ProviderRuntimeOperator] | None,
    candidate_tree: Mapping[str, bytes],
    parent_tree: Mapping[str, bytes] | None,
    member_paths: Sequence[str],
) -> Iterator[StagedProviderActivation]:
    """Prepare all CAS Providers atomically, retain pins through settlement, and roll back on fail.

    Phase 1 validates every ``cas_python`` member and prepares+verifies every ``cas_wheel``
    member BEFORE registering any deployment. Phase 2 registers the prepared deployments and
    tracks only newly inserted digests. Phase 3 yields control to proposal settlement while
    keeping environment pins held; if settlement returns ``lost_cas`` or raises before
    :meth:`StagedProviderActivation.mark_accepted`, every newly inserted registration is
    rolled back atomically before environment pins are released.
    """

    changed = candidate_executable_provider_changes(
        candidate_tree, parent_tree, member_paths=member_paths
    )
    if not changed:
        handle = StagedProviderActivation()
        yield handle
        return
    if hosted_server_profile():
        # CAS acceptance is inert. Local builds require operator review even
        # when an isolated executor is available.
        allowed_builds: frozenset[AllowedProviderBuildKey] | None = None
        for _, provider in changed:
            dist = provider.runtime_artifact.distribution
            if not isinstance(dist, (ProviderCasSourcePin, ProviderCasWheelPin)):
                if allowed_builds is None:
                    enforce_customer_code_execution_supported()
                    runtime = operator() if callable(operator) else operator
                    config = None if runtime is None else runtime.require_operational_config()
                    allowed_builds = effective_allowed_provider_builds(config)
                if hosted_build_class(provider, allowed_builds) != "first_party_local":
                    raise ProviderLocalRuntimeRefused(
                        "provider_build_not_allowed",
                        "Hosted activation requires a reviewed local Provider build",
                    )
                continue
            if hosted_build_class(provider, None) != "customer_cas_isolated":
                raise ProviderLocalRuntimeRefused(
                    "unsupported_backend", "Invalid hosted CAS artifact"
                )
            hosted_cas_inputs(provider, instance.body_store())
        yield StagedProviderActivation()
        return
    resolved_operator: ProviderRuntimeOperator | None = None
    prepared_wheels: list[tuple[ProviderRuntimeOperator, Any, NamedProviderBuild, str, bytes]] = []

    with ExitStack() as env_pins:
        # Phase 1: validate and prepare EVERY executable provider member first.
        for path, provider in changed:
            dist = provider.runtime_artifact.distribution
            if isinstance(dist, ProviderCasSourcePin):
                raw = _read_cas_bytes(instance.body_store(), dist.sha256, label=dist.filename)
                validate_cas_python_source(
                    raw,
                    expected_digest=dist.sha256,
                    filename=dist.filename,
                    function_name=dist.binding.function_name,
                    step_functions=tuple(
                        dict.fromkeys(
                            (
                                *(fn for _step_id, fn in dist.binding.steps),
                                *(step.function_name for step in dist.binding.step_bindings),
                            )
                        )
                    ),
                )
                resolve_shared_cas_runtime_interpreter()
            elif isinstance(dist, ProviderCasWheelPin):
                if resolved_operator is None and operator is not None:
                    resolved_operator = operator() if callable(operator) else operator
                if resolved_operator is None:
                    raise ProviderLocalRuntimeRefused(
                        "provider_unavailable",
                        "Activating a CAS wheel Provider requires the daemon Provider runtime "
                        "operator.",
                    )
                prov_raw = candidate_tree[path]
                for eff_extras in _cas_wheel_extra_sets(provider):
                    config_entry, _verified = prepare_cas_wheel_deployment(
                        instance,
                        operator=resolved_operator,
                        provider=provider,
                        env_pins=env_pins,
                        effective_extras=eff_extras,
                    )
                    prepared_wheels.append(
                        (resolved_operator, config_entry, provider, path, prov_raw)
                    )

        # Phase 2: stage/claim prepared wheel deployments with operator refcounting so
        # rollback cannot remove a deployment concurrently claimed/committed by another
        # activation OR already durably accepted on main before a post-CAS exception.
        staged_entries: list[tuple[ProviderRuntimeOperator, str, str, bytes]] = []
        newly_registered: list[str] = []

        def _group_by_operator(
            entries: Sequence[tuple[ProviderRuntimeOperator, str, str, bytes]],
        ) -> list[tuple[ProviderRuntimeOperator, list[str]]]:
            by_op: dict[int, tuple[ProviderRuntimeOperator, list[str]]] = {}
            for op, digest, _path, _raw in entries:
                bucket = by_op.get(id(op))
                if bucket is None:
                    by_op[id(op)] = (op, [digest])
                else:
                    bucket[1].append(digest)
            return list(by_op.values())

        def _rollback(*, check_main: bool) -> None:
            keep_digests: set[str] = set()
            if check_main and staged_entries:
                try:
                    head_oid = instance.accepted_coordinate().git_oid
                    for _op, digest, prov_path, prov_raw in staged_entries:
                        if instance.blob_at(head_oid, prov_path) == prov_raw:
                            keep_digests.add(digest)
                except Exception:
                    # Fail safe when authority cannot be read after a post-CAS error:
                    # keep deployments so an already-accepted generation stays runnable.
                    keep_digests.update(digest for _op, digest, _pp, _pr in staged_entries)
            for op, digests in _group_by_operator(staged_entries):
                op.release_staged_deployments(digests, keep_digests=keep_digests)

        try:
            for op, config_entry, provider, path, prov_raw in prepared_wheels:
                was_new = op.stage_deployment(config_entry, provider=provider)
                staged_entries.append((op, config_entry.deployment_digest, path, prov_raw))
                if was_new:
                    newly_registered.append(config_entry.deployment_digest)
        except Exception:
            _rollback(check_main=False)
            raise

        handle = StagedProviderActivation(registered_digests=tuple(newly_registered))
        try:
            yield handle
        finally:
            if staged_entries:
                if handle.accepted:
                    for op, digests in _group_by_operator(staged_entries):
                        op.commit_staged_deployments(digests)
                else:
                    _rollback(check_main=True)


def prepare_candidate_providers_for_activation(
    instance: PlaybillInstance,
    *,
    operator: ProviderRuntimeOperator | Callable[[], ProviderRuntimeOperator] | None,
    candidate_tree: Mapping[str, bytes],
    parent_tree: Mapping[str, bytes] | None,
    member_paths: Sequence[str],
) -> None:
    """Validate and materialize candidate CAS Providers (convenience wrapper)."""

    with staged_provider_activation(
        instance,
        operator=operator,
        candidate_tree=candidate_tree,
        parent_tree=parent_tree,
        member_paths=member_paths,
    ) as staged:
        staged.mark_accepted()


# -- proposal review source & unified diff builder -------------------------------------------

REVIEW_CODE_DIFF_MAX_CHARS = 64 * 1024


def _predecessor_provider_build(
    instance: PlaybillInstance,
    *,
    base: Any,
    provider_name: str,
    exclude_path: str,
) -> NamedProviderBuild | None:
    """Find the most recent accepted live build of ``provider_name`` via O(1) index lookup."""

    try:
        with instance.bind_accepted_projection(base) as projection:
            conn = projection.typed.connection
            head = conn.execute(
                "SELECT identity,ambiguous FROM main.provider_heads WHERE provider_name=?",
                (provider_name,),
            ).fetchone()
            row_path: str | None = None
            if head is not None and head[0] is not None and not head[1]:
                row = conn.execute(
                    "SELECT path FROM main.providers WHERE identity=? AND lifecycle='live'",
                    (str(head[0]),),
                ).fetchone()
                if row is not None and str(row[0]) != exclude_path:
                    row_path = str(row[0])
            if row_path is None:
                row = conn.execute(
                    "SELECT path FROM main.providers "
                    "WHERE identity LIKE ? AND lifecycle='live' AND path != ? "
                    "ORDER BY registration_sequence DESC, path DESC LIMIT 1",
                    (f"Provider:{provider_name}/%", exclude_path),
                ).fetchone()
                if row is not None:
                    row_path = str(row[0])
    except Exception:
        return None
    if row_path is None:
        return None
    raw = instance.blob_at(base.git_oid, row_path)
    if raw is None:
        return None
    parsed = parse_provider(raw, path=row_path)
    return parsed if isinstance(parsed, NamedProviderBuild) else None


def _provider_source_text(
    instance: PlaybillInstance,
    provider: NamedProviderBuild,
) -> tuple[str | None, str | None, str | None, str | None]:
    """Return ``(filename, source_digest, wheel_digest, source_text)`` for a CAS-backed build.

    For ``ProviderCasWheelPin`` builds, ``wheel_digest`` is always the wheel archive SHA-256
    and ``source_digest`` is ONLY the optional supplied ``source_sha256`` (never conflated
    with the wheel digest).
    """

    dist = provider.runtime_artifact.distribution
    if isinstance(dist, ProviderCasSourcePin):
        try:
            raw = instance.body_store().read(dist.sha256, access=_CAS_CODE_ACCESS)
            text = raw.decode("utf-8", errors="replace")
        except Exception:
            text = None
        return dist.filename, dist.sha256, None, text
    if isinstance(dist, ProviderCasWheelPin):
        if dist.source_sha256 is not None:
            try:
                raw = instance.body_store().read(dist.source_sha256, access=_CAS_CODE_ACCESS)
                text = raw.decode("utf-8", errors="replace")
            except Exception:
                text = None
            return dist.filename, dist.source_sha256, dist.sha256, text
        summary_lines = [
            f"wheel: {dist.filename} ({dist.name}=={dist.version})",
            f"sha256: {dist.sha256}",
        ]
        if dist.lock_sha256 is not None:
            summary_lines.append(f"lock_sha256: {dist.lock_sha256}")
        if dist.extras:
            summary_lines.append(f"extras: {', '.join(dist.extras)}")
        if dist.dependency_wheels:
            deps = ", ".join(f"{d.filename} ({d.sha256[:19]}...)" for d in dist.dependency_wheels)
            summary_lines.append(f"dependency_wheels: {deps}")
        return dist.filename, None, dist.sha256, "\n".join(summary_lines)
    return None, provider.source_digest, None, None


def _render_source_unified_diff(
    old_text: str | None,
    new_text: str,
    *,
    fromfile: str,
    tofile: str,
) -> str:
    """Render a newline- and line-ending-preserving unified diff.

    Unlike ``str.splitlines()``, preserves trailing-newline absence and CRLF vs LF
    differences so bytes differing only in line endings or final newline are never
    falsely reported as ``(identical source bytes)``.
    """

    if old_text is not None and old_text == new_text:
        return "(identical source bytes)"

    def _format_lines(raw_diff: Iterator[str]) -> str:
        out: list[str] = []
        for entry in raw_diff:
            if entry.startswith(("--- ", "+++ ", "@@ ")):
                out.append(entry.rstrip("\r\n"))
                continue
            if entry.endswith("\r\n"):
                out.append(entry[:-2] + "\\r")
            elif entry.endswith("\r"):
                out.append(entry[:-1] + "\\r")
                out.append("\\ No newline at end of file")
            elif entry.endswith("\n"):
                out.append(entry[:-1])
            else:
                out.append(entry)
                out.append("\\ No newline at end of file")
        return "\n".join(out)

    new_lines = new_text.splitlines(keepends=True)
    if old_text is not None:
        old_lines = old_text.splitlines(keepends=True)
        return _format_lines(
            difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile=fromfile,
                tofile=tofile,
            )
        )
    return _format_lines(
        difflib.unified_diff(
            [],
            new_lines,
            fromfile="/dev/null",
            tofile=tofile,
        )
    )


def _bounded_code_diff(text: str) -> tuple[str, bool]:
    if len(text) <= REVIEW_CODE_DIFF_MAX_CHARS:
        return text, False
    return text[:REVIEW_CODE_DIFF_MAX_CHARS] + "\n... [truncated]", True


def _line_bound_predecessors(
    member_paths: Sequence[str],
    base_blobs: Mapping[str, bytes],
    candidate_blobs: Mapping[str, bytes],
) -> dict[tuple[str, str], set[str]]:
    """Map ``(provider_name, new_build_key)`` to replaced prior ``provider/build_key`` names."""
    from cruxible_client.contracts.procedures.line_specs import parse_line_spec

    line_paths = tuple(
        path for path in member_paths if path.startswith("lines/") and path.endswith(".json")
    )
    if not line_paths:
        return {}
    by_new_build: dict[tuple[str, str], set[str]] = {}
    for line_path in line_paths:
        cand_raw = candidate_blobs.get(line_path)
        base_raw = base_blobs.get(line_path)
        if cand_raw is None or base_raw is None or cand_raw == base_raw:
            continue
        try:
            base_line = parse_line_spec(base_raw, path=line_path)
            cand_line = parse_line_spec(cand_raw, path=line_path)
        except Exception:
            continue
        for slot, cand_binding in cand_line.bindings.items():
            prior_binding = base_line.bindings.get(slot)
            if prior_binding is None:
                continue
            cand_target = cand_binding.build.target.name
            cand_prov, sep, cand_bk = cand_target.partition("/")
            if not sep or not cand_bk:
                continue
            base_target = prior_binding.build.target.name
            base_prov, b_sep, base_bk = base_target.partition("/")
            if b_sep and base_prov == cand_prov and base_bk != cand_bk:
                by_new_build.setdefault((cand_prov, cand_bk), set()).add(base_target)
    return by_new_build


def build_reviewed_provider_code_diffs(
    instance: PlaybillInstance,
    *,
    base: Any,
    member_paths: Sequence[str],
    base_blobs: Mapping[str, bytes],
    candidate_blobs: Mapping[str, bytes],
    can_read_body: bool = True,
) -> tuple[bool, tuple[ReviewedProviderCodeDiff, ...], dict[str, ReviewedProviderCodeDiff]]:
    """Build ``(requires_admin, code_diffs, diff_by_path)`` for Provider members in a proposal.

    Reads ONLY the candidate's ``providers/`` and ``lines/`` paths and O(1) predecessor rows —
    never scans the instance tree.
    """
    from cruxible_client.contracts.providers import provider_path

    provider_paths = tuple(
        path for path in member_paths if path.startswith("providers/") and path.endswith(".json")
    )
    if not provider_paths:
        return False, (), {}

    line_predecessors = _line_bound_predecessors(member_paths, base_blobs, candidate_blobs)
    requires_admin = False
    diffs: list[ReviewedProviderCodeDiff] = []
    by_path: dict[str, ReviewedProviderCodeDiff] = {}

    for path in provider_paths:
        cand_raw = candidate_blobs.get(path)
        if cand_raw is None:
            continue
        base_raw = base_blobs.get(path)
        if base_raw == cand_raw:
            continue
        parsed = parse_provider(cand_raw, path=path)
        if not isinstance(parsed, NamedProviderBuild):
            continue
        dist = parsed.runtime_artifact.distribution
        artifact_kind: Literal["cas_python", "cas_wheel", "package"] = (
            "cas_python"
            if isinstance(dist, ProviderCasSourcePin)
            else ("cas_wheel" if isinstance(dist, ProviderCasWheelPin) else "package")
        )
        if parsed.lifecycle.state == "retired":
            retired_source_digest = (
                dist.source_sha256
                if isinstance(dist, ProviderCasWheelPin)
                else parsed.source_digest
            )
            retired_wheel_digest = dist.sha256 if isinstance(dist, ProviderCasWheelPin) else None
            entry = ReviewedProviderCodeDiff(
                provider=parsed.provider_name,
                build=parsed.build_key,
                action="retired",
                artifact_kind=artifact_kind,
                source_digest=retired_source_digest,
                wheel_digest=retired_wheel_digest,
                filename=getattr(dist, "filename", None),
            )
            diffs.append(entry)
            by_path[path] = entry
            continue

        requires_admin = True
        predecessor: NamedProviderBuild | None = None
        if base_raw is not None:
            prev_parsed = parse_provider(base_raw, path=path)
            if isinstance(prev_parsed, NamedProviderBuild):
                predecessor = prev_parsed
        if predecessor is None and parsed.build_key is not None:
            prior_targets = line_predecessors.get((parsed.provider_name, parsed.build_key))
            if prior_targets and len(prior_targets) == 1:
                prior_path = provider_path(next(iter(prior_targets)))
                if prior_path != path:
                    prior_raw = instance.blob_at(base.git_oid, prior_path)
                    if prior_raw is not None:
                        prev_parsed = parse_provider(prior_raw, path=prior_path)
                        if isinstance(prev_parsed, NamedProviderBuild):
                            predecessor = prev_parsed
        if predecessor is None:
            predecessor = _predecessor_provider_build(
                instance,
                base=base,
                provider_name=parsed.provider_name,
                exclude_path=path,
            )

        action: Literal["created", "revised"] = "revised" if predecessor is not None else "created"
        if can_read_body:
            filename, source_digest, wheel_digest, new_text = _provider_source_text(
                instance, parsed
            )
        else:
            filename = getattr(dist, "filename", None)
            if isinstance(dist, ProviderCasWheelPin):
                source_digest = dist.source_sha256
                wheel_digest = dist.sha256
            else:
                source_digest = parsed.source_digest
                wheel_digest = None
            new_text = None
        pred_filename: str | None = None
        pred_source_digest: str | None = None
        pred_wheel_digest: str | None = None
        old_text: str | None = None
        if predecessor is not None:
            if can_read_body:
                pred_filename, pred_source_digest, pred_wheel_digest, old_text = (
                    _provider_source_text(instance, predecessor)
                )
            else:
                pred_dist = predecessor.runtime_artifact.distribution
                pred_filename = getattr(pred_dist, "filename", None)
                if isinstance(pred_dist, ProviderCasWheelPin):
                    pred_source_digest = pred_dist.source_sha256
                    pred_wheel_digest = pred_dist.sha256
                else:
                    pred_source_digest = predecessor.source_digest
                    pred_wheel_digest = None

        diff_text: str | None = None
        diff_truncated = False
        if can_read_body and new_text is not None:
            rendered = _render_source_unified_diff(
                old_text,
                new_text,
                fromfile=f"a/{pred_filename or filename or parsed.provider_name}",
                tofile=f"b/{filename or parsed.provider_name}",
            )
            diff_text, diff_truncated = _bounded_code_diff(rendered)

        entry = ReviewedProviderCodeDiff(
            provider=parsed.provider_name,
            build=parsed.build_key,
            action=action,
            artifact_kind=artifact_kind,
            source_digest=(
                source_digest
                if isinstance(dist, ProviderCasWheelPin)
                else (source_digest or parsed.source_digest)
            ),
            predecessor_source_digest=pred_source_digest,
            wheel_digest=wheel_digest,
            predecessor_wheel_digest=pred_wheel_digest,
            filename=filename,
            diff=diff_text,
            diff_truncated=diff_truncated,
        )
        diffs.append(entry)
        by_path[path] = entry

    return requires_admin, tuple(diffs), by_path


# -- CAS GC protection and sweep -------------------------------------------------------------


def provider_cas_digests(provider: ProviderAny) -> frozenset[str]:
    """Every CAS digest pinned by a CAS-backed Provider build."""

    if not isinstance(provider, NamedProviderBuild):
        return frozenset()
    dist = provider.runtime_artifact.distribution
    digests: set[str] = set()
    if provider.source_digest is not None:
        digests.add(provider.source_digest)
    if isinstance(dist, ProviderCasSourcePin):
        digests.add(dist.sha256)
    elif isinstance(dist, ProviderCasWheelPin):
        digests.add(dist.sha256)
        if dist.lock_sha256 is not None:
            digests.add(dist.lock_sha256)
        if dist.source_sha256 is not None:
            digests.add(dist.source_sha256)
        for dep in dist.dependency_wheels:
            digests.add(dep.sha256)
    return frozenset(digests)


def hosted_cas_inputs(provider: NamedProviderBuild, bodies: Any) -> tuple[ExecutionInput, ...]:
    """Verify the bounded immutable closure without materializing an environment."""
    digests = sorted(provider_cas_digests(provider))
    dist = provider.runtime_artifact.distribution
    if not digests or len(digests) > 128:
        raise ProviderLocalRuntimeRefused("unsupported_backend", "Invalid CAS closure size")
    inputs = []
    total = 0
    for digest in digests:
        cap = (
            CAS_PYTHON_MAX_BYTES if isinstance(dist, ProviderCasSourcePin) else CAS_WHEEL_MAX_BYTES
        )
        if isinstance(dist, ProviderCasWheelPin) and digest == dist.lock_sha256:
            cap = CAS_LOCK_MAX_BYTES
        identity = bodies.file_identity(digest)
        if (
            identity is None
            or not 0 < identity[2] <= cap
            or total + identity[2] > CAS_WHEEL_MAX_BYTES
        ):
            raise ProviderLocalRuntimeRefused(
                "artifact_hash_mismatch", "Missing or oversized CAS input"
            )
        if bodies.verified_identity(digest) != identity:
            bodies.read_readonly(digest, access=_CAS_CODE_ACCESS)
        if bodies.verified_identity(digest) != identity:
            raise ProviderLocalRuntimeRefused(
                "artifact_hash_mismatch", "CAS input differs from its pin"
            )
        total += identity[2]
        inputs.append(ExecutionInput(digest=digest, byte_length=identity[2]))
    return tuple(inputs)


def candidate_provider_cas_digests(
    tree: Mapping[str, bytes],
    *,
    paths: Sequence[str] | None = None,
) -> frozenset[str]:
    """Every CAS digest referenced by ``providers/`` artifacts in ``tree``."""

    selected = (
        tuple(p for p in paths if p.startswith("providers/") and p.endswith(".json"))
        if paths is not None
        else tuple(p for p in tree if p.startswith("providers/") and p.endswith(".json"))
    )
    digests: set[str] = set()
    for path in selected:
        raw = tree.get(path)
        if raw is None:
            continue
        try:
            provider = parse_provider(raw, path=path)
        except Exception:
            continue
        digests.update(provider_cas_digests(provider))
    return frozenset(digests)


@dataclass
class _AcceptedProviderCasIndex:
    """Incrementally maintained digest -> provider-path index over accepted ``providers/``."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    initialized: bool = False
    head_generation: int | None = None
    providers_tree_oid: str | None = None
    by_digest: dict[str, set[str]] = field(default_factory=dict)
    by_path: dict[str, frozenset[str]] = field(default_factory=dict)


_ACCEPTED_PROVIDER_CAS_INDEXES_LOCK = threading.Lock()
_ACCEPTED_PROVIDER_CAS_INDEXES: weakref.WeakKeyDictionary[Any, _AcceptedProviderCasIndex] = (
    weakref.WeakKeyDictionary()
)


def _generation_sequence_for_oid(instance: PlaybillInstance, git_oid: str) -> int | None:
    """Resolve accepted generation sequence for ``git_oid`` (O(1) on the current tip)."""

    recovered = getattr(instance, "_recovered", None)
    history = getattr(recovered, "history", None)
    if not history:
        return None
    if history[-1].oid == git_oid:
        return int(history[-1].sequence)
    for generation in reversed(history):
        if generation.oid == git_oid:
            return int(generation.sequence)
    return None


def _apply_provider_cas_changes(
    ledger: Any,
    changes: Sequence[Any],
    by_digest: dict[str, set[str]],
    by_path: dict[str, frozenset[str]],
) -> None:
    """Apply ``providers/`` tree diff entries onto ``by_digest`` and ``by_path``."""

    for change in changes:
        old_digests = by_path.pop(change.path, None)
        if old_digests:
            for old_d in old_digests:
                holders = by_digest.get(old_d)
                if holders is not None:
                    holders.discard(change.path)
                    if not holders:
                        del by_digest[old_d]
        if change.status == "D" or not change.path.endswith(".json") or change.oid is None:
            continue
        raw = ledger.read_blob(change.oid)
        try:
            provider = parse_provider(raw, path=change.path)
        except Exception:
            continue
        digests = provider_cas_digests(provider)
        if digests:
            by_path[change.path] = digests
            for digest in digests:
                by_digest.setdefault(digest, set()).add(change.path)


def _snapshot_accepted_provider_cas_index(
    instance: PlaybillInstance,
    head: Any,
    *,
    wanted: Sequence[str] | None = None,
) -> dict[str, frozenset[str]]:
    """Atomically sync the head index and copy an immutable snapshot under one lock.

    Historical/older coordinates never mutate or rewind the monotonic head index:
    when ``head`` precedes the cached head sequence (or differs from the current
    accepted head when sequence metadata is absent), an isolated snapshot is built
    from the ``providers/`` tree diff without modifying the shared cache.
    """

    with _ACCEPTED_PROVIDER_CAS_INDEXES_LOCK:
        index = _ACCEPTED_PROVIDER_CAS_INDEXES.get(instance)
        if index is None:
            index = _AcceptedProviderCasIndex()
            _ACCEPTED_PROVIDER_CAS_INDEXES[instance] = index
    ledger = instance._ledger  # noqa: SLF001
    req_seq = _generation_sequence_for_oid(instance, head.git_oid)
    with index.lock:
        cur_tree_oid = ledger.directory_tree_oid(head.git_oid, "providers")
        if index.initialized and cur_tree_oid == index.providers_tree_oid:
            if req_seq is not None and (
                index.head_generation is None or req_seq > index.head_generation
            ):
                index.head_generation = req_seq
            source_map = index.by_digest
        else:
            is_older = False
            if index.initialized:
                if req_seq is not None and index.head_generation is not None:
                    is_older = req_seq < index.head_generation
                else:
                    is_older = head.git_oid != instance.accepted_coordinate().git_oid
            if is_older:
                if cur_tree_oid is None:
                    return {}
                isolated_by_path = dict(index.by_path)
                isolated_by_digest = {d: set(ps) for d, ps in index.by_digest.items()}
                changes = ledger.directory_changes(
                    "providers", index.providers_tree_oid, cur_tree_oid
                )
                _apply_provider_cas_changes(ledger, changes, isolated_by_digest, isolated_by_path)
                source_map = isolated_by_digest
            else:
                if cur_tree_oid is None:
                    index.by_digest.clear()
                    index.by_path.clear()
                else:
                    prev_tree_oid = index.providers_tree_oid if index.initialized else None
                    changes = ledger.directory_changes("providers", prev_tree_oid, cur_tree_oid)
                    _apply_provider_cas_changes(ledger, changes, index.by_digest, index.by_path)
                index.providers_tree_oid = cur_tree_oid
                if req_seq is not None:
                    index.head_generation = req_seq
                index.initialized = True
                source_map = index.by_digest

        if wanted is not None:
            return {
                digest: frozenset(source_map[digest]) for digest in wanted if digest in source_map
            }
        return {digest: frozenset(paths) for digest, paths in source_map.items()}


def accepted_provider_paths_for_cas_digests(
    instance: PlaybillInstance,
    head: Any,
    digests: Collection[str],
) -> dict[str, frozenset[str]]:
    """Return ``{cas_digest: frozenset(provider_paths)}`` via O(|digests|) index lookup."""

    wanted = tuple(dict.fromkeys(digests))
    if not wanted:
        return {}
    return _snapshot_accepted_provider_cas_index(instance, head, wanted=wanted)


def protected_provider_cas_digests(
    instance: PlaybillInstance,
    *,
    candidate_digests: Collection[str] | None = None,
) -> frozenset[str] | None:
    """Every CAS digest protected from sweep across accepted state and open proposals.

    Uses digest-indexed lookups (``providers/`` incremental index + ``proposal_provider_refs``
    ``ref_kind='cas'`` PK seeks + accepted Document/Source/Capture indexes) instead of
    scanning the accepted tree or unrelated open proposals. Returns ``None`` (fail closed —
    erase nothing) when proposal inventory inspection is unavailable or mid-evaluation.
    """

    from cruxible_client.contracts.projection import AcceptedCoordinate
    from cruxible_core.service.proposals.proposals import _bound_inventory

    protected: set[str] = set()
    head = instance.accepted_coordinate()
    wanted = tuple(sorted(set(candidate_digests), key=str.encode)) if candidate_digests else ()

    # 1. Accepted Providers via atomic incremental digest-indexed providers/ snapshot.
    try:
        snapshot = _snapshot_accepted_provider_cas_index(
            instance, head, wanted=wanted if wanted else None
        )
        protected.update(snapshot.keys())
    except Exception:
        return None

    # 2. Open (unsettled, unwithdrawn) proposals via PK seek on proposal_provider_refs('cas').
    coord_public = AcceptedCoordinate.from_internal(head)
    try:
        with _bound_inventory(instance, coord_public) as bound:
            if bound is None:
                return None
            pconn, _sequence = bound
            incomplete_eval = pconn.execute(
                "SELECT 1 FROM proposals INDEXED BY proposals_by_incomplete_evaluation "
                "WHERE (evaluation_status='missing' "
                "OR (evaluation_status='candidate' AND admission_path IS NULL)) "
                "AND withdrawal_path IS NULL LIMIT 1"
            ).fetchone()
            if incomplete_eval is not None:
                return None
            incomplete_refs = pconn.execute(
                "SELECT 1 FROM proposal_provider_refs WHERE ref_kind='incomplete' LIMIT 1"
            ).fetchone()
            if incomplete_refs is not None:
                return None
            if wanted:
                remaining = tuple(d for d in wanted if d not in protected)
                if remaining:
                    marks = ",".join("?" for _ in remaining)
                    for (digest,) in pconn.execute(
                        "SELECT DISTINCT r.ref_key "
                        "FROM proposal_provider_refs r "
                        "JOIN proposals p ON p.proposal_id=r.proposal_id "
                        f"WHERE r.ref_kind='cas' AND r.ref_key IN ({marks}) "
                        "AND p.withdrawal_path IS NULL",
                        remaining,
                    ):
                        if isinstance(digest, str):
                            protected.add(digest)
            else:
                for (digest,) in pconn.execute(
                    "SELECT DISTINCT r.ref_key "
                    "FROM proposal_provider_refs r "
                    "JOIN proposals p ON p.proposal_id=r.proposal_id "
                    "WHERE r.ref_kind='cas' AND p.withdrawal_path IS NULL"
                ):
                    if isinstance(digest, str):
                        protected.add(digest)
    except Exception:
        return None

    # 3. Protect any remaining candidate blob that backs an accepted Document, Source, or Capture.
    # Every query below uses an indexed SEARCH (zero SCANs against the MVCC schema).
    remaining_for_accepted = tuple(d for d in wanted if d not in protected)
    if remaining_for_accepted:
        marks = ",".join("?" for _ in remaining_for_accepted)
        try:
            with instance.bind_accepted_projection(head) as projection:
                conn = projection.typed.connection
                for (digest,) in conn.execute(
                    f"SELECT body_digest FROM main.documents WHERE body_digest IN ({marks})",
                    remaining_for_accepted,
                ):
                    if isinstance(digest, str):
                        protected.add(digest)
                for cand_digest in remaining_for_accepted:
                    row = conn.execute(
                        "SELECT snapshot_digest FROM main.sources "
                        "WHERE source_class='snapshot' AND snapshot_digest=? LIMIT 1",
                        (cand_digest,),
                    ).fetchone()
                    if row is not None and isinstance(row[0], str):
                        protected.add(row[0])
                citations = projection.citations
                for row in citations._rows(
                    f"SELECT capture_digest FROM captures WHERE capture_digest IN ({marks})",
                    remaining_for_accepted,
                ):
                    digest = row["capture_digest"]
                    if isinstance(digest, str):
                        protected.add(digest)
                for row in citations._rows(
                    f"SELECT capture_digest FROM citation_uses WHERE capture_digest IN ({marks})",
                    remaining_for_accepted,
                ):
                    digest = row["capture_digest"]
                    if isinstance(digest, str):
                        protected.add(digest)
                for row in citations._rows(
                    "SELECT evidence_commitment_digest FROM captures "
                    f"WHERE evidence_commitment_digest IN ({marks})",
                    remaining_for_accepted,
                ):
                    digest = row["evidence_commitment_digest"]
                    if isinstance(digest, str):
                        protected.add(digest)
                for row in citations._rows(
                    "SELECT observed_content_digest FROM captures "
                    f"WHERE observed_content_digest IN ({marks})",
                    remaining_for_accepted,
                ):
                    digest = row["observed_content_digest"]
                    if isinstance(digest, str):
                        protected.add(digest)
        except Exception:
            return None

    return frozenset(protected)


def sweep_unreferenced_proposal_code_blobs(
    instance: PlaybillInstance,
    *,
    candidate_digests: Collection[str],
    _before_final_recheck: Callable[[], None] | None = None,
) -> tuple[str, ...]:
    """Erase unreferenced proposal code blobs under serialized final retention recheck.

    Holds ``review_projection_lock()`` then ``holding_accepted_head()`` (matching the
    canonical lock order across proposal admission and ledger activation) through both
    the final indexed retention check and CAS erasure so concurrently staged or
    activated code blobs are never deleted.
    """

    candidates = tuple(sorted(set(candidate_digests), key=str.encode))
    if not candidates:
        return ()
    # Quick unlocked pre-filter to avoid taking writer locks when everything is retained.
    precheck = protected_provider_cas_digests(instance, candidate_digests=candidates)
    if precheck is None:
        return ()
    prospective = tuple(d for d in candidates if d not in precheck)
    if not prospective:
        return ()
    if _before_final_recheck is not None:
        _before_final_recheck()

    bodies = instance.body_store()
    erased: list[str] = []
    with instance.review_projection_lock(), instance.holding_accepted_head() as head_oid:
        if instance.accepted_coordinate().git_oid != head_oid:
            return ()
        final_protected = protected_provider_cas_digests(instance, candidate_digests=prospective)
        if final_protected is None:
            return ()
        for digest in prospective:
            if digest in final_protected:
                continue
            if bodies.erase(digest):
                erased.append(digest)
    return tuple(erased)


__all__ = [
    "ALLOWED_CAS_PYTHON_ROOT_MODULES",
    "CAS_LOCK_MAX_BYTES",
    "CAS_PYTHON_MAX_BYTES",
    "CAS_RUNTIME_PYTHON_ENV",
    "CAS_WHEEL_MAX_BYTES",
    "StagedProviderActivation",
    "accepted_provider_paths_for_cas_digests",
    "bind_cas_python_provider",
    "build_cas_provider",
    "build_cas_python_provider",
    "build_cas_wheel_provider",
    "build_reviewed_provider_code_diffs",
    "candidate_executable_provider_changes",
    "candidate_provider_cas_digests",
    "cas_python_entrypoint",
    "cas_python_module_name",
    "cas_python_provider_binding",
    "collect_declares_from_tree",
    "materialize_cas_wheel_provider",
    "prepare_candidate_providers_for_activation",
    "prepare_cas_wheel_deployment",
    "protected_provider_cas_digests",
    "provider_cas_digests",
    "render_cas_python_shim",
    "resolve_shared_cas_runtime_interpreter",
    "staged_provider_activation",
    "sweep_unreferenced_proposal_code_blobs",
    "validate_cas_python_source",
    "validate_cas_wheel_bytes",
]
