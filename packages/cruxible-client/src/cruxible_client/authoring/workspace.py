"""Client-owned Cruxible floor verification and workspace replacement.

The daemon returns inert bytes. This module is the shared CLI/MCP adapter that
verifies those bytes and writes them locally without ever sending a path to the
daemon.
"""

from __future__ import annotations

import base64
import hashlib
import importlib
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import unicodedata
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast
from urllib.parse import urlsplit

from cruxible_client import contracts
from cruxible_client._safe_files import read_regular_file
from cruxible_client.authoring.floor_apply import (
    _DIRECTORY,
    FloorApplyError,
    _directory,
    _read_at,
    _write_file,
    apply_floor_delta,
    read_floor_manifest,
    read_floor_manifest_header,
)
from cruxible_client.contracts.canonical import Sha256Value, typed_digest
from cruxible_client.contracts.errors import CruxibleError
from cruxible_client.contracts.floor import (
    FLOOR_CHECKSUMS_PATH,
    FLOOR_FORMAT,
    FLOOR_LOCAL_PATHS,
    FLOOR_MANIFEST_PATH,
    FloorApplyResult,
    FloorChecksums,
    FloorDelta,
    FloorManifest,
)
from cruxible_client.contracts.floor_inventory import floor_manifest_state_of
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.workspace_layout import (
    FLOOR_PATH,
    VOCABULARY_FILE_PATH,
    refuse_legacy_file_catalogs,
    workspace_directory_conflict,
    workspace_path,
)
from cruxible_client.contracts.workspace_layout import (
    WorkspaceDirectoryConflict as WorkspaceDirectoryConflict,
)
from cruxible_client.contracts.workspace_layout import WorkspaceError as WorkspaceError
from cruxible_client.contracts.workspace_layout import (
    ensure_workspace_directory as ensure_workspace_directory,
)

if TYPE_CHECKING:
    from cruxible_client.authoring.blocks import ProjectionMarkerError, parse_projection_blocks
    from cruxible_client.authoring.projection_manifests import load_projection_manifests
    from cruxible_client.authoring.selectors import WorkspaceFiles
    from cruxible_client.contracts.declared_blocks import (
        MAX_PROJECTION_CARDS_PER_SOURCE,
        MAX_PROJECTION_COVERAGE_BINDINGS,
        PresentationPolicy,
        PresentationPolicyAny,
        PresentationPolicyNote,
        PresentationPolicyV1,
        ProjectionCoverageBinding,
        ProjectionCoverageObservation,
        projection_manifest_refs,
        projection_processing_policy,
        read_projection_source,
        resolve_projection_manifest_digest,
        upgrade_presentation_policy,
    )

_LAZY_WORKSPACE_EXPORTS: dict[str, tuple[str, str]] = {
    "ProjectionMarkerError": ("cruxible_client.authoring.blocks", "ProjectionMarkerError"),
    "parse_projection_blocks": ("cruxible_client.authoring.blocks", "parse_projection_blocks"),
    "load_projection_manifests": (
        "cruxible_client.authoring.projection_manifests",
        "load_projection_manifests",
    ),
    "WorkspaceFiles": ("cruxible_client.authoring.selectors", "WorkspaceFiles"),
    "MAX_PROJECTION_CARDS_PER_SOURCE": (
        "cruxible_client.contracts.declared_blocks",
        "MAX_PROJECTION_CARDS_PER_SOURCE",
    ),
    "MAX_PROJECTION_COVERAGE_BINDINGS": (
        "cruxible_client.contracts.declared_blocks",
        "MAX_PROJECTION_COVERAGE_BINDINGS",
    ),
    "PresentationPolicy": ("cruxible_client.contracts.declared_blocks", "PresentationPolicy"),
    "PresentationPolicyAny": ("cruxible_client.contracts.declared_blocks", "PresentationPolicyAny"),
    "PresentationPolicyNote": (
        "cruxible_client.contracts.declared_blocks",
        "PresentationPolicyNote",
    ),
    "PresentationPolicyV1": ("cruxible_client.contracts.declared_blocks", "PresentationPolicyV1"),
    "ProjectionCoverageBinding": (
        "cruxible_client.contracts.declared_blocks",
        "ProjectionCoverageBinding",
    ),
    "ProjectionCoverageObservation": (
        "cruxible_client.contracts.declared_blocks",
        "ProjectionCoverageObservation",
    ),
    "projection_manifest_refs": (
        "cruxible_client.contracts.declared_blocks",
        "projection_manifest_refs",
    ),
    "projection_processing_policy": (
        "cruxible_client.contracts.declared_blocks",
        "projection_processing_policy",
    ),
    "read_projection_source": (
        "cruxible_client.contracts.declared_blocks",
        "read_projection_source",
    ),
    "resolve_projection_manifest_digest": (
        "cruxible_client.contracts.declared_blocks",
        "resolve_projection_manifest_digest",
    ),
    "upgrade_presentation_policy": (
        "cruxible_client.contracts.declared_blocks",
        "upgrade_presentation_policy",
    ),
}


def _ensure_ws(*names: str) -> None:
    ns = globals()
    for name in names:
        if name not in ns:
            mod_name, attr_name = _LAZY_WORKSPACE_EXPORTS[name]
            ns[name] = getattr(importlib.import_module(mod_name), attr_name)


def __getattr__(name: str) -> Any:
    target = _LAZY_WORKSPACE_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    value = getattr(importlib.import_module(mod_name), attr_name)
    globals()[name] = value
    return value


def _default_presentation_policy_dict() -> dict[str, Any]:
    return {
        "tag": "playbill-presentation-policy-v2",
        "archival_source_ids": [],
        "projection_advisories": {"claim": False, "procedure": False},
    }


def _has_catalog_file(root: Path, *, include_floor_ledger: bool = False) -> bool:
    try:
        candidates: list[Path] = [workspace_path(root, "files.yaml"), root / "files.yaml"]
        if include_floor_ledger:
            candidates.append(workspace_path(root, "floor/sources/LEDGER"))
    except (OSError, ValueError, CruxibleError):
        return False
    return any(path.is_file() for path in candidates)


def _quick_floor_ledger_paths(root: Path) -> list[str]:
    """Read workspace file display paths directly from ``.cruxible/floor/sources/LEDGER``.

    Uses the shared stdlib ``_floor_ledger`` leaf (no ``selectors``/``source_file``/``yaml``
    imports) so floor-only ``orient --json`` stays within the CLI startup module budget.
    """

    from cruxible_client.authoring._floor_ledger import read_floor_ledger_workspace_sources

    resolved_root = root.expanduser().resolve()
    aliases = _quick_local_root_aliases(resolved_root)
    resolved = read_floor_ledger_workspace_sources(resolved_root, aliases)
    return sorted({display for display, _local in resolved.values()}, key=str.encode)


def _quick_local_root_aliases(root: Path) -> dict[str, Path]:
    resolved_root = root.expanduser().resolve()
    aliases: dict[str, Path] = {"default": resolved_root}
    try:
        local_path = workspace_path(resolved_root, "files.local.yaml")
    except (OSError, ValueError, CruxibleError):
        return aliases
    if not local_path.is_file():
        return aliases
    from cruxible_client.authoring.source_file import load_local_root_aliases

    return load_local_root_aliases(resolved_root)


_FLOOR_MANIFEST_V7_TAG = "playbill-floor-manifest-v7"

_CONFIG_PATH = PurePosixPath(".cruxible/coverage.json")
#: Machine-local files kept out of Git: the client binding, the folder's identity
#: record (a principal ID and a local path), the derived world stub and the file
#: catalog's edit lock.
_EXCLUDE_RULES = (
    b"/.cruxible/coverage.json\n",
    b"/.cruxible/identity.json\n",
    b"/.cruxible/world.pyi\n",
    b"/.cruxible/schema.py\n",
    b"/.cruxible/schema_types.py\n",
    b"/.cruxible/files.local.yaml\n",
    b"/.cruxible/files.yaml.lock\n",
    b"/.cruxible/floor-index.cache.json\n",
    b"/.cruxible/floor/\n",
    b"/.cruxible/inspect/\n",
    b"/.cruxible/.ignore\n",
)
_WORKSPACE_IGNORE_CONTENT = b"floor/\ninspect/\n"
_FLOOR_INDEX_CACHE_PATH = ".cruxible/floor-index.cache.json"
_FLOOR_DOMAIN = FLOOR_FORMAT
_FLOOR_PROFILE_FORMATS = {_FLOOR_DOMAIN}
_WORKSPACE_CONFIG_TAG = "playbill-coverage-workspace-config-v2"
_FLOOR_OUTPUT = {
    "tag": "playbill-floor-output-v1",
    "format": _FLOOR_DOMAIN,
}
_FLOOR_PARTS: tuple[contracts.FloorExportPart, ...] = ("discovery",)


def _floor_output(include: Sequence[str] = ()) -> dict[str, Any]:
    """The floor_output profile: the fixed format, plus any opt-in export parts."""

    parts = sorted(set(include))
    unknown = [part for part in parts if part not in _FLOOR_PARTS]
    if unknown:
        raise WorkspaceError(f"unsupported floor export part(s): {', '.join(unknown)}")
    return {**_FLOOR_OUTPUT, **({"include": parts} if parts else {})}


def _profile_include(output: Mapping[str, Any]) -> tuple[contracts.FloorExportPart, ...]:
    include = output.get("include", [])
    if not isinstance(include, list) or any(item not in _FLOOR_PARTS for item in include):
        raise WorkspaceError("coverage floor_output.include is not a list of export parts")
    if include != sorted(set(include)) or not include and "include" in output:
        raise WorkspaceError("coverage floor_output.include must be sorted and nonempty")
    # Evaluating this type at runtime imports the entire contract catalog on
    # the first configured floor observation, before next even reaches head.
    return cast("tuple[contracts.FloorExportPart, ...]", tuple(include))


_WORKSPACE_CONFIG_FIELDS = frozenset(
    {
        "tag",
        "instance_id",
        "server_url",
        "server_socket",
        "root",
        "floor_output",
    }
)
# The cut Claude Code hook read path rules from coverage.json; the file catalog
# is now the one path-to-source mapping.
_CUT_HOOK_FIELDS = frozenset({"rules", "scan_budget", "max_observed_paths"})
_SECRET_FIELD_FRAGMENTS = ("bearer", "credential", "password", "secret", "token")


class WorkspaceAttachmentError(WorkspaceError):
    """Daemon registration and the requested client workspace disagree."""

    error_code = "cruxible.workspace.registration_disagrees"

    def __init__(
        self,
        *,
        instance_id: str,
        requested_workspace: str,
        registered_workspace: str | None,
    ) -> None:
        self.instance_id = instance_id
        self.requested_workspace = requested_workspace
        self.registered_workspace = registered_workspace
        self.repair_commands = (
            f"cruxible workspace detach --instance-id {instance_id}",
            f"cruxible workspace attach --instance-id {instance_id}",
        )
        super().__init__(
            f"{self.error_code}: host {instance_id!r} is not registered to workspace "
            f"{requested_workspace!r} (registered={registered_workspace!r}); repair: release "
            f"the registered one with `{self.repair_commands[0]}`, then run "
            f"`{self.repair_commands[1]}` from this worktree"
        )


def _contains_secret_field(value: object) -> bool:
    if isinstance(value, Mapping):
        for key, child in value.items():
            normalized = str(key).casefold().replace("-", "_")
            if any(fragment in normalized for fragment in _SECRET_FIELD_FRAGMENTS):
                return True
            if _contains_secret_field(child):
                return True
    elif isinstance(value, list | tuple):
        return any(_contains_secret_field(child) for child in value)
    elif isinstance(value, str):
        try:
            parsed = urlsplit(value)
        except ValueError:
            return False
        return parsed.username is not None or parsed.password is not None
    return False


def _workspace_git_common_dir(workspace: Path) -> Path | None:
    environment = {
        key: os.environ[key]
        for key in ("PATH", "TMPDIR", "TMP", "TEMP", "SYSTEMROOT")
        if key in os.environ
    }
    environment.update(
        {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "LC_ALL": "C",
        }
    )
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(workspace),
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ],
            check=False,
            capture_output=True,
            env=environment,
            text=True,
        )
    except OSError:
        return None
    if result.returncode != 0 or not result.stdout.strip():
        return None
    try:
        return Path(result.stdout.strip()).resolve(strict=True)
    except OSError as exc:
        raise WorkspaceError(f"Git common directory cannot be resolved: {exc}") from exc


def _ensure_workspace_config_ignored(workspace: Path) -> None:
    common_dir = _workspace_git_common_dir(workspace)
    if common_dir is None:
        return
    info_dir = common_dir / "info"
    exclude_path = info_dir / "exclude"
    if info_dir.is_symlink() or exclude_path.is_symlink():
        raise WorkspaceError("Git info/exclude path must not be a symbolic link")
    try:
        info_dir.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(info_dir, _DIRECTORY)
    except OSError as exc:
        raise WorkspaceError(f"Git info/exclude cannot be read: {exc}") from exc
    try:
        try:
            existing = read_regular_file("exclude", dir_fd=descriptor)
        except FileNotFoundError:
            existing = b""
        except OSError as exc:
            raise WorkspaceError(f"Git info/exclude cannot be read: {exc}") from exc
        present = set(existing.splitlines())
        missing = [rule for rule in _EXCLUDE_RULES if rule.rstrip(b"\n") not in present]
        if not missing:
            return
        content = existing
        if content and not content.endswith(b"\n"):
            content += b"\n"
        content += b"".join(missing)
        try:
            try:
                mode = os.stat("exclude", dir_fd=descriptor, follow_symlinks=False).st_mode & 0o777
            except FileNotFoundError:
                mode = 0o644
            # Keep reads, exclusive staging, replacement and directory fsync on
            # this descriptor even if the workspace swaps .git/info meanwhile.
            _write_file(descriptor, "exclude", content, mode=mode, durable=True, preserve_mode=True)
        except (OSError, FloorApplyError) as exc:
            raise WorkspaceError(
                f"Git info/exclude could not be written atomically: {exc}"
            ) from exc
    finally:
        os.close(descriptor)


