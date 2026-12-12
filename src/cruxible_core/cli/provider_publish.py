"""``cruxible provider publish FILE``: a provider from one Python file, built and installed.

The file's operations are ``@derive`` functions (``cruxible-provider-runtime``
0.6.0 and later). Core never imports that runtime's packaging code: it drives
``python -m cruxible_provider_runtime.single_file`` in an interpreter that has
it, reads the one JSON document it prints, and does the rest here on the
client, as ``provider install WHEEL --lock FILE`` does:

1. ``describe`` the file, and gather the Contracts and CaptureKinds its
   operations reach from the selected instance (``get``, one reference at a
   time, following each Contract's pins), merged under any ``--declares``;
2. ``build`` its ``registration.json`` and ``manifest.json`` against that pool;
3. write a one-module project (the file as ``<module>/__init__.py``), lock it
   (``uv lock``) and build its wheel (``uv build --wheel``), both reproducible,
   so the same file and pool give the same version, wheel and build;
4. transfer the wheel, its lock and any local wheels through the daemon's CAS
   and install it (``ProviderInstallRequest``), with ``move`` when asked.

Without ``--version`` the version is ``0.0.0.dev<N>``, ``N`` taken from the
digest of everything the build reads: an edit names a new build, an unchanged
file the same one.
"""

from __future__ import annotations

import ast
import email.parser
import hashlib
import importlib
import importlib.metadata
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from packaging.markers import InvalidMarker, Marker, default_environment
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet
from packaging.tags import sys_tags
from packaging.utils import InvalidWheelFilename, canonicalize_name, parse_wheel_filename
from packaging.version import InvalidVersion, Version

from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.provider_installation import ProviderInstallResult
from cruxible_core.cli.provider_wheels import install_provider_wheel
from cruxible_core.errors import ConfigError

if TYPE_CHECKING:
    from cruxible_client.transport.http import CruxibleClient

#: An interpreter to run the runtime's single-file packager in (else this one,
#: ``--runtime-wheel``, or the published runtime through ``uv run``).
RUNTIME_PYTHON_ENV = "CRUXIBLE_PROVIDER_RUNTIME_PYTHON"
SINGLE_FILE_MODULE = "cruxible_provider_runtime.single_file"
#: The first runtime release with ``@derive`` and the single-file packager.
RUNTIME_REQUIREMENT = "cruxible-provider-runtime>=0.6.0"
#: Pinned exactly, so one file and pool build one wheel on every host.
BUILD_BACKEND = "hatchling==1.33.0"
#: How long one packaging step (describe, build, lock, wheel) may take.
STEP_TIMEOUT_SECONDS = 300


@dataclass(frozen=True)
class PublishedPackage:
    """What ``provider publish`` built, before the daemon installs it."""

    file: str
    distribution: str
    version: str
    module_name: str
    wheel: str
    operations: tuple[str, ...]
    #: The Contracts and CaptureKinds the registration carries, by name.
    carries: tuple[str, ...] = ()
    #: SHA-256 digest of the authored source file bytes before any pipeline staging.
    source_digest: str | None = None
    #: Pipeline Procedure name bound via ``--pipeline``, if any.
    pipeline: str | None = None


@dataclass(frozen=True)
class PublishResult:
    package: PublishedPackage
    install: ProviderInstallResult

    def as_json(self) -> dict[str, Any]:
        pkg: dict[str, Any] = {
            "file": self.package.file,
            "distribution": self.package.distribution,
            "version": self.package.version,
            "module_name": self.package.module_name,
            "wheel": self.package.wheel,
            "operations": list(self.package.operations),
            "carries": list(self.package.carries),
        }
        if self.package.source_digest is not None:
            pkg["source_digest"] = self.package.source_digest
        if self.package.pipeline is not None:
            pkg["pipeline"] = self.package.pipeline
        return {
            "package": pkg,
            "install": self.install.model_dump(mode="json"),
        }


def default_distribution_name(file: Path) -> str:
    """The canonical distribution name a file publishes as: ``stock_signals.py`` ->
    ``stock-signals``."""

    return canonical_distribution_name(file.stem, label=f"{file.name}'s name")


def canonical_distribution_name(value: str, *, label: str = "--name") -> str:
    name = canonicalize_name(value)
    if not name or not all(part.isalnum() and part.isascii() for part in name.split("-")):
        raise ConfigError(
            f"{label} {value!r} is not a distribution name; use letters, digits and - "
            "(pass --name NAME)"
        )
    if name != value and label == "--name":
        raise ConfigError(f"--name {value!r} is not canonical; use {name!r}")
    return name


def normalized_version(value: str) -> str:
    try:
        normalized = str(Version(value))
    except InvalidVersion:
        raise ConfigError(f"--version {value!r} is not a version (PEP 440)") from None
    if normalized != value:
        raise ConfigError(f"--version {value!r} is not normalized; use {normalized!r}")
    return value


def content_version(
    source: bytes, *, distribution: str, module_name: str, pool: Mapping[str, Any]
) -> str:
    """``0.0.0.dev<N>``: ``N`` from the digest of the file, its names and its shape pool.

    A development release of 0.0.0 sorts below every real release, is accepted by
    the runtime's normalized-version check, ``uv lock`` and the install path, and
    names one build per distinct input.
    """

    digest = hashlib.sha256(
        canonical_bytes(
            {
                "source": hashlib.sha256(source).hexdigest(),
                "distribution": distribution,
                "module_name": module_name,
                "pool": dict(pool),
                "build_backend": BUILD_BACKEND,
            }
        )
    ).hexdigest()
    return f"0.0.0.dev{int(digest[:12], 16)}"


# -- the runtime's packager ---------------------------------------------------------------


def _uv() -> str:
    try:
        packaged = importlib.import_module("uv")
    except ImportError:
        pass
    else:
        try:
            return str(packaged.find_uv_bin())
        except FileNotFoundError:
            pass
    uv = shutil.which("uv")
    if uv is None:
        raise ConfigError("provider publish needs uv on PATH (it locks and builds the wheel)")
    return uv


def _importable(python: str) -> bool:
    try:
        probe = subprocess.run(
            (python, "-c", f"import {SINGLE_FILE_MODULE}"),
            capture_output=True,
            timeout=60,
            check=False,
        )
    except OSError:
        return False
    return probe.returncode == 0


def packager_command(
    *,
    runtime_wheel: Path | None,
    offline: bool,
    find_links: Path | None = None,
) -> tuple[str, ...]:
    """How to run ``python -m cruxible_provider_runtime.single_file``.

    In order: the interpreter ``CRUXIBLE_PROVIDER_RUNTIME_PYTHON`` names; the
    ``--runtime-wheel`` given (so the build's runtime requirement is the wheel's
    own version); this interpreter, when its runtime has the packager; else the
    published runtime through ``uv run``.
    """

    configured = os.environ.get(RUNTIME_PYTHON_ENV)
    if configured:
        if not _importable(configured):
            raise ConfigError(
                f"{RUNTIME_PYTHON_ENV}={configured} cannot import {SINGLE_FILE_MODULE}; "
                f"install {RUNTIME_REQUIREMENT} there"
            )
        return (configured, "-m", SINGLE_FILE_MODULE)
    uv_run = (
        _uv(),
        "run",
        "--python",
        sys.executable,
        "--no-project",
        *(("--offline",) if offline else ()),
        "--with",
    )
    links = (
        ("--find-links", str(find_links.resolve()), *(("--no-index",) if offline else ()))
        if find_links is not None
        else ()
    )
    if runtime_wheel is not None:
        return (*uv_run, str(runtime_wheel.resolve()), *links, "python", "-m", SINGLE_FILE_MODULE)
    if importlib.util.find_spec("cruxible_provider_runtime") is not None and (
        importlib.util.find_spec(SINGLE_FILE_MODULE) is not None
    ):
        return (sys.executable, "-m", SINGLE_FILE_MODULE)
    return (*uv_run, RUNTIME_REQUIREMENT, *links, "python", "-m", SINGLE_FILE_MODULE)


