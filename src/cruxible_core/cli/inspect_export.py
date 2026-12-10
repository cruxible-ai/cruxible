"""Client-side `.cruxible/inspect/` export model for heavy CLI responses.

Small CLI JSON summaries (``<= CLI_INLINE_MAX_BYTES``, 8 KiB) stay inline as compact JSON.
Heavy responses (``--detail proof``, decoded ``capture read`` bodies, large Document bodies,
or any CLI JSON payload past 8 KiB) auto-export into ``.cruxible/inspect/`` when a bound
workspace exists and emit a compact ``< 1 KiB`` receipt pointing to the local file.
Callers can pass ``--inline`` (or ``CRUXIBLE_CLI_INLINE=1``) to keep full output on stdout.
"""

from __future__ import annotations

import base64
import json
import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, TypeVar

import click

from cruxible_client.contracts.workspace_layout import INSPECT_PATH

#: Inline threshold for CLI JSON and Document body outputs (8 KiB).
CLI_INLINE_MAX_BYTES = 8 * 1024
#: Maximum files retained under ``.cruxible/inspect/`` (oldest pruned by mtime).
INSPECT_MAX_FILES = 50
_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_F = TypeVar("_F", bound=Callable[..., Any])


def _remember_inline(ctx: click.Context, _param: click.Parameter, value: bool) -> bool:
    if value:
        root = ctx.find_root()
        root.ensure_object(dict)
        if isinstance(root.obj, dict):
            root.obj["cli_inline"] = True
    return value


def inline_option(function: _F) -> _F:
    """``--inline``: keep heavy output inline on stdout instead of .cruxible/inspect/."""

    return click.option(
        "--inline",
        is_flag=True,
        expose_value=False,
        callback=_remember_inline,
        help="Keep full output inline on stdout instead of exporting to .cruxible/inspect/.",
    )(function)


def _root_obj() -> dict[str, Any]:
    ctx = click.get_current_context(silent=True)
    if ctx is None:
        return {}
    root = ctx.find_root()
    root.ensure_object(dict)
    return dict(root.obj) if isinstance(root.obj, Mapping) else {}


