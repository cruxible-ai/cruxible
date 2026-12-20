"""Cloud commands have their own endpoint, credentials and organization."""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import webbrowser
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stdout
from pathlib import Path

import click
import httpx
from pydantic import ValidationError

from cruxible_client.cloud import (
    CloudApiError,
    CruxibleCloudClient,
    DeclarativeDeployRequest,
    DeployFromSnapshotRef,
    DeviceAuthStartResponse,
)
from cruxible_client.cloud.contracts import MAX_ARCHIVE, MAX_INLINE
from cruxible_client.cloud.sessions import (
    load_sessions,
    normalize_api_url,
    remove_session,
    save_session,
)
from cruxible_client.contracts.types import TrustRoot
from cruxible_core.cli.main import handle_errors
from cruxible_core.cli.payloads import PayloadFile, read_payload_bytes
from cruxible_core.cloud.snapshot import (
    pack_local_world_snapshot,
    unpack_world_snapshot,
    verify_world_snapshot_archive,
)
from cruxible_core.errors import CoreError

_api = click.option(
    "--api-url", envvar="CRUXIBLE_CLOUD_API_URL", help="Cloud origin. Defaults to the last login."
)
_org = click.option(
    "--org",
    envvar="CRUXIBLE_CLOUD_ORG_ID",
    help="Organization ID. Defaults to the stored organization.",
)
_key = click.option("--api-key", help="Cloud bearer key. Prefer CRUXIBLE_CLOUD_API_KEY.")
_token = click.option("--session-token", help="Human session. Prefer CRUXIBLE_CLOUD_SESSION_TOKEN.")
_json = click.option("--json", "as_json", is_flag=True, help="Write the result as JSON.")
_at = click.option(
    "--at", help="Generation number, Git OID prefix, semantic root, generation root or head."
)


@contextmanager
def _errors() -> Iterator[None]:
    try:
        yield
    except CloudApiError as exc:
        raise click.ClickException(str(exc)) from None
    except (ValidationError, json.JSONDecodeError):
        raise click.ClickException(
            "Invalid Cloud spec, session file or response. Check the schema."
        ) from None
    except (httpx.HTTPError, httpx.InvalidURL):
        raise click.ClickException(
            "Cloud request failed. Check the API URL and connection."
        ) from None
    except FileExistsError:
        raise click.ClickException("Output already exists. Choose a new path.") from None
    except (CoreError, TimeoutError, ValueError) as exc:
        raise click.ClickException(str(exc)) from None
    except OSError:
        raise click.ClickException(
            "Cannot read or write Cloud files. Check paths and permissions."
        ) from None


def _target(api_url: str | None, org: str | None) -> tuple[str, str]:
    store = load_sessions()
    url = api_url or store.default_api_url
    if not url:
        raise click.UsageError("Set --api-url or CRUXIBLE_CLOUD_API_URL.")
    url = normalize_api_url(url)
    session = store.sessions.get(url)
    return url, org or (session.org_id if session else None) or ""


def _client(
    url: str, org: str, api_key: str | None, session_token: str | None
) -> CruxibleCloudClient:
    if not org:
        raise click.UsageError("Set --org or log in with an organization.")
    return CruxibleCloudClient(url, api_key=api_key, session_token=session_token)


@click.command()
@_api
@_org
@click.option("--no-browser", is_flag=True)
@click.option("--timeout", type=click.IntRange(min=1), help="Maximum seconds to wait for approval.")
@click.option("--status", is_flag=True, help="Show stored session metadata.")
@click.option("--logout", is_flag=True, help="Forget this API's local session.")
@_json
@handle_errors
def login(
    api_url: str | None,
    org: str | None,
    no_browser: bool,
    timeout: int | None,
    status: bool,
    logout: bool,
    as_json: bool,
) -> None:
    """Sign in to Cruxible Cloud from this device."""
    if status and logout:
        raise click.UsageError("Choose either --status or --logout.")
    with _errors():
        url, organization = _target(api_url, org)
        if logout:
            remove_session(url)
        elif not status:

            def display(grant: DeviceAuthStartResponse) -> None:
                uri = normalize_api_url(grant.verification_uri)
                target, api = httpx.URL(uri), httpx.URL(url)
                if (target.scheme, target.raw_host, target.port) != (
                    api.scheme,
                    api.raw_host,
                    api.port,
                ):
                    raise click.ClickException(
                        "Device verification URL must match the configured Cloud API origin."
                    )
                click.echo(f"Open {uri} and enter {grant.user_code}", err=True)
                if target.scheme == "https" and not (no_browser or as_json):
                    webbrowser.open(uri)

            with CruxibleCloudClient(url) as client:
                grant = client.complete_device_login(on_code=display, timeout=timeout)
            save_session(url, grant, org_id=organization or None)
        session = load_sessions().sessions.get(url)
        data = dict(api_url=url, logged_in=session is not None)
        if session:
            data.update(session.model_dump(exclude={"session_token"}))
        if as_json:
            click.echo(json.dumps(data))
        elif session:
            click.echo(
                f"Signed in to {url}  {session.org_id or ''}\n"
                f"Session {session.session_id}  expires {session.expires_at}"
            )
        else:
            click.echo(f"No saved session for {url}")