def run_packager(
    command: Sequence[str], arguments: Sequence[str], *, file: Path, cwd: Path
) -> dict[str, Any]:
    """One packager command's JSON document; its typed error as a ConfigError."""

    try:
        completed = subprocess.run(
            (*command, *arguments),
            capture_output=True,
            cwd=cwd,
            timeout=STEP_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ConfigError(f"could not run the provider runtime's packager: {exc}") from exc
    try:
        document = json.loads(completed.stdout)
    except ValueError:
        document = None
    if isinstance(document, dict) and isinstance(document.get("error"), dict):
        error = document["error"]
        kind = str(error.get("kind", "error")).replace("_", " ")
        raise ConfigError(f"{file.name}: {kind}: {error.get('message', '')}".rstrip(": "))
    if completed.returncode != 0 or not isinstance(document, dict):
        detail = completed.stderr.decode("utf-8", "replace").strip().splitlines()[-5:]
        raise ConfigError(
            f"the provider runtime's packager failed ({' '.join(command[:1])}); it needs "
            f"{RUNTIME_REQUIREMENT}: pass --runtime-wheel, or set {RUNTIME_PYTHON_ENV}"
            + (": " + " / ".join(detail) if detail else "")
        )
    return document


# -- the shape pool -------------------------------------------------------------------------


@dataclass
class _Pool:
    contracts: dict[tuple[str, int], dict[str, Any]] = field(default_factory=dict)
    capture_kinds: dict[str, dict[str, Any]] = field(default_factory=dict)
    built_against: list[dict[str, Any]] = field(default_factory=list)

    def document(self) -> dict[str, Any]:
        return {
            "contracts": [self.contracts[key] for key in sorted(self.contracts)],
            "capture_kinds": [self.capture_kinds[key] for key in sorted(self.capture_kinds)],
            "built_against": sorted(
                self.built_against, key=lambda item: json.dumps(item, sort_keys=True)
            ),
        }


def _read_declares(path: Path) -> _Pool:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"--declares {path}: not a readable JSON document ({exc})") from None
    if not isinstance(document, dict) or set(document) - {
        "contracts",
        "capture_kinds",
        "built_against",
    }:
        raise ConfigError(
            f"--declares {path}: a declares block, {{'contracts': [...], 'capture_kinds': "
            "[...], 'built_against': [...]}"
        )
    pool = _Pool()
    for item in document.get("contracts") or ():
        pool.contracts[(str(item["name"]), int(item["version"]))] = item
    for item in document.get("capture_kinds") or ():
        pool.capture_kinds[str(item["name"])] = item
    pool.built_against = list(document.get("built_against") or ())
    return pool


def _operation_refs(operations: Sequence[Mapping[str, Any]]) -> list[str]:
    refs: list[str] = []
    for operation in operations:
        refs.extend((str(operation["in"]), str(operation["out"])))
        refs.extend(
            str(refusal["contract"]) for refusal in (operation.get("refusals") or {}).values()
        )
    return refs


def _field_kinds(field_type: Any) -> list[str]:
    """The CaptureKinds one Contract field type names (``capture<K>``, through lists)."""

    from cruxible_client.contracts.shapes import CaptureType, FieldResultType, ListType

    if isinstance(field_type, CaptureType):
        return [] if field_type.capture_kind == "*" else [field_type.capture_kind]
    if isinstance(field_type, ListType):
        return _field_kinds(field_type.item)
    if isinstance(field_type, FieldResultType):
        return _field_kinds(field_type.value)
    return []


def _accepted_envelope(
    client: CruxibleClient,
    instance_id: str,
    ref: str,
    *,
    at: Any | None = None,
) -> Any:
    """The accepted envelope of one definition, or None when the instance has none."""

    from cruxible_client.contracts.get_reads import GetRequest

    try:
        result = client.get(
            instance_id,
            request=GetRequest(ref=ref, detail="proof", at=at, surface="cli"),
        )
    except Exception as exc:
        if getattr(exc, "error_code", None) == "cruxible.get.ref_not_found":
            return None
        raise
    proof = result.proof or {}
    return proof.get("envelope")


def _contract_ref_spelling(value: Any) -> str | None:
    """Normalize a ContractRef, dict ``{'name', 'version'}`` or ``name@N`` string to ``name@N``."""

    from cruxible_client.contracts.shapes import ContractRef, parse_contract_ref

    if isinstance(value, ContractRef):
        return value.spelling
    if isinstance(value, str):
        try:
            return parse_contract_ref(value).spelling
        except ValueError:
            return None
    if isinstance(value, Mapping):
        try:
            return ContractRef.model_validate(value).spelling
        except ValueError:
            return None
    return None


def _layout_references(layout: Any) -> tuple[list[str], list[str]]:
    """Contract spellings and CaptureKind names reached through one CaptureKind layout."""

    from cruxible_client.contracts.capture_layouts import CaptureLayout, LayoutRecordSet
    from cruxible_client.contracts.procedures.extract import ExtractField
    from cruxible_client.contracts.shapes import ContractField, parse_type, type_refs

    contracts: list[str] = []
    capture_kinds: list[str] = []

    def add_rule_type(declared_type: Any) -> None:
        if declared_type is None:
            return
        try:
            if isinstance(declared_type, str):
                field_type = parse_type(declared_type)
            elif isinstance(declared_type, Mapping):
                field_type = ContractField.model_validate({"type": declared_type}).type
            else:
                return
        except ValueError:
            return
        contracts.extend(ref.spelling for ref in type_refs(field_type))
        capture_kinds.extend(_field_kinds(field_type))

    def walk_rules(rules: Any) -> None:
        if not isinstance(rules, Mapping):
            return
        for rule in rules.values():
            if isinstance(rule, ExtractField):
                add_rule_type(rule.type)
            elif isinstance(rule, Mapping):
                add_rule_type(rule.get("type"))

    if isinstance(layout, CaptureLayout):
        walk_rules(layout.header)
        records: Any = layout.records
    elif isinstance(layout, Mapping):
        walk_rules(layout.get("header"))
        records = layout.get("records")
    else:
        return contracts, capture_kinds

    if isinstance(records, Mapping):
        for record_set in records.values():
            if isinstance(record_set, LayoutRecordSet):
                contracts.append(record_set.row.spelling)
                walk_rules(record_set.key)
                walk_rules(record_set.fields)
            elif isinstance(record_set, Mapping):
                row_spelling = _contract_ref_spelling(record_set.get("row"))
                if row_spelling is not None:
                    contracts.append(row_spelling)
                walk_rules(record_set.get("key"))
                walk_rules(record_set.get("fields"))
    return contracts, capture_kinds


