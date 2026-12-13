"""Path-segment merkle trie whose recompute cost tracks the change set.

A commitment to every member of the semantic projection in a single preimage
would re-hash all of them after a change touching five: verification would be
O(total members) per generation and replay O(generations x total members). This
module builds the commitment as a path-segment trie, so accepting or replaying
a change set re-hashes only the touched leaves and the interior nodes on their
root paths. Its root is the one semantic manifest root, genesis's included.

Two manifest interior formats are supported side by side:

- ``playbill-merkle-node-v1`` (frozen verifier): hashes every directory's direct
  children as one flat sorted list under ``playbill-merkle-node-v1`` and
  ``playbill-merkle-root-v1``. Every existing v1 ledger, receipt, checkpoint,
  and proof continues to verify identically forever.
- ``playbill-merkle-node-v2`` (Option 10B, compiler revision 78+): hashes every
  directory's children through a canonical 16-way SHA-256-nibble chunk tree
  (``playbill-merkle-node-v2`` at depth 0, ``playbill-merkle-chunk-v2`` below,
  ``playbill-merkle-root-v2`` at the root). Both incremental updates and
  single-Claim inclusion proofs scale in ``O(log N)`` across both sharded
  ``claims/{ab}/`` directories and unsharded ``subjects/{kind}/`` directories.

The same trie also commits to the accepted dependency edge set via
``DEPENDENCY_EDGE_DOMAINS``. A ``MerkleDomainFamily`` parametrizes the
leaf/node/root (and optional chunk) domain tags and root spelling, so
commitments are domain-separated at every node and roots cannot be confused.
"""

from __future__ import annotations

import bisect
import functools
import hashlib
import os
import threading
from collections import OrderedDict
from collections.abc import (
    ItemsView,
    Iterable,
    Iterator,
    Mapping,
    MutableMapping,
    Sequence,
    ValuesView,
)
from dataclasses import dataclass
from typing import Any, Final, Generic, Literal, TypeVar, cast

from cruxible_client.contracts.canonical import (
    ArtifactDigest,
    CanonicalScalar,
    CanonicalValue,
    DependencyEdgeRoot,
    Manifest,
    MerkleNodeDigest,
    SemanticMerkleRoot,
    Sha256Value,
    canonical_bytes,
    canonical_list_digest,
    manifest_for_tree,
    normalize_ledger_path,
    normalize_manifest_paths,
    typed_digest,
)
from cruxible_client.contracts.content_memo import ValueMemo
from cruxible_client.contracts.errors import CanonicalEncodingError, MerkleIntegrityError
from cruxible_client.contracts.persistent import MapMutation, PersistentMap

MERKLE_LEAF_DOMAIN: Final = "playbill-merkle-leaf-v1"
MERKLE_NODE_DOMAIN: Final = "playbill-merkle-node-v1"
MERKLE_ROOT_DOMAIN: Final = "playbill-merkle-root-v1"

MERKLE_NODE_V2_DOMAIN: Final = "playbill-merkle-node-v2"
MERKLE_CHUNK_V2_DOMAIN: Final = "playbill-merkle-chunk-v2"
MERKLE_ROOT_V2_DOMAIN: Final = "playbill-merkle-root-v2"
MERKLE_V2_CHUNK_FANOUT: Final = 16

MERKLE_PROOF_V1_TAG: Final = "playbill-merkle-proof-v1"
MERKLE_PROOF_V2_TAG: Final = "playbill-merkle-proof-v2"

DEPGRAPH_LEAF_DOMAIN: Final = "playbill-depgraph-leaf-v1"
DEPGRAPH_NODE_DOMAIN: Final = "playbill-depgraph-node-v1"
DEPGRAPH_ROOT_DOMAIN: Final = "playbill-depgraph-root-v1"

ROOT_PREFIX: Final = ""
_HEX_NIBBLES: Final = frozenset("0123456789abcdef")
_MAX_CHUNK_DEPTH: Final = 64

RootT = TypeVar("RootT", bound=Sha256Value)


@dataclass(frozen=True)
class MerkleDomainFamily(Generic[RootT]):
    """The complete domain separation of one merkle commitment.

    Every hash a tree takes is tagged with these domains, and the root it
    publishes carries ``root_type``'s algorithm spelling. Two families therefore
    disagree on every node digest of the same members *and* on how their roots
    are written, so neither a value nor a spelling can cross.
    """

    leaf: str
    node: str
    root: str
    root_type: type[RootT]
    chunk: str | None = None
    fanout: int | None = None

    @property
    def is_chunked(self) -> bool:
        return self.chunk is not None and self.fanout is not None


MANIFEST_MERKLE_DOMAINS: Final[MerkleDomainFamily[SemanticMerkleRoot]] = MerkleDomainFamily(
    leaf=MERKLE_LEAF_DOMAIN,
    node=MERKLE_NODE_DOMAIN,
    root=MERKLE_ROOT_DOMAIN,
    root_type=SemanticMerkleRoot,
)
"""Frozen v1 manifest-domain family: flat directory interior hashing."""

MANIFEST_MERKLE_V2_DOMAINS: Final[MerkleDomainFamily[SemanticMerkleRoot]] = MerkleDomainFamily(
    leaf=MERKLE_LEAF_DOMAIN,
    node=MERKLE_NODE_V2_DOMAIN,
    root=MERKLE_ROOT_V2_DOMAIN,
    root_type=SemanticMerkleRoot,
    chunk=MERKLE_CHUNK_V2_DOMAIN,
    fanout=MERKLE_V2_CHUNK_FANOUT,
)
"""v2 manifest-domain family: canonical 16-way interior chunking (O(log N) proofs & updates)."""

DEPENDENCY_EDGE_DOMAINS: Final[MerkleDomainFamily[DependencyEdgeRoot]] = MerkleDomainFamily(
    leaf=DEPGRAPH_LEAF_DOMAIN,
    node=DEPGRAPH_NODE_DOMAIN,
    root=DEPGRAPH_ROOT_DOMAIN,
    root_type=DependencyEdgeRoot,
)
"""Members are source paths mapped to the digest of their outgoing edge set."""


@dataclass(frozen=True, slots=True)
class _ChunkNode:
    """Immutable 16-way nibble-trie chunk node inside one v2 directory."""

    digest: str
    count: int
    entries: tuple[tuple[str, str], ...] | None = None
    branches: tuple[tuple[str, _ChunkNode], ...] | None = None

    @property
    def is_leaf_chunk(self) -> bool:
        return self.entries is not None


@dataclass(frozen=True)
class MerkleNode:
    """One trie node: either a member leaf or an interior directory node."""

    prefix: str
    digest: MerkleNodeDigest
    member_digest: str | None = None
    segments: tuple[str, ...] = ()

    @property
    def is_leaf(self) -> bool:
        return self.member_digest is not None


@dataclass(frozen=True)
class MerkleChunkProofStep:
    """One level of a directory's interior proof (flat leaf for v1; chunk step for v2)."""

    kind: Literal["leaf", "branch"]
    depth: int
    siblings: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class MerkleDirectoryProofStep:
    """One directory hop along the path from target member leaf up to the root."""

    prefix: str
    segment: str
    chunk_steps: tuple[MerkleChunkProofStep, ...]


