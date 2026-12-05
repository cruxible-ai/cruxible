"""Zero-dependency contract snapshot digest shared by compatibility checks and authoring models."""

from __future__ import annotations

# Before this lineage's first public release, a version's digest may be re-pinned
# only with its audited snapshot, SDK handshake, and digest guardrail in the same
# commit. After first public release, every contract change must succeed the version.
AUTHORING_SDK_CONTRACT_SNAPSHOT_DIGEST = (
    "sha256:7728414521b185ef80da104abc692bab6eae7e70bb93b0605c3c8323dd6c4598"
)

__all__ = ["AUTHORING_SDK_CONTRACT_SNAPSHOT_DIGEST"]
