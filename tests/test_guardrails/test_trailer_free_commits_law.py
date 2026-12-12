"""Guardrail (`dev.law/trailer-free-commits`): commits carry no trailers of any kind.

Commits use imperative subjects and never include Git trailers (no
``Co-Authored-By:``, no ``Claude-Session:``, no ``Signed-off-by:``, and no
trailing ``Key: value`` metadata blocks). Every commit reachable after the
pre-enforcement cutoff is checked deterministically from Git history, with
shallow-clone fallback covering all reachable commits outside the closed
pre-cutoff historical allowlist.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

#: Last merged `main` commit before automated enforcement of `dev.law/trailer-free-commits`.
PRE_ENFORCEMENT_CUTOFF = "5eab88f93bf063f060166bb1b34475c0dc0512f6"

#: Closed set of pre-cutoff commits in repo history that carried Git trailers
#: (used only when running in a shallow clone where PRE_ENFORCEMENT_CUTOFF is absent).
HISTORICAL_PRE_CUTOFF_TRAILER_COMMITS: frozenset[str] = frozenset(
    {
        "c938e477d051c22cf77aacfc0a3e65fbe8f664c4",
        "dfabb02eef91b1b68e4a4bbec92c565e792b5d19",
    }
)

#: Attribution/session trailers forbidden anywhere in a commit message (even mid-body).
_BANNED_TRAILER_LINE = re.compile(
    r"^\s*(?:"
    + "|".join(
        (
            "Co-Authored-By",
            "Claude-Session",
            "Signed-off-by",
            "Reviewed-by",
            "Acked-by",
            "Generated-By",
            "Assisted-by",
            "Helped-by",
        )
    )
    + r")\s*:\s*\S.*$",
    re.IGNORECASE | re.MULTILINE,
)


def find_message_trailers(message: str) -> tuple[str, ...]:
    """Return any Git trailers or banned attribution/session lines in a commit message."""

    parsed = subprocess.run(
        ["git", "interpret-trailers", "--parse"],
        input=message,
        capture_output=True,
        text=True,
        check=True,
    )
    found: list[str] = [line.strip() for line in parsed.stdout.splitlines() if line.strip()]
    seen = set(found)
    for match in _BANNED_TRAILER_LINE.finditer(message):
        line = match.group(0).strip()
        if line not in seen:
            found.append(line)
            seen.add(line)
    return tuple(found)


def _git_available() -> bool:
    check = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    return check.returncode == 0 and check.stdout.strip() == "true"


def _commit_range_args() -> list[str]:
    ancestor = subprocess.run(
        ["git", "merge-base", "--is-ancestor", PRE_ENFORCEMENT_CUTOFF, "HEAD"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    if ancestor.returncode == 0:
        head = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, text=True
        ).strip()
        if head == PRE_ENFORCEMENT_CUTOFF:
            return ["-n", "1", "HEAD"]
        return [f"{PRE_ENFORCEMENT_CUTOFF}..HEAD"]
    return ["HEAD"]


def test_commits_since_cutoff_carry_no_trailers() -> None:
    if not _git_available():
        pytest.skip("git metadata unavailable outside a git checkout")

    args = _commit_range_args()
    raw = subprocess.check_output(
        ["git", "log", "--format=%H%x1f%(trailers:only,unfold)%x1f%B%x00", *args],
        cwd=REPO_ROOT,
        text=True,
    )
    checked = 0
    offenders: list[str] = []
    for record in raw.split("\0"):
        if not record.strip():
            continue
        sha, git_trailers, body = record.split("\x1f", 2)
        sha = sha.strip()
        if sha in HISTORICAL_PRE_CUTOFF_TRAILER_COMMITS:
            continue
        checked += 1
        trailers = [line.strip() for line in git_trailers.splitlines() if line.strip()]
        seen = set(trailers)
        for match in _BANNED_TRAILER_LINE.finditer(body):
            line = match.group(0).strip()
            if line not in seen:
                trailers.append(line)
                seen.add(line)
        if trailers:
            subject = body.splitlines()[0] if body.splitlines() else ""
            offenders.append(f"{sha[:12]} ({subject!r}): {trailers}")

    assert checked >= 1, "expected at least HEAD to be checked for commit trailers"
    assert offenders == [], (
        "Commits must not contain trailers of any kind (dev.law/trailer-free-commits):\n"
        + "\n".join(offenders)
    )


def test_trailer_detector_catches_all_trailer_forms_and_allows_prose() -> None:
    coauthor = "Co-" + "Authored-By: Agent <agent@example.test>"
    claude_session = "Claude-" + "Session: sess-1234"
    signed_off = "Signed-" + "off-by: Maintainer <maintainer@example.test>"

    assert find_message_trailers(f"Fix parser bug\n\n{coauthor}\n") == (coauthor,)
    assert find_message_trailers(f"Fix parser bug\n\n{claude_session}\n") == (claude_session,)
    assert find_message_trailers(f"Fix parser bug\n\n{signed_off}\n") == (signed_off,)
    assert find_message_trailers("Fix parser bug\n\nVerified: 12 passed\n") == (
        "Verified: 12 passed",
    )
    assert find_message_trailers(f"Fix parser bug\n\n{coauthor}\n\nTrailing prose paragraph.\n")
    assert (
        find_message_trailers(
            "Whitelist v3 provider identity in proposal admission\n\n"
            "Note: historical replay still resolves via recorded coordinates.\n"
            "See https://example.test/docs for background.\n"
        )
        == ()
    )