@dataclass(frozen=True)
class MerkleInclusionProof:
    """Self-contained inclusion proof for one member path against a Merkle root."""

    tag: Literal["playbill-merkle-proof-v1", "playbill-merkle-proof-v2"]
    path: str
    member_digest: str
    root: str
    steps: tuple[MerkleDirectoryProofStep, ...]

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "tag": self.tag,
            "path": self.path,
            "member_digest": self.member_digest,
            "root": self.root,
            "steps": [
                {
                    "prefix": step.prefix,
                    "segment": step.segment,
                    "chunk_steps": [
                        {
                            "kind": cs.kind,
                            "depth": cs.depth,
                            "siblings": [[k, d] for k, d in cs.siblings],
                        }
                        for cs in step.chunk_steps
                    ],
                }
                for step in self.steps
            ],
        }

    def canonical_size_bytes(self) -> int:
        return len(canonical_bytes(self.to_canonical_dict()))

    def sibling_count(self) -> int:
        return sum(len(cs.siblings) for step in self.steps for cs in step.chunk_steps)


# Frozen public dataclasses still have writable __dict__ values. Retain only
# scalar tuples (and slotted immutable _ChunkNode for v2) internally and detach
# public node/digest objects on each read.
_NodeRow = tuple[str, str, str | None, tuple[str, ...] | None, _ChunkNode | None]


def _collect_chunk_entries(node: _ChunkNode) -> list[tuple[str, str]]:
    if node.entries is not None:
        return list(node.entries)
    out: list[tuple[str, str]] = []
    for _nibble, child in node.branches or ():
        out.extend(_collect_chunk_entries(child))
    return out


def _sorted_segments(segments: Iterable[str]) -> list[str]:
    return sorted(segments, key=lambda segment: segment.encode("utf-8"))


def _node_row(node: MerkleNode, *, chunk: _ChunkNode | None = None) -> _NodeRow:
    if chunk is not None:
        return (node.prefix, node.digest.value, node.member_digest, None, chunk)
    return (node.prefix, node.digest.value, node.member_digest, tuple(node.segments), None)


def _row_node(row: _NodeRow) -> MerkleNode:
    segments = row[3]
    if segments is None:
        chunk = row[4]
        if chunk is None:
            segments = ()
        else:
            segments = tuple(_sorted_segments(seg for seg, _ in _collect_chunk_entries(chunk)))
    return MerkleNode(row[0], MerkleNodeDigest(row[1]), row[2], segments)


@dataclass(frozen=True, slots=True, eq=False)
class _MerkleNodes(Mapping[str, MerkleNode]):
    _rows: PersistentMap[_NodeRow]

    @classmethod
    def from_nodes(cls, nodes: Mapping[str, MerkleNode]) -> _MerkleNodes:
        if isinstance(nodes, cls):
            return cls(nodes._rows)
        return cls(PersistentMap((key, _node_row(node)) for key, node in nodes.items()))

    def __getitem__(self, key: str) -> MerkleNode:
        return _row_node(self._rows[key])

    def __iter__(self) -> Iterator[str]:
        return iter(self._rows)

    def __len__(self) -> int:
        return len(self._rows)

    def items(self) -> ItemsView[str, MerkleNode]:
        return _MerkleItemsView(self)

    def values(self) -> ValuesView[MerkleNode]:
        return _MerkleValuesView(self)

    def __deepcopy__(self, memo: dict[int, object]) -> _MerkleNodes:
        # Both the map structure and every retained scalar/slotted row are immutable.
        memo[id(self)] = self
        return self


class _MerkleItemsView(ItemsView[str, MerkleNode]):
    def __init__(self, nodes: _MerkleNodes) -> None:
        super().__init__(nodes)
        self._nodes = nodes

    def __iter__(self) -> Iterator[tuple[str, MerkleNode]]:
        return ((key, _row_node(row)) for key, row in self._nodes._rows.items())


class _MerkleValuesView(ValuesView[MerkleNode]):
    def __init__(self, nodes: _MerkleNodes) -> None:
        super().__init__(nodes)
        self._nodes = nodes

    def __iter__(self) -> Iterator[MerkleNode]:
        return (_row_node(row) for row in self._nodes._rows.values())


class _MerkleMutation(MutableMapping[str, MerkleNode]):
    def __init__(self, nodes: Mapping[str, MerkleNode]) -> None:
        self._rows = MapMutation(_MerkleNodes.from_nodes(nodes)._rows)

    def get_row(self, key: str) -> _NodeRow | None:
        return self._rows.get(key)

    def set_row(self, key: str, row: _NodeRow) -> None:
        self._rows[key] = row

    def __getitem__(self, key: str) -> MerkleNode:
        return _row_node(self._rows[key])

    def __setitem__(self, key: str, node: MerkleNode) -> None:
        self._rows[key] = _node_row(node)

    def __delitem__(self, key: str) -> None:
        del self._rows[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._rows)

    def __len__(self) -> int:
        return len(self._rows)

    def finish(self) -> _MerkleNodes:
        return _MerkleNodes(self._rows.finish())


@dataclass(frozen=True)
class MerkleTree(Generic[RootT]):
    """A merkle root plus every node needed to update it without a full rebuild."""

    root: RootT
    nodes: Mapping[str, MerkleNode]
    domains: MerkleDomainFamily[RootT]

    def node(self, prefix: str) -> MerkleNode:
        node = self.nodes.get(prefix)
        if node is None:
            raise MerkleIntegrityError(f"merkle manifest has no node at {prefix!r}")
        return node

    def members(self) -> Manifest:
        """Return the path-to-member-digest map this tree commits to."""

        if isinstance(self.nodes, _MerkleNodes):
            leaves = [(row[0], row[2]) for row in self.nodes._rows.values() if row[2] is not None]
            leaves.sort(key=lambda item: item[0].encode("utf-8"))
            return dict(leaves)
        return {
            node.prefix: cast(str, node.member_digest)
            for node in sorted(self.nodes.values(), key=lambda item: item.prefix.encode("utf-8"))
            if node.is_leaf
        }


def _copy_domains(domains: MerkleDomainFamily[RootT]) -> MerkleDomainFamily[RootT]:
    return MerkleDomainFamily(
        domains.leaf,
        domains.node,
        domains.root,
        domains.root_type,
        chunk=domains.chunk,
        fanout=domains.fanout,
    )


def detach_merkle_tree(tree: MerkleTree[RootT]) -> MerkleTree[RootT]:
    """Detach mutable public shells, sharing immutable scalar node rows in O(1).

    A legacy caller-supplied Mapping is normalized once. Current cold builds and
    incremental trees already carry scalar rows and require no enumeration.
    """
    return MerkleTree(
        root=type(tree.root)(tree.root.value),
        nodes=_MerkleNodes.from_nodes(tree.nodes),
        domains=_copy_domains(tree.domains),
    )


MerkleManifest = MerkleTree[SemanticMerkleRoot]
"""The manifest-domain tree, named for the commitment it carries."""


def _depth(prefix: str) -> int:
    return 0 if prefix == ROOT_PREFIX else prefix.count("/") + 1


def _join(prefix: str, segment: str) -> str:
    return segment if prefix == ROOT_PREFIX else f"{prefix}/{segment}"


def _bottom_up(prefixes: Iterable[str]) -> list[str]:
    """Order interior prefixes so every child is recomputed before its parent."""

    return sorted(prefixes, key=lambda prefix: (-_depth(prefix), prefix.encode("utf-8")))


