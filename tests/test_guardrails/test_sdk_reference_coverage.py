"""Every public ``Cruxible``, ``Tx``, ``Subject``, and ``ChangeSetDraft`` member has a reference entry.

The primary one-page guide (``packages/cruxible-client/README.md``) stays concise
(<= 120 lines), while the exhaustive API reference lives in ``docs/advanced-sdk.md``.
Here a member's entry is a heading that names it as ``Class.member`` in backticks
in either file (one heading may name several).
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from cruxible_client.authoring import schema, sdk, tx

REPO_ROOT = Path(__file__).resolve().parents[2]
README = REPO_ROOT / "packages" / "cruxible-client" / "README.md"
ADVANCED_SDK = REPO_ROOT / "docs" / "advanced-sdk.md"

#: The classes an SDK user writes against; each public member needs an entry.
_REFERENCED: tuple[type, ...] = (sdk.Cruxible, tx.Tx, schema.Subject, sdk.ChangeSetDraft)

_HEADING = re.compile(r"^#{2,4}\s+(?P<text>.+?)\s*$", re.MULTILINE)
_NAME = re.compile(r"`([A-Za-z_][\w.]*)`")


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
