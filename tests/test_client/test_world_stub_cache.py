"""The per-instance world stub cache behind `cruxible python --check`."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cruxible_client.authoring.schema_stub import (
    SCHEMA_STUB_MODULE,
    cached_schema_stub,
    schema_stub_cache_directory,
)
from cruxible_client.contracts.orient import OrientPredicate, OrientSubjectKind


def _stub(tag: str) -> str:
    digest = "sha256:" + tag * 64
    return f"# playbill-world-stub-v2: test\n# x\n# Vocabulary digest: {digest}\nclass World: ...\n"


class _Client:
    """Answers head and the two vocabulary orient sections; counts what was read."""

    def __init__(self) -> None:
        self.git_oid = "a" * 40
        self.severity_members: tuple[str, ...] = ("high", "low")
        self.live_claims = 3
        self.heads = 0
        self.orients: list[str] = []

    def head(self, instance_id: str) -> Any:
        self.heads += 1
        return SimpleNamespace(coordinate=SimpleNamespace(git_oid=self.git_oid))

    def orient(self, instance_id: str, *, section: str, **_: Any) -> Any:
        self.orients.append(section)
        rows: dict[str, Any] = {
            "claim_types": [
                OrientPredicate(
                    name="severity",
                    predicate="sec.vuln.severity",
                    cardinality="one",
                    type="enum",
                    members=self.severity_members,
                    revision=1,
                    live_claims=self.live_claims,
                )
            ],
            "subject_kinds": [OrientSubjectKind(kind="sec.vulnerability", rule="minted")],
        }
        page = {"claim_types": None, "subject_kinds": None, section: rows[section]}
        return SimpleNamespace(**page, truncated=False, next_cursor=None)


class _Render:
    def __init__(self) -> None:
        self.calls = 0
        self.tag = "1"

    def __call__(self, client: Any, instance_id: str) -> str:
        self.calls += 1
        return _stub(self.tag)


@pytest.fixture
def context_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "user" / "client-context.json"
    monkeypatch.setenv("CRUXIBLE_CLI_CONTEXT_PATH", str(path))
    return path


def test_the_stub_lives_beside_the_cli_context_keyed_by_instance(context_path: Path) -> None:
    client, render = _Client(), _Render()
    cached = cached_schema_stub(client, "inst_a", transport="unix:///s", render=render)  # type: ignore[arg-type]

    assert cached.path == context_path.parent.resolve() / "stubs" / "inst_a" / "schema.py"
    assert cached.directory == schema_stub_cache_directory("inst_a")
    assert SCHEMA_STUB_MODULE == "schema"
    assert cached.status == "rendered"
    assert cached.path.read_text(encoding="utf-8") == _stub("1")
    assert cached.vocabulary_digest == "sha256:" + "1" * 64
    # An id that is not a safe path component never names a path of its own.
    assert schema_stub_cache_directory("../x").name.startswith("sha256-")


def test_an_unchanged_head_reuses_the_stub_from_any_cwd_with_one_head_read(
    context_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, render = _Client(), _Render()
    first_repo, second_worktree = tmp_path / "repo", tmp_path / "worktree"
    first_repo.mkdir()
    second_worktree.mkdir()

    monkeypatch.chdir(first_repo)
    first = cached_schema_stub(client, "inst_a", transport="unix:///s", render=render)  # type: ignore[arg-type]
    orients_after_first = len(client.orients)
    monkeypatch.chdir(second_worktree)
    second = cached_schema_stub(client, "inst_a", transport="unix:///s", render=render)  # type: ignore[arg-type]

    assert second.status == "reused"
    assert second.path == first.path
    assert render.calls == 1
    assert client.heads == 2
    assert len(client.orients) == orients_after_first


def test_a_moved_head_rereads_the_listing_and_renders_only_when_the_vocabulary_moved(
    context_path: Path,
) -> None:
    client, render = _Client(), _Render()
    cached_schema_stub(client, "inst_a", transport="unix:///s", render=render)  # type: ignore[arg-type]

    # Claims were written: the head moved and the per-Claim counters moved.
    client.git_oid = "b" * 40
    client.live_claims = 40
    moved = cached_schema_stub(client, "inst_a", transport="unix:///s", render=render)  # type: ignore[arg-type]
    assert moved.status == "revalidated"
    assert render.calls == 1
    # The new head was recorded: the next use is a plain reuse.
    again = cached_schema_stub(client, "inst_a", transport="unix:///s", render=render)  # type: ignore[arg-type]
    assert again.status == "reused"

    # An enum member was added: the vocabulary moved, so the stub renders again.
    client.git_oid = "c" * 40
    client.severity_members = ("critical", "high", "low")
    render.tag = "2"
    changed = cached_schema_stub(client, "inst_a", transport="unix:///s", render=render)  # type: ignore[arg-type]
    assert changed.status == "rendered"
    assert render.calls == 2
    assert changed.path.read_text(encoding="utf-8") == _stub("2")


def test_another_endpoint_or_a_damaged_stub_renders_again(context_path: Path) -> None:
    client, render = _Client(), _Render()
    cached = cached_schema_stub(client, "inst_a", transport="unix:///s", render=render)  # type: ignore[arg-type]

    # Instance ids are not unique across daemons.
    other = cached_schema_stub(client, "inst_a", transport="http://remote", render=render)  # type: ignore[arg-type]
    assert other.status == "rendered"
    assert render.calls == 2

    cached.path.write_text("edited by hand\n", encoding="utf-8")
    repaired = cached_schema_stub(client, "inst_a", transport="http://remote", render=render)  # type: ignore[arg-type]
    assert repaired.status == "rendered"
    assert repaired.path.read_text(encoding="utf-8") == _stub("1")


def _state_path(cached_path: Path) -> Path:
    return cached_path.parent / "state.json"


def test_a_v1_state_without_the_renderer_key_renders_once(context_path: Path) -> None:
    client, render = _Client(), _Render()
    cached = cached_schema_stub(client, "inst_a", transport="unix:///s", render=render)  # type: ignore[arg-type]
    state = json.loads(_state_path(cached.path).read_text(encoding="utf-8"))
    # What a cache written before the renderer key looks like: same head, same
    # vocabulary, same stub on disk.
    state.pop("renderer")
    state["format"] = "cruxible-world-stub-cache-v1"
    _state_path(cached.path).write_text(json.dumps(state), encoding="utf-8")

    again = cached_schema_stub(client, "inst_a", transport="unix:///s", render=render)  # type: ignore[arg-type]
    assert again.status == "rendered"
    assert render.calls == 2
    assert "renderer" in json.loads(_state_path(cached.path).read_text(encoding="utf-8"))
    # Recorded now: the next use is a plain reuse.
    third = cached_schema_stub(client, "inst_a", transport="unix:///s", render=render)  # type: ignore[arg-type]
    assert third.status == "reused"


def test_a_current_format_state_missing_the_renderer_key_renders(context_path: Path) -> None:
    client, render = _Client(), _Render()
    cached = cached_schema_stub(client, "inst_a", transport="unix:///s", render=render)  # type: ignore[arg-type]
    state = json.loads(_state_path(cached.path).read_text(encoding="utf-8"))
    state.pop("renderer")
    _state_path(cached.path).write_text(json.dumps(state), encoding="utf-8")

    again = cached_schema_stub(client, "inst_a", transport="unix:///s", render=render)  # type: ignore[arg-type]
    assert again.status == "rendered"
    assert render.calls == 2


def test_another_renderer_renders_again_on_an_unchanged_head_and_vocabulary(
    context_path: Path,
) -> None:
    client, render = _Client(), _Render()
    first = cached_schema_stub(
        client,
        "inst_a",
        transport="unix:///s",
        render=render,  # type: ignore[arg-type]
        renderer_key="sha256:" + "a" * 64,
    )
    assert first.status == "rendered"
    same = cached_schema_stub(
        client,
        "inst_a",
        transport="unix:///s",
        render=render,  # type: ignore[arg-type]
        renderer_key="sha256:" + "a" * 64,
    )
    assert same.status == "reused"
    assert render.calls == 1

    # The package was upgraded (or the renderer edited): git_oid and the
    # vocabulary fingerprint are unchanged, the stub still renders again.
    render.tag = "2"
    upgraded = cached_schema_stub(
        client,
        "inst_a",
        transport="unix:///s",
        render=render,  # type: ignore[arg-type]
        renderer_key="sha256:" + "b" * 64,
    )
    assert upgraded.status == "rendered"
    assert render.calls == 2
    assert upgraded.path.read_text(encoding="utf-8") == _stub("2")


def test_the_default_renderer_key_is_stable_and_names_the_client_version() -> None:
    from cruxible_client.authoring.schema_stub import schema_stub_renderer_key

    key = schema_stub_renderer_key()
    assert key.startswith("sha256:") and len(key) == len("sha256:") + 64
    assert schema_stub_renderer_key() == key


def test_bug_s1_01_cached_stub_pins_head_coordinate_and_verifies_companion_schema_types(
    context_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BUG-S1-01 (7c): cached_schema_stub passes at=head.coordinate to render_schema_stub_for
    and invalidates cache reuse when companion schema_types.py is missing or tampered with.
    """
    from cruxible_client.authoring import schema_stub as stub_mod
    from cruxible_client.authoring.schema_stub import RenderedSchemaStub

    client = _Client()
    seen_ats: list[Any] = []
    render_calls = 0

    def _fake_render_for(
        cl: Any, instance_id: str, *, workspace: Any = None, at: Any = None
    ) -> RenderedSchemaStub:
        nonlocal render_calls
        render_calls += 1
        seen_ats.append(at)
        return RenderedSchemaStub(
            _stub("1") + "from .schema_types import *  # noqa: F403\n",
            types_text="class RowPatch: ...\n",
        )

    monkeypatch.setattr(stub_mod, "render_schema_stub_for", _fake_render_for)

    first = cached_schema_stub(client, "inst_a", transport="unix:///s")  # type: ignore[arg-type]
    assert first.status == "rendered"
    assert render_calls == 1
    assert seen_ats == [SimpleNamespace(git_oid=client.git_oid)]
    types_path = first.path.parent / "schema_types.py"
    assert types_path.is_file()
    assert types_path.read_text(encoding="utf-8") == "class RowPatch: ...\n"

    # Unchanged head + intact schema_types.py -> reused.
    second = cached_schema_stub(client, "inst_a", transport="unix:///s")  # type: ignore[arg-type]
    assert second.status == "reused"
    assert render_calls == 1

    # Missing companion schema_types.py MUST force re-render (never reuse broken stub!).
    types_path.unlink()
    repaired_missing = cached_schema_stub(client, "inst_a", transport="unix:///s")  # type: ignore[arg-type]
    assert repaired_missing.status == "rendered"
    assert render_calls == 2
    assert types_path.is_file()

    # Corrupted companion schema_types.py MUST also force re-render!
    types_path.write_text("# corrupted\n", encoding="utf-8")
    repaired_corrupt = cached_schema_stub(client, "inst_a", transport="unix:///s")  # type: ignore[arg-type]
    assert repaired_corrupt.status == "rendered"
    assert render_calls == 3
    assert types_path.read_text(encoding="utf-8") == "class RowPatch: ...\n"

    # Legacy state.json without has_types/types_digest still detects missing schema_types.py!
    legacy_state = json.loads(_state_path(first.path).read_text(encoding="utf-8"))
    legacy_state.pop("has_types", None)
    legacy_state.pop("types_digest", None)
    _state_path(first.path).write_text(json.dumps(legacy_state), encoding="utf-8")
    types_path.unlink()
    repaired_legacy = cached_schema_stub(client, "inst_a", transport="unix:///s")  # type: ignore[arg-type]
    assert repaired_legacy.status == "rendered"
    assert render_calls == 4
    assert types_path.is_file()

    # Astra R1 #9: legacy state.json (no has_types/types_digest) with schema_types.py PRESENT
    # and a moved head MUST render once to record types_digest (never revalidate with
    # has_types=True, types_digest=None and permanently disable corruption detection).
    legacy_present = json.loads(_state_path(first.path).read_text(encoding="utf-8"))
    legacy_present.pop("has_types", None)
    legacy_present.pop("types_digest", None)
    _state_path(first.path).write_text(json.dumps(legacy_present), encoding="utf-8")
    client.git_oid = "b" * 40
    upgraded_legacy = cached_schema_stub(client, "inst_a", transport="unix:///s")  # type: ignore[arg-type]
    assert upgraded_legacy.status == "rendered"
    assert render_calls == 5
    recorded = json.loads(_state_path(first.path).read_text(encoding="utf-8"))
    assert recorded["has_types"] is True
    assert isinstance(recorded["types_digest"], str) and recorded["types_digest"].startswith(
        "sha256:"
    )

    # Subsequent corruption of schema_types.py MUST be caught!
    types_path.write_text("# tampered after legacy upgrade\n", encoding="utf-8")
    repaired_after_upgrade = cached_schema_stub(client, "inst_a", transport="unix:///s")  # type: ignore[arg-type]
    assert repaired_after_upgrade.status == "rendered"
    assert render_calls == 6
    assert types_path.read_text(encoding="utf-8") == "class RowPatch: ...\n"

    # A state.json with has_types=True and types_digest=None MUST also force re-render!
    null_digest_state = json.loads(_state_path(first.path).read_text(encoding="utf-8"))
    null_digest_state["types_digest"] = None
    _state_path(first.path).write_text(json.dumps(null_digest_state), encoding="utf-8")
    repaired_null = cached_schema_stub(client, "inst_a", transport="unix:///s")  # type: ignore[arg-type]
    assert repaired_null.status == "rendered"
    assert render_calls == 7
    recorded_null = json.loads(_state_path(first.path).read_text(encoding="utf-8"))
    assert isinstance(recorded_null["types_digest"], str)