@functools.lru_cache(maxsize=65536)
def _chunk_nibble_key(segment: str) -> str:
    """Deterministic 64-nibble routing key for one v2 directory child segment."""
    return hashlib.sha256(segment.encode("utf-8")).hexdigest()


#: Leaf digests by (leaf domain, path, member digest): one change's leaves are
#: hashed by its evaluation, its derived state and its activation in turn.
_LEAF_DIGESTS: ValueMemo[MerkleNodeDigest] = ValueMemo(capacity=16384)


def _leaf_digest(
    path: str,
    member_digest: str,
    domains: MerkleDomainFamily[RootT],
) -> MerkleNodeDigest:
    return _LEAF_DIGESTS.derive(
        (domains.leaf, path, member_digest),
        lambda: typed_digest(
            MerkleNodeDigest,
            domains.leaf,
            {"path": path, "member_digest": member_digest},
        ),
    )


def _interior_digest_v1(
    children: Sequence[tuple[str, MerkleNodeDigest]],
    domains: MerkleDomainFamily[RootT],
) -> MerkleNodeDigest:
    entries: list[CanonicalValue] = [
        [segment, cast(CanonicalScalar, digest.value)] for segment, digest in children
    ]
    return typed_digest(MerkleNodeDigest, domains.node, {"children": entries})


def _chunk_tag(depth: int, domains: MerkleDomainFamily[RootT]) -> str:
    return domains.node if depth == 0 else cast(str, domains.chunk)


def _hash_leaf_chunk(
    entries: Sequence[tuple[str, str]],
    *,
    depth: int,
    domains: MerkleDomainFamily[RootT],
) -> str:
    encoded = [canonical_bytes([segment, digest]) for segment, digest in entries]
    return canonical_list_digest(_chunk_tag(depth, domains), "entries", encoded)


def _hash_branch_chunk(
    branches: Sequence[tuple[str, _ChunkNode]],
    *,
    depth: int,
    domains: MerkleDomainFamily[RootT],
) -> str:
    encoded = [canonical_bytes([nibble, child.digest]) for nibble, child in branches]
    return canonical_list_digest(_chunk_tag(depth, domains), "branches", encoded)


def _build_chunk(
    entries: Sequence[tuple[str, str]],
    *,
    depth: int,
    domains: MerkleDomainFamily[RootT],
) -> _ChunkNode:
    """Build the canonical v2 chunk tree over ``entries`` at ``depth``."""
    fanout = cast(int, domains.fanout)
    if len(entries) <= fanout or depth >= _MAX_CHUNK_DEPTH:
        ordered = tuple(sorted(entries, key=lambda item: item[0].encode("utf-8")))
        return _ChunkNode(
            digest=_hash_leaf_chunk(ordered, depth=depth, domains=domains),
            count=len(ordered),
            entries=ordered,
            branches=None,
        )
    buckets: dict[str, list[tuple[str, str]]] = {}
    for segment, child_digest in entries:
        nibble = _chunk_nibble_key(segment)[depth]
        buckets.setdefault(nibble, []).append((segment, child_digest))
    branches = tuple(
        (nibble, _build_chunk(buckets[nibble], depth=depth + 1, domains=domains))
        for nibble in sorted(buckets)
    )
    return _ChunkNode(
        digest=_hash_branch_chunk(branches, depth=depth, domains=domains),
        count=len(entries),
        entries=None,
        branches=branches,
    )


def _chunk_contains(node: _ChunkNode, segment: str, key_hex: str, depth: int) -> bool:
    if node.entries is not None:
        return any(seg == segment for seg, _ in node.entries)
    nibble = key_hex[depth]
    for br_nibble, child in node.branches or ():
        if br_nibble == nibble:
            return _chunk_contains(child, segment, key_hex, depth + 1)
    return False


def _chunk_set(
    node: _ChunkNode | None,
    segment: str,
    key_hex: str,
    child_digest: str,
    *,
    depth: int,
    domains: MerkleDomainFamily[RootT],
) -> _ChunkNode:
    """Persistently insert or update one entry in O(log_fanout N)."""
    if node is None:
        ordered = ((segment, child_digest),)
        return _ChunkNode(
            digest=_hash_leaf_chunk(ordered, depth=depth, domains=domains),
            count=1,
            entries=ordered,
            branches=None,
        )
    if node.entries is not None:
        updated: list[tuple[str, str]] = []
        replaced = False
        for seg, dig in node.entries:
            if seg == segment:
                updated.append((segment, child_digest))
                replaced = True
            else:
                updated.append((seg, dig))
        if not replaced:
            updated.append((segment, child_digest))
        return _build_chunk(updated, depth=depth, domains=domains)
    nibble = key_hex[depth]
    branches = list(node.branches or ())
    inserted = False
    for idx, (br_nibble, child) in enumerate(branches):
        if br_nibble == nibble:
            new_child = _chunk_set(
                child,
                segment,
                key_hex,
                child_digest,
                depth=depth + 1,
                domains=domains,
            )
            count_delta = new_child.count - child.count
            branches[idx] = (nibble, new_child)
            inserted = True
            new_count = node.count + count_delta
            break
    if not inserted:
        new_child = _chunk_set(
            None,
            segment,
            key_hex,
            child_digest,
            depth=depth + 1,
            domains=domains,
        )
        branches.append((nibble, new_child))
        branches.sort(key=lambda item: item[0])
        new_count = node.count + 1
    ordered_branches = tuple(branches)
    return _ChunkNode(
        digest=_hash_branch_chunk(ordered_branches, depth=depth, domains=domains),
        count=new_count,
        entries=None,
        branches=ordered_branches,
    )


def _chunk_delete(
    node: _ChunkNode,
    segment: str,
    key_hex: str,
    *,
    depth: int,
    domains: MerkleDomainFamily[RootT],
) -> _ChunkNode | None:
    """Persistently delete one entry in O(log_fanout N), collapsing to leaf when <= fanout."""
    fanout = cast(int, domains.fanout)
    if node.entries is not None:
        remaining = tuple((seg, dig) for seg, dig in node.entries if seg != segment)
        if not remaining:
            if depth == 0:
                return _ChunkNode(
                    digest=_hash_leaf_chunk((), depth=0, domains=domains),
                    count=0,
                    entries=(),
                    branches=None,
                )
            return None
        if len(remaining) == len(node.entries):
            return node
        return _ChunkNode(
            digest=_hash_leaf_chunk(remaining, depth=depth, domains=domains),
            count=len(remaining),
            entries=remaining,
            branches=None,
        )
    nibble = key_hex[depth]
    branches = list(node.branches or ())
    for idx, (br_nibble, child) in enumerate(branches):
        if br_nibble == nibble:
            new_child = _chunk_delete(
                child,
                segment,
                key_hex,
                depth=depth + 1,
                domains=domains,
            )
            if new_child is child:
                return node
            if new_child is None:
                del branches[idx]
                new_count = node.count - child.count
            else:
                new_count = node.count - (child.count - new_child.count)
                branches[idx] = (nibble, new_child)
            if new_count == 0:
                if depth == 0:
                    return _ChunkNode(
                        digest=_hash_leaf_chunk((), depth=0, domains=domains),
                        count=0,
                        entries=(),
                        branches=None,
                    )
                return None
            if new_count <= fanout:
                collected: list[tuple[str, str]] = []
                for _bn, br in branches:
                    collected.extend(_collect_chunk_entries(br))
                return _build_chunk(collected, depth=depth, domains=domains)
            ordered_branches = tuple(branches)
            return _ChunkNode(
                digest=_hash_branch_chunk(ordered_branches, depth=depth, domains=domains),
                count=new_count,
                entries=None,
                branches=ordered_branches,
            )
    return node