def inline_output_enabled(*, flag: bool = False) -> bool:
    """Whether ``--inline`` or ``CRUXIBLE_CLI_INLINE=1`` disables ``.cruxible/inspect/`` export."""

    if flag:
        return True
    if _root_obj().get("cli_inline"):
        return True
    return os.environ.get("CRUXIBLE_CLI_INLINE", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _bound_instance_id(binding_path: Path) -> str | None:
    try:
        raw = json.loads(binding_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, Mapping):
        return None
    val = raw.get("instance_id")
    return val if isinstance(val, str) and val else None


def inspect_workspace_root() -> Path | None:
    """Return the active workspace root when safe to export into ``.cruxible/inspect/``.

    Returns ``None`` when workspace discovery is off, no ``.cruxible/`` directory exists,
    or the command explicitly targets a different instance than the enclosing workspace's
    binding (for example unit tests invoking mock HTTP endpoints from a repo checkout).
    """

    obj = _root_obj()
    if obj.get("no_workspace"):
        return None
    raw_ws = obj.get("playbill_workspace")
    if not isinstance(raw_ws, str) or not raw_ws:
        return None
    ws = Path(raw_ws)
    if not (ws / ".cruxible").is_dir():
        return None

    binding = obj.get("workspace_binding_path")
    if isinstance(binding, str) and binding:
        active_instance = obj.get("instance_id")
        bound_instance = _bound_instance_id(Path(binding))
        if (
            active_instance
            and bound_instance
            and active_instance != bound_instance
            and obj.get("target_instance_source") == "explicit"
        ):
            return None
        return ws

    # Unbound `.cruxible/` directory: only export when CWD or CRUXIBLE_WORKSPACE names it directly.
    if os.environ.get("CRUXIBLE_WORKSPACE"):
        return ws
    try:
        if ws.resolve() == Path.cwd().resolve():
            return ws
    except OSError:
        return None
    return None


def safe_inspect_slug(raw: str, *, fallback: str = "output") -> str:
    cleaned = _SAFE_SLUG_RE.sub("_", raw.strip()).strip("._-")
    if not cleaned:
        return fallback
    return cleaned[:96]


def _ensure_inspect_dir(workspace: Path, category: str) -> Path:
    from cruxible_client.authoring.workspace import _ensure_workspace_config_ignored

    inspect_root = workspace / INSPECT_PATH
    target_dir = inspect_root / safe_inspect_slug(category, fallback="output")
    target_dir.mkdir(parents=True, exist_ok=True)
    # Keep `.cruxible/.ignore` and `.git/info/exclude` protecting inspect/.
    ignore_file = workspace / ".cruxible" / ".ignore"
    if not ignore_file.exists():
        try:
            ignore_file.write_text("floor/\ninspect/\n", encoding="utf-8")
        except OSError:
            pass
    try:
        _ensure_workspace_config_ignored(workspace)
    except OSError:
        pass
    return target_dir


def _prune_inspect_dir(inspect_root: Path, *, max_files: int = INSPECT_MAX_FILES) -> None:
    try:
        files = [path for path in inspect_root.rglob("*") if path.is_file()]
    except OSError:
        return
    if len(files) <= max_files:
        return
    try:
        files.sort(key=lambda item: item.stat().st_mtime)
    except OSError:
        return
    for victim in files[: len(files) - max_files]:
        try:
            victim.unlink()
        except OSError:
            pass


def _write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_bytes(data)
    tmp.replace(path)


def _describe_sections(data: Any) -> dict[str, Any]:
    if not isinstance(data, Mapping):
        return {}
    sections: dict[str, Any] = {}
    for key, val in list(data.items())[:12]:
        if isinstance(val, list | tuple):
            sections[str(key)] = f"{len(val)} items"
        elif isinstance(val, Mapping):
            sections[str(key)] = f"{len(val)} keys"
        elif isinstance(val, str) and len(val) > 120:
            sections[str(key)] = f"{len(val)} chars"
    return sections


def export_json_payload(
    data: Any,
    *,
    workspace: Path,
    category: str,
    slug: str,
) -> dict[str, Any]:
    """Write ``data`` as line-greppable JSON under ``.cruxible/inspect/`` and return a receipt."""

    target_dir = _ensure_inspect_dir(workspace, category)
    filename = f"{safe_inspect_slug(slug)}.json"
    out_path = target_dir / filename
    rendered = json.dumps(data, indent=2, ensure_ascii=False, default=str) + "\n"
    raw = rendered.encode("utf-8")
    _write_atomic(out_path, raw)
    _prune_inspect_dir(workspace / INSPECT_PATH)
    rel = out_path.relative_to(workspace).as_posix()
    receipt: dict[str, Any] = {
        "exported_to": rel,
        "bytes": len(raw),
        "lines": rendered.count("\n"),
    }
    sections = _describe_sections(data)
    if sections:
        receipt["sections"] = sections
    receipt["hint"] = f"Inspect with `rg <pattern> {rel}` or rerun with --inline"
    return receipt


def export_text_payload(
    text: str,
    *,
    workspace: Path,
    category: str,
    slug: str,
    ext: str = ".txt",
) -> dict[str, Any]:
    """Write a large text body under ``.cruxible/inspect/`` and return a compact receipt."""

    target_dir = _ensure_inspect_dir(workspace, category)
    suffix = ext if ext.startswith(".") else f".{ext}"
    out_path = target_dir / f"{safe_inspect_slug(slug)}{suffix}"
    raw = text.encode("utf-8")
    _write_atomic(out_path, raw)
    _prune_inspect_dir(workspace / INSPECT_PATH)
    rel = out_path.relative_to(workspace).as_posix()
    return {
        "exported_to": rel,
        "bytes": len(raw),
        "lines": text.count("\n") + (0 if not text or text.endswith("\n") else 1),
        "hint": f"Inspect with `rg <pattern> {rel}` or rerun with --inline",
    }


def _guess_extension(media_type: str | None, raw_bytes: bytes) -> str:
    mt = (media_type or "").lower().split(";", 1)[0].strip()
    if mt in {"application/json", "text/json"} or mt.endswith("+json"):
        return ".json"
    if mt in {"text/markdown", "text/x-markdown"}:
        return ".md"
    if mt in {"text/x-python", "application/x-python-code"}:
        return ".py"
    if mt in {"application/yaml", "text/yaml", "application/x-yaml"}:
        return ".yaml"
    if mt.startswith("text/"):
        return ".txt"
    try:
        decoded = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return ".bin"
    stripped = decoded.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            json.loads(decoded)
            return ".json"
        except ValueError:
            pass
    return ".txt"


def capture_metadata_only(result: Any) -> dict[str, Any]:
    """Return a ``CaptureRead`` JSON dict with raw base64/material bodies omitted."""

    dumped: dict[str, Any] = result.model_dump(mode="json")
    material = dumped.get("material")
    if isinstance(material, dict):
        body_access = material.get("body_access")
        if isinstance(body_access, dict) and body_access.get("body_base64") is not None:
            body_access.pop("body_base64", None)
            dumped["body_omitted"] = True
        if material.get("canonical_material") is not None:
            material.pop("canonical_material", None)
            dumped["body_omitted"] = True
    return dumped


def export_capture_read(result: Any, *, workspace: Path) -> dict[str, Any] | None:
    """Decode a verified ``CaptureRead`` body into ``.cruxible/inspect/captures/`` + sidecar."""

    material = getattr(result, "material", None)
    if material is None:
        return None
    body_access = getattr(material, "body_access", None)
    raw_bytes: bytes | None = None
    ext = ".bin"
    envelope = getattr(result, "envelope", None)
    media_type = getattr(envelope, "media_type", None)

    if body_access is not None and getattr(body_access, "body_base64", None) is not None:
        raw_bytes = base64.b64decode(body_access.body_base64, validate=True)
        ext = _guess_extension(media_type, raw_bytes)
    elif getattr(material, "canonical_material", None) is not None:
        raw_bytes = (
            json.dumps(material.canonical_material, indent=2, ensure_ascii=False, default=str)
            + "\n"
        ).encode("utf-8")
        ext = ".json"
    else:
        return None

    digest = str(getattr(result, "capture_digest", ""))
    handle = "CAP-" + digest.removeprefix("sha256:")[:12]
    target_dir = _ensure_inspect_dir(workspace, "captures")
    body_path = target_dir / f"{safe_inspect_slug(handle)}{ext}"
    meta_path = target_dir / f"{safe_inspect_slug(handle)}.meta.json"
    _write_atomic(body_path, raw_bytes)
    meta_bytes = (
        json.dumps(capture_metadata_only(result), indent=2, ensure_ascii=False, default=str) + "\n"
    ).encode("utf-8")
    _write_atomic(meta_path, meta_bytes)
    _prune_inspect_dir(workspace / INSPECT_PATH)

    body_rel = body_path.relative_to(workspace).as_posix()
    meta_rel = meta_path.relative_to(workspace).as_posix()
    receipt: dict[str, Any] = {
        "status": result.status,
        "capture": handle,
        "capture_digest": digest,
        "bytes": len(raw_bytes),
        "exported_to": body_rel,
        "meta_path": meta_rel,
        "hint": f"Inspect decoded body at {body_rel} (or rerun with --inline)",
    }
    if media_type:
        receipt["media_type"] = media_type
    return receipt


__all__ = [
    "CLI_INLINE_MAX_BYTES",
    "INSPECT_MAX_FILES",
    "capture_metadata_only",
    "export_capture_read",
    "export_json_payload",
    "export_text_payload",
    "inline_output_enabled",
    "inspect_workspace_root",
    "safe_inspect_slug",
]
