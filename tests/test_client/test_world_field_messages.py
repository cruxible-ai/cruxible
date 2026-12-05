"""Clear field validation errors on plain typed Subject models and Tx updates."""

from __future__ import annotations

from typing import ClassVar, Literal

import pytest

from cruxible_client import Subject


class Package(Subject):
    kind: ClassVar[str] = "sec.package"
    role: Literal["primary", "secondary"] = "primary"
    skills: list[str] = []


def test_field_named_role_works_directly_on_subject_without_keyword_collision() -> None:
    pkg = Package(id="click", role="secondary", skills=["cli", "parsing"])
    assert pkg.role == "secondary"
    assert pkg.skills == ["cli", "parsing"]


def test_unknown_field_on_subject_raises_type_error() -> None:
    with pytest.raises(TypeError, match="unknown"):
        Package(id="click", unknown="x")  # type: ignore[call-arg]


def test_many_valued_field_accepts_list_of_strings_not_characters() -> None:
    pkg = Package(id="click", skills=["ab"])
    assert pkg.skills == ["ab"]