def _selector(value: str | None) -> int | str | None:
    if value is None:
        return None
    stripped = value.strip()
    if re.fullmatch(r"0|[1-9][0-9]{0,9}", stripped):
        return int(stripped)
    if stripped != "head" and not re.fullmatch(r"[a-f0-9]{12,64}|sha256:[a-f0-9]{64}", stripped):
        raise click.UsageError(
            "Use --at head, a generation number, a tagged root, or at least 12 hex Git OID digits."
        )
    return stripped


def _looks_like_archive_path(source: str) -> bool:
    return (
        os.sep in source
        or (os.altsep is not None and os.altsep in source)
        or source.startswith((".", "~"))
        or source.endswith((".tar.gz", ".tgz"))
    )


def _snapshot(
    client: CruxibleCloudClient,
    org: str,
    source: str,
    state_root: Path | None,
    at: str | None,
    threshold: int,
    instance_id: str | None,
) -> DeployFromSnapshotRef:
    path = Path(source).expanduser()
    if path.is_file() or _looks_like_archive_path(source):
        if not path.is_file():
            raise click.ClickException(f"Snapshot archive not found: {source}")
        if at is not None:
            raise click.UsageError("--at requires a local instance ID.")
        if state_root is not None:
            raise click.UsageError("--state-root requires a local instance ID.")
        with path.open("rb") as f:
            data = f.read(MAX_ARCHIVE + 1)
        verified = verify_world_snapshot_archive(data)
    else:
        root = (state_root or Path(os.getenv("CRUXIBLE_STATE_ROOT", "~/.cruxible"))).expanduser()
        packed = pack_local_world_snapshot(root, source, at=_selector(at))
        data = packed.archive_bytes
        verified = packed.verified
    if instance_id and instance_id != verified.instance_id:
        raise click.UsageError("The target instance must match the snapshot.")
    if len(data) <= threshold:
        return DeployFromSnapshotRef(
            archive_base64=base64.b64encode(data).decode(), sha256=verified.archive_sha256
        )
    staged = client.upload_snapshot(org, data, sha256=verified.archive_sha256)
    return DeployFromSnapshotRef(
        snapshot_id=staged.snapshot.snapshot_id, sha256=verified.archive_sha256
    )


@click.command()
@click.argument("spec_file", required=False, type=PayloadFile())
@_api
@_org
@_key
@_token
@click.option("--instance", "instance_id")
@click.option("--from-snapshot", help="Portable archive file or local inst_* ID.")
@click.option("--state-root", type=click.Path(file_okay=False, path_type=Path))
@_at
@click.option(
    "--inline-max-bytes",
    default=MAX_INLINE,
    type=click.IntRange(0, MAX_INLINE),
    show_default=True,
    help="Set zero to always stage.",
)
@click.option("--dry-run", is_flag=True)
@click.option("--rationale")
@click.option("--principal")
@_json
@handle_errors
def deploy(
    spec_file: str | None,
    api_url: str | None,
    org: str | None,
    api_key: str | None,
    session_token: str | None,
    instance_id: str | None,
    from_snapshot: str | None,
    state_root: Path | None,
    at: str | None,
    inline_max_bytes: int,
    dry_run: bool,
    rationale: str | None,
    principal: str | None,
    as_json: bool,
) -> None:
    """Deploy a JSON spec (use - for stdin) or create a world from a verified snapshot."""
    if not spec_file and not from_snapshot:
        raise click.UsageError("Supply SPEC_FILE or --from-snapshot.")
    if not from_snapshot and (at is not None or state_root):
        raise click.UsageError("--at and --state-root require --from-snapshot.")
    with _errors(), redirect_stdout(sys.stderr):
        url, organization = _target(api_url, org)
        spec = json.loads(read_payload_bytes(spec_file)) if spec_file else {}
        if not isinstance(spec, dict):
            raise click.UsageError("SPEC_FILE must contain a JSON object.")
        if instance_id:
            spec["instance_id"] = instance_id
        if dry_run:
            spec["dry_run"] = True
        if rationale is not None:
            spec["rationale"] = rationale
        request = DeclarativeDeployRequest.model_validate(spec)
        with _client(url, organization, api_key, session_token) as client:
            if from_snapshot:
                if request.init or request.from_snapshot:
                    raise click.UsageError("--from-snapshot conflicts with init or from_snapshot.")
                spec["from_snapshot"] = _snapshot(
                    client,
                    organization,
                    from_snapshot,
                    state_root,
                    at,
                    inline_max_bytes,
                    request.instance_id,
                )
                request = DeclarativeDeployRequest.model_validate(spec)
            elif request.from_snapshot and request.from_snapshot.archive_base64:
                ref = request.from_snapshot
                verified = verify_world_snapshot_archive(
                    base64.b64decode(ref.archive_base64 or "", validate=True),
                    expected_sha256=ref.sha256,
                )
                if request.instance_id and request.instance_id != verified.instance_id:
                    raise click.UsageError("The target instance must match the snapshot.")
            result = client.deploy(organization, request, principal_id=principal)
    if as_json:
        click.echo(result.model_dump_json(exclude_unset=True))
    else:
        click.echo(f"{result.action}  {result.instance_id}")
        for label, value in (
            ("Console", result.urls.console_url),
            ("API", result.urls.api_url),
            ("Proposal", result.proposal_id),
            ("Approval", result.urls.proposal_approval_url),
        ):
            if value:
                click.echo(f"{label}  {value}")
    if result.action == "refused":
        raise click.exceptions.Exit(1)


