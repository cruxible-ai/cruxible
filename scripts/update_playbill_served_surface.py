"""Regenerate the ratified Cruxible v1 served-surface inventory.

What the pin covers, and what it did not until 2026-09-09. Each HTTP route's
request and response digest is taken over the RESOLVED JSON schema, so a field
added, renamed, retyped or removed inside a request body moves the pin. Before
that the digest was taken over FastAPI's `{"$ref": ...}`, which hashed a
component name: adding `git_object_format` to the init request moved nothing,
because the digest space was model names rather than schemas. Two routes
carrying the same model also shared one digest -- at the pin before this one,
78 routes had 77 response bodies between them and only 64 distinct response
digests. (Requests collided less: 48 of those 78 routes carried a request
body and each already digested distinctly, so the request-side defect was
blindness to field changes rather than collision.) A model that refers to
itself is inlined until it repeats and then left as a stable marker, so a
recursive body still digests deterministically.

Reviewers should expect request-body deltas to appear here now. A patch that
touches a served request model moves this snapshot even when no route, verb or
tool was added, and that movement is the freeze working rather than noise.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import inspect
import io
import json
import re
import textwrap
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import get_args, get_origin

REPO_ROOT = Path(__file__).resolve().parents[1]
FACADE = REPO_ROOT / "src/cruxible_core/runtime/playbill_api.py"
SNAPSHOT = REPO_ROOT / "tests/goldens/playbill/served-surface-dp0b-v1.json"
_COMPONENT_PREFIX = "#/components/schemas/"

FORMAT = "playbill-served-surface-v1"
# Attribution is by role: a public artifact never carries a person's name.
RATIFIED_BY = "maintainer"
_REGISTER_ENTRY_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{2,127}$")


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def surface_digest(surface: Mapping[str, object]) -> str:
    """Return the exact digest committed by a succession block."""
    return "sha256:" + hashlib.sha256(_canonical_json(surface).encode()).hexdigest()


def _resolve_schema(
    schema: object,
    components: Mapping[str, object],
    seen: tuple[str, ...] = (),
) -> object:
    """Inline every `$ref` so the digest is over the SCHEMA, not the model name.

    FastAPI puts `{"$ref": "#/components/schemas/Foo"}` where a request or
    response body goes, and digesting that hashed a component NAME. Renaming,
    adding, retyping or removing any field inside a request model moved no pin
    at all, because the digest space was model names: every request body under
    one model name digested identically no matter what the model said. Routes
    sharing a model also shared a digest -- 77 response bodies across the 78
    routes pinned before this change carried 64 distinct response digests,
    while the 48 request bodies among them happened to name 48 distinct models
    and so collided nowhere. The MCP lane was pinned properly the whole
    time -- its tool schemas are inlined already -- so the same artifact was
    honest about one transport and silent about the other.

    A model that refers to itself is inlined until it repeats, then left as a
    marker naming the cycle: the marker is stable, so a recursive model still
    digests deterministically and still moves when anything inside it moves.
    """

    if isinstance(schema, list):
        return [_resolve_schema(item, components, seen) for item in schema]
    if not isinstance(schema, Mapping):
        return schema
    reference = schema.get("$ref")
    if isinstance(reference, str) and reference.startswith(_COMPONENT_PREFIX):
        name = reference[len(_COMPONENT_PREFIX) :]
        if name in seen:
            return {"$recursive_ref": name}
        target = components.get(name)
        if target is None:
            return dict(schema)
        resolved = _resolve_schema(target, components, (*seen, name))
        siblings = {key: value for key, value in schema.items() if key != "$ref"}
        if not siblings or not isinstance(resolved, dict):
            return resolved
        inlined = {key: _resolve_schema(value, components, seen) for key, value in siblings.items()}
        return {**resolved, **inlined}
    return {key: _resolve_schema(value, components, seen) for key, value in schema.items()}


def _schema_digest(schema: object, components: Mapping[str, object] | None = None) -> str | None:
    if schema is None:
        return None
    resolved = schema if components is None else _resolve_schema(schema, components)
    return "sha256:" + hashlib.sha256(_canonical_json(resolved).encode()).hexdigest()


def _facade_operations(path: Path = FACADE) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return sorted(
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name.startswith("playbill_")
    )


def _client_public_methods() -> frozenset[str]:
    from cruxible_client import CruxibleClient

    return frozenset(
        name
        for name, value in vars(CruxibleClient).items()
        if callable(value) and not name.startswith("_")
    )


# `cruxible_core.adapters.block_detach` is the caller-side page editor the CLI
# and MCP share; the join follows it like the client package it hands the
# client to.
_JOIN_MODULE_PREFIXES = (
    "cruxible_core.mcp.",
    "cruxible_client.",
    "cruxible_core.adapters.block_detach",
)


def _client_operations(
    function: Callable[..., object], *, seen: set[object] | None = None
) -> set[str]:
    """The daemon client operations one MCP handler reaches, transitively.

    Every MCP tool runs on the daemon through the client, so the client
    operations a handler calls are the published join to the HTTP routes (and,
    through each route's own `facade_operations`, to the facade verbs). A
    handler reaches an operation three ways and all three count: it calls
    `client.<op>` itself (a lambda included); it delegates to a sibling handler
    or helper that does; or it hands the client to shared client-side code
    (`repin_projection_block(client, ...)`) whose body calls it. The closure
    follows named functions of the MCP and client packages (and the shared
    block-detach adapter) only.
    """

    visited = set() if seen is None else seen
    unwrapped = inspect.unwrap(function)
    if unwrapped in visited:
        return set()
    visited.add(unwrapped)
    try:
        source = textwrap.dedent(inspect.getsource(unwrapped))
    except (OSError, TypeError):
        return set()
    tree = ast.parse(source)
    methods = _client_public_methods()
    reached = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "client"
        and node.func.attr in methods
    }
    namespace = getattr(unwrapped, "__globals__", {})
    for name in sorted({node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}):
        target = namespace.get(name)
        if inspect.isfunction(target) and target.__module__.startswith(_JOIN_MODULE_PREFIXES):
            reached |= _client_operations(target, seen=visited)
    return reached


# The ratified surface records these Python labels alongside resolved wire schemas.
# Preserve the labels across internal package moves; they are not import aliases.
# Request/response schemas and all other surface fields are still compared exactly.
_FROZEN_MODEL_MODULE_LABELS = {
    "cruxible_client.contracts._root": "cruxible_client.contracts",
    "cruxible_client.contracts.get_request": "cruxible_client.contracts.get_reads",
    "cruxible_client.contracts.line_run": "cruxible_core.service.playbill_procedure_runs",
    "cruxible_client.contracts.next_reads": "cruxible_client.contracts",
    "cruxible_client.contracts.projection": "cruxible_client.contracts.orient",
    "cruxible_client.contracts.proposal_list": "cruxible_client.contracts",
    "cruxible_core.claims.claim_type_migrations": "cruxible_core.playbill.claim_type_migrations",
    "cruxible_core.service.procedures.procedure_runs": (
        "cruxible_core.service.playbill_procedure_runs"
    ),
}
_FROZEN_CLI_DELEGATE_MODULE_LABELS = {
    "cruxible_core.cli.commands.read_commands": "cruxible_core.cli.commands.playbill",
}


def _type_name(annotation: object) -> str | None:
    if annotation is None:
        return None
    origin = get_origin(annotation)
    if origin is not None:
        args = ",".join(filter(None, (_type_name(arg) for arg in get_args(annotation))))
        if origin.__module__ == "builtins":
            origin_name = origin.__qualname__
        else:
            origin_name = f"{origin.__module__}.{origin.__qualname__}"
        return f"{origin_name}[{args}]"
    module = getattr(annotation, "__module__", None)
    qualname = getattr(annotation, "__qualname__", None)
    if isinstance(module, str) and isinstance(qualname, str):
        label = _FROZEN_MODEL_MODULE_LABELS.get(module, module)
        return qualname if module == "builtins" else f"{label}.{qualname}"
    return str(annotation)


def _called_attributes(function: Callable[..., object], owner: str) -> list[str]:
    source = textwrap.dedent(inspect.getsource(inspect.unwrap(function)))
    tree = ast.parse(source)
    return sorted(
        {
            node.func.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == owner
        }
    )


def _http_surface() -> list[dict[str, object]]:
    from cruxible_core.server.app import create_app, iter_api_routes

    app = create_app()
    openapi = app.openapi()
    components = openapi.get("components", {}).get("schemas", {})
    result: list[dict[str, object]] = []
    for route in iter_api_routes(app.routes):
        endpoint = inspect.unwrap(route.endpoint)
        if endpoint.__module__ not in {
            "cruxible_core.server.routes.playbill",
            "cruxible_core.server.routes.events",
        }:
            continue
        body_field = route.body_field
        request_annotation = None if body_field is None else body_field.field_info.annotation
        for method in sorted(route.methods or ()):
            operation = openapi["paths"][route.path][method.lower()]
            request_schema = (
                operation.get("requestBody", {})
                .get("content", {})
                .get("application/json", {})
                .get("schema")
            )
            response_schema = (
                operation.get("responses", {})
                .get("200", {})
                .get("content", {})
                .get("application/json", {})
                .get("schema")
            )
            result.append(
                {
                    "method": method,
                    "path": route.path,
                    "request_model": _type_name(request_annotation),
                    "request_schema_digest": _schema_digest(request_schema, components),
                    "response_model": _type_name(route.response_model),
                    "response_schema_digest": _schema_digest(response_schema, components),
                    "delegate": f"{endpoint.__module__}.{endpoint.__qualname__}",
                    "facade_operations": _called_attributes(endpoint, "playbill_api"),
                }
            )
    return sorted(result, key=lambda row: (str(row["path"]), str(row["method"])))


def _mcp_surface() -> list[dict[str, object]]:
    from mcp.server.fastmcp import FastMCP

    from cruxible_core.mcp import handlers as mcp_handlers
    from cruxible_core.mcp.tools import register_tools
    from cruxible_core.runtime.permissions import TOOL_PERMISSIONS

    server = FastMCP("playbill-v1-served-surface")
    register_tools(server)
    tools = getattr(server, "_tool_manager").list_tools()
    result: list[dict[str, object]] = []
    for tool in tools:
        function = inspect.unwrap(tool.fn)
        handler_calls = _called_attributes(function, "handlers")
        delegate = (
            f"cruxible_core.mcp.handlers.{handler_calls[0]}"
            if len(handler_calls) == 1
            else f"{function.__module__}.{function.__name__}"
        )
        result.append(
            {
                "name": tool.name,
                "permission": TOOL_PERMISSIONS[tool.name].name,
                "delegate": delegate,
                # The published tool-to-client-operation join, per tool: MCP
                # reaches the facade only through the daemon's routes.
                "client_operations": sorted(
                    {
                        operation
                        for handler in handler_calls
                        for operation in _client_operations(getattr(mcp_handlers, handler))
                    }
                ),
                "input_schema_digest": _schema_digest(tool.parameters),
                "output_schema_digest": _schema_digest(tool.output_schema),
            }
        )
    return sorted(result, key=lambda row: str(row["name"]))


# Client operations that share their name with a builtin mapping, sequence, text
# or file method (``get``, ``write``): counted only when called on ``client``, so
# ``obj.get(...)`` on a dict is no client operation.
_BUILTIN_METHOD_NAMES = frozenset(
    name
    for kind in (dict, list, set, str, bytes, io.TextIOBase, io.BufferedIOBase)
    for name in dir(kind)
    if not name.startswith("_")
)


def _cli_client_calls(
    callback: Callable[..., object], *, seen: set[object] | None = None
) -> list[str]:
    """The daemon client operations one CLI command reaches, transitively.

    A command reaches an operation when its callback calls ``<client>.<op>``
    itself (a lambda or nested function included) or calls a module-level
    helper of its own module that does, followed transitively as the MCP join
    follows handlers. A builtin-named operation counts only on ``client``.
    """

    methods = _client_public_methods()
    visited = set() if seen is None else seen
    unwrapped = inspect.unwrap(callback)
    if unwrapped in visited:
        return []
    visited.add(unwrapped)
    try:
        source = textwrap.dedent(inspect.getsource(unwrapped))
    except (OSError, TypeError):
        return []
    tree = ast.parse(source)
    reached = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in methods
        and (
            node.func.attr not in _BUILTIN_METHOD_NAMES
            or (isinstance(node.func.value, ast.Name) and node.func.value.id == "client")
        )
    }
    module = getattr(unwrapped, "__module__", None)
    namespace = getattr(unwrapped, "__globals__", {})
    for name in sorted({node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}):
        target = namespace.get(name)
        if inspect.isfunction(target) and target.__module__ == module:
            reached.update(_cli_client_calls(target, seen=visited))
    return sorted(reached)


def _cli_surface() -> list[dict[str, object]]:
    import click

    from cruxible_core.cli.main import cli

    result: list[dict[str, object]] = []

    def visit(command: click.Command, path: tuple[str, ...]) -> None:
        loader = getattr(command, "_load", None)
        loaded = loader() if callable(loader) else command
        if isinstance(loaded, click.Group):
            for name, child in sorted(loaded.commands.items()):
                visit(child, (*path, name))
            return
        callback = loaded.callback
        if callback is None:
            raise RuntimeError(f"CLI leaf {' '.join(path)!r} has no callback")
        unwrapped = inspect.unwrap(callback)
        delegate_module = _FROZEN_CLI_DELEGATE_MODULE_LABELS.get(
            unwrapped.__module__, unwrapped.__module__
        )
        result.append(
            {
                "command": " ".join(path),
                "delegate": f"{delegate_module}.{unwrapped.__qualname__}",
                "client_operations": _cli_client_calls(unwrapped),
            }
        )

    visit(cli, ())
    return sorted(result, key=lambda row: str(row["command"]))


def generate_served_surface() -> dict[str, object]:
    """Discover every frozen v1 public entry and its delegation metadata."""
    return {
        "facade_verbs": _facade_operations(),
        "http_routes": _http_surface(),
        "mcp_tools": _mcp_surface(),
        "cli_leaves": _cli_surface(),
    }


def verify_served_surface_snapshot(
    snapshot: Mapping[str, object],
    *,
    live_surface: Mapping[str, object] | None = None,
) -> None:
    """Refuse malformed succession evidence or any drift from the live surface."""
    if snapshot.get("format") != FORMAT:
        raise ValueError(f"served-surface format must be {FORMAT!r}")
    succession = snapshot.get("succession")
    if not isinstance(succession, Mapping) or set(succession) != {
        "register_entry",
        "ratified_by",
        "surface_digest",
    }:
        raise ValueError("served-surface succession block has the wrong shape")
    register_entry = succession.get("register_entry")
    if not isinstance(register_entry, str) or _REGISTER_ENTRY_RE.fullmatch(register_entry) is None:
        raise ValueError("served-surface succession register_entry is invalid")
    if succession.get("ratified_by") != RATIFIED_BY:
        raise ValueError(f"served-surface succession must be ratified by {RATIFIED_BY}")
    surface = snapshot.get("surface")
    if not isinstance(surface, Mapping):
        raise ValueError("served-surface snapshot has no surface object")
    if succession.get("surface_digest") != surface_digest(surface):
        raise ValueError("served-surface succession digest does not match its surface")
    expected = generate_served_surface() if live_surface is None else live_surface
    if surface != expected:
        raise ValueError("live Cruxible served surface differs from the ratified v1 inventory")


def _render(snapshot: Mapping[str, object]) -> bytes:
    return (json.dumps(snapshot, indent=2, sort_keys=True) + "\n").encode()


def update_snapshot(path: Path = SNAPSHOT, *, succession: str | None) -> bool:
    """Write a moved surface only when a ratified register entry is supplied."""
    live_surface = generate_served_surface()
    existing: Mapping[str, object] | None = None
    if path.exists():
        parsed = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(parsed, Mapping):
            existing = parsed
    if existing is not None and existing.get("surface") == live_surface:
        verify_served_surface_snapshot(existing, live_surface=live_surface)
        return False
    if succession is None:
        raise ValueError("served-surface movement requires --succession <register-entry-id>")
    if _REGISTER_ENTRY_RE.fullmatch(succession) is None:
        raise ValueError("--succession must be a stable lower-case register-entry id")
    snapshot = {
        "format": FORMAT,
        "succession": {
            "register_entry": succession,
            "ratified_by": RATIFIED_BY,
            "surface_digest": surface_digest(live_surface),
        },
        "surface": live_surface,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_render(snapshot))
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--succession", help="Ratified register-entry id authorizing movement.")
    parser.add_argument("--snapshot", type=Path, default=SNAPSHOT)
    args = parser.parse_args(argv)
    try:
        changed = update_snapshot(args.snapshot, succession=args.succession)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    state = "Wrote" if changed else "Verified"
    try:
        display_path = args.snapshot.relative_to(REPO_ROOT)
    except ValueError:
        display_path = args.snapshot
    print(f"{state} {display_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
