"""Shared one-line ``__repr__`` helper for SDK result models (ruling S1)."""

from __future__ import annotations


def one_line_repr(result: object) -> str:
    """An SDK result's ``repr()``: the first line of the text the CLI prints for it.

    Ruling S1: a REPL echo is one short line, never a model dump; ``print()``
    shows the whole text and ``model_dump()`` (or the result's fields) the model.
    """

    first = str(result).split("\n", 1)[0].strip()
    return first or type(result).__name__


__all__ = ["one_line_repr"]
