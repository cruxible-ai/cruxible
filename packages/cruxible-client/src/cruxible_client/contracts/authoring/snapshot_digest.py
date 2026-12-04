"""Zero-dependency contract snapshot digest shared by compatibility checks and authoring models."""

from __future__ import annotations

# Before this lineage's first public release, a version's digest may be re-pinned
# only with its audited snapshot, SDK handshake, and digest guardrail in the same
# commit. After first public release, every contract change must succeed the version.
AUTHORING_SDK_CONTRACT_SNAPSHOT_DIGEST = (
    "sha256:b57c4fcb11798f7b3df083fff864f5718a70a80e89f150e52e972b433fabd75c"
)

__all__ = ["AUTHORING_SDK_CONTRACT_SNAPSHOT_DIGEST"]
