"""Bounded caller choices for a Procedure's declared slots.

A binding is keyed by slot name, or ``<invoke node path>.<slot>`` for a slot of
an invoked child, and names ``provider[/build]#operation`` or
``provider[/build]`` (when the build serves exactly one operation fitting the
slot's capability).
"""

from collections.abc import Mapping
from typing import Annotated, TypeAlias

from pydantic import Field

from cruxible_client.contracts.provider_operations import LineSecretRef

MAX_PROCEDURE_BINDINGS = 256
MAX_PROCEDURE_SLOT_NAME = 512
# "Provider:" (9) + a canonical artifact name (384) + "#" + an operation name (256).
MAX_PROCEDURE_PROVIDER_REFERENCE = 650
MAX_SECRET_SLOTS_PER_BINDING = 16
MAX_SECRET_SLOT_NAME = 64
SECRET_SLOT_NAME_PATTERN = r"^[a-z][a-z0-9_]{0,63}$"

ProcedureBindings: TypeAlias = Annotated[
    dict[
        Annotated[str, Field(min_length=1, max_length=MAX_PROCEDURE_SLOT_NAME)],
        Annotated[str, Field(min_length=1, max_length=MAX_PROCEDURE_PROVIDER_REFERENCE)],
    ],
    Field(max_length=MAX_PROCEDURE_BINDINGS),
]

ProcedureSecretBindings: TypeAlias = Annotated[
    dict[
        Annotated[str, Field(min_length=1, max_length=MAX_PROCEDURE_SLOT_NAME)],
        Annotated[
            dict[
                Annotated[
                    str,
                    Field(
                        min_length=1,
                        max_length=MAX_SECRET_SLOT_NAME,
                        pattern=SECRET_SLOT_NAME_PATTERN,
                    ),
                ],
                LineSecretRef,
            ],
            Field(max_length=MAX_SECRET_SLOTS_PER_BINDING),
        ],
    ],
    Field(max_length=MAX_PROCEDURE_BINDINGS),
]


def parse_line_secret_ref(value: object) -> object:
    """Parse ``"realm/name"`` shorthand into a structured :class:`LineSecretRef` mapping."""

    if not isinstance(value, str):
        return value
    realm, sep, name = value.partition("/")
    if not sep or "/" in name or not realm or not name:
        raise ValueError(
            "secret reference shorthand must be '<realm>/<name>' with plain nonempty components"
        )
    return {"realm": realm, "name": name}


def normalize_procedure_secret_bindings(value: object) -> object:
    """Accept ``"realm/name"`` strings or structured :class:`LineSecretRef` mappings."""

    if not isinstance(value, Mapping):
        return value
    normalized: dict[object, object] = {}
    for slot, slot_secrets in value.items():
        if isinstance(slot_secrets, Mapping):
            normalized[slot] = {
                secret_slot: parse_line_secret_ref(ref) for secret_slot, ref in slot_secrets.items()
            }
        else:
            normalized[slot] = slot_secrets
    return normalized