def instance_pool(
    client: CruxibleClient,
    instance_id: str,
    operations: Sequence[Mapping[str, Any]],
    given: _Pool,
    *,
    at: Any | None = None,
) -> _Pool:
    """``given`` plus every Contract and CaptureKind the operations reach that the
    instance accepts and ``given`` lacks: their in, out and refusal Contracts, the
    Contracts those pin, the kinds their ``capture`` fields name and those kinds'
    record-set row Contracts and layout rule types (transitively, including through
    partial ``--declares``). Cost: one read per shape reached."""

    from cruxible_client.contracts.shapes import Contract, all_field_refs, parse_contract_ref

    pool = _Pool(dict(given.contracts), dict(given.capture_kinds), list(given.built_against))
    queue = list(_operation_refs(operations))
    kinds: list[str] = []
    seen_contracts: set[tuple[str, int]] = set()
    seen_kinds: set[str] = set()
    while queue or kinds:
        if kinds:
            kind = kinds.pop()
            if kind in seen_kinds:
                continue
            seen_kinds.add(kind)
            declared = pool.capture_kinds.get(kind)
            if declared is None:
                envelope = _accepted_envelope(client, instance_id, f"CaptureContract:{kind}", at=at)
                if envelope is None:
                    continue
                declared = {"name": kind}
                for part in ("decoding", "layout"):
                    if envelope.get(part) is not None:
                        declared[part] = envelope[part]
                pool.capture_kinds[kind] = declared
            layout = declared.get("layout") if isinstance(declared, Mapping) else None
            layout_contracts, layout_kinds = _layout_references(layout)
            queue.extend(layout_contracts)
            kinds.extend(layout_kinds)
            continue
        spelling = queue.pop()
        try:
            ref = parse_contract_ref(spelling)
        except ValueError:
            continue
        key = (ref.name, ref.version)
        if key in seen_contracts:
            continue
        seen_contracts.add(key)
        contract_document = pool.contracts.get(key)
        if contract_document is None:
            contract_document = _accepted_envelope(
                client, instance_id, f"Contract:{ref.name}@{ref.version}", at=at
            )
            if contract_document is None:
                continue
            pool.contracts[key] = contract_document
        contract = Contract.model_validate(contract_document)
        queue.extend(item.spelling for item in all_field_refs(contract))
        for declared_field in contract.fields.values():
            kinds.extend(_field_kinds(declared_field.type))
    return pool


# -- declarative pipeline binding (--pipeline NAME [--fn FUNC]) ----------------------------


@dataclass(frozen=True)
class _PipelineBinding:
    """Resolved binding for one accepted pipeline Procedure at one exact coordinate."""

    pipeline: str
    coordinate: Any
    slot_name: str
    operation_name: str
    serves: str
    input_contract: str
    output_contract: str
    description: str
    capture_inputs: tuple[str, ...]
    out_capture_field: str | None
    record_sets: tuple[str, ...]
    refusals: dict[str, dict[str, Any]]
    observed_at_field: str | None = None
    optional_files: tuple[str, ...] = ()
    item_holds: bool = False


def _resolve_pipeline_binding(
    client: CruxibleClient,
    instance_id: str,
    pipeline: str,
    *,
    at: str | None = None,
    capability: str | None = None,
    pipeline_meta: Mapping[str, Any] | None = None,
) -> _PipelineBinding:
    """Resolve one accepted pipeline Procedure and its pure derive slot at one coordinate."""

    from cruxible_client.contracts._root import ProcedureReadiness
    from cruxible_client.contracts.capabilities import (
        Capability,
        is_reserved_capability_name,
        parse_capability_ref,
    )
    from cruxible_client.contracts.get_reads import GetRequest
    from cruxible_client.contracts.shapes import CaptureType, Contract, EnumType, ListType

    proc_name = pipeline.removeprefix("Procedure:")
    try:
        if at is None:
            readiness = client.procedure_readiness(instance_id, proc_name)
        else:
            got = client.get(
                instance_id,
                request=GetRequest(
                    ref=f"Procedure:{proc_name}",
                    detail="proof",
                    at=at,
                    surface="cli",
                    full_coordinate=True,
                ),
            )
            readiness = ProcedureReadiness.model_validate(got.proof)
    except Exception as exc:
        raise ConfigError(
            f"--pipeline {proc_name!r}: could not resolve accepted Procedure ({exc})"
        ) from exc

    coord = readiness.coordinate
    defn = readiness.artifact.definition
    pure_slots: list[tuple[str, Capability]] = []
    for slot_name, slot in sorted(defn.slots.items()):
        cap_ref = slot.capability
        if is_reserved_capability_name(cap_ref.name):
            continue
        env = _accepted_envelope(client, instance_id, f"Capability:{cap_ref.spelling}", at=coord)
        if not isinstance(env, Mapping):
            continue
        cap = Capability.model_validate(env)
        if cap.effect == "pure":
            pure_slots.append((slot_name, cap))

    if not pure_slots:
        raise ConfigError(f"--pipeline {proc_name!r}: Procedure has no pure provider slot to bind")
    if len(pure_slots) > 1:
        names = ", ".join(name for name, _ in pure_slots)
        raise ConfigError(
            f"--pipeline {proc_name!r}: Procedure has multiple pure slots ({names}); "
            "pipeline binding requires a single pure reducer slot"
        )
    slot_name, cap = pure_slots[0]
    if capability is not None:
        try:
            requested = parse_capability_ref(capability.removeprefix("Capability:"))
        except ValueError as exc:
            raise ConfigError(f"--capability requires NAME@N: {exc}") from exc
        if requested.name != cap.name:
            raise ConfigError(
                f"--capability must select a version of the reducer slot {cap.name!r}"
            )
        if requested.spelling != cap.ref.spelling:
            env = _accepted_envelope(
                client, instance_id, f"Capability:{requested.spelling}", at=coord
            )
            if env is None:
                raise ConfigError(
                    f"--capability {requested.spelling} is not accepted at the selected coordinate"
                )
            cap = Capability.model_validate(env)
            if cap.effect != "pure":
                raise ConfigError(f"--capability {requested.spelling} must be pure")

    in_env = _accepted_envelope(client, instance_id, f"Contract:{cap.in_.spelling}", at=coord)
    out_env = _accepted_envelope(client, instance_id, f"Contract:{cap.out.spelling}", at=coord)
    if not isinstance(in_env, Mapping) or not isinstance(out_env, Mapping):
        raise ConfigError(
            f"--pipeline {proc_name!r}: capability {cap.ref.spelling} input/output Contracts "
            "are not accepted at the Procedure's coordinate"
        )
    in_contract = Contract.model_validate(in_env)
    out_contract = Contract.model_validate(out_env)

    capture_inputs = tuple(
        sorted(
            field_name
            for field_name, field_def in in_contract.fields.items()
            if isinstance(field_def.type, CaptureType)
            or (
                isinstance(field_def.type, ListType)
                and isinstance(field_def.type.item, CaptureType)
            )
        )
    )

    out_capture_fields = [
        (field_name, field_def.type.capture_kind)
        for field_name, field_def in out_contract.fields.items()
        if isinstance(field_def.type, CaptureType)
    ]
    out_capture_field: str | None = None
    record_sets: tuple[str, ...] = ()
    if len(out_capture_fields) == 1:
        out_capture_field, out_cc_name = out_capture_fields[0]
        if out_cc_name != "*":
            cc_env = _accepted_envelope(
                client, instance_id, f"CaptureContract:{out_cc_name}", at=coord
            )
            if isinstance(cc_env, Mapping):
                layout = cc_env.get("layout")
                records = layout.get("records") if isinstance(layout, Mapping) else None
                if isinstance(records, Mapping):
                    record_sets = tuple(str(key) for key in records)

    # Read exact governed refusal declarations and state-only metadata from the
    # accepted Procedure's annotations (`cruxible_pipeline_v1`), never guessing
    # historical `<pipeline>.refusal@N` versions or hardcoding `absorbable`.
    refusals: dict[str, dict[str, Any]] = {}
    observed_at_field: str | None = None
    optional_files: tuple[str, ...] = ()
    if pipeline_meta is None and isinstance(defn.annotations, Mapping):
        pipeline_meta = defn.annotations.get("cruxible_pipeline_v1")
    if isinstance(pipeline_meta, Mapping):
        optional_files = tuple(pipeline_meta.get("optional_files", ()))
        raw_obs = pipeline_meta.get("observed_at_field")
        if isinstance(raw_obs, str) and raw_obs:
            observed_at_field = raw_obs
        raw_refusals = pipeline_meta.get("refusals")
        if isinstance(raw_refusals, list):
            verified_contracts: dict[str, Contract] = {}
            for item in raw_refusals:
                if not isinstance(item, Mapping):
                    continue
                code_val = item.get("code")
                contract_ref = item.get("contract")
                absorbable_val = bool(item.get("absorbable", False))
                if not isinstance(code_val, str) or not code_val:
                    continue
                if not isinstance(contract_ref, str) or not contract_ref:
                    raise ConfigError(
                        f"--pipeline {proc_name!r}: refusal {code_val!r} is missing its "
                        "governed detail Contract reference"
                    )
                if contract_ref not in verified_contracts:
                    ref_env = _accepted_envelope(
                        client, instance_id, f"Contract:{contract_ref}", at=coord
                    )
                    if not isinstance(ref_env, Mapping):
                        raise ConfigError(
                            f"--pipeline {proc_name!r}: refusal detail Contract "
                            f"{contract_ref!r} is not accepted at the Procedure's coordinate"
                        )
                    verified_contracts[contract_ref] = Contract.model_validate(ref_env)
                ref_contract = verified_contracts[contract_ref]
                code_field = ref_contract.fields.get("code")
                if (
                    code_field is not None
                    and isinstance(code_field.type, EnumType)
                    and code_val not in code_field.type.members
                ):
                    raise ConfigError(
                        f"--pipeline {proc_name!r}: refusal code {code_val!r} is absent from "
                        f"Contract {contract_ref!r}"
                    )
                refusals[code_val] = {
                    "contract": contract_ref,
                    "absorbable": absorbable_val,
                }

    return _PipelineBinding(
        pipeline=proc_name,
        coordinate=coord,
        slot_name=slot_name,
        operation_name=cap.name,
        serves=cap.name,
        input_contract=cap.in_.spelling,
        output_contract=cap.out.spelling,
        description=cap.description or f"Pure reducer for pipeline {proc_name}.",
        capture_inputs=capture_inputs,
        out_capture_field=out_capture_field,
        record_sets=record_sets,
        refusals=refusals,
        observed_at_field=observed_at_field,
        optional_files=optional_files,
        item_holds="holds" in out_contract.fields
        and isinstance(pipeline_meta, Mapping)
        and pipeline_meta.get("item_holds") is True,
    )