def _interior_digest(
    children: Sequence[tuple[str, MerkleNodeDigest]],
    domains: MerkleDomainFamily[RootT],
) -> MerkleNodeDigest:
    if domains.is_chunked:
        chunk = _build_chunk(
            [(segment, digest.value) for segment, digest in children],
            depth=0,
            domains=domains,
        )
        return MerkleNodeDigest(chunk.digest)
    return _interior_digest_v1(children, domains)


def _root_value(root_node: MerkleNode, domains: MerkleDomainFamily[RootT]) -> RootT:
    return typed_digest(domains.root_type, domains.root, {"node": root_node.digest.value})


def _root_value_from_digest(root_digest_hex: str, domains: MerkleDomainFamily[RootT]) -> RootT:
    return typed_digest(domains.root_type, domains.root, {"node": root_digest_hex})


@dataclass(frozen=True, slots=True)
class _InteriorListing:
    keys: tuple[bytes, ...]
    entries: tuple[bytes, ...]
    segments: tuple[str, ...]
    folded: PersistentMap[str]


@dataclass(frozen=True, slots=True)
class _V2InteriorState:
    chunk: _ChunkNode
    folded: PersistentMap[str]


_INTERIOR_LISTINGS: OrderedDict[tuple[str, str], _InteriorListing] = OrderedDict()
_V2_INTERIOR_FOLDED: OrderedDict[tuple[str, str], PersistentMap[str]] = OrderedDict()
_INTERIOR_LOCK = threading.Lock()
_INTERIOR_CAPACITY = 400_000
_INTERIOR_ENTRIES = 0


def _reset_interior_lock_after_fork() -> None:
    global _INTERIOR_LOCK
    _INTERIOR_LOCK = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_interior_lock_after_fork)


def _remember_interior(domain: str, digest: str, listing: _InteriorListing) -> None:
    global _INTERIOR_ENTRIES
    key = (domain, digest)
    with _INTERIOR_LOCK:
        old = _INTERIOR_LISTINGS.pop(key, None)
        _INTERIOR_ENTRIES += len(listing.keys) - (0 if old is None else len(old.keys))
        _INTERIOR_LISTINGS[key] = listing
        while len(_INTERIOR_LISTINGS) > 1 and (
            _INTERIOR_ENTRIES > _INTERIOR_CAPACITY or len(_INTERIOR_LISTINGS) > 4096
        ):
            _, old = _INTERIOR_LISTINGS.popitem(last=False)
            _INTERIOR_ENTRIES -= len(old.keys)


def _remember_v2_folded(domain: str, digest: str, folded: PersistentMap[str]) -> None:
    key = (domain, digest)
    with _INTERIOR_LOCK:
        _V2_INTERIOR_FOLDED.pop(key, None)
        _V2_INTERIOR_FOLDED[key] = folded
        while len(_V2_INTERIOR_FOLDED) > 4096:
            _V2_INTERIOR_FOLDED.popitem(last=False)


def _v2_folded_for(
    domain: str,
    digest: str,
    chunk: _ChunkNode,
) -> PersistentMap[str]:
    key = (domain, digest)
    with _INTERIOR_LOCK:
        cached = _V2_INTERIOR_FOLDED.get(key)
        if cached is not None:
            _V2_INTERIOR_FOLDED.move_to_end(key)
            return cached
    folded = PersistentMap((seg.casefold(), seg) for seg, _ in _collect_chunk_entries(chunk))
    _remember_v2_folded(domain, digest, folded)
    return folded


def _interior_listing(
    node: MerkleNode | None,
    nodes: Mapping[str, MerkleNode],
    domains: MerkleDomainFamily[RootT],
) -> _InteriorListing:
    if node is None:
        return _InteriorListing((), (), (), PersistentMap())
    key = (domains.node, node.digest.value)
    with _INTERIOR_LOCK:
        cached = _INTERIOR_LISTINGS.get(key)
        if cached is not None:
            _INTERIOR_LISTINGS.move_to_end(key)
            return cached
    # Cold seed only: immutable directory versions need no validity scan.
    segments = node.segments
    listing = _InteriorListing(
        tuple(segment.encode("utf-8") for segment in segments),
        tuple(
            canonical_bytes([segment, nodes[_join(node.prefix, segment)].digest.value])
            for segment in segments
        ),
        segments,
        PersistentMap((segment.casefold(), segment) for segment in segments),
    )
    _remember_interior(domains.node, node.digest.value, listing)
    return listing


def _interior_row(
    prefix: str,
    segments: Iterable[str],
    row_digests: Mapping[str, str],
    domains: MerkleDomainFamily[RootT],
) -> _NodeRow:
    ordered = tuple(_sorted_segments(segments))
    if domains.is_chunked:
        chunk = _build_chunk(
            [(segment, row_digests[_join(prefix, segment)]) for segment in ordered],
            depth=0,
            domains=domains,
        )
        _remember_v2_folded(
            domains.node,
            chunk.digest,
            PersistentMap((segment.casefold(), segment) for segment in ordered),
        )
        return (prefix, chunk.digest, None, None, chunk)
    entries = tuple(
        canonical_bytes([segment, row_digests[_join(prefix, segment)]]) for segment in ordered
    )
    digest = canonical_list_digest(domains.node, "children", entries)
    _remember_interior(
        domains.node,
        digest,
        _InteriorListing(
            tuple(segment.encode("utf-8") for segment in ordered),
            entries,
            ordered,
            PersistentMap((segment.casefold(), segment) for segment in ordered),
        ),
    )
    return (prefix, digest, None, ordered, None)


class _InteriorEdit:
    def __init__(self, listing: _InteriorListing) -> None:
        # Pointer copies and the final join/hash are the frozen v1 format's C byte
        # floor. Python encodes/gathers only changed children.
        self.keys = list(listing.keys)
        self.entries = list(listing.entries)
        self.segments = listing.segments
        self.folded = listing.folded
        self.changed: set[str] = set()

    @property
    def is_empty(self) -> bool:
        return not self.keys

    def has_segment(self, segment: str) -> bool:
        key = segment.encode("utf-8")
        index = bisect.bisect_left(self.keys, key)
        return index < len(self.keys) and self.keys[index] == key

    def set(self, prefix: str, segment: str, *, remove: bool = False) -> None:
        key = segment.encode("utf-8")
        index = bisect.bisect_left(self.keys, key)
        present = index < len(self.keys) and self.keys[index] == key
        if remove:
            if present:
                del self.keys[index]
                del self.entries[index]
                self.segments = self.segments[:index] + self.segments[index + 1 :]
                self.folded = self.folded.delete(segment.casefold())
            self.changed.discard(segment)
        else:
            if not present:
                sibling = self.folded.get(segment.casefold())
                if sibling is not None:
                    raise CanonicalEncodingError(
                        f"case-fold-colliding siblings refused below {prefix or '/'}: "
                        f"{sibling!r} and {segment!r}"
                    )
                self.keys.insert(index, key)
                self.entries.insert(index, b"")
                self.segments = self.segments[:index] + (segment,) + self.segments[index:]
                self.folded = self.folded.set(segment.casefold(), segment)
            self.changed.add(segment)

    def finish_row(
        self,
        prefix: str,
        nodes: _MerkleMutation,
        domains: MerkleDomainFamily[RootT],
    ) -> _NodeRow:
        for segment in self.changed:
            index = bisect.bisect_left(self.keys, segment.encode("utf-8"))
            child_row = nodes.get_row(_join(prefix, segment))
            assert child_row is not None
            self.entries[index] = canonical_bytes([segment, child_row[1]])
        digest = canonical_list_digest(domains.node, "children", self.entries)
        _remember_interior(
            domains.node,
            digest,
            _InteriorListing(
                tuple(self.keys),
                tuple(self.entries),
                self.segments,
                self.folded,
            ),
        )
        return (prefix, digest, None, self.segments, None)