@click.command()
@click.argument("instance_id")
@_at
@_api
@_org
@_key
@_token
@click.option(
    "--expected-sha256", help="Independently obtained archive SHA-256 (hex or sha256:hex)."
)
@click.option(
    "--trust-root", type=PayloadFile(), help="Independently obtained genesis trust root JSON."
)
@click.option("--out", help="Archive path. A directory also unpacks the world there.")
@click.option(
    "--unpack", type=click.Path(file_okay=False, path_type=Path), help="Empty offline state root."
)
@_json
@handle_errors
def pull(
    instance_id: str,
    at: str | None,
    api_url: str | None,
    org: str | None,
    api_key: str | None,
    session_token: str | None,
    expected_sha256: str | None,
    trust_root: str | None,
    out: str | None,
    unpack: Path | None,
    as_json: bool,
) -> None:
    """Verify a Cloud export and save its portable archive."""
    with _errors(), redirect_stdout(sys.stderr):
        url, organization = _target(api_url, org)
        selector = _selector(at)
        if expected_sha256 is not None:
            pin = expected_sha256.lower().removeprefix("sha256:")
            if not re.fullmatch("[0-9a-f]{64}", pin):
                raise click.UsageError("--expected-sha256 requires exactly 64 hex digits.")
            expected_sha256 = "sha256:" + pin
        trusted = (
            TrustRoot.model_validate_json(read_payload_bytes(trust_root))
            if trust_root is not None
            else None
        )
        if trusted is None and expected_sha256 is None:
            click.echo(
                "Warning: unpinned snapshot. The Cloud export supplies its own trust root. "
                "Use --trust-root or --expected-sha256 from an independent source.",
                err=True,
            )
        with _client(url, organization, api_key, session_token) as client:
            result = client.export_world(organization, instance_id, at=selector)
        data = result.archive_bytes
        verified = verify_world_snapshot_archive(
            data,
            expected_sha256=expected_sha256 or result.archive_sha256,
            expected_trust_root=trusted,
        )
        gen = verified.manifest.target_generation
        if (
            verified.instance_id != instance_id
            or verified.archive_sha256 != result.archive_sha256
            or verified.manifest_sha256 != result.manifest_sha256
            or gen.sequence != result.generation_sequence
            or gen.git_oid != result.generation_git_oid
            or gen.semantic_root != result.generation_semantic_root
            or gen.generation_root != result.generation_root
            or isinstance(selector, int)
            and selector != gen.sequence
            or isinstance(selector, str)
            and selector not in ("head", gen.semantic_root, gen.generation_root)
            and not gen.git_oid.startswith(selector)
        ):
            raise click.ClickException(
                "Cloud export does not match the requested world and generation."
            )
        name = f"{instance_id}-gen-{gen.sequence}.tar.gz"
        archive = Path(out or name).expanduser()
        unpack_dir = unpack.expanduser() if unpack else None
        if out and (archive.is_dir() or out.endswith(os.sep)):
            unpack_dir = unpack_dir or archive
            archive = archive / name
        notice = None
        if archive.is_symlink() or archive.exists():
            raise click.ClickException("Archive already exists. Choose a new --out path.")
        if unpack_dir is None:
            with archive.open("xb") as output:
                output.write(data)
        elif unpack_dir == archive.parent:
            notice = unpack_world_snapshot(
                data, unpack_dir, expected_sha256=result.archive_sha256
            ).notice
            with archive.open("xb") as output:
                output.write(data)
        else:
            with archive.open("xb") as output:
                output.write(data)
            try:
                notice = unpack_world_snapshot(
                    data, unpack_dir, expected_sha256=result.archive_sha256
                ).notice
            except Exception:
                archive.unlink(missing_ok=True)
                raise
        unpack = unpack_dir
    if as_json:
        click.echo(
            json.dumps(
                dict(
                    **result.model_dump(),
                    instance_id=instance_id,
                    out=str(archive),
                    unpack=str(unpack) if unpack else None,
                    notice=notice,
                )
            )
        )
    else:
        click.echo(f"Verified generation {gen.sequence}  {archive}")
        if notice:
            click.echo(f"Unpacked to {unpack}\n{notice}")
