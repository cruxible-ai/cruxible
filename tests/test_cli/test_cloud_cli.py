import base64
import json
from pathlib import Path

import httpx
import pytest
from click.testing import CliRunner

from cruxible_client.cloud import CruxibleCloudClient
from cruxible_core.cli.main import cli
from cruxible_core.cloud.snapshot import pack_local_world_snapshot
from tests.test_client.test_cloud_client import DIGEST, GRANT, START, URL
from tests.test_cloud.test_world_snapshot import ID, world


@pytest.fixture
def runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> CliRunner:
    monkeypatch.setenv("CRUXIBLE_CLOUD_SESSIONS_PATH", str(tmp_path / "login" / "sessions.json"))
    monkeypatch.setenv("CRUXIBLE_CLOUD_API_URL", URL)
    monkeypatch.setenv("CRUXIBLE_CLOUD_ORG_ID", "org_1")
    monkeypatch.setenv("CRUXIBLE_CLOUD_API_KEY", "sensitive")
    return CliRunner()


def test_login(runner: CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    def handle(req: httpx.Request) -> httpx.Response:
        assert "Authorization" not in req.headers
        return httpx.Response(
            200, json=GRANT if req.url.path.endswith("/token") else {**START, "interval": 1}
        )

    monkeypatch.setattr(
        "cruxible_core.cli.commands.cloud.CruxibleCloudClient",
        lambda url: CruxibleCloudClient(url, transport=httpx.MockTransport(handle)),
    )
    monkeypatch.setattr("webbrowser.open", lambda _: pytest.fail("browser opened"))
    result = runner.invoke(cli, ["login", "--json"])
    assert result.exit_code == 0, result.output
    assert START["user_code"] in result.stderr
    monkeypatch.delenv("CRUXIBLE_CLOUD_API_URL")
    monkeypatch.delenv("CRUXIBLE_CLOUD_ORG_ID")
    for action in ("--status", "--logout"):
        result = runner.invoke(cli, ["login", action, "--json"])
        assert result.exit_code == 0, result.output
        assert "sensitive" not in result.output and "session_token" not in result.output
        payload = json.loads(result.stdout)
        assert payload["logged_in"] == (action == "--status")
        if action == "--status":
            assert payload["session_id"] == "sess_1" and payload["org_id"] == "org_1"


def test_deploy_pull(runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    world(tmp_path)
    packed = pack_local_world_snapshot(tmp_path, ID, at=1)
    verified = packed.verified
    gen = verified.manifest.target_generation
    headers = {
        "X-Cruxible-" + k: v
        for k, v in {
            "Snapshot-Format": verified.manifest.archive_format,
            "Snapshot-Sha256": packed.archive_sha256,
            "Snapshot-Manifest-Sha256": verified.manifest_sha256,
            "Generation-Sequence": "1",
            "Generation-Git-Oid": gen.git_oid,
            "Generation-Semantic-Root": gen.semantic_root,
            "Generation-Root": gen.generation_root,
            "Request-ID": "req",
        }.items()
    }
    routes = []

    def handle(req: httpx.Request) -> httpx.Response:
        assert req.headers["Authorization"] == "Bearer sensitive"
        assert req.url.path.startswith("/api/v1/control-plane/orgs/org_1/")
        routes.append(req.url.path.split("/")[-1])
        if routes[-1] == "snapshots":
            assert req.headers["Content-Type"] == "application/gzip"
            assert req.content == packed.archive_bytes
            assert req.headers["X-Cruxible-Snapshot-Sha256"] == packed.archive_sha256
            return httpx.Response(
                201,
                json=dict(
                    snapshot=dict(
                        snapshot_id="snap_1",
                        org_id="org_1",
                        source_instance_id=ID,
                        archive_sha256=packed.archive_sha256,
                        manifest_sha256=verified.manifest_sha256,
                        archive_bytes=len(req.content),
                        git_object_format="sha1",
                        target_generation=gen.model_dump(),
                        cas_object_count=1,
                        exhaust_segment_count=0,
                        status="staged",
                        created_by_principal_type="human_user",
                        created_by_principal_id="usr_1",
                        created_at="now",
                        expires_at="later",
                    ),
                    verified={},
                ),
            )
        if routes[-1] == "deployments":
            spec = json.loads(req.content)
            assert req.headers["X-Cruxible-Principal-Id"] == "owner" and spec["dry_run"]
            if "from_snapshot" in spec:
                ref = spec["from_snapshot"]
                if "archive_base64" in ref:
                    assert base64.b64decode(ref["archive_base64"]) == packed.archive_bytes
                else:
                    assert ref == dict(snapshot_id="snap_1", sha256=packed.archive_sha256)
            else:
                assert spec["rationale"] == "preview"
            return httpx.Response(
                200,
                json=dict(
                    mode="create",
                    action="validated",
                    dry_run=True,
                    instance_id=ID,
                    spec_digest=DIGEST,
                    kits=[],
                    provider_builds=[],
                    secret_bindings=[],
                    warm_pool_claimed=False,
                    urls=dict(api_url="/api", mcp_url="/mcp", console_url="/console"),
                    principal_binding={"token": "sensitive"},
                ),
            )
        assert req.url.path.endswith(f"/instances/{ID}/exports") and json.loads(req.content) == {
            "at": 1
        }
        return httpx.Response(200, content=packed.archive_bytes, headers=headers)

    monkeypatch.setattr(
        "cruxible_core.cli.commands.cloud.CruxibleCloudClient",
        lambda *a, **kw: CruxibleCloudClient(*a, **kw, transport=httpx.MockTransport(handle)),
    )
    output = tmp_path / "world.tar.gz"
    offline = tmp_path / "offline"
    pull = ["pull", ID, "--at", "1", "--out", str(output), "--unpack", str(offline), "--json"]
    headers["X-Cruxible-Generation-Root"] = DIGEST
    assert runner.invoke(cli, pull).exit_code != 0
    assert not output.exists() and not offline.exists()
    headers["X-Cruxible-Generation-Root"] = gen.generation_root
    root = tmp_path / "trust" / f"{ID}.json"
    wrong = tmp_path / "different-root.json"
    wrong.write_text(json.dumps({**json.loads(root.read_text()), "instance_id": "inst_other"}))
    for args, message in (
        (["--expected-sha256", DIGEST[7:]], "SHA-256 mismatch"),
        (["--expected-sha256", "abc"], "64 hex digits"),
        (["--trust-root", str(wrong)], "trust root does not match"),
        (["--trust-root", str(root), "--expected-sha256", DIGEST], "SHA-256 mismatch"),
    ):
        denied = runner.invoke(cli, [*pull, *args])
        assert denied.exit_code != 0 and message in denied.output, denied.output
        assert not output.exists() and not offline.exists()
    result = runner.invoke(
        cli, [*pull, "--trust-root", str(root), "--expected-sha256", packed.archive_sha256.upper()]
    )
    assert result.exit_code == 0, result.output
    assert "unpinned" not in result.stderr
    # A malformed digest is refused locally. The three mismatches need the export.
    assert routes == ["exports"] * 5
    routes.clear()
    assert json.loads(result.stdout)["generation_sequence"] == 1
    assert output.read_bytes() == packed.archive_bytes and (offline / "instances" / ID).is_dir()
    spec = tmp_path / "deploy.json"
    spec.write_text(json.dumps({"instance_id": ID}))
    for args in (
        [
            "--from-snapshot",
            ID,
            "--at",
            "1",
            "--state-root",
            str(tmp_path),
            "--inline-max-bytes",
            "0",
        ],
        ["--from-snapshot", str(output)],
        [str(spec), "--rationale", "preview"],
    ):
        result = runner.invoke(
            cli, ["deploy", *args, "--dry-run", "--principal", "owner", "--json"]
        )
        assert result.exit_code == 0, result.output
        assert (
            json.loads(result.stdout)["action"] == "validated" and "sensitive" not in result.output
        )
    assert routes == [
        "snapshots",
        "deployments",
        "deployments",
        "deployments",
    ]


def test_invalid_spec_is_value_free(runner: CliRunner, tmp_path: Path) -> None:
    spec = tmp_path / "deploy.json"
    spec.write_text('{"private_key":"sensitive"}')
    result = runner.invoke(cli, ["deploy", str(spec)])
    assert result.exit_code != 0 and "sensitive" not in result.output
    stdin = runner.invoke(cli, ["deploy", "-"], input=spec.read_text())
    assert stdin.exit_code == result.exit_code and stdin.output == result.output


def test_deploy_missing_archive_and_pull_atomic_failure(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    missing = runner.invoke(cli, ["deploy", "--from-snapshot", "./does-not-exist.tar.gz"])
    assert missing.exit_code != 0
    assert "Snapshot archive not found" in missing.output

    world(tmp_path)
    packed = pack_local_world_snapshot(tmp_path, ID, at=1)
    archive_file = tmp_path / "sample.tar.gz"
    archive_file.write_bytes(packed.archive_bytes)
    conflict = runner.invoke(
        cli, ["deploy", "--from-snapshot", str(archive_file), "--state-root", str(tmp_path)]
    )
    assert conflict.exit_code != 0
    assert "--state-root requires a local instance ID" in conflict.output

    verified = packed.verified
    gen = verified.manifest.target_generation
    headers = {
        "X-Cruxible-" + k: v
        for k, v in {
            "Snapshot-Format": verified.manifest.archive_format,
            "Snapshot-Sha256": packed.archive_sha256,
            "Snapshot-Manifest-Sha256": verified.manifest_sha256,
            "Generation-Sequence": "1",
            "Generation-Git-Oid": gen.git_oid,
            "Generation-Semantic-Root": gen.semantic_root,
            "Generation-Root": gen.generation_root,
            "Request-ID": "req",
        }.items()
    }
    monkeypatch.setattr(
        "cruxible_core.cli.commands.cloud.CruxibleCloudClient",
        lambda url, **kw: CruxibleCloudClient(
            url,
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, headers=headers, content=packed.archive_bytes)
            ),
            **kw,
        ),
    )
    unpack_target = tmp_path / "should-not-exist"
    failed = runner.invoke(
        cli,
        [
            "pull",
            ID,
            "--at",
            " 1 ",
            "--out",
            str(tmp_path / "missing-parent" / "out.tar.gz"),
            "--unpack",
            str(unpack_target),
        ],
    )
    assert failed.exit_code != 0
    assert not unpack_target.exists()

    good_out = tmp_path / "good.tar.gz"
    ok = runner.invoke(
        cli,
        ["pull", ID, "--at", " 1 ", "--out", str(good_out), "--unpack", str(unpack_target)],
    )
    assert ok.exit_code == 0, ok.output
    assert "unpinned snapshot" in ok.stderr
    assert good_out.is_file() and (unpack_target / "instances" / ID).is_dir()


@pytest.mark.parametrize(
    ("api", "uri", "allowed", "opens"),
    [
        (URL, "https://cloud.test:443/verify", True, True),
        (URL, "https://other.test/verify", False, False),
        (URL, "https://cloud.test:444/verify", False, False),
        (URL, "http://cloud.test/verify", False, False),
        ("http://localhost:8000", "http://localhost:8000/verify", True, False),
    ],
)
def test_login_confines_verification_to_cloud_origin(
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
    api: str,
    uri: str,
    allowed: bool,
    opens: bool,
) -> None:
    opened: list[str] = []

    def handle(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/token"):
            assert allowed
            return httpx.Response(200, json=GRANT)
        return httpx.Response(200, json={**START, "verification_uri": uri, "interval": 1})

    monkeypatch.setattr(
        "cruxible_core.cli.commands.cloud.CruxibleCloudClient",
        lambda url: CruxibleCloudClient(url, transport=httpx.MockTransport(handle)),
    )
    monkeypatch.setattr("webbrowser.open", opened.append)
    result = runner.invoke(cli, ["login", "--api-url", api])
    assert (result.exit_code == 0) == allowed, result.output
    assert (START["user_code"] in result.output) == allowed
    assert opened == (["https://cloud.test/verify"] if opens else [])


@pytest.mark.parametrize("selector", ["", "  ", "ab", "0123456789a", "12345678901", "g" * 12])
def test_pull_rejects_invalid_selectors_before_export(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch, selector: str
) -> None:
    monkeypatch.setattr(
        "cruxible_core.cli.commands.cloud.CruxibleCloudClient",
        lambda *a, **kw: pytest.fail("contacted Cloud for invalid selector"),
    )
    result = runner.invoke(cli, ["pull", ID, "--at", selector])
    assert result.exit_code == 2 and "12 hex" in result.output, result.output
