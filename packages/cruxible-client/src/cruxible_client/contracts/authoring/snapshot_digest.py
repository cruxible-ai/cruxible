"""Zero-dependency contract snapshot digest shared by compatibility checks and authoring models."""

from __future__ import annotations

# Before this lineage's first public release, a version's digest may be re-pinned
# only with its audited snapshot, SDK handshake, and digest guardrail in the same
# commit. After first public release, every contract change must succeed the version.
AUTHORING_SDK_CONTRACT_SNAPSHOT_DIGEST = (
    "sha256:9089cc6cbc67c86f579de69aebadb3bd895995998b7048da9e63ace234d5767b"
)

__all__ = ["AUTHORING_SDK_CONTRACT_SNAPSHOT_DIGEST"]
