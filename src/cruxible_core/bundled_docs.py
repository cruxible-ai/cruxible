"""Plain Markdown user documentation shipped inside the installed ``cruxible`` package.

The 24 git-tracked top-level Markdown guides under ``docs/`` plus the Python SDK
reference (``packages/cruxible-client/README.md`` -> ``python-sdk.md``) ship as
regular Markdown files at ``cruxible_core/bundled_docs/*.md`` (Hatch
``force-include`` in ``pyproject.toml``). Developer notes under ``docs/dev/``
and web assets under ``docs/assets/`` are never included.

Nothing prints or dumps whole documents through the CLI: ``cruxible orient`` and
``cruxible skills install`` report this directory path so agents and humans can
search the plain Markdown files directly with ``rg`` or ``grep``.
"""

from __future__ import annotations

from pathlib import Path

#: Canonical sorted filenames of the 24 git-tracked user Markdown docs.
USER_DOC_NAMES: tuple[str, ...] = (
    "advanced-sdk.md",
    "architecture.md",
    "asking-questions.md",
    "building-team-knowledge.md",
    "cli-reference.md",
    "concepts.md",
    "data-and-network.md",
    "documents-and-notes.md",
    "evidence-and-admission.md",
    "evolving-your-vocabulary.md",
    "for-ai-agents.md",
    "hosted-runtime-image.md",
    "index.md",
    "iot-fleet-walkthrough.md",
    "isolated-deployment.md",
    "keeping-knowledge-current.md",
    "kits.md",
    "lines-and-automation.md",
    "mcp-tools.md",
    "project-state-walkthrough.md",
    "quickstart.md",
    "review-and-governance.md",
    "security-walkthrough.md",
    "upgrading.md",
)

#: Packaged filename for ``packages/cruxible-client/README.md`` inside the wheel.
PYTHON_SDK_DOC_NAME = "python-sdk.md"

#: All 25 bundled Markdown filenames carried in ``cruxible_core/bundled_docs/``.
BUNDLED_DOC_NAMES: tuple[str, ...] = tuple(sorted((*USER_DOC_NAMES, PYTHON_SDK_DOC_NAME)))

#: Where the wheel carries the docs, inside the ``cruxible_core`` package.
BUNDLED_DOCS_DIRECTORY = "bundled_docs"


class DocBundleError(Exception):
    """A shipped doc directory or file is missing or invalid (a broken build)."""


def _real_directory(path: Path) -> bool:
    if path.is_symlink():
        raise DocBundleError(f"bundled docs root {path} is a symbolic link")
    return path.is_dir()


def bundled_docs_root() -> Path:
    """The packaged ``bundled_docs/`` folder, else a source checkout's ``docs/``."""

    packaged = Path(__file__).resolve().parent / BUNDLED_DOCS_DIRECTORY
    if _real_directory(packaged):
        return packaged
    checkout = Path(__file__).resolve().parents[2] / "docs"
    if _real_directory(checkout):
        return checkout
    raise DocBundleError(
        f"no bundled docs: neither {packaged} nor {checkout} exists (reinstall cruxible)"
    )


def _python_sdk_doc_for_root(root: Path) -> Path:
    packaged = Path(__file__).resolve().parent / BUNDLED_DOCS_DIRECTORY
    if root == packaged:
        path = root / PYTHON_SDK_DOC_NAME
    else:
        path = Path(__file__).resolve().parents[2] / "packages/cruxible-client/README.md"
    if path.is_symlink():
        raise DocBundleError(f"{path} is a symbolic link")
    if not path.is_file():
        raise DocBundleError(f"bundled doc {PYTHON_SDK_DOC_NAME!r} is missing at {path}")
    return path.resolve()


def bundled_python_sdk_doc() -> Path:
    """Return the verified regular-file path to the Python SDK reference Markdown.

    Inside an installed wheel this resolves ``bundled_docs/python-sdk.md``;
    inside a source checkout it resolves ``packages/cruxible-client/README.md``.
    """

    return _python_sdk_doc_for_root(bundled_docs_root())


def bundled_doc_paths() -> dict[str, Path]:
    """Return every bundled doc filename mapped to its verified regular file path."""

    root = bundled_docs_root()
    found: dict[str, Path] = {}
    for name in USER_DOC_NAMES:
        path = root / name
        if path.is_symlink():
            raise DocBundleError(f"{path} is a symbolic link")
        if not path.is_file():
            raise DocBundleError(f"bundled doc {name!r} is missing at {path}")
        found[name] = path.resolve()
    found[PYTHON_SDK_DOC_NAME] = _python_sdk_doc_for_root(root)
    return dict(sorted(found.items()))


__all__ = [
    "BUNDLED_DOCS_DIRECTORY",
    "BUNDLED_DOC_NAMES",
    "DocBundleError",
    "PYTHON_SDK_DOC_NAME",
    "USER_DOC_NAMES",
    "bundled_doc_paths",
    "bundled_docs_root",
    "bundled_python_sdk_doc",
]
