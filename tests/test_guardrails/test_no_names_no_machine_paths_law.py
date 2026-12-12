"""Guardrail (`dev.law/no-names-no-machine-paths`): no personal paths or names in tracked files.

Tracked files under ``src/``, ``packages/``, ``tests/``, and ``docs/`` must not
contain absolute developer home-directory paths, personal email addresses, or
contributor personal names/handles. Untracked gitignored files (such as
``docs/dev/``) are naturally excluded via ``git ls-files``.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
from collections.abc import Iterable, Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCAN_SUBTREES = ("src", "packages", "tests", "docs")

#: Closed, digest-pinned allowlist of pre-existing frozen historical fixtures
#: whose bytes belong to legacy storage tests rather than authored source.
FROZEN_HISTORICAL_FIXTURES: dict[str, str] = {
    "tests/fixtures/storage_schema_14_history/history.json": (
        "64175ede089267ef91ef560b76a7d69b89167b7aafa31be82e796a0ad94daa49"
    ),
}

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

_GENERIC_HANDLE_TOKENS = frozenset(
    {
        "action",
        "actions",
        "admin",
        "agent",
        "automation",
        "bot",
        "build",
        "builder",
        "ci",
        "claude",
        "client",
        "codex",
        "copilot",
        "cruxible",
        "dependabot",
        "deploy",
        "dev",
        "developer",
        "example",
        "fork",
        "github",
        "info",
        "local",
        "maintainer",
        "no",
        "noreply",
        "operator",
        "ops",
        "owner",
        "playbill",
        "release",
        "renovate",
        "reply",
        "reviewer",
        "root",
        "runner",
        "security",
        "server",
        "service",
        "support",
        "system",
        "test",
        "user",
        "worker",
    }
)

_GENERIC_NAME_PHRASES = frozenset(
    {
        "ci runner",
        "github actions",
        "test user",
        "build bot",
        "release bot",
        "fork maintainer",
        "local operator",
    }
)

_BOT_SUBSTRINGS = (
    "[bot]",
    "dependabot",
    "renovate",
    "github-actions",
    "noreply@github.com",
    "actions@github.com",
)

# Built via concatenation so this guardrail never trips test_test_tree_portability.py.
_MAC_HOME = "/" + "Users/"
_LINUX_HOME = "/" + "home/"
_WIN_HOME_RE = r"[A-Za-z]:\\{1,2}" + "Users" + r"\\{1,2}"

_MACHINE_HOME_PATH_RE = re.compile(
    r"(?:"
    + re.escape(_MAC_HOME)
    + r"|"
    + re.escape(_LINUX_HOME)
    + r"|"
    + _WIN_HOME_RE
    + r")(?P<user>[A-Za-z0-9._-]+)(?=/|\\|$|[^A-Za-z0-9._-])"
)

_PERSONAL_EMAIL_RE = re.compile(
    r"\b[A-Za-z0-9._%+-]+@(?:"
    r"gmail|yahoo|hotmail|outlook|icloud|me|proton|protonmail|fastmail"
    r")\.[A-Za-z]{2,}\b",
    re.IGNORECASE,
)

_GITHUB_NOREPLY_SUFFIX = "@users.noreply.github.com"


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


def _is_bot_identity(name: str, email: str) -> bool:
    combined = f"{name.strip().lower()} {email.strip().lower()}"
    return any(marker in combined for marker in _BOT_SUBSTRINGS)


def _extract_github_noreply_handle(email: str) -> str | None:
    lowered = email.strip().lower()
    if not lowered.endswith(_GITHUB_NOREPLY_SUFFIX):
        return None
    local = lowered.removesuffix(_GITHUB_NOREPLY_SUFFIX)
    if "+" in local:
        _, handle = local.split("+", 1)
        return handle.strip() or None
    return local.strip() or None


_ATTRIBUTION_PREFIX_RE = (
    r"(?i:\b(?:ruling|decided|approved|authored|signed|reviewed|"
    r"confirmed|requested|suggested|co-authored)\s+by)\s+@?"
)


def _is_attribution_handle_candidate(handle: str) -> bool:
    """Return True for non-bot, non-generic handles checked only in attribution prose."""

    cleaned = handle.strip().lower()
    if len(cleaned) < 3 or cleaned in _GENERIC_HANDLE_TOKENS:
        return False
    if _is_bot_identity(cleaned, ""):
        return False
    return bool(re.fullmatch(r"[a-z0-9][a-z0-9._-]{2,}", cleaned))


def build_personal_name_patterns(
    identities: Sequence[tuple[str, str]],
) -> tuple[re.Pattern[str], ...]:
    """Derive deterministic, fork-safe regexes from contributor metadata.

    Only multi-word personal names and exact full email addresses are matched
    repository-wide; single-token handles (including email locals and GitHub
    noreply handles) are matched strictly in attribution prose so ordinary code
    tokens (such as ``sha256``, ``read-only``, or ``@property``) can never
    trigger false positives across forks or contributors.
    """

    patterns: list[re.Pattern[str]] = []
    seen: set[str] = set()

    def add(raw_regex: str) -> None:
        if raw_regex not in seen:
            seen.add(raw_regex)
            patterns.append(re.compile(raw_regex, re.IGNORECASE))

    def add_attribution_handle(handle: str) -> None:
        if _is_attribution_handle_candidate(handle):
            add(_ATTRIBUTION_PREFIX_RE + re.escape(handle.strip()) + r"\b")

    for name, email in identities:
        if _is_bot_identity(name, email):
            continue
        cleaned_name = name.strip()
        parts = [part for part in re.split(r"\s+", cleaned_name) if len(part) >= 2]
        lower_phrase = " ".join(part.lower() for part in parts)
        if (
            len(parts) >= 2
            and lower_phrase not in _GENERIC_NAME_PHRASES
            and not all(part.lower() in _GENERIC_HANDLE_TOKENS for part in parts)
        ):
            add(r"\b" + r"\s+".join(re.escape(part) for part in parts) + r"\b")
            joined = "".join(parts).lower()
            if len(joined) >= 6 and joined not in _GENERIC_HANDLE_TOKENS:
                add(r"\b" + re.escape(joined) + r"\b")
        elif len(parts) == 1:
            add_attribution_handle(parts[0])

        cleaned_email = email.strip()
        if not cleaned_email:
            continue
        noreply_handle = _extract_github_noreply_handle(cleaned_email)
        if noreply_handle is not None:
            add_attribution_handle(noreply_handle)
        else:
            add(re.escape(cleaned_email))
            local = cleaned_email.split("@", 1)[0].strip()
            add_attribution_handle(local)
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


def test_frozen_historical_fixture_exemptions_match_pinned_digests() -> None:
    for rel, expected_sha256 in sorted(FROZEN_HISTORICAL_FIXTURES.items()):
        fixture_path = REPO_ROOT / rel
        assert fixture_path.is_file(), f"Exempt historical fixture missing: {rel}"
        actual = hashlib.sha256(fixture_path.read_bytes()).hexdigest()
        assert actual == expected_sha256, (
            f"Exempt historical fixture {rel} changed digest ({actual} != {expected_sha256}); "
            "frozen fixture exemptions must not cover mutable content"
        )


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
    mac_terminal_sample = f'home = "{_MAC_HOME}developer"\n'
    linux_sample = f"socket = '{_LINUX_HOME}developer/.cruxible/daemon.sock'\n"
    linux_terminal_sample = f'home = "{_LINUX_HOME}developer"\n'
    win_sample = "cfg = 'C:\\" + "Users" + "\\developer\\cruxible.json'\n"
    win_json_sample = '{"path": "C:\\\\' + "Users" + '\\\\developer\\\\cruxible.json"}\n'
    win_terminal_sample = '{"home": "C:\\\\' + "Users" + '\\\\developer"}\n'

    for sample in (
        mac_sample,
        mac_terminal_sample,
        linux_sample,
        linux_terminal_sample,
        win_sample,
        win_json_sample,
        win_terminal_sample,
    ):
        assert [cat for _, cat, _ in find_personal_leaks_in_text(sample)] == ["machine_path"]

    email_sample = "contact = 'someone" + "@gmail.com'\n"
    assert [cat for _, cat, _ in find_personal_leaks_in_text(email_sample)] == ["personal_email"]
    assert [
        cat
        for _, cat, _ in find_personal_leaks_in_text(
            "Recorded ruling by Ada Lovelace (adalovelace), approved by ada.lovelace.\n",
            name_patterns=patterns,
        )
    ] == ["personal_name", "personal_name", "personal_name"]

    # Generic placeholders and ellipsis examples are allowed.
    clean = (
        f"Raw paths like `{_MAC_HOME}...` are refused.\n"
        'socket = "/path/to/.cruxible/run/daemon.sock"\n'
        "Recorded ruling — maintainer.\n"
    )
    assert find_personal_leaks_in_text(clean, name_patterns=patterns) == []


def test_contributor_identity_rules_are_fork_bot_and_noreply_safe() -> None:
    # Synthetic fork/contributor emails whose locals are ordinary code tokens
    # must never match code words or Python decorators like @property.
    tricky_patterns = build_personal_name_patterns(
        (
            ("CI Runner", "runner@company.example"),
            ("sha256", "sha256@company.example"),
            ("read-only", "read-only@company.example"),
            ("property", "12345+property@users.noreply.github.com"),
        ),
    )
    ordinary_code = (
        "runner = CliRunner()\n"
        "digest = hashlib.sha256(b'ok').hexdigest()\n"
        "mode = 'read-only'  # keyed by sha256\n"
        "@property\n"
        "def value(self) -> str:\n"
        "    return 'ok'\n"
    )
    assert find_personal_leaks_in_text(ordinary_code, name_patterns=tricky_patterns) == []
    assert [
        cat
        for _, cat, _ in find_personal_leaks_in_text(
            "owner = 'runner@company.example'\n"
            "contact = 'sha256@company.example'\n"
            "approved by read-only\n"
            "reviewed by @property\n",
            name_patterns=tricky_patterns,
        )
    ] == ["personal_name", "personal_name", "personal_name", "personal_name"]

    # Bot identities produce zero banned patterns.
    bot_patterns = build_personal_name_patterns(
        (
            ("dependabot[bot]", "49699333+dependabot[bot]@users.noreply.github.com"),
            ("github-actions[bot]", "41898282+github-actions[bot]@users.noreply.github.com"),
        ),
    )
    assert bot_patterns == ()

    # Single-name GitHub noreply contributors are caught in attribution prose
    # without matching bare code identifiers.
    noreply_patterns = build_personal_name_patterns(
        (
            ("octocat", "12345+octocat@users.noreply.github.com"),
            ("jdoe42", "99999+jdoe42@users.noreply.github.com"),
        ),
    )
    assert [
        cat
        for _, cat, _ in find_personal_leaks_in_text(
            "Reviewed by @octocat and approved by jdoe42.\n",
            name_patterns=noreply_patterns,
        )
    ] == ["personal_name", "personal_name"]
    assert (
        find_personal_leaks_in_text(
            "octocat_fixture = 'ok'\njdoe42_id = 'ok'\n",
            name_patterns=noreply_patterns,
        )
        == []
    )
