"""Zero-dependency contract snapshot digest shared by compatibility checks and authoring models."""

from __future__ import annotations

# Before this lineage's first public release, a version's digest may be re-pinned
# only with its audited snapshot, SDK handshake, and digest guardrail in the same
# commit. After first public release, every contract change must succeed the version.
AUTHORING_SDK_CONTRACT_SNAPSHOT_DIGEST = (
    "sha256:f52de617ee3a1ff8fff84eff32a1b86285ede68089ed3dcd29c9a2831defb4e8"
)

__all__ = ["AUTHORING_SDK_CONTRACT_SNAPSHOT_DIGEST"]