def _contains_yield(node: ast.FunctionDef) -> bool:
    """True when ``node`` directly yields (ignoring nested function/class definitions)."""

    stack: list[ast.AST] = list(node.body)
    while stack:
        current = stack.pop()
        if isinstance(current, (ast.Yield, ast.YieldFrom)):
            return True
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        stack.extend(ast.iter_child_nodes(current))
    return False


def _has_derive_decorator(tree: ast.Module) -> bool:
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            target = dec.func if isinstance(dec, ast.Call) else dec
            if isinstance(target, ast.Name) and target.id == "derive":
                return True
            if isinstance(target, ast.Attribute) and target.attr == "derive":
                return True
    return False


def _validate_pipeline_source_fn(
    authored_source: bytes,
    *,
    file: Path,
    fn: str | None,
) -> str:
    """Validate a plain reducer module and selected function via AST before staging/building."""

    try:
        text = authored_source.decode("utf-8")
        tree = ast.parse(text, filename=str(file))
    except (UnicodeDecodeError, SyntaxError) as exc:
        raise ConfigError(f"{file.name}: cannot parse Python source ({exc})") from exc

    if _has_derive_decorator(tree):
        raise ConfigError(
            f"{file.name} already defines an explicit @derive operation; omit --pipeline to "
            "publish it directly, or remove @derive to bind it to a pipeline"
        )

    top_defs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    if fn is not None:
        chosen = top_defs.get(fn)
        if chosen is None:
            available = ", ".join(sorted(top_defs)) or "none"
            raise ConfigError(
                f"{file.name}: --fn {fn!r} not found as a top-level function (found: {available})"
            )
    else:
        public_defs = [node for name, node in top_defs.items() if not name.startswith("_")]
        if len(public_defs) == 0:
            raise ConfigError(
                f"{file.name}: defines no top-level reducer function; define one function "
                "or pass --fn FUNC"
            )
        if len(public_defs) > 1:
            names = ", ".join(sorted(node.name for node in public_defs))
            raise ConfigError(
                f"{file.name}: defines multiple top-level functions ({names}); pass --fn FUNC "
                "to select the reducer"
            )
        chosen = public_defs[0]

    if isinstance(chosen, ast.AsyncFunctionDef):
        raise ConfigError(
            f"{file.name}: reducer {chosen.name!r} is async; pipeline reducers must be plain "
            "synchronous functions"
        )
    if _contains_yield(chosen):
        raise ConfigError(
            f"{file.name}: reducer {chosen.name!r} is a generator; pipeline reducers must return "
            "their output directly"
        )
    return chosen.name


def _stage_pipeline_source(
    authored_source: bytes,
    *,
    file: Path,
    fn: str | None,
    binding: _PipelineBinding,
) -> tuple[bytes, str]:
    """Validate a plain reducer module and append one runtime-0.6.0 ``@derive`` binding."""

    chosen_name = _validate_pipeline_source_fn(authored_source, file=file, fn=fn)

    base_bytes = authored_source if authored_source.endswith(b"\n") else authored_source + b"\n"
    refusals_literal = repr(binding.refusals) if binding.refusals else "None"
    footer = (
        "\n\n# --- cruxible pipeline binding (generated) ---\n"
        "import inspect as _cruxible_inspect\n"
        "from collections.abc import Mapping as _cruxible_Mapping\n"
        "from datetime import datetime as _cruxible_datetime, timezone as _cruxible_timezone\n"
        "from cruxible_provider_runtime import (\n"
        "    CaptureView as _cruxible_CaptureView,\n"
        "    DeriveOperation as _cruxible_DeriveOperation,\n"
        "    ProviderResult as _cruxible_ProviderResult,\n"
        "    derived_capture as _cruxible_derived_capture,\n"
        ")\n\n"
        "def __cruxible_pipeline_collect_captures__(_value):\n"
        "    if isinstance(_value, _cruxible_CaptureView):\n"
        "        return [_value]\n"
        "    if isinstance(_value, (list, tuple)):\n"
        "        _out = []\n"
        "        for _item in _value:\n"
        "            _out.extend(__cruxible_pipeline_collect_captures__(_item))\n"
        "        return _out\n"
        "    return []\n\n"
        "def __cruxible_pipeline_entry__(**kwargs):\n"
        f"    _fn = {chosen_name}\n"
        f"    _obs_field = {binding.observed_at_field!r}\n"
        "    _user_kwargs = (\n"
        "        {_k: _v for _k, _v in kwargs.items() if _k != _obs_field}\n"
        "        if _obs_field is not None\n"
        "        else kwargs\n"
        "    )\n"
        "    _user_kwargs = dict(_user_kwargs)\n"
        f"    for _name in {binding.optional_files!r}:\n"
        "        _files = _user_kwargs[_name]\n"
        "        if len(_files) > 1:\n"
        "            raise ValueError(f'optional file {_name!r} has multiple matches')\n"
        "        _user_kwargs[_name] = _files[0] if _files else None\n"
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
        f"    _out_field = {binding.out_capture_field!r}\n"
        f"    _record_sets = {binding.record_sets!r}\n"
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
        "    if isinstance(_returned, list) and len(_record_sets) == 1:\n"
        "        _doc = {_record_sets[0]: _returned}\n"
        "    elif isinstance(_returned, _cruxible_Mapping):\n"
        "        _doc = dict(_returned)\n"
        "    else:\n"
        "        raise TypeError(\n"
        "            f'pipeline reducer {_fn.__name__!r} must return a mapping '\n"
        "            f'(or list of rows for a single-target pipeline), not '\n"
        "            f'{type(_returned).__name__}'\n"
        "        )\n"
        f"    _extra = {{'holds': _doc.get('holds', [])}} if {binding.item_holds!r} else {{}}\n"
        "    _sources = []\n"
        f"    for _cap_name in {binding.capture_inputs!r}:\n"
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
        "class __CruxiblePipelineDeriveOperation__(_cruxible_DeriveOperation):\n"
        "    def __call__(self, context):\n"
        "        _payload = dict(context.input)\n"
        f"        _obs_field = {binding.observed_at_field!r}\n"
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
        "__cruxible_pipeline_op__ = __CruxiblePipelineDeriveOperation__(\n"
        "    __cruxible_pipeline_entry__,\n"
        f"    name={binding.operation_name!r},\n"
        f"    serves={binding.serves!r},\n"
        f"    input_contract={binding.input_contract!r},\n"
        f"    output_contract={binding.output_contract!r},\n"
        f"    description={binding.description!r},\n"
        f"    refusals={refusals_literal},\n"
        f"    capture_inputs={binding.capture_inputs!r},\n"
        ")\n"
    ).encode("utf-8")
    return base_bytes + footer, chosen_name


