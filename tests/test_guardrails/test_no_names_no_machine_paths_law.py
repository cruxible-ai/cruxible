"""Guardrail (`dev.law/no-names-no-machine-paths`): no personal paths or names in tracked files.

Tracked files under ``src/``, ``packages/``, ``tests/``, and ``docs/`` must not
contain absolute developer home-directory paths, personal email addresses, or
contributor personal names/handles. Untracked gitignored files (such as
``docs/dev/``) are naturally excluded via ``git ls-files``.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Iterable, Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCAN_SUBTREES = ("src", "packages", "tests", "docs")

#: Closed allowlist of pre-existing frozen binary/metadata fixtures whose bytes
#: are owned by legacy schema storage fixtures rather than authored source.
FROZEN_HISTORICAL_FIXTURES: frozenset[str] = frozenset(
    {
        "tests/fixtures/storage_schema_14_history/history.json",
    }
)

_BINARY_SUFFIXES = frozenset(
    {
        ".gz",
        ".tar",
        ".tgz",
        ".zip",
        ".whl",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".pdf",
        ".pyc",
        ".sqlite",
        ".sqlite3",
        ".db",
    }
)

_GENERIC_EMAIL_LOCALS = frozenset(
    {
        "admin",
        "agent",
        "bot",
        "ci",
        "dev",
        "github",
        "info",
        "maintainer",
        "noreply",
        "operator",
        "owner",
        "reviewer",
        "root",
        "security",
        "support",
        "test",
        "user",
    }
)

# Built via concatenation so this guardrail never trips test_test_tree_portability.py.
_MAC_HOME = "/" + "Users/"
_LINUX_HOME = "/" + "home/"
_WIN_HOME_RE = r"[A-Za-z]:\\" + "Users" + r"\\"

_MACHINE_HOME_PATH_RE = re.compile(
    r"(?:"
    + re.escape(_MAC_HOME)
    + r"|"
    + re.escape(_LINUX_HOME)
    + r"|"
    + _WIN_HOME_RE
    + r")(?P<user>[A-Za-z0-9._-]+)(?:/|\\)"
)

_PERSONAL_EMAIL_RE = re.compile(
    r"\b[A-Za-z0-9._%+-]+@(?:"
    r"gmail|yahoo|hotmail|outlook|icloud|me|proton|protonmail|fastmail"
    r")\.[A-Za-z]{2,}\b",
    re.IGNORECASE,
)


def _tracked_files() -> list[Path]:
    completed = subprocess.run(
        ["git", "ls-files", *SCAN_SUBTREES],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    if completed.returncode == 0:
        paths = [REPO_ROOT / raw for raw in completed.stdout.splitlines() if raw.strip()]
    else:
        paths = [
            path
            for root in SCAN_SUBTREES
            if (REPO_ROOT / root).exists()
            for path in sorted((REPO_ROOT / root).rglob("*"))
        ]
    result: list[Path] = []
    for path in sorted(set(paths)):
        if not path.is_file():
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel.startswith("docs/dev/") or rel in FROZEN_HISTORICAL_FIXTURES:
            continue
        if path.suffix.lower() in _BINARY_SUFFIXES:
            continue
        result.append(path)
    return result


def _git_author_identities() -> tuple[tuple[str, str], ...]:
    completed = subprocess.run(
        ["git", "log", "--format=%an%x1f%ae"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        return ()
    identities: set[tuple[str, str]] = set()
    for line in completed.stdout.splitlines():
        if "\x1f" not in line:
            continue
        name, email = line.split("\x1f", 1)
        identities.add((name.strip(), email.strip()))
    return tuple(sorted(identities))


def build_personal_name_patterns(
    identities: Sequence[tuple[str, str]],
) -> tuple[re.Pattern[str], ...]:
    """Derive case-insensitive regexes from contributor metadata without hardcoding names."""

    patterns: list[re.Pattern[str]] = []
    seen: set[str] = set()

    def add(raw_regex: str) -> None:
        if raw_regex not in seen:
            seen.add(raw_regex)
            patterns.append(re.compile(raw_regex, re.IGNORECASE))

    for name, email in identities:
        parts = [part for part in re.split(r"\s+", name.strip()) if len(part) >= 2]
        if len(parts) >= 2:
            add(r"\b" + r"\s+".join(re.escape(part) for part in parts) + r"\b")
            joined = "".join(parts).lower()
            if len(joined) >= 6:
                add(r"\b" + re.escape(joined) + r"\b")
        cleaned_email = email.strip()
        if cleaned_email and not cleaned_email.lower().endswith("@users.noreply.github.com"):
            add(re.escape(cleaned_email))
            local = cleaned_email.split("@", 1)[0].strip().lower()
            if len(local) >= 6 and local not in _GENERIC_EMAIL_LOCALS:
                add(r"\b" + re.escape(local) + r"\b")
    return tuple(patterns)


def find_personal_leaks_in_text(
    text: str,
    *,
    name_patterns: Iterable[re.Pattern[str]] = (),
) -> list[tuple[int, str, str]]:
    """Return ``(line_number, category, snippet)`` for every leak found in ``text``."""

    compiled_names = tuple(name_patterns)
    leaks: list[tuple[int, str, str]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for match in _MACHINE_HOME_PATH_RE.finditer(line):
            user = match.group("user")
            if re.fullmatch(r"\.+", user):
                continue
            leaks.append((lineno, "machine_path", match.group(0)))
        for match in _PERSONAL_EMAIL_RE.finditer(line):
            leaks.append((lineno, "personal_email", match.group(0)))
        for pattern in compiled_names:
            for match in pattern.finditer(line):
                leaks.append((lineno, "personal_name", match.group(0)))
    return leaks


def test_tracked_code_tests_and_docs_contain_no_machine_paths_or_personal_names() -> None:
    name_patterns = build_personal_name_patterns(_git_author_identities())
    offenders: list[str] = []
    for path in _tracked_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for lineno, category, hit in find_personal_leaks_in_text(text, name_patterns=name_patterns):
            offenders.append(f"{rel}:{lineno} [{category}] {hit!r}")
    assert offenders == [], (
        "Tracked files must not contain personal machine paths, emails, or names "
        "(dev.law/no-names-no-machine-paths):\n" + "\n".join(offenders)
    )


def test_scanner_catches_machine_paths_personal_emails_and_names() -> None:
    patterns = build_personal_name_patterns((("Ada Lovelace", "ada.lovelace@example.org"),))
    mac_sample = f"root = '{_MAC_HOME}developer/work/repo'\n"
    linux_sample = f"socket = '{_LINUX_HOME}developer/.cruxible/daemon.sock'\n"
    win_sample = "cfg = 'C:\\" + "Users" + "\\developer\\cruxible.json'\n"

    assert [cat for _, cat, _ in find_personal_leaks_in_text(mac_sample)] == ["machine_path"]
    assert [cat for _, cat, _ in find_personal_leaks_in_text(linux_sample)] == ["machine_path"]
    assert [cat for _, cat, _ in find_personal_leaks_in_text(win_sample)] == ["machine_path"]
    email_sample = "contact = 'someone" + "@gmail.com'\n"
    assert [cat for _, cat, _ in find_personal_leaks_in_text(email_sample)] == ["personal_email"]
    assert [
        cat
        for _, cat, _ in find_personal_leaks_in_text(
            "Recorded ruling by Ada Lovelace (adalovelace).\n",
            name_patterns=patterns,
        )
    ] == ["personal_name", "personal_name"]

    # Generic placeholders and ellipsis examples are allowed.
    clean = (
        f"Raw paths like `{_MAC_HOME}...` are refused.\n"
        'socket = "/path/to/.cruxible/run/daemon.sock"\n'
        "Recorded ruling — maintainer.\n"
    )
    assert find_personal_leaks_in_text(clean, name_patterns=patterns) == []
