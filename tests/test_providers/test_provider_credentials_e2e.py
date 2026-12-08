"""Slice 5 CLI, zero-served-API guardrail, and end-to-end HTTP provider credential tests."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import threading
import time
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from cruxible_client.contracts.authoring.inputs import ProcedureMandateInput
from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.procedure_mandates import (
    parse_procedure_mandate,
    procedure_mandate_digest,
)
from cruxible_client.contracts.procedures.line_specs import line_spec_digest, parse_line_spec
from cruxible_client.contracts.provider_execution import (
    ProviderSecretBindingIdentity,
    provider_secret_binding_identity_digest,
)
from cruxible_client.contracts.providers import (
    ProviderDistributionRef,
    ProviderImplementationManifest,
    ProviderLocalDistributionPin,
    ProviderLocalEnvBackendPin,
    ProviderRuntimeManifest,
)
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.cli.main import cli
from cruxible_core.runtime.provider_runtime import (
    ProviderDeploymentConfigV1,
    ProviderRuntimeOperator,
)
from cruxible_core.service.procedures.procedure_runs import (
    LineRunRequest,
    ProcedureRunRequest,
    service_run_playbill_line,
    service_run_playbill_procedure,
)
from tests.support.declared_operations import registration_document
from tests.support.operation_world import (
    LINE,
    NOW,
    PROCEDURE,
    VALUE,
    actor,
    author,
    author_line,
    author_procedure,
    operation,
    slotted_spec,
    world,
)
from tests.support.short_temporary_root import short_temporary_directory

pytestmark = pytest.mark.executor_only


class _Clock:
    def __init__(self, at: Any) -> None:
        self.at = at

    def now(self) -> Any:
        return self.at

    def monotonic_ns(self) -> int:
        return time.monotonic_ns()


def test_zero_served_secret_custody_api() -> None:
    """Secret custody is local-operator-only: zero HTTP routes, MCP tools, or SDK custody calls."""

    from cruxible_core.mcp.server import create_server
    from cruxible_core.server.app import create_app

    app = create_app()
    route_paths = [getattr(route, "path", "") for route in app.routes]
    secret_routes = [path for path in route_paths if "secret" in path.lower()]
    assert secret_routes == [], f"Unexpected served secret custody HTTP routes: {secret_routes}"

    server = create_server()
    tool_names = [tool.name for tool in server._tool_manager.list_tools()]
    secret_tools = [name for name in tool_names if "secret" in name.lower()]
    assert secret_tools == [], f"Unexpected MCP secret tools: {secret_tools}"

    client_methods = [
        name
        for name in dir(CruxibleClient)
        if not name.startswith("_") and "secret" in name.lower()
    ]
    assert client_methods == [], f"Unexpected CruxibleClient secret methods: {client_methods}"


def test_secret_cli_set_list_remove_and_input_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    state_root = tmp_path / "state"

    # 1. Empty store lists cleanly.
    empty = runner.invoke(cli, ["secret", "list", "--state-root", str(state_root)])
    assert empty.exit_code == 0, empty.output
    assert "No secrets stored." in empty.output

    # 2. Store via --from-stdin (auto epoch 1) — value never echoed.
    tok1 = "cl-stdin-token-alpha-111"
    res1 = runner.invoke(
        cli,
        [
            "secret",
            "set",
            "legal/courtlistener",
            "--from-stdin",
            "--state-root",
            str(state_root),
            "--json",
        ],
        input=f"{tok1}\n",
    )
    assert res1.exit_code == 0, res1.output
    assert tok1 not in res1.output
    data1 = json.loads(res1.output)
    assert data1["ref"] == "legal/courtlistener"
    assert data1["epoch"] == "1"
    assert data1["active"] is True
    assert data1["binding_identity_digest"] == provider_secret_binding_identity_digest(
        ProviderSecretBindingIdentity(realm="legal", name="courtlistener")
    )

    # 3. Rotate via --from-file (auto increments to epoch 2).
    secret_file = tmp_path / "token.txt"
    tok2 = "cl-file-token-beta-222"
    secret_file.write_text(f"{tok2}\n", encoding="utf-8")
    res2 = runner.invoke(
        cli,
        [
            "secret",
            "set",
            "legal/courtlistener",
            "--from-file",
            str(secret_file),
            "--state-root",
            str(state_root),
            "--json",
        ],
    )
    assert res2.exit_code == 0, res2.output
    assert tok2 not in res2.output
    assert json.loads(res2.output)["epoch"] == "2"

    # 4. Store another realm via --from-env with explicit epoch.
    tok3 = "gh-env-token-gamma-333"
    monkeypatch.setenv("TEST_GH_TOKEN_VAR", tok3)
    res3 = runner.invoke(
        cli,
        [
            "secret",
            "set",
            "vcs/github",
            "--epoch",
            "2026-12",
            "--from-env",
            "TEST_GH_TOKEN_VAR",
            "--state-root",
            str(state_root),
        ],
    )
    assert res3.exit_code == 0, res3.output
    assert tok3 not in res3.output
    assert "Stored vcs/github epoch 2026-12" in res3.output

    # 5. Interactive hidden prompt (no --from-* flags).
    tok4 = "prompt-token-delta-444"
    res4 = runner.invoke(
        cli,
        ["secret", "set", "legal/pacer", "--state-root", str(state_root)],
        input=f"{tok4}\n{tok4}\n",
    )
    assert res4.exit_code == 0, res4.output
    assert tok4 not in res4.output

    # 6. List (all and filtered by --realm) emits metadata only, never values.
    listed = runner.invoke(cli, ["secret", "list", "--state-root", str(state_root), "--json"])
    assert listed.exit_code == 0, listed.output
    for secret_val in (tok1, tok2, tok3, tok4):
        assert secret_val not in listed.output
    rows = json.loads(listed.output)["secrets"]
    assert [(r["ref"], r["epoch"], r["active"]) for r in rows] == [
        ("legal/courtlistener", "1", False),
        ("legal/courtlistener", "2", True),
        ("legal/pacer", "1", True),
        ("vcs/github", "2026-12", True),
    ]

    filtered = runner.invoke(
        cli, ["secret", "list", "--realm", "vcs", "--state-root", str(state_root), "--json"]
    )
    assert filtered.exit_code == 0, filtered.output
    assert [r["ref"] for r in json.loads(filtered.output)["secrets"]] == ["vcs/github"]

    # 7. Mutually exclusive sources, empty material, and invalid refs refuse.
    bad_combo = runner.invoke(
        cli,
        [
            "secret",
            "set",
            "legal/courtlistener",
            "--from-stdin",
            "--from-env",
            "TEST_GH_TOKEN_VAR",
            "--state-root",
            str(state_root),
        ],
    )
    assert bad_combo.exit_code != 0

    empty_val = runner.invoke(
        cli,
        ["secret", "set", "legal/empty", "--from-stdin", "--state-root", str(state_root)],
        input="\n",
    )
    assert empty_val.exit_code != 0

    bad_ref = runner.invoke(
        cli,
        ["secret", "set", "not-a-realm-ref", "--from-stdin", "--state-root", str(state_root)],
        input="abc\n",
    )
    assert bad_ref.exit_code != 0

    # 8. Remove active epoch 2 -> falls back to epoch 1; then remove all; missing remove fails.
    rm1 = runner.invoke(
        cli,
        [
            "secret",
            "remove",
            "legal/courtlistener",
            "--epoch",
            "2",
            "--state-root",
            str(state_root),
            "--json",
        ],
    )
    assert rm1.exit_code == 0, rm1.output
    assert json.loads(rm1.output)["active_epoch"] == "1"

    rm_all = runner.invoke(
        cli,
        ["secret", "remove", "legal/courtlistener", "--state-root", str(state_root), "--json"],
    )
    assert rm_all.exit_code == 0, rm_all.output
    assert json.loads(rm_all.output)["active_epoch"] is None

    rm_missing = runner.invoke(
        cli,
        ["secret", "remove", "legal/courtlistener", "--state-root", str(state_root)],
    )
    assert rm_missing.exit_code != 0


def test_courtlistener_style_http_provider_e2e(tmp_path: Path) -> None:
    """Full end-to-end test: local HTTP API -> real subprocess child -> CLI custody -> rotation."""

    expected_token = {"value": "cl-live-token-v1-xyz-999111"}
    seen_auth_headers: list[str | None] = []

    class _CourtListenerHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            auth = self.headers.get("Authorization")
            seen_auth_headers.append(auth)
            if auth != f"Token {expected_token['value']}":
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"detail":"unauthorized"}')
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            # Return input query integer + 100 so output proves the HTTP call succeeded.
            raw_q = self.path.partition("?q=")[2] or "0"
            body = json.dumps({"value": int(raw_q) + 100}).encode("utf-8")
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _CourtListenerHandler)
    port = httpd.server_address[1]
    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()

    state_root = short_temporary_directory("pcred-e2e-")
    try:
        env_root = state_root / "provider-env"
        pkg_root = env_root / "site"
        (pkg_root / "legal_http").mkdir(parents=True)
        (pkg_root / "legal_http" / "__init__.py").write_text("", encoding="utf-8")
        provider_module = pkg_root / "legal_http" / "client.py"
        provider_module.write_text(
            f"""
