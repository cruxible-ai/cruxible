"""Example vocabulary parity guard."""

from __future__ import annotations

from typing import get_args

from cruxible_client import contracts
from cruxible_client.authoring.examples import AuthoringExampleName


def test_public_example_vocabulary_exactly_matches_authoring_input_examples() -> None:
    assert get_args(contracts.AuthoringExampleName) == get_args(AuthoringExampleName)