class _V2InteriorEdit:
    """Strictly O(log N) persistent chunk-tree edit for one v2 directory."""

    def __init__(self, chunk: _ChunkNode | None, folded: PersistentMap[str]) -> None:
        self.chunk = chunk
        self.folded = folded
        self.removed: set[str] = set()
        self.changed: set[str] = set()
        self._count = 0 if chunk is None else chunk.count

    @property
    def is_empty(self) -> bool:
        return self._count == 0

    def has_segment(self, segment: str) -> bool:
        if segment in self.removed:
            return False
        if segment in self.changed:
            return True
        if self.chunk is None:
            return False
        return _chunk_contains(self.chunk, segment, _chunk_nibble_key(segment), 0)

    def set(self, prefix: str, segment: str, *, remove: bool = False) -> None:
        present = self.has_segment(segment)
        if remove:
            if present:
                self._count -= 1
                self.folded = self.folded.delete(segment.casefold())
                self.removed.add(segment)
            self.changed.discard(segment)
        else:
            if not present:
                sibling = self.folded.get(segment.casefold())
                if sibling is not None:
                    raise CanonicalEncodingError(
                        f"case-fold-colliding siblings refused below {prefix or '/'}: "
                        f"{sibling!r} and {segment!r}"
                    )
                self._count += 1
                self.folded = self.folded.set(segment.casefold(), segment)
                self.removed.discard(segment)
            self.changed.add(segment)

    def finish_row(
        self,
        prefix: str,
        nodes: _MerkleMutation,
        domains: MerkleDomainFamily[RootT],
    ) -> _NodeRow:
        chunk = self.chunk
        for segment in sorted(self.removed):
            if chunk is not None:
                chunk = _chunk_delete(
                    chunk,
                    segment,
                    _chunk_nibble_key(segment),
                    depth=0,
                    domains=domains,
                )
        for segment in sorted(self.changed):
            child_row = nodes.get_row(_join(prefix, segment))
            assert child_row is not None
            chunk = _chunk_set(
                chunk,
                segment,
                _chunk_nibble_key(segment),
                child_row[1],
                depth=0,
                domains=domains,
            )
        if chunk is None:
            chunk = _build_chunk((), depth=0, domains=domains)
        _remember_v2_folded(domains.node, chunk.digest, self.folded)
        return (prefix, chunk.digest, None, None, chunk)


def _member_digest(path: str, value: str) -> str:
    try:
        return ArtifactDigest(value).value
    except ValueError as exc:
        raise CanonicalEncodingError(f"merkle member digest is malformed at {path!r}") from exc


def normalize_member_manifest(manifest: Mapping[str, str]) -> Manifest:
    """Normalize a path-to-member-digest map exactly as `manifest_for_tree` does."""

    raw_by_normalized: dict[str, str] = {}
    for raw_path in manifest:
        path = normalize_ledger_path(raw_path)
        if path in raw_by_normalized:
            raise CanonicalEncodingError(
                "paths collide after NFC normalization: "
                f"{raw_by_normalized[path]!r} and {raw_path!r}"
            )
        raw_by_normalized[path] = raw_path
    ordered = normalize_manifest_paths(list(manifest))
    return {path: _member_digest(path, manifest[raw_by_normalized[path]]) for path in ordered}


def build_merkle_tree(
    manifest: Mapping[str, str],
    *,
    domains: MerkleDomainFamily[RootT],
) -> MerkleTree[RootT]:
    """Build the complete trie from a path-to-member-digest map."""

    # `normalize_member_manifest` already refused case-fold sibling collisions,
    # so the trie only has to discover structure here.
    members = normalize_member_manifest(manifest)
    interior: dict[str, set[str]] = {ROOT_PREFIX: set()}
    for path in members:
        prefix = ROOT_PREFIX
        for segment in path.split("/"):
            interior.setdefault(prefix, set()).add(segment)
            prefix = _join(prefix, segment)
    for path in members:
        if path in interior:
            raise CanonicalEncodingError(f"path is both a member and a directory: {path!r}")

    rows: dict[str, _NodeRow] = {}
    row_digests: dict[str, str] = {}
    for path, digest in members.items():
        leaf_hex = _leaf_digest(path, digest, domains).value
        rows[path] = (path, leaf_hex, digest, (), None)
        row_digests[path] = leaf_hex

    for prefix in _bottom_up(interior):
        row = _interior_row(prefix, interior[prefix], row_digests, domains)
        rows[prefix] = row
        row_digests[prefix] = row[1]

    return MerkleTree(
        root=_root_value_from_digest(row_digests[ROOT_PREFIX], domains),
        nodes=_MerkleNodes(PersistentMap(rows.items())),
        domains=_copy_domains(domains),
    )


def build_merkle_manifest(
    manifest: Mapping[str, str],
    *,
    domains: MerkleDomainFamily[SemanticMerkleRoot] = MANIFEST_MERKLE_DOMAINS,
) -> MerkleManifest:
    """Build the manifest-domain trie (frozen v1 by default)."""

    return build_merkle_tree(manifest, domains=domains)


def build_merkle_manifest_v2(manifest: Mapping[str, str]) -> MerkleManifest:
    """Build the v2 chunked manifest-domain trie (``playbill-merkle-node-v2``)."""

    return build_merkle_tree(manifest, domains=MANIFEST_MERKLE_V2_DOMAINS)


def merkle_manifest_root(
    tree: Mapping[str, bytes],
    *,
    domains: MerkleDomainFamily[SemanticMerkleRoot] = MANIFEST_MERKLE_DOMAINS,
) -> SemanticMerkleRoot:
    """Hash a tree's members through the trie: the semantic manifest root of ``tree``."""

    return build_merkle_manifest(manifest_for_tree(tree), domains=domains).root


def merkle_manifest_v2_root(tree: Mapping[str, bytes]) -> SemanticMerkleRoot:
    """Hash a tree's members through the v2 chunked trie."""

    return build_merkle_manifest_v2(manifest_for_tree(tree)).root


def _v2_chunk_for_row(
    row: _NodeRow,
    nodes: Mapping[str, MerkleNode],
    domains: MerkleDomainFamily[RootT],
) -> _ChunkNode:
    chunk = row[4]
    if chunk is not None:
        return chunk
    # Legacy caller-supplied Mapping without attached _ChunkNode: seed once from segments.
    prefix = row[0]
    segments = row[3] or ()
    return _build_chunk(
        [(segment, nodes[_join(prefix, segment)].digest.value) for segment in segments],
        depth=0,
        domains=domains,
    )


