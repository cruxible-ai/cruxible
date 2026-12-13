"""Zero-dependency contract snapshot digest shared by compatibility checks and authoring models."""

from __future__ import annotations

# Before this lineage's first public release, a version's digest may be re-pinned
# only with its audited snapshot, SDK handshake, and digest guardrail in the same
# commit. After first public release, every contract change must succeed the version.
AUTHORING_SDK_CONTRACT_SNAPSHOT_DIGEST = (
    "sha256:4e4fc61c4bfa0bf177514acc289ea644f07ab900d222f61d2ddc20a263515a63"
)

__all__ = ["AUTHORING_SDK_CONTRACT_SNAPSHOT_DIGEST"]
