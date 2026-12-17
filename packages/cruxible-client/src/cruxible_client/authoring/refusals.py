"""Reusable domain refusal codes for reducers, pipeline declarations and dispatch."""

from __future__ import annotations

from enum import EnumType, StrEnum
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from collections.abc import Callable

    from cruxible_client.contracts.gate_outcome import GateOutcome


class _RefusalCodes(EnumType):
    def __contains__(cls, code: object) -> bool:
        # Python 3.11 EnumType raises TypeError on a plain wire string.
        return isinstance(code, str) and code in cls._value2member_map_


class Refusals(StrEnum, metaclass=_RefusalCodes):
    """Declare e.g. ``class Codes(Refusals): BLOCKED = "blocked"``.

    Pass ``refusals=Codes`` to a pipeline, raise ``decline(Codes.BLOCKED, ...)``
    and use ``Codes.matches(gate_outcome)`` when dispatching. Membership of a
    bare code checks the vocabulary alone, independent of failure cause.
    """

    @staticmethod
    def from_enum(codes: type[StrEnum]) -> type[Refusals]:
        """Adapt a reducer's stdlib StrEnum for SDK declaration and dispatch.

        Single-file providers can import enum without depending on the SDK.
        """
        # mypy only recognizes Enum's functional constructor with a literal
        # class name. The reducer supplies both the name and its members.
        factory = cast("Callable[[str, dict[str, str]], type[Refusals]]", Refusals)
        return factory(codes.__name__, {member.name: member.value for member in codes})

    @classmethod
    def matches(cls, outcome: GateOutcome) -> bool:
        """Only a declared domain refusal merits dispatch by this code set."""
        return (
            outcome.status == "review_required"
            and outcome.cause == "declared_domain_refusal"
            and outcome.code in cls
        )