# -- the project, lock and wheel ------------------------------------------------------------


def _pyproject(
    *,
    distribution: str,
    version: str,
    module_name: str,
    requirement: str,
    entry_points: Mapping[str, str],
    runtime_wheel: str | None,
    constraint_wheels: Mapping[str, str] | None = None,
) -> str:
    points = "".join(
        f"{json.dumps(name)} = {json.dumps(value)}\n"
        for name, value in sorted(entry_points.items())
    )
    constraints = ""
    if constraint_wheels:
        constraint_lines = "".join(
            f"  {json.dumps(f'{name} @ file://${{PROJECT_ROOT}}/wheels/{filename}')},\n"
            for name, filename in sorted(constraint_wheels.items())
        )
        constraints = f"\n[tool.uv]\nconstraint-dependencies = [\n{constraint_lines}]\n"
    sources = (
        ""
        if runtime_wheel is None
        else "\n[tool.uv.sources]\n"
        f"cruxible-provider-runtime = {{ path = {json.dumps(f'wheels/{runtime_wheel}')} }}\n"
    )
    return (
        "[project]\n"
        f'name = "{distribution}"\n'
        f'version = "{version}"\n'
        'requires-python = ">=3.11"\n'
        f"dependencies = [{json.dumps(requirement)}]\n"
        '\n[project.entry-points."cruxible.providers"]\n'
        f"{points}"
        "\n[build-system]\n"
        f'requires = ["{BUILD_BACKEND}"]\n'
        'build-backend = "hatchling.build"\n'
        "\n[tool.hatch.build.targets.wheel]\n"
        f'packages = ["src/{module_name}"]\n'
        f"{constraints}"
        f"{sources}"
    )