def _read_workspace_config(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    if path.is_symlink():
        raise WorkspaceError("coverage config must not be a symbolic link")
    try:
        payload: Any = json.loads(read_regular_file(path).decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkspaceError(f"coverage config is invalid: {exc}") from exc
    if not isinstance(payload, dict):
        raise WorkspaceError("coverage config is not an object")
    if _contains_secret_field(payload):
        raise WorkspaceError(
            "coverage config contains a forbidden bearer, credential, password, secret, or "
            "token field"
        )
    unknown = sorted(set(payload).difference(_WORKSPACE_CONFIG_FIELDS))
    if unknown:
        hint = (
            "; path rules are gone: delete them and catalog the files in .cruxible/files.yaml"
            if _CUT_HOOK_FIELDS & set(unknown)
            else ""
        )
        raise WorkspaceError(
            f"coverage config contains unsupported field(s): {', '.join(unknown)}{hint}"
        )
    return payload


def _atomic_write_workspace_config(path: Path, payload: Mapping[str, Any]) -> None:
    if _contains_secret_field(payload):  # defensive: writer inputs are fixed below
        raise WorkspaceError("coverage config writer refuses secret-bearing data")
    content = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    _write_workspace_local(path.parent.parent, _CONFIG_PATH.as_posix(), content, durable=True)


def _planned_workspace_config(
    workspace: str | Path,
    *,
    instance_id: str | None,
    server_url: str | None = None,
    server_socket: str | None = None,
    replace: bool = False,
) -> tuple[Path, dict[str, Any] | None, bool]:
    root = _workspace_root(workspace)
    if instance_id is not None and not instance_id.strip():
        raise WorkspaceError("workspace instance_id must be nonempty")
    transports = [value for value in (server_url, server_socket) if value is not None]
    if len(transports) != 1 or not transports[0].strip():
        raise WorkspaceError("workspace config requires exactly one nonempty transport")
    if _contains_secret_field({"transport": transports[0]}):
        raise WorkspaceError(
            "workspace config refuses URL user information; pass credentials with "
            "CRUXIBLE_SERVER_BEARER_TOKEN"
        )
    path = root / _CONFIG_PATH
    try:
        existing = _read_workspace_config(path)
    except WorkspaceError:
        if not replace:
            raise
        existing = None
    if instance_id is None:
        if existing is not None and not replace:
            raise WorkspaceError(
                f"refusing to overwrite differing workspace config {path}; rerun with --replace"
            )
        return path, None, False
    desired: dict[str, Any] = (
        dict(existing)
        if existing is not None
        and existing.get("tag") in {"playbill-coverage-workspace-config-v1", _WORKSPACE_CONFIG_TAG}
        else {}
    )
    previous_output = (existing or {}).get("floor_output")
    previous_include = (
        previous_output.get("include", []) if isinstance(previous_output, Mapping) else []
    )
    desired.update(
        {
            "tag": _WORKSPACE_CONFIG_TAG,
            "instance_id": instance_id,
            "floor_output": _floor_output(
                previous_include if isinstance(previous_include, list) else ()
            ),
        }
    )
    desired.pop("server_url", None)
    desired.pop("server_socket", None)
    desired["server_url" if server_url is not None else "server_socket"] = (
        server_url if server_url is not None else server_socket
    )
    if existing == desired:
        return path, desired, True
    if existing is not None and not replace:
        raise WorkspaceError(
            f"refusing to overwrite differing workspace config {path}; rerun with --replace"
        )
    return path, desired, False


def validate_workspace_config_write(
    workspace: str | Path,
    *,
    instance_id: str | None,
    server_url: str | None = None,
    server_socket: str | None = None,
    replace: bool = False,
) -> None:
    """Refuse a differing config before a host or init request mutates daemon state."""

    _planned_workspace_config(
        workspace,
        instance_id=instance_id,
        server_url=server_url,
        server_socket=server_socket,
        replace=replace,
    )


def write_workspace_config(
    workspace: str | Path,
    *,
    instance_id: str,
    server_url: str | None = None,
    server_socket: str | None = None,
    replace: bool = False,
) -> Path:
    """Attach one workspace target without ever accepting or persisting a secret."""

    path, desired, current = _planned_workspace_config(
        workspace,
        instance_id=instance_id,
        server_url=server_url,
        server_socket=server_socket,
        replace=replace,
    )
    assert desired is not None
    _ensure_workspace_config_ignored(path.parent.parent)
    if current:
        return path
    _atomic_write_workspace_config(path, desired)
    return path


def record_floor_output(
    workspace: str | Path,
    *,
    instance_id: str,
    server_url: str | None = None,
    server_socket: str | None = None,
    include: Sequence[contracts.FloorExportPart] = (),
    _exclusions_written: bool = False,
) -> Path:
    """Record the fixed floor output and its opt-in parts, keeping safe coverage fields.

    Refresh after an activation exports the parts recorded here. A profile an
    earlier build wrote (the v2 or v3 format) is rewritten to the current one.
    """

    root = _workspace_root(workspace)
    path = root / _CONFIG_PATH
    desired_output = _floor_output(include)
    existing = _read_workspace_config(path)
    if existing is None:
        path, config, _ = _planned_workspace_config(
            root,
            instance_id=instance_id,
            server_url=server_url,
            server_socket=server_socket,
        )
        assert config is not None
        # Local projection output already updated Git via a held directory
        # descriptor. Never reopen that path after it may have been replaced.
        if not _exclusions_written:
            _ensure_workspace_config_ignored(root)
        _atomic_write_workspace_config(path, {**config, "floor_output": desired_output})
        return path
    tag = existing.get("tag")
    if tag not in {
        "playbill-coverage-workspace-config-v1",
        _WORKSPACE_CONFIG_TAG,
    }:
        raise WorkspaceError("coverage config has an unsupported tag")
    output = existing.get("floor_output")
    if output is not None:
        if not isinstance(output, Mapping) or output.get("tag") != "playbill-floor-output-v1":
            raise WorkspaceError("coverage floor_output has an unsupported profile")
        if output == desired_output:
            return path
    desired = dict(existing)
    desired["tag"] = _WORKSPACE_CONFIG_TAG
    desired["floor_output"] = desired_output
    _atomic_write_workspace_config(path, desired)
    return path


def _presentation_policy(
    root: Path,
    *,
    known_source_ids: Sequence[str],
) -> tuple[PresentationPolicy | None, tuple[PresentationPolicyNote, ...]]:
    _ensure_ws("PresentationPolicy", "PresentationPolicyV1", "upgrade_presentation_policy")
    path = workspace_path(root, "presentation-policy.json")
    try:
        if not path.exists():
            return PresentationPolicy(), ()
        resolved = path.resolve(strict=True)
    except OSError:
        return None, ("presentation_policy_unreadable",)
    if not resolved.is_relative_to(root):
        return None, ("presentation_policy_path_escape",)
    try:
        raw = json.loads(read_regular_file(path).decode("utf-8"))
        if isinstance(raw, Mapping) and raw.get("tag") == "playbill-presentation-policy-v2":
            parsed: PresentationPolicyAny = PresentationPolicy.model_validate(raw)
        else:
            parsed = PresentationPolicyV1.model_validate(raw)
        policy = upgrade_presentation_policy(parsed)
    except OSError:
        return None, ("presentation_policy_unreadable",)
    except (ValueError, json.JSONDecodeError):
        return None, ("presentation_policy_malformed",)
    unknown = tuple(
        source_id
        for source_id in policy.archival_source_ids
        if source_id not in set(known_source_ids)
    )
    if unknown:
        return None, ("presentation_policy_unknown_source_id",)
    return policy, ()


def _observe_presentation_policy(
    observation: dict[str, object],
    root: Path,
    *,
    known_source_ids: Sequence[str],
) -> None:
    try:
        policy_path = workspace_path(root, "presentation-policy.json")
        if not policy_path.exists():
            observation["presentation_policy"] = _default_presentation_policy_dict()
            observation["presentation_policy_notes"] = []
            return
    except (OSError, ValueError, CruxibleError):
        pass
    policy, notes = _presentation_policy(root, known_source_ids=known_source_ids)
    observation["presentation_policy"] = None if policy is None else policy.model_dump(mode="json")
    observation["presentation_policy_notes"] = list(notes)


class _FloorClient(Protocol):
    def activate_proposal(
        self, instance_id: str, proposal_id: str
    ) -> contracts.ProposalActivationResult: ...

    def export_floor(
        self,
        instance_id: str,
        *,
        at: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
        include: Sequence[contracts.FloorExportPart] = (),
    ) -> contracts.FloorExport: ...

    def floor_delta(
        self,
        instance_id: str,
        *,
        at: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
        base_generation: int | None = None,
        base_renderer: str | None = None,
    ) -> FloorDelta: ...

    def check_projection_blocks(
        self,
        instance_id: str,
        *,
        request: contracts.ProjectionCheckRequest,
    ) -> contracts.ProjectionCheckResult: ...


class _CoverageClient(Protocol):
    def resolve_coverage(
        self,
        instance_id: str,
        *,
        observations: Sequence[Mapping[str, Any]],
        at: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
        budget: Mapping[str, Any] | None = None,
        scan_budget: Mapping[str, Any] | None = None,
    ) -> contracts.CoverageResult: ...

    def head(self, instance_id: str) -> contracts.Head: ...


def _canonical_json(value: object) -> bytes:
    def normalize(item: object) -> object:
        if item is None or isinstance(item, (bool, int)):
            return item
        if isinstance(item, float):
            raise WorkspaceError("floor manifest contains a floating-point value")
        if isinstance(item, str):
            normalized = unicodedata.normalize("NFC", item)
            if normalized != item:
                raise WorkspaceError("floor manifest text is not NFC-normalized")
            return item
        if isinstance(item, list):
            return [normalize(value) for value in item]
        if isinstance(item, Mapping):
            normalized_map: dict[str, object] = {}
            for key, value in item.items():
                if not isinstance(key, str):
                    raise WorkspaceError("floor manifest keys must be strings")
                normalized_key = unicodedata.normalize("NFC", key)
                if normalized_key in normalized_map:
                    raise WorkspaceError("floor manifest keys collide after NFC")
                normalized_map[normalized_key] = normalize(value)
            return normalized_map
        raise WorkspaceError(f"floor manifest contains unsupported {type(item).__name__}")

    return json.dumps(
        normalize(value),
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _typed_digest(domain: str, payload: Mapping[str, object]) -> str:
    if "tag" in payload:
        raise WorkspaceError("floor digest payload may not supply tag")
    digest = hashlib.sha256(_canonical_json({"tag": domain, **payload})).hexdigest()
    return f"sha256:{digest}"


def _safe_export_path(value: object) -> str:
    if not isinstance(value, str):
        raise WorkspaceError("floor export path is not text")
    path = PurePosixPath(value)
    if not value or path.is_absolute() or path.as_posix() != value or ".." in path.parts:
        raise WorkspaceError(f"floor export path escapes its root: {value}")
    return value


def verified_floor_files(export: contracts.FloorExport) -> dict[str, bytes]:
    """Verify the export envelope, compact manifest, checksums inventory, and bytes."""

    if export.tag != _FLOOR_DOMAIN:
        raise WorkspaceError(f"floor refresh requires floor export {_FLOOR_DOMAIN}")
    manifest = export.manifest
    if manifest.get("tag") != export.tag.replace("export", "manifest"):
        raise WorkspaceError("floor export manifest has an unsupported tag")
    if manifest.get("format") != export.tag:
        raise WorkspaceError("floor export manifest has an unsupported format")
    coordinate = manifest.get("coordinate")
    if coordinate != export.coordinate.model_dump(mode="json"):
        raise WorkspaceError("floor export envelope and manifest coordinates differ")
    file_count = manifest.get("file_count")
    if not isinstance(file_count, int) or isinstance(file_count, bool) or file_count < 0:
        raise WorkspaceError("floor export manifest file_count is invalid")
    checksums_digest = manifest.get("checksums_digest")
    if not isinstance(checksums_digest, str):
        raise WorkspaceError("floor export manifest checksums_digest is invalid")

    decoded: dict[str, bytes] = {}
    for exported_file in export.files:
        path = _safe_export_path(exported_file.path)
        if path in decoded:
            raise WorkspaceError(f"floor export repeats path: {path}")
        try:
            decoded[path] = base64.b64decode(exported_file.content_base64, validate=True)
        except (ValueError, TypeError) as exc:
            raise WorkspaceError("floor export contains invalid base64 bytes") from exc

    if FLOOR_MANIFEST_PATH not in decoded or FLOOR_CHECKSUMS_PATH not in decoded:
        raise WorkspaceError("floor export must include manifest.json and checksums.json")
    try:
        decoded_manifest = json.loads(decoded[FLOOR_MANIFEST_PATH])
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkspaceError("floor export manifest bytes are invalid") from exc
    if decoded_manifest != manifest:
        raise WorkspaceError("floor export manifest bytes differ from the envelope")

    actual_checksums_digest = "sha256:" + hashlib.sha256(decoded[FLOOR_CHECKSUMS_PATH]).hexdigest()
    if actual_checksums_digest != checksums_digest:
        raise WorkspaceError("floor export checksums digest differs from manifest")
    try:
        checksums = json.loads(decoded[FLOOR_CHECKSUMS_PATH])
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkspaceError("floor export checksums bytes are invalid") from exc
    if (
        not isinstance(checksums, Mapping)
        or checksums.get("tag") != "playbill-floor-checksums-v1"
        or checksums.get("format") != export.tag
    ):
        raise WorkspaceError("floor export checksums has an unsupported tag or format")
    inventory = checksums.get("files")
    if not isinstance(inventory, list):
        raise WorkspaceError("floor export checksums inventory is not a list")
    if len(inventory) != file_count:
        raise WorkspaceError("floor export manifest file_count differs from checksums inventory")

    try:
        typed_checksums = FloorChecksums.model_validate(checksums)
        if "renderer" in decoded_manifest:
            typed_manifest = FloorManifest.model_validate(decoded_manifest)
            floor_manifest_state_of(typed_manifest, typed_checksums)
    except ValueError as exc:
        raise WorkspaceError(f"floor export manifest or checksums are invalid: {exc}") from exc

    expected_paths = {FLOOR_MANIFEST_PATH, FLOOR_CHECKSUMS_PATH}
    seen_inventory_paths: set[str] = set()
    for raw_item in inventory:
        if not isinstance(raw_item, Mapping):
            raise WorkspaceError("floor checksums inventory entry is not an object")
        entry_path = _safe_export_path(raw_item.get("path"))
        if entry_path in seen_inventory_paths:
            raise WorkspaceError(f"floor checksums inventory duplicates path: {entry_path}")
        seen_inventory_paths.add(entry_path)
        expected_paths.add(entry_path)
    if set(decoded) != expected_paths:
        raise WorkspaceError("floor export files differ from the checksums inventory")

    for raw_item in inventory:
        assert isinstance(raw_item, Mapping)
        path = _safe_export_path(raw_item.get("path"))
        content = decoded[path]
        byte_length = raw_item.get("byte_length")
        content_digest = raw_item.get("content_digest")
        if not isinstance(byte_length, int) or isinstance(byte_length, bool) or byte_length < 0:
            raise WorkspaceError(f"floor export byte length is invalid for {path}")
        if len(content) != byte_length:
            raise WorkspaceError(f"floor export byte length differs for {path}")
        digest = "sha256:" + hashlib.sha256(content).hexdigest()
        if digest != content_digest:
            raise WorkspaceError(f"floor export content digest differs for {path}")
    expected_floor_digest = _typed_digest(export.tag, {"files": inventory})
    if (
        checksums.get("floor_digest") != expected_floor_digest
        or manifest.get("floor_digest") != expected_floor_digest
    ):
        raise WorkspaceError("floor export root digest differs from its inventory")
    return decoded


def _workspace_root(workspace: str | Path) -> Path:
    return ensure_workspace_directory(Path(workspace).expanduser().resolve())


def _relative_destination(workspace: Path, relative_path: str) -> Path:
    if relative_path != FLOOR_PATH:
        raise WorkspaceError(f"floor output path is fixed at {FLOOR_PATH}")
    destination = workspace / relative_path
    try:
        resolved = destination.resolve()
    except OSError as exc:
        raise WorkspaceError(f"could not resolve configured floor output: {exc}") from exc
    if not resolved.is_relative_to(workspace):
        raise WorkspaceError("configured floor output escapes the workspace root")
    return destination


def configured_floor_output(
    workspace: str | Path,
) -> tuple[str, tuple[contracts.FloorExportPart, ...]] | None:
    """The declared floor path and its opt-in export parts, or ``None`` when unconfigured."""

    root = _workspace_root(workspace)
    config_path = root / _CONFIG_PATH
    if not config_path.exists():
        return None
    try:
        config: Any = json.loads(read_regular_file(config_path).decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkspaceError(f"coverage config is invalid: {exc}") from exc
    if not isinstance(config, Mapping):
        raise WorkspaceError("coverage config is not an object")
    if config.get("tag") != "playbill-coverage-workspace-config-v2":
        return None
    output = config.get("floor_output")
    if output is None:
        return None
    if not isinstance(output, Mapping):
        raise WorkspaceError("coverage floor_output is not an object")
    if "path" in output:
        raise WorkspaceError(
            f"coverage floor_output.path is obsolete; the path is fixed at {FLOOR_PATH}"
        )
    if (
        output.get("tag") != "playbill-floor-output-v1"
        or output.get("format") not in _FLOOR_PROFILE_FORMATS
        or set(output) - {"tag", "format", "include"}
    ):
        raise WorkspaceError(
            "coverage floor_output has an unsupported profile; rewrite it with "
            "`cruxible floor export --force`"
        )
    include = _profile_include(output)
    _relative_destination(root, FLOOR_PATH)
    return FLOOR_PATH, include


def configured_floor_path(workspace: str | Path) -> str | None:
    """Return the declared floor path, or ``None`` when absent/unconfigured."""

    configured = configured_floor_output(workspace)
    return None if configured is None else configured[0]


def _holds_exactly(destination: Path, files: Mapping[str, bytes]) -> bool:
    """Whether `destination` holds exactly these files, byte for byte, and no links."""

    if not destination.is_dir() or destination.is_symlink():
        return False
    observed: set[str] = set()
    for parent, directories, filenames in os.walk(destination, followlinks=False):
        if any((Path(parent) / name).is_symlink() for name in directories):
            return False
        for name in filenames:
            source = Path(parent) / name
            relative = source.relative_to(destination).as_posix()
            if relative in FLOOR_LOCAL_PATHS:
                # Client-written from workspace bindings; never daemon bytes.
                continue
            observed.add(relative)
            if source.is_symlink() or relative not in files:
                return False
            try:
                if read_regular_file(source, max_bytes=len(files[relative]) + 1) != files[relative]:
                    return False
            except OSError:
                return False
    return observed == set(files)


def _replace_exact(destination: Path, files: Mapping[str, bytes], *, root: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not destination.parent.resolve().is_relative_to(root):
        raise WorkspaceError("configured floor output parent escapes the workspace root")
    # Verify bytes, not just the manifest: a locally edited derived file must
    # be repaired even when the accepted coordinate has not moved. Never
    # reuse symlinks or share writable inodes with the previous installation.
    if _holds_exactly(destination, files):
        return
    stage = Path(
        tempfile.mkdtemp(prefix=f".{destination.name}.cruxible-floor-", dir=destination.parent)
    )
    backup = destination.parent / f".{destination.name}.cruxible-backup-{secrets.token_hex(8)}"
    moved_old = False
    installed = False
    try:
        stage_root = stage.resolve()
        for path, content in files.items():
            target = (stage / path).resolve()
            if not target.is_relative_to(stage_root):  # pragma: no cover - prevalidated
                raise WorkspaceError(f"floor export path escapes its stage: {path}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        if destination.exists() or destination.is_symlink():
            destination.rename(backup)
            moved_old = True
        stage.rename(destination)
        installed = True
    except Exception:
        if moved_old and not (destination.exists() or destination.is_symlink()):
            backup.rename(destination)
            moved_old = False
        raise
    finally:
        if stage.exists():
            shutil.rmtree(stage)
        if installed and moved_old and backup.exists():
            if backup.is_dir() and not backup.is_symlink():
                shutil.rmtree(backup)
            else:
                backup.unlink()


def materialize_floor(
    workspace: str | Path,
    *,
    export: contracts.FloorExport,
    force: bool = True,
) -> contracts.WorkspaceFloorWriteResult:
    """Verify and exactly replace one workspace-relative floor directory."""

    root = _workspace_root(workspace)
    relative_path = FLOOR_PATH
    destination = _relative_destination(root, relative_path)
    files = verified_floor_files(export)
    occupied = destination.exists() and any(destination.iterdir()) and not force
    # A floor of another format (a format bump) is this writer's own floor and
    # is replaced whole; anything else non-empty is the caller's and refused.
    replaceable = holds_floor_of_another_format(destination, str(export.manifest.get("format")))
    if occupied and not _holds_exactly(destination, files) and not replaceable:
        raise WorkspaceError(
            f"refusing to write the floor into a non-empty directory: {destination}"
        )
    if occupied and _holds_exactly(destination, files):
        # Already exactly this floor (as it is right after an activation's
        # refresh): nothing to write, and nothing of the caller's is at risk.
        write_projection_index(root)
        return contracts.WorkspaceFloorWriteResult(
            status="unchanged",
            path=relative_path,
            destination=str(destination),
            floor_digest=str(export.manifest["floor_digest"]),
            coordinate=export.coordinate,
            file_count=len(export.files),
        )
    _replace_exact(destination, files, root=root)
    write_projection_index(root)
    return contracts.WorkspaceFloorWriteResult(
        path=relative_path,
        destination=str(destination),
        floor_digest=str(export.manifest["floor_digest"]),
        coordinate=export.coordinate,
        file_count=len(export.files),
    )


PROJECTIONS_INDEX_PATH = "projections/INDEX"
SOURCES_INDEX_PATH = "sources/INDEX"
_SOURCES_LEDGER_PATH = "sources/LEDGER"


def _sources_ledger(floor: Path) -> tuple[str, list[list[str]]] | None:
    """The floor's ``sources/LEDGER``: its header and its five-cell rows."""

    anchor = os.open(floor.anchor, _DIRECTORY)
    try:
        with _directory(anchor, (*floor.parts[1:], "sources"), create=False) as directory:
            if directory is None:
                return None
            text = _read_at(directory, "LEDGER").decode("utf-8")
    except FloorApplyError as exc:
        raise WorkspaceError(f"{_SOURCES_LEDGER_PATH} could not be read: {exc}") from exc
    except (OSError, UnicodeDecodeError):
        return None
    finally:
        os.close(anchor)
    header = ""
    rows: list[list[str]] = []
    for line in text.splitlines():
        if line.startswith("#"):
            header = header or line
            continue
        cells = line.split("\t")
        if len(cells) == 5 and cells[4].isdigit():
            rows.append(cells)
    return header, rows


def _sources_generations(rows: Sequence[Sequence[str]]) -> dict[str, str]:
    """Each source, and each Document ref a source lives at, to the generation it last changed."""

    generations: dict[str, str] = {}
    for source, _contracts, locator, _citing, changed in rows:
        for key in (source, locator) if locator.startswith("Document:") else (source,):
            known = generations.get(key)
            if known is None or int(changed) > int(known):
                generations[key] = changed
    return generations


def _workspace_locators(root: Path, sources: WorkspaceFiles | None) -> dict[str, str]:
    """Each catalog file name and ``Document:<id>`` to its workspace path.

    A path outside the workspace stays absolute; a bound file that does not
    exist is marked ``(missing)``, which ``next`` reports for repair.
    """

    found: dict[str, str] = {}
    for entry in () if sources is None else sources.file_entries:
        try:
            path = sources.path_for_file(entry.name) if sources is not None else None
        except (OSError, ValueError, CruxibleError):
            path = None
        if path is None:
            shown = entry.locator
            missing = False
        else:
            shown = path.relative_to(root).as_posix() if path.is_relative_to(root) else str(path)
            missing = not path.is_file()
        located = f"{shown} (missing)" if missing else shown
        found.setdefault(entry.name, located)
        if entry.document_id is not None:
            found.setdefault(f"Document:{entry.document_id}", located)
    return found


def _write_workspace_local(
    workspace: Path,
    relative: str,
    content: bytes,
    *,
    durable: bool = False,
    only_if_changed: bool = False,
) -> None:
    """Anchor the workspace and every output component without following links.

    Keep directory creation, staging and replacement on floor_apply's held
    descriptors: a workspace process swapping a parent must not redirect a
    local join or coverage profile outside the workspace.
    """

    ensure_workspace_directory(workspace)
    anchor = os.open(workspace.anchor, _DIRECTORY)
    try:
        with _directory(anchor, workspace.parts[1:], create=True) as directory:
            assert directory is not None
            if only_if_changed:
                parts = PurePosixPath(relative).parts
                with _directory(directory, parts[:-1], create=True) as parent:
                    assert parent is not None
                    try:
                        if _read_at(parent, parts[-1], max_bytes=len(content) + 1) == content:
                            return
                    except FileNotFoundError:
                        pass
                    _write_file(parent, parts[-1], content, mode=0o600, durable=durable)
            else:
                _write_file(directory, relative, content, mode=0o600, durable=durable)
    except (OSError, FloorApplyError) as exc:
        raise WorkspaceError(f"{relative} could not be written atomically: {exc}") from exc
    finally:
        os.close(anchor)


def _write_floor_local(workspace: Path, relative: str, text: str) -> None:
    """Write one client-owned floor file, leaving it untouched when its bytes hold."""

    _write_workspace_local(
        workspace, f"{FLOOR_PATH}/{relative}", text.encode("utf-8"), only_if_changed=True
    )


def _rendered_blocks(root: Path, content: bytes) -> list[tuple[str, str]]:
    """Each compact projection block in ``content``: its ref and declared generation."""

    _ensure_ws("projection_manifest_refs", "resolve_projection_manifest_digest")
    directory = workspace_path(root, "manifests")
    blocks: list[tuple[str, str]] = []
    try:
        refs = projection_manifest_refs(content)
    except (CruxibleError, ValueError):
        return blocks
    for ref in refs:
        try:
            digest = (
                ref
                if ref.startswith("sha256:")
                else resolve_projection_manifest_digest(
                    ref, ("sha256:" + path.stem for path in directory.glob(ref + "*.json"))
                )
            )
            manifest = json.loads(
                read_regular_file(directory / (digest.removeprefix("sha256:") + ".json")).decode(
                    "utf-8"
                )
            )
        except (CruxibleError, OSError, ValueError):
            continue
        if not isinstance(manifest, Mapping):
            continue
        source_id, block_id = manifest.get("source_id"), manifest.get("block_id")
        generation = manifest.get("declared_generation")
        if isinstance(source_id, str) and isinstance(block_id, str):
            blocks.append(
                (f"{source_id}#{block_id}", str(generation) if isinstance(generation, int) else "-")
            )
    return blocks


def write_projection_index(workspace: str | Path) -> int | None:
    """Join the floor's ledger-pure sources with this workspace's bindings.

    Writes local files outside the coordinate-pure manifest whichever workspace
    writer applies it:

    - ``.gitignore``: ``*`` to ignore every floor file in Git, including itself;

    - ``.ignore``: un-ignore ``*.yaml``, ``INDEX``, and ``README.md`` for
      ripgrep so ``rg .cruxible/floor`` searches governed state out of the box
      without changing Git status, while excluding ``*.txt`` raw sidecars,
      ``checksums.json``, and ``changes/*.json``;

    - ``sources/INDEX``: ``sources/LEDGER`` with each source's locator replaced
      by the workspace path its catalog entry (by source name, or by the
      Document it lives at) binds it to; a source the catalog does not bind
      keeps its ledger locator;
    - ``projections/INDEX``: one line per workspace file bound to accepted
      state -- a Document body, an evidence source, or a rendered projection
      block -- with its role, the ref it is bound to, and the generation that
      ref last changed. A bound file that does not exist is left out; ``next``
      reports it for repair.

    Each INDEX file is rewritten only when its bytes change, so a refresh that
    moved nothing the workspace binds writes nothing here.

    Returns the number of ``projections/INDEX`` lines, or ``None`` when there
    is no v5 floor.
    """

    # Keep the supplied workspace path for no-follow output traversal. Resolving
    # it again must not bless a replacement symlink after a caller's check.
    _ensure_ws("WorkspaceFiles", "read_projection_source")
    output_root = Path(workspace).expanduser().absolute()
    root = _workspace_root(workspace)
    floor = _relative_destination(root, FLOOR_PATH)
    if not floor.is_dir():
        return None
    _write_workspace_local(
        output_root,
        ".cruxible/.ignore",
        _WORKSPACE_IGNORE_CONTENT,
        only_if_changed=True,
    )
    _write_workspace_local(output_root, f"{FLOOR_PATH}/.gitignore", b"*\n", only_if_changed=True)
    _write_workspace_local(
        output_root,
        f"{FLOOR_PATH}/.ignore",
        b"*\n!*/\n!*.yaml\n!INDEX\n!README.md\n",
        only_if_changed=True,
    )
    _ensure_workspace_config_ignored(root)
    ledger = _sources_ledger(floor)
    if ledger is None:
        return None
    ledger_header, ledger_rows = ledger
    generations = _sources_generations(ledger_rows)
    from cruxible_client.authoring.source_file import (
        load_local_root_aliases,
        resolve_workspace_source_path,
    )

    try:
        sources: WorkspaceFiles | None = WorkspaceFiles(root)
    except (OSError, ValueError, CruxibleError):
        sources = None
    locators = _workspace_locators(root, sources)
    local_aliases = load_local_root_aliases(root)

    def _join_locator(source_name: str, ledger_locator: str) -> str:
        if ledger_locator.startswith("workspace:"):
            parts = ledger_locator.split(":", 2)
            if len(parts) == 3:
                root_name, rel_path = parts[1], parts[2]
                if root_name == "default":
                    return rel_path
                resolved = resolve_workspace_source_path(
                    root, root=root_name, path=rel_path, aliases=local_aliases
                )
                if resolved is not None:
                    return str(resolved)
                return ledger_locator
        return locators.get(source_name) or locators.get(ledger_locator) or ledger_locator

    joined = [
        [source, contracts_cell, _join_locator(source, locator), *rest]
        for source, contracts_cell, locator, *rest in ledger_rows
    ]
    stamp = ledger_header.rsplit("  ", 1)[-1]
    sources_header = (
        f"# sources INDEX  {len(joined)} sources  columns: source, contracts, locator, "
        f"citing claims, changed gen  {stamp}  (locators joined from the local "
        "workspace catalog)"
    )
    _write_floor_local(
        output_root,
        SOURCES_INDEX_PATH,
        "".join(f"{line}\n" for line in (sources_header, *("\t".join(row) for row in joined))),
    )
    cache_path = workspace_path(root, "floor-index.cache.json")
    block_cache: dict[str, list[Any]] = {}
    if cache_path.is_file():
        try:
            loaded_cache = json.loads(read_regular_file(cache_path).decode("utf-8"))
            if isinstance(loaded_cache, dict):
                block_cache = {
                    str(k): v
                    for k, v in loaded_cache.items()
                    if isinstance(k, str) and isinstance(v, list) and len(v) == 3
                }
        except (OSError, ValueError):
            block_cache = {}
    cache_dirty = False
    scanned_paths: set[str] = set()
    blocks_by_path: dict[str, tuple[tuple[str, str], ...]] = {}

    def _blocks_for(resolved_path: Path, relative_key: str) -> tuple[tuple[str, str], ...]:
        nonlocal cache_dirty
        existing = blocks_by_path.get(relative_key)
        if existing is not None:
            return existing
        scanned_paths.add(relative_key)
        try:
            st = resolved_path.stat()
        except OSError:
            blocks_by_path[relative_key] = ()
            return ()
        entry = block_cache.get(relative_key)
        if (
            entry is not None
            and entry[0] == st.st_mtime_ns
            and entry[1] == st.st_size
            and isinstance(entry[2], list)
        ):
            parsed = tuple(
                (str(item[0]), str(item[1]))
                for item in entry[2]
                if isinstance(item, list) and len(item) == 2
            )
            blocks_by_path[relative_key] = parsed
            return parsed
        try:
            content = read_projection_source(resolved_path)
        except (OSError, ValueError, CruxibleError):
            blocks_by_path[relative_key] = ()
            return ()
        found = tuple(_rendered_blocks(root, content))
        block_cache[relative_key] = [
            st.st_mtime_ns,
            st.st_size,
            [[ref, gen] for ref, gen in found],
        ]
        cache_dirty = True
        blocks_by_path[relative_key] = found
        return found

    rows: list[tuple[str, str, str, str]] = []
    seen_evidence_sources: set[str] = set()
    for source, _contracts_cell, locator, *_rest in ledger_rows:
        if not locator.startswith("workspace:"):
            continue
        parts = locator.split(":", 2)
        if len(parts) != 3 or parts[1] != "default":
            continue
        resolved = resolve_workspace_source_path(
            root, root="default", path=parts[2], aliases=local_aliases
        )
        if resolved is None or not resolved.is_file() or not resolved.is_relative_to(root):
            continue
        relative = resolved.relative_to(root).as_posix()
        if source in generations:
            rows.append((relative, "evidence-source", source, generations[source]))
            seen_evidence_sources.add(source)
        rows.extend(
            (relative, "rendered-block", ref, generation)
            for ref, generation in _blocks_for(resolved, relative)
        )
    for entry in () if sources is None else sources.file_entries:
        try:
            path = sources.path_for_file(entry.name) if sources is not None else None
        except (OSError, ValueError, CruxibleError):
            continue
        if path is None or not path.is_file() or not path.is_relative_to(root):
            continue
        relative = path.relative_to(root).as_posix()
        document = None if entry.document_id is None else f"Document:{entry.document_id}"
        if document is not None and document in generations:
            rows.append((relative, "document-body", document, generations[document]))
        if entry.name in generations and entry.name not in seen_evidence_sources:
            rows.append((relative, "evidence-source", entry.name, generations[entry.name]))
        rows.extend(
            (relative, "rendered-block", ref, generation)
            for ref, generation in _blocks_for(path, relative)
        )
    stale_keys = [k for k in block_cache if k not in scanned_paths]
    if stale_keys:
        for k in stale_keys:
            del block_cache[k]
        cache_dirty = True
    if cache_dirty and workspace_path(root).is_dir():
        try:
            _write_workspace_local(
                output_root,
                _FLOOR_INDEX_CACHE_PATH,
                json.dumps(block_cache, sort_keys=True, separators=(",", ":")).encode("utf-8"),
                only_if_changed=True,
            )
        except (OSError, WorkspaceError, FloorApplyError):
            pass
    rows = sorted(set(rows), key=lambda row: tuple(cell.encode() for cell in row))
    header = (
        f"# projections INDEX  {len(rows)} bindings  columns: workspace path, role, "
        "bound ref, changed gen  (written from the local workspace)"
    )
    _write_floor_local(
        output_root,
        PROJECTIONS_INDEX_PATH,
        "".join(f"{line}\n" for line in (header, *("\t".join(row) for row in rows))),
    )
    return len(rows)


def floor_export_parts(
    include: Sequence[contracts.FloorExportPart],
) -> dict[str, Any]:
    """Keyword arguments naming opt-in parts, empty for the default floor.

    A client that predates opt-in parts is only ever asked for the default.
    """

    return {"include": tuple(sorted(set(include)))} if include else {}


FloorDeltaFetch = Callable[[int | None, str | None], FloorDelta]


_FLOOR_FORMAT_RE = re.compile(r"playbill-floor-export-v\d+")


def holds_floor_of_another_format(directory: Path, current_format: str) -> bool:
    """Whether ``directory`` holds a floor whose manifest names another floor format.

    A floor written before a format bump fails the current manifest model, but
    it is still the floor this writer owns, so a refresh replaces it whole. A
    floor of the same format that does not verify is still refused without force.
    """

    try:
        raw = json.loads(read_regular_file(directory / FLOOR_MANIFEST_PATH, max_bytes=16 << 20))
    except (OSError, ValueError):
        return False
    form = raw.get("format") if isinstance(raw, dict) else None
    return (
        isinstance(form, str)
        and _FLOOR_FORMAT_RE.fullmatch(form) is not None
        and form != current_format
    )


def sync_floor_directory(
    fetch_delta: FloorDeltaFetch,
    floor_dir: Path,
    *,
    allow_full_fallback: bool = True,
) -> tuple[FloorDelta, FloorApplyResult]:
    """Bring ``floor_dir`` to the daemon's answer through the one shared apply.

    Sends the generation and renderer of the floor the directory holds, so the
    answer is a delta; a directory that turns out not to hold that base gets
    the whole floor on a second ask unless ``allow_full_fallback`` is false
    (used when recovering an interrupted commit candidate without ``force``).
    """

    local = read_floor_manifest(floor_dir)
    if local is None:
        local = read_floor_manifest_header(floor_dir)
    delta = fetch_delta(
        None if local is None else local.generation,
        None if local is None else local.renderer,
    )
    result = apply_floor_delta(floor_dir, delta)
    if result.status == "base_mismatch":
        if not allow_full_fallback:
            raise WorkspaceError(
                f"refusing to write the floor into a non-empty directory: {floor_dir}"
            )
        delta = fetch_delta(None, None)
        result = apply_floor_delta(floor_dir, delta)
    if result.status == "base_mismatch":  # pragma: no cover - a full floor names no base
        raise WorkspaceError("a full floor could not be applied")
    return delta, result


class _FloorDeliveryClient(Protocol):
    socket_path: str | None

    def host_workspace_registration(
        self, instance_id: str, *, workspace_root: str | None = None
    ) -> contracts.HostWorkspaceRegistration: ...

    def deliver_floor_now(
        self,
        instance_id: str,
        *,
        include: tuple[contracts.FloorExportPart, ...] = (),
        at: contracts.AcceptedCoordinate | None = None,
    ) -> contracts.FloorDeliveryResult: ...


def daemon_floor_delivery(
    client: _FloorDeliveryClient,
    instance_id: str,
    workspace: str | Path,
    *,
    include: tuple[contracts.FloorExportPart, ...] = (),
    at: contracts.AcceptedCoordinate | None = None,
) -> contracts.FloorDeliveryResult | None:
    """A daemon delivering this exact workspace's floor is its only writer.

    Over the local socket the daemon writes now. Over TCP it cannot be asked
    to, and a client write would be a second writer, so the export refuses;
    a workspace the daemon does not deliver is written by the client.
    """

    root = _workspace_root(workspace)
    registration = client.host_workspace_registration(instance_id, workspace_root=str(root))
    if not registration.floor_delivery:
        return None
    if getattr(client, "socket_path", None) is None:
        if registration.delivers_here:
            raise WorkspaceError(
                "the daemon delivers this workspace's floor and is its only writer; it "
                "refreshes after every accepted generation. Export over the local "
                "--server-socket to deliver now, or run cruxible floor delivery off "
                "to write the floor from this client."
            )
        return None
    if registration.workspace_path is None or Path(registration.workspace_path).resolve() != root:
        raise WorkspaceError("Daemon delivery is bound to another workspace")
    if include or at is not None:
        return client.deliver_floor_now(instance_id, include=include, at=at)
    return client.deliver_floor_now(instance_id)


def write_projection_index_for_delta(
    workspace: str | Path, *, delta: FloorDelta, applied: FloorApplyResult
) -> int | None:
    """Refresh `sources/INDEX` and `projections/INDEX` using the stat-keyed rendered-block cache.

    Reconciles deleted or edited local files even on unchanged floor deltas while reading
    file bytes only for files whose `(mtime_ns, size)` changed (0 reads on idle deltas,
    1 read on a single-file locator change).
    """

    del delta, applied
    return write_projection_index(workspace)


def write_workspace_floor_delta(
    fetch_delta: FloorDeltaFetch,
    *,
    instance_id: str,
    workspace: str | Path,
    force: bool = True,
    server_url: str | None = None,
    server_socket: str | None = None,
    delivery: Callable[[], contracts.FloorDeliveryResult | None] | None = None,
) -> tuple[FloorDelta, contracts.WorkspaceFloorWriteResult]:
    """Write the default floor through the shared apply and record its refresh profile.

    The CLI and MCP write path for a floor without opt-in parts: it asks for a
    delta from the floor already there, so an up-to-date floor costs nothing.
    A non-empty directory that holds no floor is replaced only with ``force``.
    """

    root = _workspace_root(workspace)
    destination = _relative_destination(root, FLOOR_PATH)
    non_empty = destination.is_dir() and any(destination.iterdir())
    verified_floor = read_floor_manifest(destination) is not None if non_empty else False
    other_format = (
        holds_floor_of_another_format(destination, FLOOR_FORMAT)
        if non_empty and not verified_floor
        else False
    )
    interrupted_candidate = (
        read_floor_manifest_header(destination) is not None
        if non_empty and not verified_floor and not other_format
        else False
    )
    if (
        not force
        and non_empty
        and not verified_floor
        and not other_format
        and not interrupted_candidate
    ):
        raise WorkspaceError(
            f"refusing to write the floor into a non-empty directory: {destination}"
        )
    allow_full_fallback = force or not non_empty or verified_floor or other_format
    delivered = None if delivery is None else delivery()
    if delivered is None:
        delta, applied = sync_floor_directory(
            fetch_delta, destination, allow_full_fallback=allow_full_fallback
        )
        write_projection_index_for_delta(root, delta=delta, applied=applied)
        assert applied.floor_digest is not None
        written = contracts.WorkspaceFloorWriteResult(
            status="unchanged" if applied.status == "unchanged" else "written",
            path=FLOOR_PATH,
            destination=str(destination),
            floor_digest=applied.floor_digest,
            coordinate=contracts.AcceptedCoordinate.model_validate(
                delta.head.coordinate().model_dump(mode="json")
            ),
            file_count=applied.file_count + 2,
        )
    else:
        delta, written = delivered.delta, delivered.written
    if (root / _CONFIG_PATH).exists() or server_url is not None or server_socket is not None:
        record_floor_output(
            workspace,
            _exclusions_written=delivered is None,
            instance_id=instance_id,
            server_url=server_url,
            server_socket=server_socket,
        )
    return delta, written


def write_workspace_floor(
    export_floor: Callable[[], contracts.FloorExport],
    *,
    instance_id: str,
    workspace: str | Path,
    include: Sequence[contracts.FloorExportPart] = (),
    force: bool = True,
    server_url: str | None = None,
    server_socket: str | None = None,
    delivery: Callable[[], contracts.FloorDeliveryResult | None] | None = None,
) -> tuple[contracts.FloorExport, contracts.WorkspaceFloorWriteResult]:
    """Write an exported floor into the workspace and record its refresh profile.

    The one write path every surface (CLI, MCP) takes, so a floor written with
    opt-in parts is refreshed with the same parts after an activation.
    ``export_floor`` exports exactly ``include`` (see ``floor_export_parts``).
    The profile is recorded into an existing coverage config, or a new one
    naming the given transport; with neither, there is no daemon to name and
    nothing is recorded.
    """

    delivered = None if delivery is None else delivery()
    if delivered is None:
        export = export_floor()
        written = materialize_floor(workspace, export=export, force=force)
    else:
        if delivered.export is None:
            raise WorkspaceError("daemon delivery omitted the requested full export")
        export, written = delivered.export, delivered.written
    if (
        (_workspace_root(workspace) / _CONFIG_PATH).exists()
        or server_url is not None
        or server_socket is not None
    ):
        record_floor_output(
            workspace,
            _exclusions_written=delivered is None,
            instance_id=instance_id,
            server_url=server_url,
            server_socket=server_socket,
            include=include,
        )
    return export, written


def _verify_v7_checksums_binding(floor_dir: Path, manifest: Mapping[str, Any]) -> None:
    """Verify a v7 floor manifest's ``checksums.json`` exists, parses, and matches its digest."""

    checksums_digest = manifest.get("checksums_digest")
    if not isinstance(checksums_digest, str):
        raise ValueError("floor manifest checksums_digest is missing")
    checksums_bytes = read_regular_file(floor_dir / FLOOR_CHECKSUMS_PATH)
    actual = "sha256:" + hashlib.sha256(checksums_bytes).hexdigest()
    if actual != checksums_digest:
        raise ValueError("floor checksums digest differs from manifest")
    checksums = FloorChecksums.model_validate(json.loads(checksums_bytes))
    if checksums.floor_digest != manifest.get("floor_digest"):
        raise ValueError("floor checksums root digest differs from manifest")
    file_count = manifest.get("file_count")
    if isinstance(file_count, int) and not isinstance(file_count, bool):
        if len(checksums.files) != file_count:
            raise ValueError("floor checksums file_count differs from manifest")


def inspect_workspace_floor(
    workspace: str | Path,
    *,
    current_coordinate: contracts.AcceptedCoordinate | None,
) -> contracts.WorkspaceFloorStatus:
    """Compare the installed configured floor with a daemon coordinate."""

    root = _workspace_root(workspace)
    try:
        relative_path = configured_floor_path(root)
    except WorkspaceError as exc:
        return contracts.WorkspaceFloorStatus(status="invalid", message=str(exc))
    if relative_path is None:
        return contracts.WorkspaceFloorStatus(
            status="not_configured", current_coordinate=current_coordinate
        )
    destination = _relative_destination(root, relative_path)
    manifest_path = destination / "manifest.json"
    if not manifest_path.is_file():
        return contracts.WorkspaceFloorStatus(
            status="missing",
            path=relative_path,
            destination=str(destination),
            current_coordinate=current_coordinate,
        )
    try:
        manifest = json.loads(read_regular_file(manifest_path).decode("utf-8"))
        if isinstance(manifest, Mapping) and (
            manifest.get("tag") == _FLOOR_MANIFEST_V7_TAG or manifest.get("format") == FLOOR_FORMAT
        ):
            _verify_v7_checksums_binding(destination, manifest)
        installed = contracts.AcceptedCoordinate.model_validate(manifest["coordinate"])
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return contracts.WorkspaceFloorStatus(
            status="invalid",
            path=relative_path,
            destination=str(destination),
            current_coordinate=current_coordinate,
            message=str(exc),
        )
    status: Literal["current", "stale"]
    if current_coordinate is not None and installed == current_coordinate:
        status = "current"
    else:
        status = "stale"
    return contracts.WorkspaceFloorStatus(
        status=status,
        path=relative_path,
        destination=str(destination),
        installed_coordinate=installed,
        current_coordinate=current_coordinate,
    )


def workspace_floor_freshness(
    workspace: str | Path,
    orientation: contracts.OrientResult,
) -> contracts.OrientResult:
    """``orientation`` with ``floor`` set when the workspace holds this instance's floor.

    Cheap by construction: it reads the floor's manifest (its coordinate and
    generation), never re-exports, and
    leaves ``orientation`` as it is when there is no readable floor, or when the
    workspace's coverage config names another instance.
    """

    if workspace_directory_conflict(Path(workspace).expanduser().resolve()) is not None:
        return orientation
    root = _workspace_root(workspace)
    floor = root / FLOOR_PATH
    try:
        manifest = json.loads(read_regular_file(floor / "manifest.json").decode("utf-8"))
        if isinstance(manifest, Mapping) and (
            manifest.get("tag") == _FLOOR_MANIFEST_V7_TAG or manifest.get("format") == FLOOR_FORMAT
        ):
            _verify_v7_checksums_binding(floor, manifest)
        at = manifest["coordinate"]["git_oid"]
        if not isinstance(at, str):
            return orientation
        config = _read_workspace_config(root / _CONFIG_PATH)
    except (OSError, KeyError, TypeError, ValueError):
        return orientation
    if config is not None and config.get("instance_id") not in (None, orientation.instance):
        return orientation
    behind: int | None = None
    if at == orientation.coordinate.git_oid:
        behind = 0
    else:
        generation = manifest.get("generation")
        if isinstance(generation, int) and not isinstance(generation, bool):
            behind = max(0, orientation.generation - generation)
    return orientation.model_copy(
        update={"floor": contracts.OrientFloor(at=at, generations_behind=behind)}
    )


def workspace_catalog_files(
    workspace: str | Path,
    orientation: contracts.OrientResult,
) -> contracts.OrientResult:
    """``orientation`` with ``workspace_files`` set on the default map: the catalog's files.

    One catalog parse (cached by its revision); no file is opened. Leaves
    ``orientation`` as it is for a kind or section read, and when the
    workspace has no readable catalog or catalogues nothing.
    """

    from cruxible_client.authoring.selectors import catalog_file_paths
    from cruxible_client.contracts.orient import ORIENT_WORKSPACE_FILES

    if orientation.kinds is None or orientation.section is not None:
        return orientation
    if workspace_directory_conflict(Path(workspace).expanduser().resolve()) is not None:
        return orientation
    paths = sorted(set(catalog_file_paths(_workspace_root(workspace)).values()), key=str.encode)
    if not paths:
        return orientation
    return orientation.model_copy(
        update={
            "workspace_files": contracts.OrientWorkspaceFiles(
                total=len(paths), paths=tuple(paths[:ORIENT_WORKSPACE_FILES])
            )
        }
    )


def workspace_vocabulary_at(workspace: str | Path) -> str | None:
    """The Git OID to send as orient's ``vocabulary_at``: the vocabulary file's baseline.

    None when the workspace has no vocabulary file or its header cannot be read
    (``workspace_vocabulary_freshness`` then marks it invalid).
    """

    root = Path(workspace).expanduser().resolve()
    if workspace_directory_conflict(root) is not None or not (root / VOCABULARY_FILE_PATH).exists():
        return None
    from cruxible_client.authoring.vocabulary_file import workspace_vocabulary_baseline

    baseline = workspace_vocabulary_baseline(workspace)
    return baseline if isinstance(baseline, str) else None


def workspace_vocabulary_freshness(
    workspace: str | Path,
    orientation: contracts.OrientResult,
) -> contracts.OrientResult:
    """``orientation`` with ``vocabulary_file`` marked invalid when the file's header is unreadable.

    A readable header was sent as ``vocabulary_at`` and the daemon answered for
    it; this reads only the header lines.
    """

    if orientation.vocabulary_file is not None:
        return orientation
    root = Path(workspace).expanduser().resolve()
    if workspace_directory_conflict(root) is not None or not (root / VOCABULARY_FILE_PATH).exists():
        return orientation
    from cruxible_client.authoring.vocabulary_file import workspace_vocabulary_baseline

    if workspace_vocabulary_baseline(workspace) is not False:
        return orientation
    return orientation.model_copy(
        update={"vocabulary_file": contracts.OrientVocabularyFile(at=None, state="invalid")}
    )


def enrich_orient_payload_dict(workspace: str | Path, payload: dict[str, Any]) -> dict[str, Any]:
    """Apply floor, vocabulary, and catalog freshness directly onto a JSON orient dict."""

    resolved = Path(workspace).expanduser().resolve()
    if workspace_directory_conflict(resolved) is not None:
        return payload
    root = _workspace_root(workspace)
    result = dict(payload)

    floor = root / FLOOR_PATH
    try:
        manifest = json.loads(read_regular_file(floor / "manifest.json").decode("utf-8"))
        if isinstance(manifest, Mapping) and (
            manifest.get("tag") == _FLOOR_MANIFEST_V7_TAG or manifest.get("format") == FLOOR_FORMAT
        ):
            _verify_v7_checksums_binding(floor, manifest)
        at = manifest["coordinate"]["git_oid"]
        config = _read_workspace_config(root / _CONFIG_PATH)
        if isinstance(at, str) and (
            config is None or config.get("instance_id") in (None, result.get("instance"))
        ):
            behind: int | None = None
            coord = result.get("coordinate")
            if isinstance(coord, Mapping) and at == coord.get("git_oid"):
                behind = 0
            else:
                gen = manifest.get("generation")
                cur_gen = result.get("generation")
                if (
                    isinstance(gen, int)
                    and not isinstance(gen, bool)
                    and isinstance(cur_gen, int)
                    and not isinstance(cur_gen, bool)
                ):
                    behind = max(0, cur_gen - gen)
            floor_entry: dict[str, Any] = {"at": at, "generations_behind": behind}
            result["floor"] = floor_entry
    except (OSError, KeyError, TypeError, ValueError):
        pass

    if result.get("vocabulary_file") is None and (root / VOCABULARY_FILE_PATH).exists():
        from cruxible_client.authoring.vocabulary_file import workspace_vocabulary_baseline

        if workspace_vocabulary_baseline(workspace) is False:
            result["vocabulary_file"] = {"at": None, "state": "invalid"}

    if result.get("kinds") is not None and result.get("section") is None:
        if _has_catalog_file(root):
            from cruxible_client.authoring.selectors import catalog_file_paths
            from cruxible_client.contracts.orient import ORIENT_WORKSPACE_FILES

            paths = sorted(set(catalog_file_paths(root).values()), key=str.encode)
            cap = ORIENT_WORKSPACE_FILES
        elif _has_catalog_file(root, include_floor_ledger=True):
            # Lightweight stdlib floor-ledger parse (cap matches ORIENT_WORKSPACE_FILES = 10)
            # so floor-only `orient --json` never imports selectors/yaml/contracts.orient.
            paths = _quick_floor_ledger_paths(root)
            cap = 10
        else:
            paths = []
            cap = 10
        if paths:
            result["workspace_files"] = {
                "total": len(paths),
                "paths": list(paths[:cap]),
            }
    return result


def next_unobserved_reasons(domains: Sequence[str], workspace_root: Path) -> list[str]:
    """Each unobserved domain with why, leaving out a domain there is nothing to observe in.

    Workspace sources are observed through the file catalog (``files.yaml``)
    and projections through the markers its entries carry: with no catalog,
    neither has anything to observe and neither is named.
    """

    workspace = workspace_root.expanduser()
    catalog_present = any(
        path.is_file()
        for path in (workspace_path(workspace, "files.yaml"), workspace / "files.yaml")
    )
    sources: Any = None
    if catalog_present:
        _ensure_ws("WorkspaceFiles")
        try:
            sources = WorkspaceFiles(workspace)
        except (OSError, ValueError):
            sources = None
    reasons = []
    for domain in domains:
        if domain not in ("workspace_sources", "workspace_projections"):
            reasons.append(domain)
        elif not catalog_present:
            continue
        elif sources is None:
            reasons.append(f"{domain} (the file catalog could not be read)")
        elif domain == "workspace_sources":
            reasons.append(f"{domain} (the access profile does not cover instance sources)")
        elif sources.file_entries or sources.procedure_projection_entries:
            reasons.append(f"{domain} (no projection markers were read at this coordinate)")
    return reasons


def _has_v1_sources_catalog(root: Path) -> bool:
    candidates = (
        workspace_path(root, "files.yaml"),
        root / "files.yaml",
    )
    existing = tuple(path for path in candidates if path.is_file())
    if len(existing) != 1 or not existing[0].resolve().is_relative_to(root):
        return False
    import yaml

    try:
        raw_cat = yaml.safe_load(read_regular_file(existing[0]))
    except (OSError, ValueError, yaml.YAMLError):
        return False
    return isinstance(raw_cat, dict) and raw_cat.get("format") == "cruxible-sources-v1"


# Only the exact, plain scalar header emitted by render_vocabulary_file.
# Everything else (including a potentially numeric YAML OID) must go through
# the strict vocabulary reader with its duplicate-key and scalar checks.
_EXPORTED_HEADER = re.compile(
    rb"(?:#[ -~]*\n)*format: cruxible-vocabulary-v1\ninstance: inst_[a-zA-Z0-9_-]+\n"
    rb"based_on:\n  git_oid: (?P<git_oid>[0-9a-f]{40})\n"
    rb"  semantic_root: (?P<semantic_root>sha256:[0-9a-f]{64})\n"
    rb"  generation_root: (?P<generation_root>sha256:[0-9a-f]{64})\n"
    rb"  compiler_digest: (?P<compiler_digest>sha256:[0-9a-f]{64})\n"
    rb"  vocabulary_digest: sha256:[0-9a-f]{64}\nkinds:"
)


def _next_vocabulary_observation(root: Path) -> dict[str, object] | None:
    """Avoid importing the authoring compiler for an ordinary export header."""
    try:
        content = read_regular_file(root / VOCABULARY_FILE_PATH)
    except FileNotFoundError:
        return None
    except OSError:
        return {"tag": "playbill-next-vocabulary-file-v1", "git_oid": None}
    match = _EXPORTED_HEADER.match(content)
    if match and re.search(rb"[acdf]", match["git_oid"]):
        coordinate = AcceptedCoordinate.model_validate(
            {key: value.decode("ascii") for key, value in match.groupdict().items()}
        )
        return {"tag": "playbill-next-vocabulary-file-v1", "git_oid": coordinate.git_oid}

    from cruxible_client.contracts.vocabulary_file import read_vocabulary_header

    baseline = read_vocabulary_header(content)
    return {
        "tag": "playbill-next-vocabulary-file-v1",
        "git_oid": None if baseline is None else baseline.git_oid,
    }


def observe_next_workspace(
    workspace: str | Path,
    *,
    skip_uncited_v1_sources: bool = False,
    only_source_ids: Collection[str] | None = None,
) -> dict[str, object]:
    """Observe the configured floor and every resolvable installed catalog file.

    The daemon compares ``installed_coordinate`` with its resolved coordinate.  Therefore
    the local ``stale`` spelling produced without a daemon coordinate is only a transport
    hint; it cannot manufacture a stale or current queue item. Invalid catalogs leave
    sources unobserved; individual unavailable sources are omitted from an otherwise
    valid observation so the daemon can explain each accepted citation separately.
    """

    unchecked = Path(workspace).expanduser().resolve()
    if workspace_directory_conflict(unchecked) is not None:
        # Observation is optional: a root that is no workspace observes nothing.
        return {
            "tag": "playbill-next-workspace-observation-v1",
            "floor_status": "not_configured",
            "installed_coordinate": None,
            "drift_observations": None,
            "presentation_policy": _default_presentation_policy_dict(),
            "presentation_policy_notes": [],
        }
    root = unchecked  # resolved and checked above
    refuse_legacy_file_catalogs(root)
    floor = inspect_workspace_floor(root, current_coordinate=None)
    observation: dict[str, object] = {
        "tag": "playbill-next-workspace-observation-v1",
        "floor_status": floor.status,
        "installed_coordinate": (
            None
            if floor.installed_coordinate is None
            else floor.installed_coordinate.model_dump(mode="json")
        ),
        "drift_observations": None,
        "presentation_policy": _default_presentation_policy_dict(),
        "presentation_policy_notes": [],
    }
    # The vocabulary file's export baseline (its header alone); next names a file
    # behind accepted state.
    if (root / VOCABULARY_FILE_PATH).exists():
        vocabulary = _next_vocabulary_observation(root)
        if vocabulary is not None:
            observation["vocabulary_file"] = vocabulary
    try:
        candidates = (
            workspace_path(root, "files.yaml"),
            root / "files.yaml",
        )
        existing = tuple(path for path in candidates if path.is_file())
        if not existing or any(not path.resolve().is_relative_to(root) for path in existing):
            _observe_presentation_policy(observation, root, known_source_ids=())
            return observation
        overlay_path = workspace_path(root, "files.local.yaml")
        if overlay_path.is_file() and not overlay_path.resolve().is_relative_to(root):
            return observation
        _ensure_ws("WorkspaceFiles", "read_projection_source")
        sources = WorkspaceFiles(root)
    except (OSError, ValueError, CruxibleError):
        _observe_presentation_policy(observation, root, known_source_ids=())
        return observation
    is_v1_sources_file = skip_uncited_v1_sources and sources.is_v1_sources_file
    _observe_presentation_policy(
        observation,
        root,
        known_source_ids=tuple(entry.name for entry in sources.file_entries),
    )
    only_set = None if only_source_ids is None else frozenset(only_source_ids)
    source_observations: list[dict[str, str]] = []
    missing: list[dict[str, str | None]] = []
    for entry in sources.file_entries:
        if only_set is not None and entry.name not in only_set:
            continue
        try:
            path = sources.path_for_file(entry.name)
        except (OSError, ValueError, CruxibleError):
            continue
        if not path.exists() and not path.is_symlink():
            # A binding to a file that is not there is repair work, not an
            # unobserved source: next names it with the catalog entry to fix.
            missing.append(
                {
                    "tag": "playbill-next-missing-binding-v1",
                    "source_id": entry.name,
                    "document_id": entry.document_id,
                    "locator": entry.locator,
                }
            )
            continue
        if is_v1_sources_file and entry.document_id is None and only_set is None:
            # Governed `cruxible-sources-v1` views list all workspace sources; when a
            # live daemon is queried via `cited_only=True`, skip reading/hashing
            # uncited evidence-only entries so idle `next` reads zero uncited files.
            continue
        try:
            content = read_projection_source(path)
        except (OSError, ValueError, CruxibleError):
            continue
        source_observations.append(
            {
                "source_id": entry.name,
                # An evidence-only entry names no Document.
                **({} if entry.document_id is None else {"document_id": entry.document_id}),
                "observed_source_digest": "sha256:" + hashlib.sha256(content).hexdigest(),
            }
        )
    observation["source_observations"] = source_observations
    if missing:
        observation["missing_bindings"] = sorted(
            missing, key=lambda item: str(item["source_id"]).encode("utf-8")
        )
    return observation


def _manifest_observation(root: Path, content: bytes) -> dict[str, object]:
    _ensure_ws("ProjectionMarkerError", "load_projection_manifests")
    try:
        manifests = load_projection_manifests(root, content)
    except ProjectionMarkerError:
        return {}
    if not manifests:
        return {}
    return {
        "projection_manifests": {
            key: base64.b64encode(body).decode("ascii") for key, body in manifests.items()
        }
    }


def _projection_marker_observation(
    source_id: str, content: bytes, *, workspace: Path
) -> tuple[list[dict[str, object]], tuple[str, ...]]:
    _ensure_ws("ProjectionMarkerError", "load_projection_manifests", "parse_projection_blocks")
    try:
        blocks = parse_projection_blocks(
            content,
            source_id=source_id,
            allow_bootstrap=True,
            manifests=load_projection_manifests(workspace, content),
        )
    except (ProjectionMarkerError, ValueError):
        return [], ("projection_marker_invalid",)
    marker_notes = (
        ("projection_block_unstamped",) if any(block.stamp is None for block in blocks) else ()
    )
    return (
        [
            block.summary().model_dump(mode="json")
            for block in sorted(blocks, key=lambda item: item.block_id.encode("utf-8"))
            if block.stamp is not None
        ],
        marker_notes,
    )


def observe_projection_coverage(
    workspace: str | Path,
    *,
    coordinate: contracts.AcceptedCoordinate | Mapping[str, Any],
) -> dict[str, object] | None:
    """Build bounded, coordinate-bound proof of configured local projections.

    A valid catalog completely describes Procedure projection intent. Claim
    coverage is complete only when every Document source can be read and its
    complete marker set parses. Missing or malformed evidence removes that
    kind from ``complete_kinds`` instead of manufacturing absence.
    """

    _ensure_ws(
        "MAX_PROJECTION_COVERAGE_BINDINGS",
        "ProjectionCoverageBinding",
        "ProjectionCoverageObservation",
        "ProjectionMarkerError",
        "WorkspaceFiles",
        "load_projection_manifests",
        "parse_projection_blocks",
        "projection_processing_policy",
        "read_projection_source",
    )
    root = _workspace_root(workspace)
    try:
        sources = WorkspaceFiles(root)
    except (OSError, ValueError, CruxibleError):
        return None

    accepted = contracts.AcceptedCoordinate.model_validate(coordinate)
    procedure_bindings: list[ProjectionCoverageBinding] = []
    procedures_complete = True
    for procedure_entry in sources.procedure_projection_entries:
        try:
            sources.path_for_procedure(procedure_entry.procedure_identity.qualified)
        except (OSError, ValueError, CruxibleError):
            procedures_complete = False
            procedure_bindings.clear()
            break
        procedure_bindings.append(
            ProjectionCoverageBinding(
                artifact=procedure_entry.procedure_identity,
                workspace_path=procedure_entry.locator,
                evidence_kind="procedure_catalog",
            )
        )

    claim_bindings: list[ProjectionCoverageBinding] = []
    claims_complete = True
    scanned_bytes = 0
    for document_entry in sources.file_entries:
        try:
            content = read_projection_source(sources.path_for_file(document_entry.name))
        except (OSError, ValueError, CruxibleError):
            claims_complete = False
            break
        scanned_bytes += len(content)
        if scanned_bytes > projection_processing_policy().max_bytes:
            claims_complete = False
            break
        try:
            blocks = parse_projection_blocks(
                content,
                source_id=document_entry.name,
                allow_bootstrap=True,
                manifests=load_projection_manifests(root, content),
            )
        except (ProjectionMarkerError, ValueError):
            claims_complete = False
            break
        if any(block.stamp is None for block in blocks):
            claims_complete = False
            break
        for block in blocks:
            assert block.stamp is not None
            for backing in block.stamp.backing:
                if backing.identity.kind == "Claim":
                    claim_bindings.append(
                        ProjectionCoverageBinding(
                            artifact=backing.identity,
                            workspace_path=document_entry.locator,
                            evidence_kind="claim_marker",
                        )
                    )
    if not claims_complete:
        claim_bindings.clear()

    complete_kinds: list[Literal["Claim", "Procedure"]] = []
    bindings: list[ProjectionCoverageBinding] = []
    if claims_complete and len(claim_bindings) <= MAX_PROJECTION_COVERAGE_BINDINGS:
        complete_kinds.append("Claim")
        bindings.extend(claim_bindings)
    if procedures_complete and (
        len(bindings) + len(procedure_bindings) <= MAX_PROJECTION_COVERAGE_BINDINGS
    ):
        complete_kinds.append("Procedure")
        bindings.extend(procedure_bindings)
    ordered_bindings = tuple(
        sorted(
            set(bindings),
            key=lambda item: (
                item.artifact.qualified.encode("utf-8"),
                item.workspace_path.encode("utf-8"),
                item.evidence_kind.encode("utf-8"),
            ),
        )
    )
    result = ProjectionCoverageObservation(
        coordinate=AcceptedCoordinate.model_validate(accepted.model_dump(mode="json")),
        complete_kinds=tuple(sorted(complete_kinds, key=lambda item: item.encode("utf-8"))),
        bindings=ordered_bindings,
    )
    return result.model_dump(mode="json")


def _coverage_v3_fields(
    span: Mapping[str, Any],
    *,
    source_id: str,
    content: bytes,
    scoped_to_observed_sources: bool = False,
) -> tuple[
    list[dict[str, object]],
    list[dict[str, object]],
    list[dict[str, object]],
    tuple[str, ...],
]:
    _ensure_ws("MAX_PROJECTION_CARDS_PER_SOURCE")
    notes: set[str] = set()
    if span.get("tag") != "playbill-coverage-span-result-v3":
        return [], [], [], ("coverage_result_version_unsupported",)
    coverage_meta = span.get("coverage")
    span_reasons = coverage_meta.get("reason_codes") if isinstance(coverage_meta, Mapping) else None
    # When workspace observation explicitly scoped coverage to observed sources,
    # a partial span whose sole reason is ``evidence_index_truncated`` means
    # only foreign/unobserved citations were excluded -- every citation naming
    # this observed source was loaded and scanned completely.
    scoped_foreign_only = (
        scoped_to_observed_sources
        and span.get("health") == "partial"
        and isinstance(span_reasons, list)
        and span_reasons == ["evidence_index_truncated"]
    )
    if span.get("health") != "complete" and not scoped_foreign_only:
        notes.add("coverage_" + str(span.get("health", "unavailable")))
    if span.get("ambiguous_occurrence_count", 0):
        notes.add("coverage_occurrence_ambiguous")
    if span.get("omitted_card_count", 0):
        notes.add("coverage_cards_omitted")
    raw_cards = span.get("cards", [])
    cards_clipped = not isinstance(raw_cards, list) or (
        len(raw_cards) > MAX_PROJECTION_CARDS_PER_SOURCE
    )
    cards = raw_cards
    if cards_clipped:
        notes.add("coverage_card_limit_exceeded")
        cards = []

    expected_source = {
        "tag": "playbill-logical-source-identity-v1",
        "plane": "external",
        "identity": source_id,
    }
    proofs: dict[tuple[str, int], dict[str, object]] = {}
    raw_proofs = span.get("commitment_scan_proofs", [])
    if not isinstance(raw_proofs, list) or len(raw_proofs) > MAX_PROJECTION_CARDS_PER_SOURCE:
        notes.add("coverage_proof_limit_exceeded")
        raw_proofs = []
    for proof in raw_proofs:
        if not isinstance(proof, Mapping) or proof.get("source") != expected_source:
            notes.add("coverage_proof_invalid")
            continue
        digest, length = proof.get("commitment_digest"), proof.get("byte_length")
        if (
            proof.get("tag") != "playbill-coverage-commitment-scan-proof-v1"
            or proof.get("complete") is not True
            or not isinstance(digest, str)
            or not isinstance(length, int)
            or isinstance(length, bool)
            or length < 0
        ):
            notes.add("coverage_proof_invalid")
            continue
        try:
            Sha256Value.from_tagged(digest)
        except ValueError:
            notes.add("coverage_proof_invalid")
            continue
        proof_value = dict(proof)
        proof_previous = proofs.setdefault((digest, length), proof_value)
        if proof_previous != proof_value:
            notes.add("coverage_proof_invalid")
    if cards_clipped:
        proofs.clear()

    skipped_occurrences: dict[tuple[str, int], set[str]] = {}
    forced_drops: set[tuple[str, int]] = set()

    def discard_proof_for_skipped_card(
        card: Mapping[str, object] | None,
        *,
        force: bool = False,
    ) -> None:
        """A proof may survive only beside a complete occurrence enumeration."""

        if card is None:
            proofs.clear()
            return
        match_state = card.get("match_state")
        if match_state not in {"exact", "candidate"}:
            return
        digest = card.get("expected_commitment_digest")
        overlay = card.get("line_overlay")
        if not isinstance(digest, str) or not isinstance(overlay, Mapping):
            proofs.clear()
            return
        try:
            Sha256Value.from_tagged(digest)
        except ValueError:
            proofs.clear()
            return
        start, end = overlay.get("start_byte"), overlay.get("end_byte")
        observed_digest = card.get("observed_commitment_digest")
        identity = card.get("occurrence_identity_digest")
        if (
            not isinstance(start, int)
            or isinstance(start, bool)
            or not isinstance(end, int)
            or isinstance(end, bool)
            or not 0 <= start <= end <= len(content)
            or not isinstance(observed_digest, str)
            or observed_digest != "sha256:" + hashlib.sha256(content[start:end]).hexdigest()
            or not isinstance(identity, str)
        ):
            for key in tuple(proofs):
                if key[0] == digest:
                    proofs.pop(key)
            return
        pair = (digest, end - start)
        skipped_occurrences.setdefault(pair, set()).add(identity)
        if force:
            forced_drops.add(pair)

    windows: dict[tuple[str, int, int], dict[str, object]] = {}
    raw_windows = span.get("citation_window_observations", [])
    if not isinstance(raw_windows, list) or len(raw_windows) > MAX_PROJECTION_CARDS_PER_SOURCE:
        notes.add("coverage_window_limit_exceeded")
        raw_windows = []
    for window in raw_windows:
        if not isinstance(window, Mapping) or window.get("source") != expected_source:
            notes.add("coverage_window_invalid")
            continue
        citation_id = window.get("citation_id")
        commitment_digest = window.get("commitment_digest")
        start, end = window.get("original_start"), window.get("original_end")
        addressable = window.get("addressable")
        observed_digest = window.get("observed_window_digest")
        if (
            window.get("tag") != "playbill-citation-window-observation-v1"
            or not isinstance(citation_id, str)
            or not isinstance(commitment_digest, str)
            or not isinstance(start, int)
            or isinstance(start, bool)
            or not isinstance(end, int)
            or isinstance(end, bool)
            or not isinstance(addressable, bool)
            or not 0 <= start <= end
        ):
            notes.add("coverage_window_invalid")
            continue
        try:
            Sha256Value.from_tagged(citation_id)
            Sha256Value.from_tagged(commitment_digest)
        except ValueError:
            notes.add("coverage_window_invalid")
            continue
        if addressable:
            expected_digest = (
                "sha256:" + hashlib.sha256(content[start:end]).hexdigest()
                if end <= len(content)
                else None
            )
            if observed_digest != expected_digest:
                notes.add("coverage_window_invalid")
                continue
        elif observed_digest is not None:
            notes.add("coverage_window_invalid")
            continue
        value = dict(window)
        key = (citation_id, start, end)
        window_previous = windows.setdefault(key, value)
        if window_previous != value:
            notes.add("coverage_window_invalid")

    occurrences: dict[str, dict[str, object]] = {}
    for card in cards:
        if not isinstance(card, Mapping):
            notes.add("coverage_card_invalid")
            discard_proof_for_skipped_card(None)
            continue
        observed_source = card.get("observed_source")
        accepted_source = card.get("accepted_source")
        if observed_source != expected_source:
            notes.add("coverage_source_mismatch")
            discard_proof_for_skipped_card(card)
            continue
        if accepted_source != expected_source:
            notes.add("coverage_source_mismatch")
            discard_proof_for_skipped_card(card)
            continue
        expected_digest = card.get("expected_commitment_digest")
        if not isinstance(expected_digest, str):
            notes.add("coverage_card_invalid")
            discard_proof_for_skipped_card(card)
            continue
        try:
            Sha256Value.from_tagged(expected_digest)
        except ValueError:
            notes.add("coverage_card_invalid")
            discard_proof_for_skipped_card(card)
            continue
        if card.get("match_state") not in {"exact", "candidate"}:
            continue
        overlay = card.get("line_overlay")
        observed_digest = card.get("observed_commitment_digest")
        identity = card.get("occurrence_identity_digest")
        if (
            not isinstance(overlay, Mapping)
            or not isinstance(observed_digest, str)
            or not isinstance(identity, str)
        ):
            notes.add("coverage_occurrence_invalid")
            discard_proof_for_skipped_card(card)
            continue
        start, end = overlay.get("start_byte"), overlay.get("end_byte")
        if (
            not isinstance(start, int)
            or isinstance(start, bool)
            or not isinstance(end, int)
            or isinstance(end, bool)
            or not 0 <= start <= end <= len(content)
            or observed_digest != "sha256:" + hashlib.sha256(content[start:end]).hexdigest()
        ):
            notes.add("coverage_occurrence_invalid")
            discard_proof_for_skipped_card(card)
            continue
        ordinal = next(
            (
                candidate
                for candidate in range(max(len(cards), 1))
                if typed_digest(
                    Sha256Value,
                    "playbill-coverage-occurrence-identity-v1",
                    {
                        "source": expected_source,
                        "observed_commitment_digest": observed_digest,
                        "ordinal": candidate,
                    },
                ).tagged
                == identity
            ),
            None,
        )
        if ordinal is None:
            notes.add("coverage_occurrence_ambiguous")
            discard_proof_for_skipped_card(card)
            continue
        if (observed_digest, end - start) not in proofs:
            notes.add(
                "coverage_occurrence_unverified"
                if card.get("match_state") == "candidate"
                else "coverage_occurrence_unproved"
            )
            continue
        occurrence: dict[str, object] = {
            "tag": "playbill-coverage-working-occurrence-v1",
            "source": expected_source,
            "observed_commitment_digest": observed_digest,
            "byte_length": end - start,
            "ordinal": ordinal,
            "identity_digest": identity,
            "line_overlay": dict(overlay),
        }
        occurrence_previous = occurrences.get(identity)
        if occurrence_previous is not None and occurrence_previous != occurrence:
            notes.add("coverage_occurrence_ambiguous")
            discard_proof_for_skipped_card(card, force=True)
            continue
        occurrences[identity] = occurrence
    for pair, identities in skipped_occurrences.items():
        if pair in forced_drops or not identities.issubset(occurrences):
            proofs.pop(pair, None)
    occurrences = {
        identity: occurrence
        for identity, occurrence in occurrences.items()
        if (
            cast(str, occurrence["observed_commitment_digest"]),
            cast(int, occurrence["byte_length"]),
        )
        in proofs
    }
    return (
        sorted(
            occurrences.values(),
            key=lambda item: (
                str(item["source"]).encode("utf-8"),
                str(item["observed_commitment_digest"]).encode("ascii"),
                cast(int, item["ordinal"]),
            ),
        ),
        [proofs[key] for key in sorted(proofs)],
        [windows[key] for key in sorted(windows)],
        tuple(sorted(notes, key=lambda item: item.encode("utf-8"))),
    )


def observe_next_workspace_with_coverage(
    client: _CoverageClient,
    instance_id: str,
    workspace: str | Path,
    *,
    observation: Mapping[str, object] | None = None,
    coordinate: contracts.AcceptedCoordinate | Mapping[str, Any] | None = None,
    access_profile: Mapping[str, Any] | None = None,
    resolve_coordinate: Callable[[], contracts.AcceptedCoordinate] | None = None,
    only_source_ids: Collection[str] | None = None,
    ref: str | None = None,
    allow_unchanged_shortcut: bool | None = None,
) -> tuple[dict[str, object], contracts.AcceptedCoordinate | None]:
    """Enrich next with one existing, coordinate-bound coverage-scanner read.

    This adapter never searches source bytes. Every accepted occurrence comes
    from the existing server coverage card; the local slice check only verifies
    that card against the exact bytes it previously sent to the sole scanner.
    When ``only_source_ids`` is given, only those exact source IDs are queried,
    read from disk, and sent for coverage resolution. When ``ref`` is given (one
    Subject or Claim ref), the daemon supplies only that target's live-cited
    workspace source IDs, and only those files are read and resolved. When
    ``allow_unchanged_shortcut`` is enabled (default whenever ``only_source_ids``
    is ``None``), local files whose SHA-256 matches the unique recorded
    ``source_digest`` of every live citation to that source are reported as
    explicitly ``unchanged: True`` without uploading their contents to
    ``/coverage/resolve``; older daemons that do not return citation digests
    fall back automatically to the full scan.
    """

    only_set = None if only_source_ids is None else frozenset(only_source_ids)
    scoped_by_ref = ref is not None and only_set is None
    use_unchanged_shortcut = (
        (only_set is None) if allow_unchanged_shortcut is None else allow_unchanged_shortcut
    )
    if observation is not None:
        base: dict[str, object] = dict(observation)
    elif only_set is not None or scoped_by_ref:
        # Scoped workspace observation (repin planning, settlement, or single-ref
        # next): build the minimal valid observation envelope directly so governed
        # workspace checks never parse files.yaml, instantiate WorkspaceFiles, or
        # scan presentation policy over unrelated catalog entries.
        base = {
            "tag": "playbill-next-workspace-observation-v1",
            "floor_status": "not_configured",
            "installed_coordinate": None,
            "drift_observations": None,
            "presentation_policy": _default_presentation_policy_dict(),
            "presentation_policy_notes": [],
        }
    else:
        skip_v1 = hasattr(client, "list_sources")
        base = dict(
            observe_next_workspace(
                workspace,
                skip_uncited_v1_sources=skip_v1,
            )
        )
    unchecked = Path(workspace).expanduser().resolve()
    valid_workspace = workspace_directory_conflict(unchecked) is None
    root = unchecked
    local_aliases = _quick_local_root_aliases(root) if valid_workspace else {}
    observed_roots = sorted(
        (name for name, directory in local_aliases.items() if directory.is_dir()), key=str.encode
    )

    # Read ONLY cited / Document-linked / Note-linked governed workspace sources so
    # idle `next` reads never scale with uncited workspace registrations, or ONLY the
    # requested `only_source_ids` via keyed lookups for scoped repin/settlement checks.
    # Bind source listing, coverage resolution, and the caller's subsequent `next` read
    # to one verified coordinate so concurrent head advances never fabricate `gone`.
    pinned_coordinate: contracts.AcceptedCoordinate | None = (
        contracts.AcceptedCoordinate.model_validate(coordinate) if coordinate is not None else None
    )
    pinned_at: str | None = pinned_coordinate.git_oid if pinned_coordinate is not None else None
    listed_git_oid: str | None = None
    coordinate_skew = False
    governed_workspace_paths: dict[str, tuple[Path, str | None]] = {}
    governed_resolved_ids: set[str] = set()
    non_workspace_live_ids: set[str] = set()
    unregistered_cited_ids: set[str] = set()
    unregistered_cited_supported = False
    expected_citation_digests: dict[str, str] = {}
    citation_digests_supported = False
    unreadable_existing_workspace_file = False
    has_governed_workspace = False
    client_supports_sources = False
    source_listing_failed = False
    if valid_workspace and hasattr(client, "list_sources"):
        client_supports_sources = True
        governed: dict[str, Any] = {}
        try:
            if pinned_coordinate is None and hasattr(client, "head"):
                head_res = cast(Any, client).head(instance_id)
                head_coord = getattr(head_res, "coordinate", None)
                if head_coord is not None:
                    pinned_coordinate = contracts.AcceptedCoordinate.model_validate(
                        head_coord.model_dump(mode="json")
                        if hasattr(head_coord, "model_dump")
                        else head_coord
                    )
                    pinned_at = pinned_coordinate.git_oid
            raw_empty_unscoped = False
            raw_first_page: dict[str, Any] | None = None
            if only_set is None and not scoped_by_ref and hasattr(client, "_list_sources_raw_json"):
                raw_kwargs: dict[str, Any] = {
                    "source_class": "workspace",
                    "include_retired": False,
                    "cited_only": True,
                    "include_unregistered_cited": True,
                    "at": pinned_at,
                    "limit": 200,
                }
                if use_unchanged_shortcut:
                    raw_kwargs["include_citation_digests"] = True
                raw_page = cast(Any, client)._list_sources_raw_json(
                    instance_id,
                    **raw_kwargs,
                )
                raw_items = raw_page.get("items") or []
                if not raw_items and raw_page.get("next_cursor") is None:
                    raw_empty_unscoped = True
                    raw_digests = raw_page.get("citation_source_digests")
                    if isinstance(raw_digests, Mapping):
                        citation_digests_supported = True
                        for sid, dig in raw_digests.items():
                            if isinstance(sid, str) and isinstance(dig, str):
                                expected_citation_digests[sid] = dig
                    raw_oid = raw_page.get("git_oid")
                    if isinstance(raw_oid, str) and raw_oid and raw_oid != "0" * 40:
                        listed_git_oid = raw_oid
                    raw_unreg = raw_page.get("unregistered_cited_ids")
                    if raw_unreg is not None:
                        unregistered_cited_supported = True
                        if isinstance(raw_unreg, list):
                            unregistered_cited_ids.update(
                                str(item) for item in raw_unreg if isinstance(item, str)
                            )
                else:
                    raw_first_page = raw_page
            if raw_empty_unscoped:
                pass
            elif scoped_by_ref:
                import inspect

                from cruxible_client.contracts.sources import (
                    SourceRegistration,
                    WorkspaceSourceSpec,
                )

                list_fn = cast(Any, client).list_sources
                ref_sig_params: Mapping[str, inspect.Parameter] = {}
                try:
                    ref_sig_params = inspect.signature(list_fn).parameters
                except (TypeError, ValueError):
                    ref_sig_params = {}
                has_var_kw = any(
                    p.kind is inspect.Parameter.VAR_KEYWORD for p in ref_sig_params.values()
                )
                if "ref" in ref_sig_params or has_var_kw:
                    supports_at = "at" in ref_sig_params or has_var_kw
                    supports_digests = "include_citation_digests" in ref_sig_params or has_var_kw
                    cursor_after: str | None = None
                    ref_digests_all_pages = use_unchanged_shortcut and supports_digests
                    while True:
                        ref_call_kwargs: dict[str, Any] = {
                            "source_class": "workspace",
                            "include_retired": False,
                            "include_unregistered_cited": True,
                            "ref": ref,
                            "limit": 500,
                        }
                        if use_unchanged_shortcut and supports_digests:
                            ref_call_kwargs["include_citation_digests"] = True
                        if supports_at and pinned_at is not None:
                            ref_call_kwargs["at"] = pinned_at
                        if cursor_after is not None:
                            ref_call_kwargs["after"] = cursor_after
                        page = list_fn(instance_id, **ref_call_kwargs)
                        page_oid = getattr(page, "git_oid", None)
                        if isinstance(page_oid, str) and page_oid and page_oid != "0" * 40:
                            if pinned_at is None:
                                pinned_at = page_oid
                            elif page_oid != pinned_at:
                                coordinate_skew = True
                                break
                            if listed_git_oid is None:
                                listed_git_oid = page_oid
                            elif listed_git_oid != page_oid:
                                coordinate_skew = True
                                break
                        elif pinned_at is not None and page_oid is not None:
                            coordinate_skew = True
                            break
                        if cursor_after is None:
                            raw_unreg = getattr(page, "unregistered_cited_ids", None)
                            if raw_unreg is not None:
                                unregistered_cited_supported = True
                                unregistered_cited_ids.update(
                                    str(item) for item in raw_unreg if isinstance(item, str)
                                )
                        if use_unchanged_shortcut and supports_digests:
                            page_digests = getattr(page, "citation_source_digests", None)
                            if isinstance(page_digests, Mapping):
                                for sid, dig in page_digests.items():
                                    if isinstance(sid, str) and isinstance(dig, str):
                                        expected_citation_digests[sid] = dig
                            else:
                                ref_digests_all_pages = False
                        for entry in page.items:
                            reg = SourceRegistration.model_validate(
                                entry.source.model_dump(mode="json")
                            )
                            if reg.lifecycle.state == "live":
                                governed_resolved_ids.add(reg.source_id)
                                if isinstance(reg.spec, WorkspaceSourceSpec):
                                    governed[reg.source_id] = reg
                                else:
                                    non_workspace_live_ids.add(reg.source_id)
                        next_cursor = getattr(page, "next_cursor", None)
                        if not next_cursor:
                            break
                        cursor_after = str(next_cursor)
                    if ref_digests_all_pages:
                        citation_digests_supported = True
                    else:
                        expected_citation_digests.clear()
                    if not coordinate_skew:
                        only_set = frozenset(governed.keys()) | frozenset(unregistered_cited_ids)
                else:
                    only_set = frozenset()
            elif only_set is not None:
                from cruxible_client.contracts.sources import (
                    SourceRegistration,
                    WorkspaceSourceSpec,
                )

                ordered_ids = sorted(only_set, key=lambda item: item.encode("utf-8"))
                list_fn = cast(Any, client).list_sources
                import inspect

                sig_params: Mapping[str, inspect.Parameter] = {}
                try:
                    sig_params = inspect.signature(list_fn).parameters
                except (TypeError, ValueError):
                    sig_params = {}
                has_var_kw = any(
                    p.kind is inspect.Parameter.VAR_KEYWORD for p in sig_params.values()
                )
                supports_batch = len(ordered_ids) > 1 and ("source_ids" in sig_params or has_var_kw)
                supports_at = "at" in sig_params or has_var_kw
                if supports_batch:
                    for start in range(0, len(ordered_ids), 500):
                        chunk = ordered_ids[start : start + 500]
                        call_kwargs: dict[str, Any] = {
                            "source_ids": chunk,
                            "include_retired": False,
                            "limit": len(chunk),
                        }
                        if supports_at and pinned_at is not None:
                            call_kwargs["at"] = pinned_at
                        page = list_fn(instance_id, **call_kwargs)
                        page_oid = getattr(page, "git_oid", None)
                        if isinstance(page_oid, str) and page_oid:
                            if pinned_at is None:
                                pinned_at = page_oid
                            elif page_oid != pinned_at:
                                coordinate_skew = True
                                break
                            if listed_git_oid is None:
                                listed_git_oid = page_oid
                            elif listed_git_oid != page_oid:
                                coordinate_skew = True
                                break
                        elif pinned_at is not None and page_oid is not None:
                            coordinate_skew = True
                            break
                        for entry in page.items:
                            reg = SourceRegistration.model_validate(
                                entry.source.model_dump(mode="json")
                            )
                            if reg.source_id in only_set and reg.lifecycle.state == "live":
                                governed_resolved_ids.add(reg.source_id)
                                if isinstance(reg.spec, WorkspaceSourceSpec):
                                    governed[reg.source_id] = reg
                                else:
                                    non_workspace_live_ids.add(reg.source_id)
                else:
                    for sid in ordered_ids:
                        call_kwargs = {
                            "source_id": sid,
                            "include_retired": False,
                            "limit": 1,
                        }
                        if supports_at and pinned_at is not None:
                            call_kwargs["at"] = pinned_at
                        page = list_fn(instance_id, **call_kwargs)
                        page_oid = getattr(page, "git_oid", None)
                        if isinstance(page_oid, str) and page_oid:
                            if pinned_at is None:
                                pinned_at = page_oid
                            elif page_oid != pinned_at:
                                coordinate_skew = True
                                break
                            if listed_git_oid is None:
                                listed_git_oid = page_oid
                            elif listed_git_oid != page_oid:
                                coordinate_skew = True
                                break
                        elif pinned_at is not None and page_oid is not None:
                            coordinate_skew = True
                            break
                        if not page.items:
                            continue
                        reg = SourceRegistration.model_validate(
                            page.items[0].source.model_dump(mode="json")
                        )
                        if reg.lifecycle.state == "live":
                            governed_resolved_ids.add(sid)
                            if isinstance(reg.spec, WorkspaceSourceSpec):
                                governed[sid] = reg
                            else:
                                non_workspace_live_ids.add(sid)
            else:
                from cruxible_client.authoring.source_file import read_governed_sources

                parsed_first_page: Any = None
                if raw_first_page is not None:
                    from cruxible_client.contracts.sources import SourceListResponse

                    parsed_first_page = SourceListResponse.model_validate(raw_first_page)
                unregistered_supported_flag: list[bool] = []
                citation_digests_flag: list[bool] = []
                _coord, governed = read_governed_sources(
                    cast(Any, client),
                    instance_id,
                    source_class="workspace",
                    include_retired=False,
                    cited_only=True,
                    at=pinned_at,
                    need_coordinate=False,
                    unregistered_out=unregistered_cited_ids,
                    unregistered_supported_out=unregistered_supported_flag,
                    citation_digests_out=(
                        expected_citation_digests if use_unchanged_shortcut else None
                    ),
                    citation_digests_supported_out=(
                        citation_digests_flag if use_unchanged_shortcut else None
                    ),
                    initial_page=parsed_first_page,
                )
                unregistered_cited_supported = bool(
                    unregistered_supported_flag and unregistered_supported_flag[0]
                )
                citation_digests_supported = bool(
                    citation_digests_flag and citation_digests_flag[0]
                )
                if _coord.git_oid and _coord.git_oid != "0" * 40:
                    listed_git_oid = _coord.git_oid
            if pinned_at is not None and listed_git_oid is not None and listed_git_oid != pinned_at:
                coordinate_skew = True
        except Exception as exc:  # noqa: BLE001 - fake/offline coverage clients fall back gracefully
            from cruxible_client.contracts.errors import ReadRefusalError

            if scoped_by_ref and isinstance(exc, ReadRefusalError):
                raise
            if getattr(exc, "error_code", None) == "cruxible.source_file.coordinate_skew":
                governed = {}
                governed_resolved_ids.clear()
                non_workspace_live_ids.clear()
                unregistered_cited_ids.clear()
                unregistered_cited_supported = False
                listed_git_oid = None
                client_supports_sources = False
                source_listing_failed = True
                coordinate_skew = True
            else:
                if only_set is None:
                    governed = {}
                    governed_resolved_ids.clear()
                    non_workspace_live_ids.clear()
                unregistered_cited_ids.clear()
                unregistered_cited_supported = False
                listed_git_oid = None
                client_supports_sources = False
                source_listing_failed = True
        if coordinate_skew:
            base.pop("source_observations", None)
            base.pop("missing_bindings", None)
            base.pop("observed_roots", None)
            if only_set is not None:
                base["observed_source_ids"] = sorted(
                    only_set, key=lambda item: item.encode("utf-8")
                )
            return base, None
        if governed:
            from cruxible_client.authoring.source_file import resolve_workspace_source_path
            from cruxible_client.contracts.sources import WorkspaceSourceSpec

            has_governed_workspace = True
            governed_resolved_ids.update(governed)
            for source_id, reg in sorted(governed.items(), key=lambda kv: kv[0].encode("utf-8")):
                if not isinstance(reg.spec, WorkspaceSourceSpec):
                    continue
                if reg.spec.root not in local_aliases:
                    continue
                resolved_path = resolve_workspace_source_path(
                    root, root=reg.spec.root, path=reg.spec.path, aliases=local_aliases
                )
                if resolved_path is not None and resolved_path.is_file():
                    governed_workspace_paths[source_id] = (resolved_path, reg.document_id)
                elif (
                    resolved_path is not None
                    and not resolved_path.exists()
                    and not resolved_path.is_symlink()
                ):
                    existing_missing = base.get("missing_bindings")
                    missing_list: list[dict[str, Any]] = (
                        [dict(item) for item in existing_missing if isinstance(item, Mapping)]
                        if isinstance(existing_missing, (list, tuple))
                        else []
                    )
                    if not any(item.get("source_id") == source_id for item in missing_list):
                        missing_list.append(
                            {
                                "tag": "playbill-next-missing-binding-v1",
                                "source_id": source_id,
                                "document_id": reg.document_id,
                                "locator": reg.spec.path,
                            }
                        )
                        missing_list.sort(
                            key=lambda item: str(item.get("source_id", "")).encode("utf-8")
                        )
                        base["missing_bindings"] = missing_list

    # For scoped queries with legacy local-only catalog entries not found via governed
    # `list_sources`, or for accepted legacy citations reported via `unregistered_cited_ids`,
    # lazily look up only those unresolved IDs without reading unrelated catalog entries.
    prefetched_content: dict[str, bytes] = {}
    added_local_entries = False
    local_needed_ids: set[str] = set()
    if valid_workspace:
        if observation is None and only_set is not None:
            local_needed_ids.update(only_set - governed_resolved_ids)
        elif only_set is None and unregistered_cited_ids:
            already_present_ids: set[str] = set(governed_resolved_ids)
            existing_obs_raw = base.get("source_observations")
            if isinstance(existing_obs_raw, (list, tuple)):
                for item in existing_obs_raw:
                    if isinstance(item, Mapping) and isinstance(item.get("source_id"), str):
                        already_present_ids.add(item["source_id"])
            existing_miss_raw = base.get("missing_bindings")
            if isinstance(existing_miss_raw, (list, tuple)):
                for item in existing_miss_raw:
                    if isinstance(item, Mapping) and isinstance(item.get("source_id"), str):
                        already_present_ids.add(item["source_id"])
            local_needed_ids.update(unregistered_cited_ids - already_present_ids)
    if valid_workspace and local_needed_ids:
        _ensure_ws("WorkspaceFiles", "read_projection_source")
        try:
            local_fallback = WorkspaceFiles(root)
        except (OSError, ValueError, CruxibleError):
            local_fallback = None
        if local_fallback is not None:
            fallback_entries: list[dict[str, object]] = []
            for entry_obj in local_fallback.file_entries:
                if entry_obj.name not in local_needed_ids:
                    continue
                try:
                    resolved_local = local_fallback.path_for_file(entry_obj.name)
                except (OSError, ValueError, CruxibleError):
                    continue
                if not resolved_local.exists() and not resolved_local.is_symlink():
                    existing_missing = base.get("missing_bindings")
                    missing_list = (
                        [dict(item) for item in existing_missing if isinstance(item, Mapping)]
                        if isinstance(existing_missing, (list, tuple))
                        else []
                    )
                    if not any(item.get("source_id") == entry_obj.name for item in missing_list):
                        missing_list.append(
                            {
                                "tag": "playbill-next-missing-binding-v1",
                                "source_id": entry_obj.name,
                                "document_id": entry_obj.document_id,
                                "locator": entry_obj.locator,
                            }
                        )
                        missing_list.sort(
                            key=lambda item: str(item.get("source_id", "")).encode("utf-8")
                        )
                        base["missing_bindings"] = missing_list
                    continue
                try:
                    content = read_projection_source(resolved_local)
                except (OSError, ValueError, CruxibleError):
                    unreadable_existing_workspace_file = True
                    continue
                prefetched_content[entry_obj.name] = content
                fallback_entries.append(
                    {
                        "source_id": entry_obj.name,
                        **(
                            {}
                            if entry_obj.document_id is None
                            else {"document_id": entry_obj.document_id}
                        ),
                        "observed_source_digest": ("sha256:" + hashlib.sha256(content).hexdigest()),
                    }
                )
            if fallback_entries:
                existing_raw = base.get("source_observations")
                merged_local: list[dict[str, object]] = (
                    [dict(item) for item in existing_raw if isinstance(item, Mapping)]
                    if isinstance(existing_raw, (list, tuple))
                    else []
                )
                merged_local_ids = {
                    str(item["source_id"])
                    for item in merged_local
                    if isinstance(item.get("source_id"), str)
                }
                for item in fallback_entries:
                    sid = str(item["source_id"])
                    if sid not in merged_local_ids:
                        merged_local.append(item)
                        merged_local_ids.add(sid)
                merged_local.sort(key=lambda item: str(item.get("source_id", "")).encode("utf-8"))
                base["source_observations"] = merged_local
                added_local_entries = True

    # If governed source enumeration failed, is unavailable, or came from an older
    # daemon that did not report `unregistered_cited_ids` on an unscoped v1 catalog,
    # recover local catalog entries that the first pass may have skipped.
    if (
        only_set is None
        and valid_workspace
        and (not client_supports_sources or not unregistered_cited_supported)
        and _has_v1_sources_catalog(root)
    ):
        fallback_v1 = observe_next_workspace(workspace, skip_uncited_v1_sources=False)
        fallback_sources = fallback_v1.get("source_observations")
        if isinstance(fallback_sources, (list, tuple)) and fallback_sources:
            existing_raw = base.get("source_observations")
            merged_sources: list[dict[str, object]] = (
                [dict(item) for item in existing_raw if isinstance(item, Mapping)]
                if isinstance(existing_raw, (list, tuple))
                else []
            )
            merged_ids = {
                str(item["source_id"])
                for item in merged_sources
                if isinstance(item.get("source_id"), str)
            }
            for item in fallback_sources:
                if (
                    isinstance(item, Mapping)
                    and isinstance(item.get("source_id"), str)
                    and item["source_id"] not in merged_ids
                ):
                    merged_sources.append(dict(item))
                    merged_ids.add(item["source_id"])
            merged_sources.sort(key=lambda item: str(item.get("source_id", "")).encode("utf-8"))
            base["source_observations"] = merged_sources
        fallback_missing = fallback_v1.get("missing_bindings")
        if isinstance(fallback_missing, (list, tuple)) and fallback_missing:
            existing_missing = base.get("missing_bindings")
            merged_missing: list[dict[str, Any]] = (
                [dict(item) for item in existing_missing if isinstance(item, Mapping)]
                if isinstance(existing_missing, (list, tuple))
                else []
            )
            missing_ids = {
                str(item["source_id"])
                for item in merged_missing
                if isinstance(item.get("source_id"), str)
            }
            for item in fallback_missing:
                if (
                    isinstance(item, Mapping)
                    and isinstance(item.get("source_id"), str)
                    and item["source_id"] not in missing_ids
                ):
                    merged_missing.append(dict(item))
                    missing_ids.add(item["source_id"])
            merged_missing.sort(key=lambda item: str(item.get("source_id", "")).encode("utf-8"))
            base["missing_bindings"] = merged_missing

    raw_missing = base.get("missing_bindings")
    if isinstance(raw_missing, (list, tuple)):
        if only_set is not None or non_workspace_live_ids:
            filtered_missing = [
                dict(item)
                for item in raw_missing
                if isinstance(item, Mapping)
                and isinstance(item.get("source_id"), str)
                and (only_set is None or item["source_id"] in only_set)
                and item["source_id"] not in non_workspace_live_ids
            ]
            if filtered_missing:
                filtered_missing.sort(
                    key=lambda item: str(item.get("source_id", "")).encode("utf-8")
                )
                base["missing_bindings"] = filtered_missing
            else:
                base.pop("missing_bindings", None)
        elif isinstance(raw_missing, tuple):
            base["missing_bindings"] = [
                dict(item) for item in raw_missing if isinstance(item, Mapping)
            ]

    entries_raw = base.get("source_observations")
    has_entries_raw = isinstance(entries_raw, (list, tuple))
    entries_list: list[dict[str, object]] = (
        [
            dict(item)
            for item in entries_raw
            if isinstance(item, Mapping)
            and (
                only_set is None
                or (isinstance(item.get("source_id"), str) and item["source_id"] in only_set)
            )
            and (
                not isinstance(item.get("source_id"), str)
                or item["source_id"] not in non_workspace_live_ids
            )
        ]
        if isinstance(entries_raw, (list, tuple))
        else []
    )
    if has_governed_workspace:
        _ensure_ws("read_projection_source")
        seen_ids = {
            str(item["source_id"])
            for item in entries_list
            if isinstance(item.get("source_id"), str)
        }
        for source_id, (resolved_path, doc_id) in governed_workspace_paths.items():
            if source_id in seen_ids:
                continue
            try:
                content = read_projection_source(resolved_path)
            except (OSError, ValueError, CruxibleError):
                unreadable_existing_workspace_file = True
                continue
            prefetched_content[source_id] = content
            entries_list.append(
                {
                    "source_id": source_id,
                    **({} if doc_id is None else {"document_id": doc_id}),
                    "observed_source_digest": "sha256:" + hashlib.sha256(content).hexdigest(),
                }
            )
            seen_ids.add(source_id)
    if (
        has_governed_workspace
        or added_local_entries
        or (only_set is not None and (has_entries_raw or scoped_by_ref))
        or (bool(non_workspace_live_ids) and has_entries_raw)
        or isinstance(entries_raw, tuple)
    ):
        entries_list.sort(key=lambda item: str(item.get("source_id", "")).encode("utf-8"))
        base["source_observations"] = entries_list

    if source_listing_failed or coordinate_skew or unreadable_existing_workspace_file:
        base.pop("observed_roots", None)
    elif valid_workspace and (has_governed_workspace or client_supports_sources):
        base["observed_roots"] = list(observed_roots)
    elif isinstance(base.get("observed_roots"), tuple):
        base["observed_roots"] = list(cast(tuple[object, ...], base["observed_roots"]))
    if only_set is not None:
        base["observed_source_ids"] = sorted(only_set, key=lambda item: item.encode("utf-8"))

    entries = base.get("source_observations")
    if not isinstance(entries, (list, tuple)) or not entries:
        resolved_coordinate: contracts.AcceptedCoordinate | None = (
            pinned_coordinate if (client_supports_sources and not coordinate_skew) else None
        )
        if only_set is not None:
            return base, resolved_coordinate
        local_sources = None
        if _has_catalog_file(root) or "WorkspaceFiles" in globals():
            _ensure_ws("WorkspaceFiles")
            try:
                local_sources = WorkspaceFiles(root)
            except (OSError, ValueError, CruxibleError):
                local_sources = None
        if local_sources is not None and local_sources.procedure_projection_entries:
            if resolved_coordinate is None:
                if pinned_coordinate is not None:
                    resolved_coordinate = pinned_coordinate
                else:
                    resolved_coordinate = (
                        resolve_coordinate()
                        if resolve_coordinate is not None
                        else contracts.AcceptedCoordinate.model_validate(
                            client.head(instance_id).coordinate.model_dump(mode="json")
                        )
                    )
            projection = observe_projection_coverage(
                workspace,
                coordinate=resolved_coordinate,
            )
            if projection is not None:
                base["projection_coverage"] = projection
        return base, resolved_coordinate

    needs_local_sources = any(
        isinstance(entry, Mapping)
        and isinstance(entry.get("source_id"), str)
        and entry["source_id"] not in prefetched_content
        and entry["source_id"] not in governed_workspace_paths
        for entry in entries
    )
    sources: WorkspaceFiles | None = None
    if needs_local_sources:
        _ensure_ws("WorkspaceFiles")
        try:
            sources = WorkspaceFiles(root)
        except (OSError, ValueError, CruxibleError):
            sources = None
    if sources is None and not governed_workspace_paths and not prefetched_content:
        base.pop("source_observations", None)
        base.pop("observed_roots", None)
        return base, None

    _ensure_ws(
        "MAX_PROJECTION_CARDS_PER_SOURCE", "projection_processing_policy", "read_projection_source"
    )
    material: dict[str, bytes] = {}
    unchanged_material: dict[str, tuple[bytes, str]] = {}
    document_ids: dict[str, str | None] = {}
    payloads: list[dict[str, object]] = []
    can_shortcut_unchanged = (
        use_unchanged_shortcut
        and citation_digests_supported
        and not coordinate_skew
        and pinned_coordinate is not None
    )
    for entry in entries:
        if not isinstance(entry, Mapping) or not isinstance(entry.get("source_id"), str):
            continue
        source_id = entry["source_id"]
        try:
            cached = prefetched_content.get(source_id)
            if cached is not None:
                content = cached
            elif source_id in governed_workspace_paths:
                content = read_projection_source(governed_workspace_paths[source_id][0])
            elif sources is not None:
                content = read_projection_source(sources.path_for_file(source_id))
            else:
                continue
        except (OSError, ValueError, CruxibleError):
            base.pop("observed_roots", None)
            continue
        document_id = entry.get("document_id")
        document_ids[source_id] = document_id if isinstance(document_id, str) else None
        content_digest = "sha256:" + hashlib.sha256(content).hexdigest()
        if can_shortcut_unchanged and expected_citation_digests.get(source_id) == content_digest:
            unchanged_material[source_id] = (content, content_digest)
            continue
        material[source_id] = content
        payloads.append(
            {
                "tag": "playbill-coverage-working-source-observation-v1",
                "source": {
                    "tag": "playbill-logical-source-identity-v1",
                    "plane": "external",
                    "identity": source_id,
                },
                "content_base64": base64.b64encode(content).decode("ascii"),
                **_manifest_observation(root, content),
                "content_digest": content_digest,
                "byte_length": len(content),
                "selections": [],
            }
        )

    if not payloads and not unchanged_material:
        base["source_observations"] = []
        return base, (None if coordinate_skew else pinned_coordinate)

    enriched: dict[str, dict[str, object]] = {}
    resolved_coordinate = None
    coordinate_matches = (
        not coordinate_skew
        and pinned_coordinate is not None
        and (listed_git_oid is None or pinned_coordinate.git_oid == listed_git_oid)
    )
    if payloads:
        resolve_at = pinned_coordinate if pinned_coordinate is not None else coordinate
        resolve_kwargs: dict[str, Any] = {
            "observations": payloads,
            "at": resolve_at,
            "budget": {
                "tag": "playbill-coverage-card-budget-v1",
                "max_cards_per_span": MAX_PROJECTION_CARDS_PER_SOURCE,
                "max_candidate_cards_per_span": MAX_PROJECTION_CARDS_PER_SOURCE,
            },
            "scan_budget": {
                "tag": "playbill-coverage-scan-budget-v1",
                "max_scanned_bytes": projection_processing_policy().max_bytes,
            },
        }
        import inspect

        params: Mapping[str, inspect.Parameter]
        try:
            params = inspect.signature(client.resolve_coverage).parameters
        except (TypeError, ValueError):
            params = {}
        if "only_observed_sources" in params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        ):
            resolve_kwargs["only_observed_sources"] = True
        coverage = client.resolve_coverage(
            instance_id,
            **resolve_kwargs,
        )
        returned_at = coverage.coordinate.model_dump(mode="json")
        expected_at = (
            pinned_coordinate.model_dump(mode="json") if pinned_coordinate is not None else None
        )
        coordinate_matches = (
            not coordinate_skew
            and coverage.result.get("at") == returned_at
            and (expected_at is None or expected_at == returned_at)
            and (listed_git_oid is None or returned_at.get("git_oid") == listed_git_oid)
        )
        if not coordinate_matches:
            base.pop("observed_roots", None)
        returned_profile = coverage.result.get("access_profile")
        if not isinstance(returned_profile, Mapping):
            profile_matches = False
        elif access_profile is None:
            profile_matches = True
        else:
            req_classes = access_profile.get("permitted_access_classes")
            ret_classes = returned_profile.get("permitted_access_classes")
            classes_match = ret_classes == req_classes or (
                isinstance(req_classes, (list, tuple))
                and isinstance(ret_classes, (list, tuple))
                and set(req_classes) - set(ret_classes) == {"restricted"}
                and returned_profile.get("disclose_restricted_existence") is True
            )
            profile_matches = classes_match and (
                returned_profile.get("disclose_restricted_existence")
                == access_profile.get("disclose_restricted_existence")
            )
        spans = coverage.result.get("spans", [])
        by_source: dict[str, list[Mapping[str, Any]]] = {}
        if isinstance(spans, list):
            for span in spans:
                if not isinstance(span, Mapping):
                    continue
                request = span.get("request")
                source = request.get("source") if isinstance(request, Mapping) else None
                if isinstance(source, Mapping) and isinstance(source.get("identity"), str):
                    by_source.setdefault(source["identity"], []).append(span)

        for source_id, content in material.items():
            markers, marker_notes = _projection_marker_observation(
                source_id, content, workspace=root
            )
            notes: list[str] = []
            if not coordinate_matches:
                notes.append("coverage_coordinate_mismatch")
            if not profile_matches:
                notes.append("coverage_access_mismatch")
            candidates = by_source.get(source_id, [])
            if len(candidates) != 1:
                notes.append(
                    "coverage_span_missing" if not candidates else "coverage_span_ambiguous"
                )
            occurrences: list[dict[str, object]] = []
            proofs: list[dict[str, object]] = []
            windows: list[dict[str, object]] = []
            if not notes:
                occurrences, proofs, windows, scan_notes = _coverage_v3_fields(
                    candidates[0],
                    source_id=source_id,
                    content=content,
                    scoped_to_observed_sources=bool(resolve_kwargs.get("only_observed_sources")),
                )
                notes.extend(scan_notes)
            enriched[source_id] = {
                "tag": "playbill-next-source-observation-v4",
                "source_id": source_id,
                "document_id": document_ids[source_id],
                "observed_source_digest": "sha256:" + hashlib.sha256(content).hexdigest(),
                "byte_length": len(content),
                "marker_summaries": markers,
                "occurrences": occurrences,
                "commitment_scan_proofs": proofs,
                "citation_window_observations": windows,
                "scan_notes": sorted(set(notes), key=lambda item: item.encode("utf-8")),
                "marker_notes": list(marker_notes),
            }
        if getattr(coverage, "observation_receipt", None) is not None:
            base["observation_receipt"] = coverage.observation_receipt
        resolved_coordinate = coverage.coordinate if coordinate_matches else None
    else:
        if not coordinate_matches:
            base.pop("observed_roots", None)
        resolved_coordinate = pinned_coordinate if coordinate_matches else None

    for source_id, (content, content_digest) in unchanged_material.items():
        markers, marker_notes = _projection_marker_observation(source_id, content, workspace=root)
        unchanged_notes = [] if coordinate_matches else ["coverage_coordinate_mismatch"]
        enriched[source_id] = {
            "tag": "playbill-next-source-observation-v4",
            "source_id": source_id,
            "document_id": document_ids[source_id],
            "observed_source_digest": content_digest,
            "byte_length": len(content),
            "marker_summaries": markers,
            "occurrences": [],
            "commitment_scan_proofs": [],
            "citation_window_observations": [],
            "scan_notes": unchanged_notes,
            "marker_notes": list(marker_notes),
            "unchanged": True,
        }
    base["source_observations"] = [
        enriched[source_id] for source_id in sorted(enriched, key=lambda item: item.encode("utf-8"))
    ]
    if resolved_coordinate is not None and only_set is None:
        projection = observe_projection_coverage(
            workspace,
            coordinate=resolved_coordinate,
        )
        if projection is not None:
            base["projection_coverage"] = projection
    return base, resolved_coordinate


def refresh_workspace_floor(
    client: _FloorClient,
    instance_id: str,
    *,
    workspace: str | Path,
    at: contracts.AcceptedCoordinate | None = None,
) -> contracts.FloorRefreshResult:
    """Refresh only the local floor and report the coordinate actually written.

    A pinned request refuses a mismatched export before touching local files.
    No projection prose or declaration changes.
    """

    try:
        configured = configured_floor_output(workspace)
        if configured is None:
            return contracts.FloorRefreshResult(status="not_configured")
        relative_path, include = configured
        if hasattr(client, "host_workspace_registration"):
            delivered = daemon_floor_delivery(
                cast(_FloorDeliveryClient, client),
                instance_id,
                workspace,
                include=tuple(include),
                at=at,
            )
            if delivered is not None:
                written = delivered.written
                return contracts.FloorRefreshResult(
                    status="refreshed",
                    path=relative_path,
                    destination=written.destination,
                    floor_digest=written.floor_digest,
                    coordinate=written.coordinate,
                )
        if include:
            # Opt-in discovery cards are a full export's; they never travel in a delta.
            export = client.export_floor(instance_id, at=at, **floor_export_parts(include))
            if at is not None and export.coordinate != at:
                raise WorkspaceError("floor export differs from requested coordinate")
            written = materialize_floor(workspace, export=export)
            return contracts.FloorRefreshResult(
                status="refreshed",
                path=relative_path,
                destination=written.destination,
                floor_digest=written.floor_digest,
                coordinate=export.coordinate,
            )
        root = _workspace_root(workspace)
        destination = _relative_destination(root, relative_path)

        def fetch(generation: int | None, renderer: str | None) -> FloorDelta:
            delta = client.floor_delta(
                instance_id, at=at, base_generation=generation, base_renderer=renderer
            )
            # A pinned request refuses a mismatched answer before anything is written:
            # the whole coordinate, not only its Git OID.
            if at is not None and delta.head.coordinate().model_dump(mode="json") != at.model_dump(
                mode="json"
            ):
                raise WorkspaceError("floor delta differs from requested coordinate")
            return delta

        delta, applied = sync_floor_directory(fetch, destination)
        write_projection_index_for_delta(root, delta=delta, applied=applied)
        return contracts.FloorRefreshResult(
            status="refreshed",
            path=relative_path,
            destination=str(destination),
            floor_digest=applied.floor_digest,
            coordinate=contracts.AcceptedCoordinate.model_validate(
                delta.head.coordinate().model_dump(mode="json")
            ),
        )
    except Exception as exc:
        return contracts.FloorRefreshResult(status="failed", message=str(exc))


__all__ = [
    "WorkspaceAttachmentError",
    "WorkspaceDirectoryConflict",
    "WorkspaceError",
    "configured_floor_path",
    "next_unobserved_reasons",
    "observe_next_workspace",
    "observe_next_workspace_with_coverage",
    "observe_projection_coverage",
    "configured_floor_output",
    "floor_export_parts",
    "record_floor_output",
    "sync_floor_directory",
    "daemon_floor_delivery",
    "write_workspace_floor",
    "write_workspace_floor_delta",
    "refresh_workspace_floor",
    "validate_workspace_config_write",
    "verified_floor_files",
    "write_workspace_config",
    "write_projection_index",
    "write_projection_index_for_delta",
]
