"""`cruxible secret`: local operator custody for Provider credentials.

Manages local file-backed Provider secrets under
``<state-root>/daemon/provider-secrets/`` directly from the operator's machine.
No served HTTP or MCP API exposes secret custody: material is read only from a
hidden prompt, stdin, a local file, or an environment variable, never from a
command-line argument, and never printed back.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import click
from pydantic import ValidationError

from cruxible_client.contracts.provider_execution import (
    ProviderSecretBindingIdentity,
    ProviderSecretReference,
    provider_secret_binding_identity_digest,
)
from cruxible_core.cli.commands._common import _emit_json
from cruxible_core.cli.main import handle_errors
from cruxible_core.providers.provider_local_runtime import FileProviderSecretStore
from cruxible_core.providers.provider_process_leases import ProviderLocalRuntimeRefused
from cruxible_core.providers.provider_runtime_contract import MAX_PROVIDER_SECRET_BUNDLE_BYTES
from cruxible_core.server.config import get_server_state_root


def _parse_secret_ref(ref: str) -> tuple[str, str]:
    realm, sep, name = ref.partition("/")
    if (
        not sep
        or "/" in name
        or not realm
        or not name
        or realm.startswith(".")
        or name.startswith(".")
    ):
        raise click.BadParameter(
            "secret reference must be '<realm>/<name>' with plain nonempty components "
            "not starting with '.'",
            param_hint="REF",
        )
    try:
        ProviderSecretBindingIdentity(realm=realm, name=name)
    except ValidationError as exc:
        raise click.BadParameter(str(exc), param_hint="REF") from exc
    return realm, name


def _store(state_root: Path | None) -> tuple[Path, FileProviderSecretStore]:
    root = (
        Path(os.path.abspath(state_root.expanduser()))
        if state_root is not None
        else get_server_state_root()
    )
    try:
        store = FileProviderSecretStore(root / "daemon" / "provider-secrets", anchor=root)
    except (ProviderLocalRuntimeRefused, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    return root, store


def _strip_single_trailing_newline(value: str) -> str:
    if value.endswith("\r\n"):
        return value[:-2]
    if value.endswith("\n"):
        return value[:-1]
    return value


def _read_secret_material(
    ref: str,
    *,
    from_stdin: bool,
    from_file: Path | None,
    from_env: str | None,
) -> str:
    sources = sum(
        (
            1 if from_stdin else 0,
            1 if from_file is not None else 0,
            1 if from_env is not None else 0,
        )
    )
    if sources > 1:
        raise click.UsageError("--from-stdin, --from-file, and --from-env are mutually exclusive")
    if from_stdin:
        stdin_buffer = getattr(sys.stdin, "buffer", None)
        raw = stdin_buffer.read().decode("utf-8") if stdin_buffer is not None else sys.stdin.read()
        material = _strip_single_trailing_newline(raw)
    elif from_file is not None:
        material = _strip_single_trailing_newline(from_file.read_bytes().decode("utf-8"))
    elif from_env is not None:
        env_value = os.environ.get(from_env)
        if env_value is None:
            raise click.ClickException(f"environment variable {from_env!r} is not set")
        material = env_value
    else:
        material = click.prompt(
            f"Secret value for {ref}",
            hide_input=True,
            confirmation_prompt=True,
        )
    if not material:
        raise click.UsageError("secret material must not be empty")
    if len(material.encode("utf-8")) > MAX_PROVIDER_SECRET_BUNDLE_BYTES:
        raise click.UsageError(
            f"secret material exceeds the {MAX_PROVIDER_SECRET_BUNDLE_BYTES}-byte channel limit"
        )
    return material


@click.group("secret")
def secret_group() -> None:
    """Manage local operator-custody Provider secrets (never served over HTTP or MCP)."""


@secret_group.command("set")
@click.argument("ref", metavar="REALM/NAME")
@click.option(
    "--epoch",
    default=None,
    help="Explicit epoch identifier; omitted auto-increments the active epoch (1, 2, ...).",
)
@click.option(
    "--from-stdin",
    is_flag=True,
    default=False,
    help="Read secret material from standard input.",
)
@click.option(
    "--from-file",
    type=click.Path(exists=True, dir_okay=False, readable=True, path_type=Path),
    default=None,
    help="Read secret material from a local UTF-8 file.",
)
@click.option(
    "--from-env",
    metavar="VAR",
    default=None,
    help="Read secret material from an environment variable.",
)
@click.option(
    "--state-root",
    type=click.Path(path_type=Path, file_okay=False),
    default=None,
    help="Daemon state root (defaults to CRUXIBLE_STATE_ROOT or ~/.cruxible).",
)
@click.option("--json", "output_json", is_flag=True, default=False, help="Emit JSON metadata.")
@handle_errors
def secret_set(
    ref: str,
    epoch: str | None,
    from_stdin: bool,
    from_file: Path | None,
    from_env: str | None,
    state_root: Path | None,
    output_json: bool,
) -> None:
    """Store a credential epoch in local custody and mark it active.

    Material is read from a hidden interactive prompt by default, or via
    --from-stdin, --from-file, or --from-env. Secret values are never accepted
    as positional arguments or flags, and never echoed back.
    """

    realm, name = _parse_secret_ref(ref)
    if epoch is not None:
        if epoch.startswith("."):
            raise click.BadParameter("epoch may not start with '.'", param_hint="--epoch")
        try:
            ProviderSecretReference(
                realm=realm,
                name=name,
                epoch=epoch,
                resolver_kind="file",
            )
        except ValidationError as exc:
            raise click.BadParameter(str(exc), param_hint="--epoch") from exc
    root, store = _store(state_root)
    material = _read_secret_material(
        f"{realm}/{name}",
        from_stdin=from_stdin,
        from_file=from_file,
        from_env=from_env,
    )
    try:
        reference = store.store_next(realm, name, material, epoch=epoch, set_active=True)
    except ProviderLocalRuntimeRefused as exc:
        raise click.ClickException(str(exc)) from exc
    chosen_epoch = reference.epoch
    digest = provider_secret_binding_identity_digest(
        ProviderSecretBindingIdentity(realm=realm, name=name)
    )
    if output_json:
        _emit_json(
            {
                "state_root": str(root),
                "realm": realm,
                "name": name,
                "ref": reference.ref,
                "epoch": chosen_epoch,
                "active": True,
                "binding_identity_digest": digest,
            }
        )
        return
    click.echo(f"Stored {reference.ref} epoch {chosen_epoch} ({digest[:19]})")


@secret_group.command("list")
@click.option(
    "--realm",
    default=None,
    help="Show only secrets in this realm.",
)
@click.option(
    "--state-root",
    type=click.Path(path_type=Path, file_okay=False),
    default=None,
    help="Daemon state root (defaults to CRUXIBLE_STATE_ROOT or ~/.cruxible).",
)
@click.option("--json", "output_json", is_flag=True, default=False, help="Emit JSON metadata.")
@handle_errors
def secret_list(
    realm: str | None,
    state_root: Path | None,
    output_json: bool,
) -> None:
    """List locally stored Provider secret metadata (never secret values)."""

    root, store = _store(state_root)
    try:
        rows = store.list(realm=realm)
    except ValidationError as exc:
        raise click.BadParameter(str(exc), param_hint="--realm") from exc
    except ProviderLocalRuntimeRefused as exc:
        raise click.ClickException(str(exc)) from exc
    if output_json:
        _emit_json(
            {
                "state_root": str(root),
                "secrets": [
                    {
                        "realm": row.realm,
                        "name": row.name,
                        "ref": row.ref,
                        "epoch": row.epoch,
                        "active": row.active,
                        "binding_identity_digest": row.binding_identity_digest,
                    }
                    for row in rows
                ],
            }
        )
        return
    if not rows:
        click.echo("No secrets stored.")
        return
    ref_width = max(len(row.ref) for row in rows)
    epoch_width = max(len(row.epoch) for row in rows)
    for row in rows:
        marker = "*" if row.active else " "
        click.echo(
            f"{marker} {row.ref:<{ref_width}}  epoch {row.epoch:<{epoch_width}}  "
            f"{row.binding_identity_digest[:19]}"
        )


@secret_group.command("remove")
@click.argument("ref", metavar="REALM/NAME")
@click.option(
    "--epoch",
    default=None,
    help="Remove only this epoch; omitted removes all stored epochs of REALM/NAME.",
)
@click.option(
    "--state-root",
    type=click.Path(path_type=Path, file_okay=False),
    default=None,
    help="Daemon state root (defaults to CRUXIBLE_STATE_ROOT or ~/.cruxible).",
)
@click.option("--json", "output_json", is_flag=True, default=False, help="Emit JSON metadata.")
@handle_errors
def secret_remove(
    ref: str,
    epoch: str | None,
    state_root: Path | None,
    output_json: bool,
) -> None:
    """Remove one epoch or all epochs of a locally stored Provider secret."""

    realm, name = _parse_secret_ref(ref)
    root, store = _store(state_root)
    try:
        removed = store.delete(realm, name, epoch=epoch)
    except ValidationError as exc:
        raise click.BadParameter(str(exc), param_hint="--epoch") from exc
    except ProviderLocalRuntimeRefused as exc:
        raise click.ClickException(str(exc)) from exc
    if not removed:
        qualifier = "" if epoch is None else f" epoch {epoch}"
        raise click.ClickException(f"secret {realm}/{name}{qualifier} not found")
    active = store.active_epoch(realm, name)
    if output_json:
        _emit_json(
            {
                "state_root": str(root),
                "realm": realm,
                "name": name,
                "ref": f"{realm}/{name}",
                "removed_epochs": list(removed),
                "active_epoch": active,
            }
        )
        return
    suffix = "" if active is None else f" (active epoch now {active})"
    click.echo(f"Removed {realm}/{name} epoch(s): {', '.join(removed)}{suffix}")
