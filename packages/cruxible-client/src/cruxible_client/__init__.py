"""Client package for talking to a governed Cruxible daemon.

Start with ``cx = Cruxible.connect()`` and plain typed ``Subject`` subclasses
(generated into ``.cruxible/schema.py`` by ``cruxible stub`` or defined inline).
Write atomically with ``with cx.tx(because=...) as tx:`` (``tx.schema``,
``tx.put``, ``tx.update``, ``tx.retire``, ``tx.gate``), attach evidence with
``cite(...)``, read plain values with ``cx.get(Model, id)`` and ``cx.list(Model)``,
run bounded read-only SQL with ``cx.sql(...)``, and define deterministic gates
with ``@cx.gate(...)`` and ``NeedsReview``. Low-level authoring, DAG, pipeline,
source, signing, and contract APIs live under ``cruxible_client.advanced``.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cruxible_client import advanced, contracts, errors
    from cruxible_client.authoring.cite import CitationSpec, cite
    from cruxible_client.authoring.gate import GateFunction, GateSpec, NeedsReview, gate
    from cruxible_client.authoring.schema import (
        ContendedClaimError,
        Field,
        Ref,
        SchemaDefinitionError,
        Subject,
        ref,
    )
    from cruxible_client.authoring.sdk import Cruxible
    from cruxible_client.authoring.tx import Tx, TxReceipt, TxRefusalError, TxStatus
    from cruxible_client.contracts.gate_outcome import GateOutcome
    from cruxible_client.contracts.sql_read import SqlReadResponse
    from cruxible_client.transport.http import CruxibleClient

_PRIMARY_EXPORTS: dict[str, tuple[str, str]] = {
    "CitationSpec": ("cruxible_client.authoring.cite", "CitationSpec"),
    "ContendedClaimError": ("cruxible_client.authoring.schema", "ContendedClaimError"),
    "Cruxible": ("cruxible_client.authoring.sdk", "Cruxible"),
    "CruxibleClient": ("cruxible_client.transport.http", "CruxibleClient"),
    "Field": ("cruxible_client.authoring.schema", "Field"),
    "GateFunction": ("cruxible_client.authoring.gate", "GateFunction"),
    "GateOutcome": ("cruxible_client.contracts.gate_outcome", "GateOutcome"),
    "GateSpec": ("cruxible_client.authoring.gate", "GateSpec"),
    "NeedsReview": ("cruxible_client.authoring.gate", "NeedsReview"),
    "Ref": ("cruxible_client.authoring.schema", "Ref"),
    "SchemaDefinitionError": ("cruxible_client.authoring.schema", "SchemaDefinitionError"),
    "SqlReadResponse": ("cruxible_client.contracts.sql_read", "SqlReadResponse"),
    "Subject": ("cruxible_client.authoring.schema", "Subject"),
    "Tx": ("cruxible_client.authoring.tx", "Tx"),
    "TxReceipt": ("cruxible_client.authoring.tx", "TxReceipt"),
    "TxRefusalError": ("cruxible_client.authoring.tx", "TxRefusalError"),
    "TxStatus": ("cruxible_client.authoring.tx", "TxStatus"),
    "cite": ("cruxible_client.authoring.cite", "cite"),
    "gate": ("cruxible_client.authoring.gate", "gate"),
    "ref": ("cruxible_client.authoring.schema", "ref"),
}

_SUBMODULES = frozenset({"advanced", "contracts", "errors"})

__all__ = [
    "CitationSpec",
    "ContendedClaimError",
    "Cruxible",
    "CruxibleClient",
    "Field",
    "GateFunction",
    "GateOutcome",
    "GateSpec",
    "NeedsReview",
    "Ref",
    "SchemaDefinitionError",
    "SqlReadResponse",
    "Subject",
    "Tx",
    "TxReceipt",
    "TxRefusalError",
    "TxStatus",
    "advanced",
    "cite",
    "contracts",
    "errors",
    "gate",
    "ref",
]

__version__ = "0.6.5"


def __dir__() -> list[str]:
    """Primary public names; low-level APIs live in ``cruxible_client.advanced``.

    Next: ``Cruxible.connect(...)`` to open a connection, then ``cx.tx(...)`` or ``cx.get(...)``.
    """

    return sorted({*__all__, "__version__"})


def __getattr__(name: str) -> Any:
    """Load primary public symbols lazily on first access."""
    if name in _SUBMODULES:
        return importlib.import_module(f"cruxible_client.{name}")
    target = _PRIMARY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    module = importlib.import_module(module_name)
    return getattr(module, attr_name)