def _uv_step(arguments: Sequence[str], *, cwd: Path, what: str) -> None:
    try:
        completed = subprocess.run(
            (_uv(), *arguments),
            capture_output=True,
            cwd=cwd,
            timeout=STEP_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ConfigError(f"{what} failed: {exc}") from exc
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", "replace").strip().splitlines()[-8:]
        raise ConfigError(f"{what} failed: " + " / ".join(detail))


def _wheel_name(path: Path, *, label: str) -> str:
    if not path.is_file() or path.suffix != ".whl":
        raise ConfigError(f"{label} {path} is not a wheel file")
    try:
        return canonicalize_name(parse_wheel_filename(path.name)[0])
    except InvalidWheelFilename as exc:
        raise ConfigError(f"{label} {path} is not a wheel file name") from exc


def _collect_local_wheels(
    *,
    distribution: str,
    runtime_wheel: Path | None,
    dependency_wheels: Sequence[Path],
) -> tuple[Path | None, dict[str, Path]]:
    """Validate and deduplicate supplied local wheels by canonical distribution name."""

    local_by_name: dict[str, Path] = {}
    digests_by_name: dict[str, str] = {}

    def register(path: Path, *, label: str) -> str:
        resolved = path.resolve()
        pkg_name = _wheel_name(resolved, label=label)
        if pkg_name == distribution:
            raise ConfigError(
                f"{label} {path} has the same distribution name as the provider ({distribution!r})"
            )
        digest = hashlib.sha256(resolved.read_bytes()).hexdigest()
        existing = local_by_name.get(pkg_name)
        if existing is not None:
            if existing.name == resolved.name and digests_by_name[pkg_name] == digest:
                return pkg_name
            raise ConfigError(
                f"conflicting local wheels supplied for {pkg_name!r}: "
                f"{existing.name} and {resolved.name}"
            )
        local_by_name[pkg_name] = resolved
        digests_by_name[pkg_name] = digest
        return pkg_name

    effective_runtime: Path | None = None
    if runtime_wheel is not None:
        if register(runtime_wheel, label="--runtime-wheel") != "cruxible-provider-runtime":
            raise ConfigError(
                f"--runtime-wheel {runtime_wheel} is not a cruxible-provider-runtime wheel"
            )
        effective_runtime = local_by_name["cruxible-provider-runtime"]
    for path in dependency_wheels:
        pkg_name = register(path, label="--dependency")
        if pkg_name == "cruxible-provider-runtime" and effective_runtime is None:
            effective_runtime = local_by_name[pkg_name]
    return effective_runtime, dict(sorted(local_by_name.items()))


def _collect_scoped_local_wheels(
    *,
    distribution: str,
    runtime_wheel: Path | None,
    dependency_wheels: Sequence[Path],
    build_dependency_wheels: Sequence[Path] = (),
) -> tuple[Path | None, dict[str, Path], dict[str, Path]]:
    """Collect separate runtime and build-backend wheel maps, keeping differing versions."""

    effective_runtime, runtime_by_name = _collect_local_wheels(
        distribution=distribution,
        runtime_wheel=runtime_wheel,
        dependency_wheels=dependency_wheels,
    )
    build_overrides: dict[str, Path] = {}
    build_digests: dict[str, str] = {}
    for path in build_dependency_wheels:
        resolved = path.resolve()
        pkg_name = _wheel_name(resolved, label="--build-dependency")
        if pkg_name == distribution:
            raise ConfigError(
                f"--build-dependency {path} has the same distribution name as the provider "
                f"({distribution!r})"
            )
        digest = hashlib.sha256(resolved.read_bytes()).hexdigest()
        existing = build_overrides.get(pkg_name)
        if existing is not None:
            if existing.name == resolved.name and build_digests[pkg_name] == digest:
                continue
            raise ConfigError(
                f"conflicting build-backend local wheels supplied for {pkg_name!r}: "
                f"{existing.name} and {resolved.name}"
            )
        build_overrides[pkg_name] = resolved
        build_digests[pkg_name] = digest
    build_by_name = dict(sorted({**runtime_by_name, **build_overrides}.items()))
    return effective_runtime, runtime_by_name, build_by_name


def _locked_runtime_packages(
    lock_path: Path, *, distribution: str
) -> dict[str, list[dict[str, Any]]]:
    """Parse ``uv.lock`` and index non-root package rows by canonical distribution name."""

    document = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    packages: dict[str, list[dict[str, Any]]] = {}
    for row in document.get("package", []):
        if not isinstance(row, dict) or "name" not in row:
            continue
        pkg_name = canonicalize_name(str(row["name"]))
        if pkg_name == distribution:
            continue
        packages.setdefault(pkg_name, []).append(row)
    return packages


def _wheel_metadata_info(
    path: Path, *, host_tags: set[str]
) -> tuple[Version | None, bool, tuple[str, ...]]:
    """Read version, host tag compatibility, and Requires-Dist headers from one wheel."""

    try:
        _, version, _, wheel_tags = parse_wheel_filename(path.name)
    except InvalidWheelFilename:
        return None, False, ()
    compatible = any(str(tag) in host_tags for tag in wheel_tags)
    requires: tuple[str, ...] = ()
    try:
        with zipfile.ZipFile(path) as archive:
            metadata_members = [
                name for name in archive.namelist() if name.endswith(".dist-info/METADATA")
            ]
            if metadata_members:
                parsed = email.parser.Parser().parsestr(
                    archive.read(metadata_members[0]).decode("utf-8", "replace")
                )
                requires = tuple(parsed.get_all("Requires-Dist") or ())
    except (OSError, zipfile.BadZipFile, KeyError):
        pass
    return version, compatible, requires


def _marker_matches(
    marker_text: str | None,
    env_markers: Mapping[str, str],
    *,
    extras: Sequence[str] = ("",),
) -> bool:
    if not marker_text:
        return True
    try:
        marker = Marker(marker_text)
    except InvalidMarker:
        return True
    return any(marker.evaluate({**env_markers, "extra": extra}) for extra in extras)


def _installed_requires_for_specifier(
    pkg_name: str, specifier: SpecifierSet
) -> tuple[str, ...] | None:
    """Return installed Requires-Dist for ``pkg_name`` when its version satisfies ``specifier``."""

    try:
        dist = importlib.metadata.distribution(pkg_name)
        installed_version = Version(dist.version)
    except (importlib.metadata.PackageNotFoundError, InvalidVersion):
        return None
    if specifier and installed_version not in specifier:
        return None
    return tuple(dist.requires or ())


def _default_marker_env(env_markers: Mapping[str, str] | None) -> dict[str, str]:
    if env_markers is not None:
        return dict(env_markers)
    return {str(key): str(value) for key, value in default_environment().items()}


def _knowable_missing_for_roots(
    *,
    root_requirements: Sequence[str],
    local_by_name: Mapping[str, Path],
    env_markers: Mapping[str, str] | None = None,
    host_tags: set[str] | None = None,
) -> dict[str, str]:
    """Collect every knowable target-compatible missing or incompatible wheel from requirements."""

    markers = _default_marker_env(env_markers)
    tags = {str(tag) for tag in sys_tags()} if host_tags is None else host_tags
    wheel_cache: dict[str, tuple[Version | None, bool, tuple[str, ...]]] = {}
    queue: list[tuple[str, SpecifierSet, frozenset[str]]] = []
    for raw in root_requirements:
        try:
            req = Requirement(raw)
        except InvalidRequirement:
            continue
        if req.marker is not None and not req.marker.evaluate({**markers, "extra": ""}):
            continue
        queue.append((canonicalize_name(req.name), req.specifier, frozenset(req.extras)))

    expanded: set[tuple[str, frozenset[str]]] = set()
    specifiers: dict[str, SpecifierSet] = {}
    problems: dict[str, str] = {}

    while queue:
        pkg_name, specifier, extras = queue.pop()
        if specifier:
            specifiers[pkg_name] = (
                specifiers[pkg_name] & specifier if pkg_name in specifiers else specifier
            )
        else:
            specifiers.setdefault(pkg_name, SpecifierSet())
        local_path = local_by_name.get(pkg_name)
        requires_dist: tuple[str, ...] = ()
        if local_path is not None:
            info = wheel_cache.get(pkg_name)
            if info is None:
                info = _wheel_metadata_info(local_path, host_tags=tags)
                wheel_cache[pkg_name] = info
            wheel_version, compatible, requires_dist = info
            if not compatible:
                problems[pkg_name] = f"supplied wheel {local_path.name} is incompatible with host"
            elif wheel_version is not None and specifier and wheel_version not in specifier:
                problems[pkg_name] = (
                    f"supplied wheel {local_path.name} ({wheel_version}) does not satisfy "
                    f"{specifier}"
                )
        else:
            problems.setdefault(pkg_name, "missing local wheel")
            installed_requires = _installed_requires_for_specifier(pkg_name, specifiers[pkg_name])
            if installed_requires is not None:
                requires_dist = installed_requires

        if (pkg_name, extras) in expanded:
            continue
        expanded.add((pkg_name, extras))
        active_extras = ("",) if not extras else ("", *sorted(extras))
        for raw_req in requires_dist:
            try:
                child = Requirement(raw_req)
            except InvalidRequirement:
                continue
            if child.marker is not None and not any(
                child.marker.evaluate({**markers, "extra": extra}) for extra in active_extras
            ):
                continue
            queue.append((canonicalize_name(child.name), child.specifier, frozenset(child.extras)))

    formatted: dict[str, str] = {}
    for pkg_name in sorted(problems):
        spec = str(specifiers.get(pkg_name, ""))
        label = f"{pkg_name}{spec}" if spec else pkg_name
        reason = problems[pkg_name]
        formatted[pkg_name] = label if reason == "missing local wheel" else f"{label} ({reason})"
    return formatted


def _missing_entry_key(entry: str) -> tuple[str, str]:
    """Extract canonical ``(distribution_name, version_or_spec)`` for deduplication."""

    head = entry.split(" (", 1)[0].split(" [", 1)[0].strip()
    try:
        req = Requirement(head)
    except InvalidRequirement:
        name, sep, rest = head.partition("==")
        if sep:
            return canonicalize_name(name), f"=={rest.strip()}"
        return canonicalize_name(head.split(" ", 1)[0]), ""
    return canonicalize_name(req.name), str(req.specifier)


def _merge_runtime_and_build_missing(
    runtime_entries: Sequence[str],
    build_entries: Sequence[str],
) -> tuple[str, ...]:
    """Merge runtime and build-backend missing-wheel entries, preserving differing specs."""

    combined = list(runtime_entries)
    seen_keys = {_missing_entry_key(entry) for entry in runtime_entries}
    for entry in build_entries:
        key = _missing_entry_key(entry)
        if key not in seen_keys:
            seen_keys.add(key)
            combined.append(f"{entry} [build backend]")
    return tuple(sorted(combined))


def _knowable_offline_missing_distributions(
    *,
    runtime_requirements: Sequence[str],
    local_by_name: Mapping[str, Path],
    build_local_by_name: Mapping[str, Path] | None = None,
    include_build_backend: bool = False,
    env_markers: Mapping[str, str] | None = None,
    host_tags: set[str] | None = None,
) -> tuple[str, ...]:
    """Return every knowable missing/incompatible distribution for an offline publish failure."""

    markers = _default_marker_env(env_markers)
    tags = {str(tag) for tag in sys_tags()} if host_tags is None else host_tags
    runtime_missing = _knowable_missing_for_roots(
        root_requirements=runtime_requirements,
        local_by_name=local_by_name,
        env_markers=markers,
        host_tags=tags,
    )
    if not include_build_backend:
        return tuple(runtime_missing[name] for name in sorted(runtime_missing))
    build_missing = _knowable_missing_for_roots(
        root_requirements=(BUILD_BACKEND,),
        local_by_name=local_by_name if build_local_by_name is None else build_local_by_name,
        env_markers=markers,
        host_tags=tags,
    )
    return _merge_runtime_and_build_missing(
        tuple(runtime_missing[name] for name in sorted(runtime_missing)),
        tuple(build_missing[name] for name in sorted(build_missing)),
    )


def _pick_lock_wheel_filename(row: Mapping[str, Any], *, host_tags: set[str]) -> str | None:
    for wheel in row.get("wheels") or ():
        if not isinstance(wheel, Mapping):
            continue
        url = str(wheel.get("url", ""))
        filename = url.rsplit("/", 1)[-1]
        try:
            _, _, _, wheel_tags = parse_wheel_filename(filename)
        except InvalidWheelFilename:
            continue
        if any(str(tag) in host_tags for tag in wheel_tags):
            return filename
    return None


def _locked_closure_missing_distributions(
    lock_path: Path,
    *,
    distribution: str,
    local_by_name: Mapping[str, Path],
    env_markers: Mapping[str, str] | None = None,
    host_tags: set[str] | None = None,
) -> tuple[str, ...]:
    """Walk the target-compatible locked closure of ``uv.lock`` for unsatisfied offline wheels."""

    markers = _default_marker_env(env_markers)
    tags = {str(tag) for tag in sys_tags()} if host_tags is None else host_tags
    document = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    entries: dict[str, list[dict[str, Any]]] = {}
    for row in document.get("package", []):
        if isinstance(row, dict) and "name" in row:
            entries.setdefault(canonicalize_name(str(row["name"])), []).append(row)
    root_key = canonicalize_name(distribution)
    if root_key not in entries:
        return ()

    queue: list[tuple[str, frozenset[str]]] = [(root_key, frozenset())]
    seen: set[tuple[str, frozenset[str]]] = set()
    checked: set[str] = set()
    missing: dict[str, str] = {}

    while queue:
        pkg_name, selected = queue.pop()
        if (pkg_name, selected) in seen:
            continue
        seen.add((pkg_name, selected))
        candidates = entries.get(pkg_name)
        if not candidates:
            missing.setdefault(pkg_name, f"{pkg_name} (absent from uv.lock)")
            continue
        if len(candidates) == 1:
            package = candidates[0]
        else:
            matching = [
                candidate
                for candidate in candidates
                if any(
                    _marker_matches(str(marker), markers)
                    for marker in candidate.get("resolution-markers", ())
                )
            ]
            if len(matching) != 1:
                continue
            package = matching[0]
        optional = package.get("optional-dependencies") or {}
        dep_rows: list[Mapping[str, Any]] = list(package.get("dependencies") or ())
        for extra in sorted(selected):
            dep_rows.extend(optional.get(extra) or ())
        for dependency in dep_rows:
            if not _marker_matches(dependency.get("marker"), markers):
                continue
            queue.append(
                (
                    canonicalize_name(str(dependency["name"])),
                    frozenset(dependency.get("extra") or ()),
                )
            )
        if pkg_name == root_key or pkg_name in checked:
            continue
        checked.add(pkg_name)
        version = str(package.get("version") or "")
        label = f"{pkg_name}=={version}" if version else pkg_name
        local_path = local_by_name.get(pkg_name)
        locked_source = package.get("source")
        if local_path is None:
            expected_filename = _pick_lock_wheel_filename(package, host_tags=tags)
            missing[pkg_name] = (
                f"{label} (expected wheel {expected_filename})" if expected_filename else label
            )
            continue
        if (
            not isinstance(locked_source, dict)
            or "registry" in locked_source
            or "path" not in locked_source
        ):
            missing[pkg_name] = (
                f"{label} (uv lock did not bind local wheel {local_path.name} as a local path "
                f"source: {locked_source!r})"
            )
            continue
        wheel_version, compatible, _ = _wheel_metadata_info(local_path, host_tags=tags)
        if not compatible:
            missing[pkg_name] = (
                f"{label} (supplied wheel {local_path.name} is incompatible with host)"
            )
        elif version and wheel_version is not None and str(wheel_version) != version:
            missing[pkg_name] = (
                f"{label} (supplied wheel {local_path.name} has version {wheel_version})"
            )
    return tuple(missing[name] for name in sorted(missing))


def _offline_missing_wheels_error(
    *,
    what: str,
    missing: Sequence[str],
    local_by_name: Mapping[str, Path],
    build_local_by_name: Mapping[str, Path] | None = None,
    detail: str = "",
) -> ConfigError:
    supplied_names = {path.name for path in local_by_name.values()}
    if build_local_by_name is not None:
        supplied_names.update(path.name for path in build_local_by_name.values())
    supplied = ", ".join(sorted(supplied_names)) or "none"
    base = (
        f"{what} failed: offline publish is missing {len(missing)} required local wheel(s): "
        f"{', '.join(missing)}. Supplied wheels: {supplied}. "
        "Supply compatible local wheels for all missing distributions via --dependency "
        "(or --build-dependency for build-backend wheels, --runtime-wheel for "
        "cruxible-provider-runtime), or retry without --offline."
    )
    if detail:
        return ConfigError(f"{base} Detail: {detail}")
    return ConfigError(base)


def publish_provider_file(  # noqa: PLR0913
    client: CruxibleClient,
    instance_id: str,
    file: Path,
    *,
    name: str | None = None,
    version: str | None = None,
    move: bool = False,
    only: tuple[str, ...] = (),
    control_domain: str = "operator",
    runtime_wheel: Path | None = None,
    wheelhouse: str | Path | None = None,
    dependency_wheels: tuple[Path, ...] = (),
    build_dependency_wheels: tuple[Path, ...] = (),
    declares: Path | None = None,
    offline: bool = False,
    dry_run: bool | None = None,
    at: str | None = None,
    pipeline: str | None = None,
    capability: str | None = None,
    pipeline_meta: Mapping[str, Any] | None = None,
    fn: str | None = None,
) -> PublishResult:
    """Build ``file`` into a provider wheel and install it on ``instance_id``.

    When ``pipeline`` is given, resolves that accepted pipeline Procedure at one
    coordinate, stages one immutable module binding ``fn`` (or the sole top-level
    function) via ``@derive`` for unmodified ``cruxible-provider-runtime==0.6.0``,
    and feeds those exact staged bytes to ``content_version``, ``describe``,
    ``build``, and wheel packaging while preserving the authored file's digest.
    """

    if capability is not None and pipeline is None:
        raise ConfigError("--capability requires --pipeline")
    if fn is not None and pipeline is None:
        raise ConfigError("--fn requires --pipeline")
    file = file.resolve()
    if file.suffix != ".py" or not file.is_file():
        raise ConfigError(f"{file} is not a Python file")
    distribution = canonical_distribution_name(name) if name else default_distribution_name(file)
    module_name = file.stem
    if wheelhouse is not None:
        directory = Path(wheelhouse)
        if not directory.is_dir():
            raise ConfigError(f"--wheelhouse {directory} is not a directory")
        # Accept both a flat wheelhouse and the runtime/deps/build layout produced
        # by scripts/provision_provider_wheelhouse.py. Build pins have their own scope.
        dependency_wheels = (
            *dependency_wheels,
            *sorted(directory.glob("*.whl")),
            *sorted((directory / "runtime").glob("*.whl")),
            *sorted((directory / "deps").glob("*.whl")),
        )
        build_dependency_wheels = (
            *build_dependency_wheels,
            *sorted((directory / "build").glob("*.whl")),
        )
        offline = True
    effective_runtime, local_by_name, build_local_by_name = _collect_scoped_local_wheels(
        distribution=distribution,
        runtime_wheel=runtime_wheel,
        dependency_wheels=dependency_wheels,
        build_dependency_wheels=build_dependency_wheels,
    )
    dependency_by_name = {
        pkg_name: path
        for pkg_name, path in local_by_name.items()
        if pkg_name != "cruxible-provider-runtime"
    }
    given = _read_declares(declares) if declares is not None else _Pool()
    authored_source = file.read_bytes()
    source_digest = "sha256:" + hashlib.sha256(authored_source).hexdigest()
    pipeline_binding: _PipelineBinding | None = None
    if pipeline is not None:
        _validate_pipeline_source_fn(authored_source, file=file, fn=fn)
        pipeline_binding = _resolve_pipeline_binding(
            client, instance_id, pipeline, at=at, capability=capability, pipeline_meta=pipeline_meta
        )
        source, _chosen_fn = _stage_pipeline_source(
            authored_source, file=file, fn=fn, binding=pipeline_binding
        )
    else:
        source = authored_source
    pool_at = None if pipeline_binding is None else pipeline_binding.coordinate
    with tempfile.TemporaryDirectory(prefix="cruxible-publish-") as scratch:
        root = Path(scratch)
        if pipeline_binding is not None:
            pack_file = root / file.name
            pack_file.write_bytes(source)
        else:
            pack_file = file
        staged_wheels: Path | None = None
        if local_by_name:
            staged_wheels = root / "staged-wheels"
            staged_wheels.mkdir()
            for path in local_by_name.values():
                shutil.copyfile(path, staged_wheels / path.name)
        command = packager_command(
            runtime_wheel=effective_runtime,
            offline=offline,
            find_links=staged_wheels,
        )
        try:
            described = run_packager(
                command,
                ("describe", str(pack_file), "--module-name", module_name),
                file=file,
                cwd=root,
            )
        except ConfigError as exc:
            if (
                offline
                and len(command) >= 2
                and command[1] == "run"
                and str(exc).startswith("the provider runtime's packager failed")
            ):
                missing = _knowable_offline_missing_distributions(
                    runtime_requirements=(RUNTIME_REQUIREMENT,),
                    local_by_name=local_by_name,
                    build_local_by_name=build_local_by_name,
                    include_build_backend=True,
                )
                if missing:
                    raise _offline_missing_wheels_error(
                        what="provider runtime packager",
                        missing=missing,
                        local_by_name=local_by_name,
                        build_local_by_name=build_local_by_name,
                        detail=str(exc),
                    ) from exc
            raise
        operations = described.get("operations") or ()
        pool = instance_pool(client, instance_id, operations, given, at=pool_at).document()
        chosen = (
            normalized_version(version)
            if version
            else content_version(
                source, distribution=distribution, module_name=module_name, pool=pool
            )
        )
        (root / "declares.json").write_bytes(canonical_bytes(pool))
        metadata = root / "metadata"
        built = run_packager(
            command,
            (
                "build",
                str(pack_file),
                "--module-name",
                module_name,
                "--distribution",
                distribution,
                "--version",
                chosen,
                "--declares",
                str(root / "declares.json"),
                "--out",
                str(metadata),
            ),
            file=file,
            cwd=root,
        )
        project = root / distribution
        package = project / "src" / module_name
        package.mkdir(parents=True)
        (package / "__init__.py").write_bytes(source)
        for item in ("registration.json", "manifest.json"):
            shutil.copyfile(metadata / item, package / item)
        wheels = project / "wheels"
        wheels.mkdir()
        for path in local_by_name.values():
            shutil.copyfile(path, wheels / path.name)
        build_wheels = project / "build-wheels"
        build_wheels.mkdir()
        for path in build_local_by_name.values():
            shutil.copyfile(path, build_wheels / path.name)
        requirement = str(built.get("runtime_requirement") or RUNTIME_REQUIREMENT)
        entry_points = built.get("entry_points") or {}
        runtime_filename = None if effective_runtime is None else effective_runtime.name
        all_constraints = {pkg_name: path.name for pkg_name, path in dependency_by_name.items()}
        (project / "pyproject.toml").write_text(
            _pyproject(
                distribution=distribution,
                version=chosen,
                module_name=module_name,
                requirement=requirement,
                entry_points=entry_points,
                runtime_wheel=runtime_filename,
                constraint_wheels=all_constraints,
            )
        )
        offline_flag = ("--offline",) if offline else ()

        def _lock_project() -> None:
            try:
                lock_links = (
                    ("--no-index", "--find-links", str(wheels)) if wheelhouse is not None else ()
                )
                _uv_step(
                    ("lock", "--python", sys.executable, *offline_flag, *lock_links),
                    cwd=project,
                    what="uv lock",
                )
            except ConfigError as exc:
                if offline:
                    missing = _knowable_offline_missing_distributions(
                        runtime_requirements=(requirement,),
                        local_by_name=local_by_name,
                        build_local_by_name=build_local_by_name,
                        include_build_backend=True,
                    )
                    if missing:
                        raise _offline_missing_wheels_error(
                            what="uv lock",
                            missing=missing,
                            local_by_name=local_by_name,
                            build_local_by_name=build_local_by_name,
                            detail=str(exc),
                        ) from exc
                raise

        _lock_project()
        lock_path = project / "uv.lock"
        locked_packages = _locked_runtime_packages(lock_path, distribution=distribution)
        used_constraints = {
            pkg_name: filename
            for pkg_name, filename in all_constraints.items()
            if pkg_name in locked_packages
        }
        # Re-lock without unused (build-only or unrelated) constraints so uv.lock
        # never records or depends on packages outside the provider's runtime closure.
        if len(used_constraints) != len(all_constraints):
            (project / "pyproject.toml").write_text(
                _pyproject(
                    distribution=distribution,
                    version=chosen,
                    module_name=module_name,
                    requirement=requirement,
                    entry_points=entry_points,
                    runtime_wheel=runtime_filename,
                    constraint_wheels=used_constraints,
                )
            )
            _lock_project()
            locked_packages = _locked_runtime_packages(lock_path, distribution=distribution)
        if offline:
            locked_missing = _locked_closure_missing_distributions(
                lock_path,
                distribution=distribution,
                local_by_name=local_by_name,
            )
            if locked_missing:
                build_missing = _knowable_missing_for_roots(
                    root_requirements=(BUILD_BACKEND,),
                    local_by_name=build_local_by_name,
                )
                combined_missing = _merge_runtime_and_build_missing(
                    locked_missing,
                    tuple(build_missing[pkg_name] for pkg_name in sorted(build_missing)),
                )
                raise _offline_missing_wheels_error(
                    what="uv lock",
                    missing=combined_missing,
                    local_by_name=local_by_name,
                    build_local_by_name=build_local_by_name,
                )
        transferred: list[Path] = []
        for pkg_name, path in local_by_name.items():
            rows = locked_packages.get(pkg_name)
            if not rows:
                continue
            for row in rows:
                locked_source = row.get("source")
                if (
                    not isinstance(locked_source, dict)
                    or "registry" in locked_source
                    or "path" not in locked_source
                ):
                    raise ConfigError(
                        f"uv lock did not bind local wheel {path.name} for {pkg_name!r} as a "
                        f"local path source (locked source: {locked_source!r})"
                    )
            transferred.append(path)
        build_links = (
            ("--find-links", str(build_wheels), *(("--no-index",) if offline else ()))
            if build_local_by_name
            else ()
        )
        try:
            _uv_step(
                ("build", "--wheel", *offline_flag, *build_links, "--out-dir", str(root / "dist")),
                cwd=project,
                what="uv build --wheel",
            )
        except ConfigError as exc:
            if offline:
                missing_build = _knowable_offline_missing_distributions(
                    runtime_requirements=(BUILD_BACKEND,),
                    local_by_name=build_local_by_name,
                    include_build_backend=False,
                )
                if missing_build:
                    raise _offline_missing_wheels_error(
                        what="uv build --wheel",
                        missing=missing_build,
                        local_by_name=local_by_name,
                        build_local_by_name=build_local_by_name,
                        detail=str(exc),
                    ) from exc
            raise
        (wheel,) = tuple((root / "dist").glob("*.whl")) or (None,)
        if wheel is None:
            raise ConfigError("uv build --wheel produced no wheel")
        declared = json.loads((metadata / "registration.json").read_bytes()).get("declares") or {}
        published = PublishedPackage(
            file=str(file),
            distribution=distribution,
            version=chosen,
            module_name=module_name,
            wheel=wheel.name,
            operations=tuple(str(item["name"]) for item in operations),
            carries=tuple(
                [f"{item['name']}@{item['version']}" for item in declared.get("contracts") or ()]
                + [str(item["name"]) for item in declared.get("capture_kinds") or ()]
            ),
            source_digest=source_digest,
            pipeline=None if pipeline_binding is None else pipeline_binding.pipeline,
        )
        install = install_provider_wheel(
            client,
            instance_id,
            wheel=wheel,
            lock=lock_path,
            dependency_wheels=tuple(transferred),
            control_domain=control_domain,
            move=move,
            move_only=only,
            offline=offline,
            dry_run=dry_run,
            at=at,
        )
    return PublishResult(package=published, install=install)


__all__ = [
    "BUILD_BACKEND",
    "RUNTIME_PYTHON_ENV",
    "RUNTIME_REQUIREMENT",
    "PublishResult",
    "PublishedPackage",
    "canonical_distribution_name",
    "content_version",
    "default_distribution_name",
    "instance_pool",
    "normalized_version",
    "packager_command",
    "publish_provider_file",
    "run_packager",
]