import json
import urllib.request
from cruxible_provider_runtime import ProviderResult, ProviderRunContext

class CourtListenerProvider:
    operations = ("compute",)

    def __call__(self, context: ProviderRunContext) -> ProviderResult:
        token = context.secrets["api_token"]
        q = int(context.input["value"])
        url = f"http://127.0.0.1:{port}/api/rest/v4/search/?q={{q}}"
        req = urllib.request.Request(url, headers={{"Authorization": f"Token {{token}}"}})
        context.egress.record("http://127.0.0.1:{port}")
        with urllib.request.urlopen(req, timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return ProviderResult.ok({{"value": int(payload["value"])}})
""".lstrip(),
            encoding="utf-8",
        )

        # Wrapper interpreter inside env_root so the sealed child environment loads legal_http.
        bin_dir = env_root / "bin"
        bin_dir.mkdir(parents=True)
        wrapper = bin_dir / "python"
        wrapper.write_text(
            f'#!/bin/sh\nPYTHONPATH={str(pkg_root)!r} exec {sys.executable!r} "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)

        # Seal the local environment cleanly for ProviderRuntimeOperator.
        site_root = env_root / "lib" / "site-packages"
        rt_init = site_root / "cruxible_provider_runtime" / "__init__.py"
        rt_child = site_root / "cruxible_provider_runtime" / "child.py"
        rt_init.parent.mkdir(parents=True)
        rt_init.write_text('__version__ = "1.0.0"\n', encoding="utf-8")
        rt_child.write_text("# marker for seal inventory\n", encoding="utf-8")
        record = site_root / "cruxible_provider_runtime-1.0.0.dist-info" / "RECORD"
        record.parent.mkdir(parents=True)
        record.write_text(
            "cruxible_provider_runtime/__init__.py,,\n"
            "cruxible_provider_runtime/child.py,,\n"
            f"{record.parent.name}/RECORD,,\n",
            encoding="utf-8",
        )

        dist_path = env_root / "artifacts" / "legal_http-1.0.0-py3-none-any.whl"
        lock_path = env_root / "artifacts" / "uv.lock"
        dist_path.parent.mkdir(parents=True, exist_ok=True)
        dist_path.write_bytes(b"legal-http-wheel-bytes-v1")
        lock_path.write_bytes(b"legal-http-lock-bytes-v1")
        dist_sha = "sha256:" + hashlib.sha256(dist_path.read_bytes()).hexdigest()
        lock_sha = "sha256:" + hashlib.sha256(lock_path.read_bytes()).hexdigest()
        mat_digest = "sha256:" + hashlib.sha256(b"legal-http-mat-v1").hexdigest()

        covered = sorted(
            (
                wrapper,
                dist_path,
                lock_path,
                pkg_root / "legal_http" / "__init__.py",
                provider_module,
                rt_init,
                rt_child,
                record,
            ),
            key=lambda p: p.relative_to(env_root).as_posix().encode("utf-8"),
        )
        seal_path = env_root / "seal.json"
        seal_path.write_bytes(
            canonical_bytes(
                {
                    "tag": "cruxible.provider.seal.v3",
                    "installed_distributions": {
                        "cruxible-provider-runtime": "1.0.0",
                        "legal-http": "1.0.0",
                    },
                    "lock_sha256": lock_sha,
                    "materialization_digest": mat_digest,
                    "links": [],
                    "files": [
                        {
                            "path": p.relative_to(env_root).as_posix(),
                            "sha256": "sha256:" + hashlib.sha256(p.read_bytes()).hexdigest(),
                        }
                        for p in covered
                    ],
                }
            )
        )

        # Build cruxible-provider-v7 declaring required api_token secret slot.
        secret_op = operation(
            "compute",
            effect="external_read",
            entrypoint="legal_http.client:CourtListenerProvider",
            secrets=(
                {
                    "name": "api_token",
                    "description": "CourtListener API bearer token.",
                    "required": True,
                },
            ),
        )
        manifest = ProviderRuntimeManifest(
            provider_id="legal-http",
            distribution=ProviderDistributionRef(name="legal-http", version="1.0.0"),
            supported_protocol_majors=(2,),
            implementations=(
                ProviderImplementationManifest(
                    entrypoint="legal_http.client:CourtListenerProvider",
                    backends=("local_env",),
                    declared_endpoints=(f"http://127.0.0.1:{port}",),
                    deterministic=False,
                ),
            ),
        )
        doc = registration_document(manifest, (secret_op,), (VALUE,))
        build = doc.provider_definition(
            distribution=ProviderLocalDistributionPin(
                name="legal-http",
                version="1.0.0",
                filename=dist_path.name,
                sha256=dist_sha,
            ),
            local_env=ProviderLocalEnvBackendPin(
                lock_sha256=lock_sha,
                materialization_digests={"linux-cp311": mat_digest},
            ),
            control_domain="legal-http",
            operations=doc.pinned_operations(),
        )
        assert build.artifact_format == "cruxible-provider-v7"

        # Initialize instance, author Procedure, cruxible-line-v9 Line, and settle Mandate.
        instance_root = tmp_path / "instance"
        instance_root.mkdir()
        instance = world(instance_root, build)
        author_procedure(instance, slotted_spec(effect="external_read"))
        author_line(
            instance,
            bindings={"compute": "legal-http"},
            secrets={"compute": {"api_token": "legal/courtlistener"}},
            parameters={"value": 7},
        )
        author(
            instance,
            ProcedureMandateInput(
                kind="procedure_mandate",
                name="legal.mandate",
                line_name=LINE,
                grants="propose",
                namespace=("claims",),
                valid_from=NOW - timedelta(days=1),
                expires_at=NOW + timedelta(days=30),
            ),
            name="mandate-legal",
        )
        line_before = line_spec_digest(
            parse_line_spec(
                instance.tree_at(instance.accepted_coordinate().git_oid)[f"lines/{LINE}.json"],
                path=f"lines/{LINE}.json",
            )
        )
        mandate_before = procedure_mandate_digest(
            parse_procedure_mandate(
                instance.tree_at(instance.accepted_coordinate().git_oid)[
                    "procedure-mandates/legal.mandate.json"
                ],
                path="procedure-mandates/legal.mandate.json",
            )
        )

        # Register real local deployment on ProviderRuntimeOperator.
        from cruxible_core.providers.provider_local_runtime import (
            LocalProviderDeploymentV1,
            verify_provider_installation,
        )

        operator = ProviderRuntimeOperator(state_root)
        assert operator.process_leases is not None
        assert operator.unavailable_reason is None, operator.unavailable_reason
        dep_digest = "sha256:" + hashlib.sha256(b"dep-legal-http-1").hexdigest()
        deployment = LocalProviderDeploymentV1(
            deployment_digest=dep_digest,
            distribution_path=dist_path,
            lock_path=lock_path,
            environment_path=env_root,
            environment_manifest_path=seal_path,
            environment_pin_key="linux-cp311",
            interpreter_path=wrapper,
            provider_runtime_version="1.0.0",
        )
        verification = verify_provider_installation(build, deployment)
        operator.register_deployment(
            ProviderDeploymentConfigV1(
                deployment_digest=dep_digest,
                distribution_path=dist_path.relative_to(state_root).as_posix(),
                lock_path=lock_path.relative_to(state_root).as_posix(),
                environment_path=env_root.relative_to(state_root).as_posix(),
                environment_manifest_path=seal_path.relative_to(state_root).as_posix(),
                environment_pin_key="linux-cp311",
                interpreter_path=wrapper.relative_to(state_root).as_posix(),
                provider_runtime_version="1.0.0",
                installation_verification=verification,
            )
        )

        # 1. Store token v1 via real CLI `cruxible secret set --from-stdin`.
        runner = CliRunner()
        set1 = runner.invoke(
            cli,
            [
                "secret",
                "set",
                "legal/courtlistener",
                "--from-stdin",
                "--state-root",
                str(state_root),
            ],
            input=f"{expected_token['value']}\n",
        )
        assert set1.exit_code == 0, set1.output
        assert expected_token["value"] not in set1.output

        # 2. Run the Line end-to-end against the real HTTP server!
        run1 = service_run_playbill_line(
            instance,
            path_identity_digest=LINE,
            request=LineRunRequest(line=LINE),
            actor_context=actor(),
            caller_rung=2,
            daemon_clock=_Clock(NOW),
            provider_runtime_operator=operator,
        )
        assert run1.status == "succeeded", run1
        assert run1.result == {"value": 107}
        assert seen_auth_headers == [f"Token {expected_token['value']}"]

        # 3. Verify zero secret material in response OR anywhere on disk outside provider-secrets/.
        tok1_bytes = expected_token["value"].encode("utf-8")
        assert expected_token["value"] not in run1.model_dump_json()
        secrets_root = (state_root / "daemon" / "provider-secrets").resolve()
        for scan_root in (tmp_path, state_root):
            for root_dir, _dirs, files in os.walk(scan_root):
                for fname in files:
                    fpath = Path(root_dir) / fname
                    if fpath.is_symlink():
                        continue
                    if fpath.resolve().is_relative_to(secrets_root):
                        continue
                    assert tok1_bytes not in fpath.read_bytes(), f"Secret leaked to {fpath}!"

        # 4. Rotate token via CLI (auto epoch 2) without touching the Line or Mandate.
        tok2 = "cl-live-token-v2-rotated-888222"
        expected_token["value"] = tok2
        set2 = runner.invoke(
            cli,
            [
                "secret",
                "set",
                "legal/courtlistener",
                "--from-stdin",
                "--state-root",
                str(state_root),
            ],
            input=f"{tok2}\n",
        )
        assert set2.exit_code == 0, set2.output
        assert tok2 not in set2.output

        run2 = service_run_playbill_line(
            instance,
            path_identity_digest=LINE,
            request=LineRunRequest(line=LINE),
            actor_context=actor(),
            caller_rung=2,
            daemon_clock=_Clock(NOW + timedelta(seconds=1)),
            provider_runtime_operator=operator,
        )
        assert run2.status == "succeeded", run2
        assert run2.result == {"value": 107}
        assert seen_auth_headers[-1] == f"Token {tok2}"
        assert tok2 not in run2.model_dump_json()

        # Line & settle Mandate stayed completely untouched across rotation!
        line_after = line_spec_digest(
            parse_line_spec(
                instance.tree_at(instance.accepted_coordinate().git_oid)[f"lines/{LINE}.json"],
                path=f"lines/{LINE}.json",
            )
        )
        mandate_after = procedure_mandate_digest(
            parse_procedure_mandate(
                instance.tree_at(instance.accepted_coordinate().git_oid)[
                    "procedure-mandates/legal.mandate.json"
                ],
                path="procedure-mandates/legal.mandate.json",
            )
        )
        assert line_after == line_before
        assert mandate_after == mandate_before

        # 5. Direct `procedure run` uses rotated epoch 2 and succeeds.
        direct = service_run_playbill_procedure(
            instance,
            name=PROCEDURE,
            request=ProcedureRunRequest.model_validate(
                {
                    "input": {},
                    "parameters": {"value": 25},
                    "bindings": {"compute": "legal-http"},
                    "secrets": {"compute": {"api_token": "legal/courtlistener"}},
                }
            ),
            actor_context=actor(),
            caller_rung=2,
            daemon_clock=_Clock(NOW + timedelta(seconds=2)),
            provider_runtime_operator=operator,
        )
        assert direct.status == "succeeded", direct
        assert direct.result == {"value": 125}

        # 6. Remove secret via CLI -> next run refuses at admission with secret_epoch_unavailable.
        rm = runner.invoke(
            cli,
            ["secret", "remove", "legal/courtlistener", "--state-root", str(state_root)],
        )
        assert rm.exit_code == 0, rm.output

        refused = service_run_playbill_line(
            instance,
            path_identity_digest=LINE,
            request=LineRunRequest(line=LINE),
            actor_context=actor(),
            caller_rung=2,
            daemon_clock=_Clock(NOW + timedelta(seconds=3)),
            provider_runtime_operator=operator,
        )
        assert refused.status == "operational_failed", refused
        assert refused.terminal is not None
        assert refused.terminal.code == "secret_epoch_unavailable"
        assert refused.terminal.repair is not None
    finally:
        httpd.shutdown()
        httpd.server_close()
        shutil.rmtree(state_root, ignore_errors=True)