def update_merkle_tree(
    manifest: MerkleTree[RootT],
    *,
    updated: Mapping[str, str] | None = None,
    removed: Iterable[str] | None = None,
) -> MerkleTree[RootT]:
    """Apply one change set, rehashing only touched leaves and their ancestors.

    Untouched scalar/chunk node rows are carried over by identity; public
    ``MerkleNode`` objects are detached on read. Under v2 domains, directory
    edits update only ``O(log N)`` persistent nibble-trie chunk nodes without
    copying sibling lists.
    """

    domains = manifest.domains
    updates = {
        normalize_ledger_path(path): _member_digest(path, digest)
        for path, digest in (updated or {}).items()
    }
    deletions = {normalize_ledger_path(path) for path in (removed or ())}
    collisions = sorted(set(updates) & deletions)
    if collisions:
        raise CanonicalEncodingError(f"merkle change set both updates and removes: {collisions}")

    nodes = _MerkleMutation(manifest.nodes)
    dirty: dict[str, _InteriorEdit | _V2InteriorEdit] = {}

    def segments_of(prefix: str) -> _InteriorEdit | _V2InteriorEdit:
        if prefix not in dirty:
            row = nodes.get_row(prefix)
            if row is None:
                if domains.is_chunked:
                    dirty[prefix] = _V2InteriorEdit(None, PersistentMap())
                else:
                    dirty[prefix] = _InteriorEdit(_interior_listing(None, nodes, domains))
            elif row[2] is not None:
                raise CanonicalEncodingError(f"path is both a member and a directory: {prefix!r}")
            elif domains.is_chunked:
                chunk = _v2_chunk_for_row(row, manifest.nodes, domains)
                folded = _v2_folded_for(domains.node, chunk.digest, chunk)
                dirty[prefix] = _V2InteriorEdit(chunk, folded)
            else:
                dirty[prefix] = _InteriorEdit(
                    _interior_listing(_row_node(row), manifest.nodes, domains)
                )
        return dirty[prefix]

    for path in sorted(deletions):
        row = nodes.get_row(path)
        if row is None or row[2] is None:
            raise CanonicalEncodingError(f"merkle removal names a non-member path: {path!r}")
        del nodes[path]
        child = path
        pruning = True
        while child != ROOT_PREFIX:
            prefix, _, segment = child.rpartition("/")
            siblings = segments_of(prefix)
            if pruning:
                siblings.set(prefix, segment, remove=True)
                if not siblings.is_empty or prefix == ROOT_PREFIX:
                    pruning = False
                else:
                    nodes.pop(prefix, None)
                    dirty.pop(prefix, None)
            if not pruning and siblings.has_segment(segment):
                siblings.changed.add(segment)
            child = prefix

    for path, member_digest in sorted(updates.items()):
        existing = nodes.get_row(path)
        if existing is not None and existing[2] is None:
            raise CanonicalEncodingError(f"path is both a member and a directory: {path!r}")
        segments = path.split("/")
        prefix = ROOT_PREFIX
        for segment in segments[:-1]:
            siblings = segments_of(prefix)
            siblings.set(prefix, segment)
            prefix = _join(prefix, segment)
        siblings = segments_of(prefix)
        siblings.set(prefix, segments[-1])
        leaf_hex = _leaf_digest(path, member_digest, domains).value
        nodes.set_row(path, (path, leaf_hex, member_digest, (), None))

    for prefix in _bottom_up(dirty):
        nodes.set_row(prefix, dirty[prefix].finish_row(prefix, nodes, domains))

    root_row = nodes.get_row(ROOT_PREFIX)
    assert root_row is not None
    return MerkleTree(
        root=_root_value_from_digest(root_row[1], domains),
        nodes=nodes.finish(),
        domains=_copy_domains(domains),
    )


def update_merkle_manifest(
    manifest: MerkleManifest,
    *,
    updated: Mapping[str, str] | None = None,
    removed: Iterable[str] | None = None,
) -> MerkleManifest:
    """Apply one change set to a manifest-domain trie (v1 or v2)."""

    return update_merkle_tree(manifest, updated=updated, removed=removed)


def verify_merkle_tree(
    manifest: Mapping[str, str],
    *,
    claimed_root: str,
    domains: MerkleDomainFamily[RootT],
) -> MerkleTree[RootT]:
    """Rebuild from members and refuse unless the claimed merkle root reproduces."""

    expected = domains.root_type.from_tagged(claimed_root)
    built = build_merkle_tree(manifest, domains=domains)
    if built.root != expected:
        raise MerkleIntegrityError("merkle manifest root does not reproduce from its members")
    return built


def verify_merkle_manifest(
    manifest: Mapping[str, str],
    *,
    claimed_root: str,
    domains: MerkleDomainFamily[SemanticMerkleRoot] = MANIFEST_MERKLE_DOMAINS,
) -> MerkleManifest:
    """Rebuild the manifest-domain trie (v1 by default) and refuse unless its root reproduces."""

    return verify_merkle_tree(
        manifest,
        claimed_root=claimed_root,
        domains=domains,
    )


def verify_merkle_manifest_v2(
    manifest: Mapping[str, str],
    *,
    claimed_root: str,
) -> MerkleManifest:
    """Rebuild the v2 chunked manifest-domain trie and refuse unless its root reproduces."""

    return verify_merkle_tree(
        manifest,
        claimed_root=claimed_root,
        domains=MANIFEST_MERKLE_V2_DOMAINS,
    )


def verify_merkle_tree_nodes(
    nodes: Mapping[str, MerkleNode],
    *,
    claimed_root: str,
    domains: MerkleDomainFamily[RootT],
) -> None:
    """Recompute every node digest from the node map and refuse any drift.

    This is the carried-forward-state check: a node map is only usable as a warm
    cache if every digest in it still derives from its own children.
    """

    expected = domains.root_type.from_tagged(claimed_root)
    visited: list[str] = []
    pending = [ROOT_PREFIX]
    while pending:
        prefix = pending.pop()
        node = nodes.get(prefix)
        if node is None:
            raise MerkleIntegrityError(f"merkle node map has no node at {prefix!r}")
        if node.prefix != prefix:
            raise MerkleIntegrityError(f"merkle node at {prefix!r} disagrees with its own prefix")
        visited.append(prefix)
        if not node.is_leaf:
            pending.extend(_join(prefix, segment) for segment in node.segments)
    if len(visited) != len(nodes):
        raise MerkleIntegrityError("merkle node map holds nodes unreachable from its root")

    for prefix in reversed(visited):
        node = nodes[prefix]
        if node.is_leaf:
            recomputed = _leaf_digest(prefix, cast(str, node.member_digest), domains)
        else:
            ordered = _sorted_segments(node.segments)
            if list(node.segments) != ordered:
                raise MerkleIntegrityError(f"merkle node children are unordered at {prefix!r}")
            recomputed = _interior_digest(
                [(segment, nodes[_join(prefix, segment)].digest) for segment in ordered],
                domains,
            )
        if recomputed != node.digest:
            raise MerkleIntegrityError(f"merkle node digest does not reproduce at {prefix!r}")
    if _root_value(nodes[ROOT_PREFIX], domains) != expected:
        raise MerkleIntegrityError("merkle root does not reproduce from its node map")


def verify_merkle_nodes(
    nodes: Mapping[str, MerkleNode],
    *,
    claimed_root: str,
    domains: MerkleDomainFamily[SemanticMerkleRoot] = MANIFEST_MERKLE_DOMAINS,
) -> None:
    """Recompute every manifest-domain node digest (v1 by default) and refuse any drift."""

    verify_merkle_tree_nodes(
        nodes,
        claimed_root=claimed_root,
        domains=domains,
    )


