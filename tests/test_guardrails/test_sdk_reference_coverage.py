"""Every public ``Cruxible``, ``Tx``, and ``Subject`` member is documented.

The primary one-page guide (``packages/cruxible-client/README.md``) stays concise
(<= 120 lines), while the exhaustive API reference lives in ``docs/advanced-sdk.md``.
Here a member's entry is a heading that names it as ``Class.member`` in backticks
in either file (one heading may name several).
"""

from __future__ import annotations

import ast
import inspect
import re
from collections.abc import Iterator
from importlib import import_module
from pathlib import Path

import pytest

import cruxible_client
from cruxible_client.authoring import schema, sdk, tx

REPO_ROOT = Path(__file__).resolve().parents[2]
README = REPO_ROOT / "packages" / "cruxible-client" / "README.md"
ADVANCED_SDK = REPO_ROOT / "docs" / "advanced-sdk.md"
SKILLS = REPO_ROOT / "skills"

#: The classes an SDK user writes against; each public member needs an entry.
_REFERENCED: tuple[type, ...] = (sdk.Cruxible, tx.Tx, schema.Subject)

_HEADING = re.compile(r"^#{2,4}\s+(?P<text>.+?)\s*$", re.MULTILINE)
_NAME = re.compile(r"`([A-Za-z_][\w.]*)`")
_PYTHON_BLOCK = re.compile(r"^(```|~~~)python[ \t]*\n(.*?)^\1[ \t]*$", re.MULTILINE | re.DOTALL)


def _public_members(cls: type) -> Iterator[str]:
    """Public methods and properties the class defines or inherits from SDK code."""

    for name in sorted(dir(cls)):
        if name.startswith("_"):
            continue
        attribute = inspect.getattr_static(cls, name)
        if isinstance(attribute, property):
            target: object = attribute.fget
        elif isinstance(attribute, (staticmethod, classmethod)):
            target = attribute.__func__
        elif inspect.isfunction(attribute):
            target = attribute
        else:
            continue
        if (getattr(target, "__module__", "") or "").startswith("cruxible_client."):
            yield name


def _referenced_names(text: str) -> set[str]:
    return {name for heading in _HEADING.finditer(text) for name in _NAME.findall(heading["text"])}


def _all_documented_names() -> set[str]:
    return _referenced_names(README.read_text(encoding="utf-8")) | _referenced_names(
        ADVANCED_SDK.read_text(encoding="utf-8")
    )


def test_primary_sdk_readme_stays_one_page() -> None:
    lines = README.read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 120, f"packages/cruxible-client/README.md grew to {len(lines)} lines"


@pytest.mark.parametrize("cls", _REFERENCED, ids=lambda cls: cls.__name__)
def test_every_public_member_has_a_reference_entry(cls: type) -> None:
    documented = _all_documented_names()
    missing = [
        f"{cls.__name__}.{name}"
        for name in _public_members(cls)
        if f"{cls.__name__}.{name}" not in documented
    ]
    assert not missing, (
        "public SDK members with no heading in README.md or docs/advanced-sdk.md "
        "(add a `### \\`Class.member\\`` entry):\n" + "\n".join(missing)
    )


def test_the_rule_reads_headings_not_prose() -> None:
    text = "### `Cruxible.set`\nUse `Cruxible.note` for prose.\n## `Tx.put` and `Tx.update`\n"

    assert _referenced_names(text) == {"Cruxible.set", "Tx.put", "Tx.update"}


def test_no_entry_names_a_member_that_is_gone() -> None:
    documented = _all_documented_names()
    stale = sorted(
        name
        for cls in _REFERENCED
        for name in documented
        if name.startswith(f"{cls.__name__}.") and not hasattr(cls, name.split(".", 1)[1])
    )
    assert not stale, stale


def test_documented_sdk_types_and_exceptions_are_importable() -> None:
    names = set(re.findall(r"`(cruxible_client(?:\.\w+)*\.[A-Z]\w*)`", ADVANCED_SDK.read_text()))
    assert names
    for qualified in sorted(names):
        module, name = qualified.rsplit(".", 1)
        assert hasattr(import_module(module), name), qualified


@pytest.mark.parametrize("skill", ["create-state", "automate-state", "review-state"])
def test_skill_python_snippets_import_the_sdk_names_they_use(skill: str) -> None:
    """Check SDK imports without executing workspace-specific reads or writes."""
    path = SKILLS / skill / "SKILL.md"
    blocks = _PYTHON_BLOCK.findall(path.read_text(encoding="utf-8"))
    if skill != "review-state":
        assert blocks, path
    for _, code in blocks:
        tree = ast.parse(code, filename=str(path))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0] == "cruxible_client":
                        import_module(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module.split(".")[0] == "cruxible_client":
                    module = import_module(node.module)
                    for alias in node.names:
                        assert hasattr(module, alias.name), f"{path}: {node.module}.{alias.name}"
                        imported.add(alias.asname or alias.name)
        # A missing import (e.g. Emit used in a pipeline) also parses successfully.
        used = {
            n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
        }
        missing = used.intersection(cruxible_client.__all__) - imported
        assert not missing, f"{path}: missing SDK imports {sorted(missing)}"


def test_automation_reducer_can_be_staged_as_a_single_file() -> None:
    from cruxible_client.authoring.pipeline_staging import validate_client_cas_python_source

    skill = (SKILLS / "automate-state" / "SKILL.md").read_text(encoding="utf-8")
    _, reducer = _PYTHON_BLOCK.findall(skill)[0]
    assert (
        validate_client_cas_python_source(reducer.encode(), filename="reducer.py") == "sync_batch"
    )


def test_skills_are_free_of_benchmark_identifiers() -> None:
    forbidden = (
        "ADV-",
        "INV-PATH-TRAVERSAL",
        "feeds/live_advisories",
        "MK5_",
        "on_tick.py",
        "AR1",
        "EXC-01",
        "M1b",
        "starlette",
        "mlflow",
        "not_imported",
        "version_safe",
    )
    for path in SKILLS.rglob("*"):
        if path.is_file():
            body = path.read_bytes().lower()
            for token in forbidden:
                assert token.lower().encode() not in body, f"{path}: {token}"