def verify_merkle_nodes_v2(nodes: Mapping[str, MerkleNode], *, claimed_root: str) -> None:
    """Recompute every v2 manifest-domain node digest and refuse any drift."""

    verify_merkle_tree_nodes(
        nodes,
        claimed_root=claimed_root,
        domains=MANIFEST_MERKLE_V2_DOMAINS,
    )


def _v2_chunk_proof_steps(
    chunk: _ChunkNode,
    segment: str,
    key_hex: str,
    *,
    depth: int,
) -> list[MerkleChunkProofStep]:
    """Walk down to ``segment``'s leaf chunk and emit bottom-up sibling steps."""
    if chunk.entries is not None:
        siblings = tuple((seg, dig) for seg, dig in chunk.entries if seg != segment)
        if len(siblings) == len(chunk.entries):
            raise MerkleIntegrityError(f"segment {segment!r} is absent from v2 merkle chunk")
        return [MerkleChunkProofStep(kind="leaf", depth=depth, siblings=siblings)]
    nibble = key_hex[depth]
    target_child: _ChunkNode | None = None
    sibling_branches: list[tuple[str, str]] = []
    for br_nibble, child in chunk.branches or ():
        if br_nibble == nibble:
            target_child = child
        else:
            sibling_branches.append((br_nibble, child.digest))
    if target_child is None:
        raise MerkleIntegrityError(f"segment {segment!r} nibble {nibble!r} absent at depth {depth}")
    steps = _v2_chunk_proof_steps(target_child, segment, key_hex, depth=depth + 1)
    steps.append(MerkleChunkProofStep(kind="branch", depth=depth, siblings=tuple(sibling_branches)))
    return steps


def build_merkle_inclusion_proof(
    tree: MerkleTree[RootT],
    path: str,
) -> MerkleInclusionProof:
    """Build a self-contained inclusion proof for ``path`` (v1 flat or v2 O(log N) chunked)."""
    normalized = normalize_ledger_path(path)
    leaf = tree.nodes.get(normalized)
    if leaf is None or not leaf.is_leaf:
        raise MerkleIntegrityError(f"merkle tree has no member leaf at {normalized!r}")
    domains = tree.domains
    tag: Literal["playbill-merkle-proof-v1", "playbill-merkle-proof-v2"] = (
        MERKLE_PROOF_V2_TAG if domains.is_chunked else MERKLE_PROOF_V1_TAG
    )
    steps: list[MerkleDirectoryProofStep] = []
    child = normalized
    internal_rows = tree.nodes._rows if isinstance(tree.nodes, _MerkleNodes) else None
    while child != ROOT_PREFIX:
        prefix, _, segment = child.rpartition("/")
        if domains.is_chunked:
            if internal_rows is not None:
                row = internal_rows.get(prefix)
                if row is None:
                    raise MerkleIntegrityError(f"merkle tree has no node at {prefix!r}")
                chunk = _v2_chunk_for_row(row, tree.nodes, domains)
            else:
                dir_node = tree.node(prefix)
                chunk = _build_chunk(
                    [
                        (seg, tree.node(_join(prefix, seg)).digest.value)
                        for seg in dir_node.segments
                    ],
                    depth=0,
                    domains=domains,
                )
            chunk_steps = tuple(
                _v2_chunk_proof_steps(chunk, segment, _chunk_nibble_key(segment), depth=0)
            )
        else:
            dir_node = tree.node(prefix)
            siblings = tuple(
                (seg, tree.node(_join(prefix, seg)).digest.value)
                for seg in dir_node.segments
                if seg != segment
            )
            chunk_steps = (MerkleChunkProofStep(kind="leaf", depth=0, siblings=siblings),)
        steps.append(
            MerkleDirectoryProofStep(prefix=prefix, segment=segment, chunk_steps=chunk_steps)
        )
        child = prefix
    return MerkleInclusionProof(
        tag=tag,
        path=normalized,
        member_digest=cast(str, leaf.member_digest),
        root=tree.root.tagged,
        steps=tuple(steps),
    )


def _validate_digest_hex(value: str, *, label: str) -> str:
    try:
        return MerkleNodeDigest(value).value
    except ValueError as exc:
        raise MerkleIntegrityError(f"malformed {label} digest in merkle proof") from exc


def verify_merkle_inclusion_proof(
    proof: MerkleInclusionProof,
    *,
    claimed_root: str | None = None,
    domains: MerkleDomainFamily[RootT] | None = None,
) -> None:
    """Verify one inclusion proof against its claimed root (supports frozen v1 and chunked v2)."""
    if domains is None:
        if proof.tag == MERKLE_PROOF_V1_TAG:
            resolved_domains: MerkleDomainFamily[Any] = MANIFEST_MERKLE_DOMAINS
        elif proof.tag == MERKLE_PROOF_V2_TAG:
            resolved_domains = MANIFEST_MERKLE_V2_DOMAINS
        else:
            raise MerkleIntegrityError(f"unknown merkle proof tag {proof.tag!r}")
    else:
        resolved_domains = domains
        expected_tag = MERKLE_PROOF_V2_TAG if resolved_domains.is_chunked else MERKLE_PROOF_V1_TAG
        if proof.tag != expected_tag:
            raise MerkleIntegrityError(
                f"merkle proof tag {proof.tag!r} disagrees with domain family ({expected_tag!r})"
            )

    try:
        path = normalize_ledger_path(proof.path)
        member_digest = _member_digest(path, proof.member_digest)
        expected_root = resolved_domains.root_type.from_tagged(proof.root)
        if claimed_root is not None:
            claimed = resolved_domains.root_type.from_tagged(claimed_root)
            if claimed != expected_root:
                raise MerkleIntegrityError("merkle proof root disagrees with claimed root")
    except (CanonicalEncodingError, ValueError) as exc:
        raise MerkleIntegrityError(str(exc)) from exc

    if path != proof.path:
        raise MerkleIntegrityError("merkle proof path is not canonical")

    expected_hops: list[tuple[str, str]] = []
    cur = path
    while cur != ROOT_PREFIX:
        prefix, _, segment = cur.rpartition("/")
        expected_hops.append((prefix, segment))
        cur = prefix
    if len(proof.steps) != len(expected_hops):
        raise MerkleIntegrityError("merkle proof directory step count disagrees with path depth")

    current_digest = _leaf_digest(path, member_digest, resolved_domains).value

    for step, (expected_prefix, expected_segment) in zip(proof.steps, expected_hops, strict=True):
        if step.prefix != expected_prefix or step.segment != expected_segment:
            raise MerkleIntegrityError(
                f"merkle proof step {(step.prefix, step.segment)!r} disagrees with "
                f"expected {(expected_prefix, expected_segment)!r}"
            )
        if not resolved_domains.is_chunked:
            if len(step.chunk_steps) != 1:
                raise MerkleIntegrityError("v1 merkle proof directory step must have 1 flat step")
            flat = step.chunk_steps[0]
            if flat.kind != "leaf" or flat.depth != 0:
                raise MerkleIntegrityError("v1 merkle proof step must be depth-0 leaf listing")
            seen_folded: dict[str, str] = {expected_segment.casefold(): expected_segment}
            prev_key: bytes | None = None
            children: list[tuple[str, MerkleNodeDigest]] = [
                (expected_segment, MerkleNodeDigest(current_digest))
            ]
            for sib_seg, sib_dig in flat.siblings:
                if sib_seg == expected_segment:
                    raise MerkleIntegrityError("merkle proof sibling duplicates target segment")
                sib_key = sib_seg.encode("utf-8")
                if prev_key is not None and sib_key <= prev_key:
                    raise MerkleIntegrityError("merkle proof siblings are unordered or duplicated")
                prev_key = sib_key
                cf = sib_seg.casefold()
                if cf in seen_folded:
                    raise MerkleIntegrityError("merkle proof siblings contain case-fold collision")
                seen_folded[cf] = sib_seg
                children.append(
                    (sib_seg, MerkleNodeDigest(_validate_digest_hex(sib_dig, label="sibling")))
                )
            children.sort(key=lambda item: item[0].encode("utf-8"))
            current_digest = _interior_digest_v1(children, resolved_domains).value
            continue

        # v2 chunked directory verification
        if not step.chunk_steps:
            raise MerkleIntegrityError("v2 merkle proof directory step has no chunk steps")
        fanout = cast(int, resolved_domains.fanout)
        key_hex = _chunk_nibble_key(expected_segment)
        leaf_step = step.chunk_steps[0]
        if leaf_step.kind != "leaf":
            raise MerkleIntegrityError("v2 merkle proof must start with a leaf chunk step")
        leaf_depth = leaf_step.depth
        if not (0 <= leaf_depth <= _MAX_CHUNK_DEPTH):
            raise MerkleIntegrityError("v2 merkle proof leaf chunk depth out of range")
        if len(step.chunk_steps) != leaf_depth + 1:
            raise MerkleIntegrityError(
                "v2 merkle proof chunk step count disagrees with leaf chunk depth"
            )
        if leaf_depth < _MAX_CHUNK_DEPTH and len(leaf_step.siblings) + 1 > fanout:
            raise MerkleIntegrityError("v2 merkle proof leaf chunk exceeds chunk fanout")

        key_prefix = key_hex[:leaf_depth]
        prev_key = None
        seen_folded = {expected_segment.casefold(): expected_segment}
        leaf_entries: list[tuple[str, str]] = [(expected_segment, current_digest)]
        for sib_seg, sib_dig in leaf_step.siblings:
            if sib_seg == expected_segment:
                raise MerkleIntegrityError("v2 merkle proof sibling duplicates target segment")
            sib_key = sib_seg.encode("utf-8")
            if prev_key is not None and sib_key <= prev_key:
                raise MerkleIntegrityError("v2 merkle proof leaf siblings unordered or duplicated")
            prev_key = sib_key
            cf = sib_seg.casefold()
            if cf in seen_folded:
                raise MerkleIntegrityError("v2 merkle proof leaf siblings collide on case-fold")
            seen_folded[cf] = sib_seg
            if leaf_depth > 0 and _chunk_nibble_key(sib_seg)[:leaf_depth] != key_prefix:
                raise MerkleIntegrityError(
                    "v2 merkle proof leaf sibling disagrees with chunk nibble prefix"
                )
            leaf_entries.append((sib_seg, _validate_digest_hex(sib_dig, label="leaf sibling")))
        leaf_entries.sort(key=lambda item: item[0].encode("utf-8"))
        current_digest = _hash_leaf_chunk(leaf_entries, depth=leaf_depth, domains=resolved_domains)

        for expected_depth, branch_step in zip(
            range(leaf_depth - 1, -1, -1), step.chunk_steps[1:], strict=True
        ):
            if branch_step.kind != "branch" or branch_step.depth != expected_depth:
                raise MerkleIntegrityError(
                    f"v2 merkle proof expected branch chunk at depth {expected_depth}"
                )
            target_nibble = key_hex[expected_depth]
            prev_nib: str | None = None
            branch_entries: list[tuple[str, _ChunkNode]] = [
                (target_nibble, _ChunkNode(digest=current_digest, count=0))
            ]
            for sib_nib, sib_dig in branch_step.siblings:
                if len(sib_nib) != 1 or sib_nib not in _HEX_NIBBLES:
                    raise MerkleIntegrityError(f"v2 merkle proof invalid branch nibble {sib_nib!r}")
                if sib_nib == target_nibble:
                    raise MerkleIntegrityError("v2 merkle proof branch duplicates target nibble")
                if prev_nib is not None and sib_nib <= prev_nib:
                    raise MerkleIntegrityError(
                        "v2 merkle proof branch siblings unordered or duplicated"
                    )
                prev_nib = sib_nib
                valid_hex = _validate_digest_hex(sib_dig, label="branch sibling")
                branch_entries.append((sib_nib, _ChunkNode(digest=valid_hex, count=0)))
            branch_entries.sort(key=lambda item: item[0])
            current_digest = _hash_branch_chunk(
                branch_entries, depth=expected_depth, domains=resolved_domains
            )

    derived_root = _root_value_from_digest(current_digest, resolved_domains)
    if derived_root != expected_root:
        raise MerkleIntegrityError("merkle inclusion proof does not reproduce claimed root")


EMPTY_MERKLE_ROOT: Final = build_merkle_manifest({}).root
"""The root of a v1 manifest with no members, defined rather than left undefined."""

EMPTY_MERKLE_V2_ROOT: Final = build_merkle_manifest_v2({}).root
"""The root of a v2 chunked manifest with no members, defined rather than left undefined."""

EMPTY_DEPENDENCY_EDGE_ROOT: Final = build_merkle_tree({}, domains=DEPENDENCY_EDGE_DOMAINS).root
"""The root of an edge set with no edges, defined rather than left undefined."""


__all__ = [
    "DEPENDENCY_EDGE_DOMAINS",
    "EMPTY_DEPENDENCY_EDGE_ROOT",
    "EMPTY_MERKLE_ROOT",
    "EMPTY_MERKLE_V2_ROOT",
    "MANIFEST_MERKLE_DOMAINS",
    "MANIFEST_MERKLE_V2_DOMAINS",
    "MERKLE_CHUNK_V2_DOMAIN",
    "MERKLE_LEAF_DOMAIN",
    "MERKLE_NODE_DOMAIN",
    "MERKLE_NODE_V2_DOMAIN",
    "MERKLE_PROOF_V1_TAG",
    "MERKLE_PROOF_V2_TAG",
    "MERKLE_ROOT_DOMAIN",
    "MERKLE_ROOT_V2_DOMAIN",
    "MERKLE_V2_CHUNK_FANOUT",
    "MerkleChunkProofStep",
    "MerkleDirectoryProofStep",
    "MerkleDomainFamily",
    "MerkleInclusionProof",
    "MerkleManifest",
    "MerkleNode",
    "MerkleTree",
    "ROOT_PREFIX",
    "build_merkle_inclusion_proof",
    "build_merkle_manifest",
    "build_merkle_manifest_v2",
    "build_merkle_tree",
    "detach_merkle_tree",
    "merkle_manifest_root",
    "merkle_manifest_v2_root",
    "normalize_member_manifest",
    "update_merkle_manifest",
    "update_merkle_tree",
    "verify_merkle_inclusion_proof",
    "verify_merkle_manifest",
    "verify_merkle_manifest_v2",
    "verify_merkle_nodes",
    "verify_merkle_nodes_v2",
    "verify_merkle_tree",
    "verify_merkle_tree_nodes",
]
