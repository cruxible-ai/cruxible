import json
from pathlib import Path

import pytest
from tests.core_support._head_mover import move_head
from tests.core_support._support import initialize_without_base_kit

from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_core.cloud._archive import SnapshotError, digest, extract, pack
from cruxible_core.cloud.snapshot import (
    pack_local_world_snapshot,
    unpack_world_snapshot,
    verify_world_snapshot_archive,
)

ID = "inst_playbill_test"


def world(root: Path) -> str:
    instance, owner = initialize_without_base_kit(root, object_format="sha1")
    first = move_head(instance, owner, "first")
    move_head(instance, owner, "later")
    (root / "trust").mkdir()
    (root / "trust" / f"{ID}.json").write_bytes(
        canonical_bytes(instance.trust_root.model_dump(mode="json")) + b"\n"
    )
    (root / "instances").mkdir()
    instance.root.rename(root / "instances" / ID)
    return first


def test_roundtrip(tmp_path: Path) -> None:
    first = world(tmp_path)
    packed = pack_local_world_snapshot(tmp_path, ID, at=1)
    assert (
        packed.archive_bytes == pack_local_world_snapshot(tmp_path, ID, at=first[:12]).archive_bytes
    )
    verified = verify_world_snapshot_archive(
        packed.archive_bytes, expected_sha256=packed.archive_sha256
    )
    assert verified.manifest.target_generation.git_oid == first
    assert verified.manifest.referenced_cas_digests == [digest(b"first\n")]
    dest = tmp_path / "offline"
    unpacked = unpack_world_snapshot(packed.archive_bytes, dest)
    assert {p.name for p in (unpacked.instance_dir / "credentials").iterdir()} == {
        "daemon_ed25519.pub",
        "allowed_signers",
    }
    assert (
        json.loads((unpacked.instance_dir / "snapshot-import-receipt.json").read_bytes())[
            "target_generation"
        ]["sequence"]
        == 1
    )
    assert pack_local_world_snapshot(dest, ID).archive_bytes == packed.archive_bytes
    with pytest.raises(SnapshotError):
        unpack_world_snapshot(packed.archive_bytes, dest)


def test_journal_prefix_sha256(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_storage.test_journal_backends import _draft, _stream

    from cruxible_client.contracts.projection import AcceptedCoordinate
    from cruxible_core.exhaust import LocalJournalBackend, journal_payload_bytes

    instance, owner = initialize_without_base_kit(tmp_path)
    stream = _stream().model_copy(update={"instance_id": ID})
    runs = instance.root / "exhaust" / "procedure-runs"
    runs.mkdir(exist_ok=True)
    backend = LocalJournalBackend(runs)
    for label in ("one", "two"):
        move_head(instance, owner, label)
        instance.body_store().store(journal_payload_bytes({"label": label}))
        draft = _draft(label, stream=stream).model_copy(
            update={
                "accepted_coordinate": AcceptedCoordinate.from_internal(
                    instance.accepted_coordinate()
                )
            }
        )
        head = backend.read_head(stream, draft.partition_id)
        if label == "one":
            backend.activate_writer(
                stream, draft.partition_id, fencing_token="writer", expected_head=head
            )
        backend.append(draft, fencing_token="writer", expected_head=head)
    (tmp_path / "trust").mkdir()
    (tmp_path / "trust" / f"{ID}.json").write_bytes(
        canonical_bytes(instance.trust_root.model_dump(mode="json")) + b"\n"
    )
    (tmp_path / "instances").mkdir()
    instance.root.rename(tmp_path / "instances" / ID)
    packed = pack_local_world_snapshot(tmp_path, ID, at=1)
    manifest = packed.verified.manifest
    assert len(manifest.exhaust_segments) == 1 and manifest.exhaust_segments[0].last_seq == 1
    assert len(manifest.cas_objects) == 2
    out = unpack_world_snapshot(packed.archive_bytes, tmp_path / "restored")
    restored = LocalJournalBackend(out.instance_dir / "exhaust" / "procedure-runs")
    assert restored.read_head(stream, draft.partition_id).sequence == 1
    files = extract(packed.archive_bytes)
    path = manifest.exhaust_segments[0].path
    files[path] = files[path].replace(b'"record_count":1', b'"record_count":2')
    with pytest.raises(SnapshotError):
        verify_world_snapshot_archive(pack(files))

    # Alter a segment after the source replay has verified it. An export may
    # publish only the exact exhaust bytes the verifier just consumed.
    def corrupt_segment(members):
        members[path] = files[path]
        return pack(members)

    monkeypatch.setattr("cruxible_core.cloud.snapshot.pack", corrupt_segment)
    output = tmp_path / "corrupt-exhaust.tar.gz"
    with pytest.raises(SnapshotError, match="differs from verified members"):
        pack_local_world_snapshot(tmp_path, ID, at=1, out_path=output)
    assert not output.exists()


def test_tamper_and_no_residue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world(tmp_path)
    packed = pack_local_world_snapshot(tmp_path, ID)
    original = extract(packed.archive_bytes)
    dest = tmp_path / "empty"
    dest.mkdir()
    for path in ("ledger.bundle", "trust-root.json", packed.verified.manifest.cas_objects[0].path):
        with pytest.raises(SnapshotError):
            unpack_world_snapshot(pack({**original, path: b"invalid"}), dest)
        assert not any(dest.iterdir())
    with pytest.raises(SnapshotError):
        verify_world_snapshot_archive(packed.archive_bytes, expected_sha256=digest(b"bad"))
    with pytest.raises(SnapshotError):
        verify_world_snapshot_archive(pack({**original, "../outside": b"x"}))
    with monkeypatch.context() as ctx:
        ctx.setattr("cruxible_core.cloud._archive.check_secret", lambda *_: None)
        secret = pack({**original, "credentials/daemon_ed25519": b"x"})
        pem = pack({**original, "instance.json": b"-----BEGIN OPENSSH PRIVATE KEY-----"})
    for archive in (secret, pem):
        with pytest.raises(SnapshotError, match="Private key"):
            verify_world_snapshot_archive(archive)
    old = Path.write_bytes

    def fail(path: Path, data: bytes) -> int:
        if path.name == "snapshot-import-receipt.json":
            raise OSError()
        return old(path, data)

    monkeypatch.setattr(Path, "write_bytes", fail)
    with pytest.raises(SnapshotError):
        unpack_world_snapshot(packed.archive_bytes, dest)
    assert not any(dest.iterdir())


def test_confined_source_and_selectors(tmp_path: Path) -> None:
    world(tmp_path)
    inst = tmp_path / "instances" / ID
    (inst / "credentials").rename(tmp_path / "unavailable")
    zero = pack_local_world_snapshot(tmp_path, ID, at=0)
    target = zero.verified.manifest.target_generation
    assert not zero.verified.manifest.cas_objects
    for root in (target.generation_root, target.semantic_root):
        assert pack_local_world_snapshot(tmp_path, ID, at=root).archive_bytes == zero.archive_bytes
    for selector in (-1, 3, "not-a-selector"):
        with pytest.raises(SnapshotError):
            pack_local_world_snapshot(tmp_path, ID, at=selector)
    trust = tmp_path / "trust" / f"{ID}.json"
    trust.rename(tmp_path / "redirect")
    trust.symlink_to(tmp_path / "redirect")
    with pytest.raises(SnapshotError):
        pack_local_world_snapshot(tmp_path, ID)


def test_flattened_tree_bound() -> None:
    from cruxible_core.cloud._git import _check_tree_sizes

    trees = {b"leaf": (25000, []), b"parent": (0, [b"leaf", b"leaf"])}
    _check_tree_sizes(trees)
    with pytest.raises(SnapshotError, match="tree entries"):
        _check_tree_sizes({**trees, b"root": (1, [b"parent"])})


def test_git_inventory_inspects_individual_objects_including_history(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from unittest.mock import Mock

    from cruxible_core.cloud import _git

    repo = tmp_path / "inventory.git"
    _git.init(repo, "sha1")

    def commit(content: bytes, message: str, *parents: str) -> str:
        blob = _git.git(repo, "hash-object", "-w", "--stdin", data=content).strip()
        entry = b"100644 blob " + blob + b"\tfile\n"
        tree = _git.git(repo, "mktree", data=entry).decode().strip()
        oid = _git.git(repo, "commit-tree", tree, *parents, "-m", message).decode().strip()
        _git.git(repo, "update-ref", _git.MAIN, oid)
        return oid

    first = commit(b"old" * 4096, "first")
    second = commit(b"new" * 4096, "second", "-p", first)
    checked = []
    check = _git.check_secret
    output = _git._git_output
    batches = []

    @contextmanager
    def measured(repo, *args, **kwargs):
        with output(repo, *args, **kwargs) as stream:
            if args == ("cat-file", "--batch"):
                stream = Mock(wraps=stream)
                batches.append(stream)
            yield stream

    def inspect(path, data):
        checked.append((len(data), digest(data)))
        check(path, data)

    monkeypatch.setattr(_git, "check_secret", inspect)
    monkeypatch.setattr(_git, "_git_output", measured)
    _git._inventory(repo)
    assert len(batches) == 1
    assert all(0 <= call.args[0] <= 3 * 4096 for call in batches[0].read.call_args_list)
    assert len(checked) == 6  # Two commits, two trees and both versions of the blob.
    assert max(size for size, _ in checked) == 3 * 4096
    assert {digest(b"old" * 4096), digest(b"new" * 4096)} <= {key for _, key in checked}

    secret = commit(b"-----BEGIN OPENSSH PRIVATE KEY-----", "third", "-p", second)
    commit(b"clean", "fourth", "-p", secret)
    with pytest.raises(SnapshotError, match="Private key"):
        _git._inventory(repo)


def test_unsigned_successor(tmp_path: Path) -> None:
    """Matching file digests and an unchanged tree cannot replace a signature."""
    from cruxible_core.cloud import _git

    world(tmp_path)
    files = extract(pack_local_world_snapshot(tmp_path, ID, at=1).archive_bytes)
    repo = tmp_path / "edit.git"
    _git.unbundle(repo, "sha1", files["ledger.bundle"])
    genesis, head = _git.history(repo)
    tree = _git.git(repo, "rev-parse", head + "^{tree}").decode().strip()
    unsigned = _git.git(repo, "commit-tree", tree, "-p", genesis, "-m", "test").decode().strip()
    _git.git(repo, "update-ref", _git.MAIN, unsigned)
    data = _git.git(repo, "bundle", "create", "-", _git.MAIN)
    files["ledger.bundle"] = data
    manifest = json.loads(files["manifest.json"])
    manifest["ledger_bundle"].update(length=len(data), sha256=digest(data))
    manifest["target_generation"]["git_oid"] = unsigned
    files["manifest.json"] = canonical_bytes(manifest) + b"\n"
    with pytest.raises(SnapshotError):
        verify_world_snapshot_archive(pack(files))


def test_legitimate_credentials_path_and_custom_exported_at(tmp_path: Path) -> None:
    import sys

    src = tmp_path / "src"
    src.mkdir()
    instance, owner = initialize_without_base_kit(src, object_format="sha1")
    move_head(instance, owner, "tls.pem")
    (src / "trust").mkdir()
    (src / "trust" / f"{ID}.json").write_bytes(
        canonical_bytes(instance.trust_root.model_dump(mode="json")) + b"\n"
    )
    (src / "instances").mkdir()
    instance.root.rename(src / "instances" / ID)

    packed = pack_local_world_snapshot(src, ID, at=1)
    files = extract(packed.archive_bytes)
    manifest = json.loads(files["manifest.json"])
    manifest["exported_at"] = "2026-12-18T12:34:56Z"
    files["manifest.json"] = canonical_bytes(manifest) + b"\n"
    repacked = pack(files)
    verified = verify_world_snapshot_archive(repacked)
    assert verified.manifest.exported_at == "2026-12-18T12:34:56Z"

    manifest["exported_at"] = "not-a-timestamp"
    files["manifest.json"] = canonical_bytes(manifest) + b"\n"
    with pytest.raises(SnapshotError):
        verify_world_snapshot_archive(pack(files))

    if sys.platform == "darwin" and src.as_posix().startswith("/private/var/"):
        mac_root = Path("/" + src.as_posix().removeprefix("/private/"))
        packed_mac = pack_local_world_snapshot(mac_root, ID, at=1)
        assert packed_mac.archive_bytes == packed.archive_bytes


def test_conditional_mandate_replays_from_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_procedures.test_procedure_settlement_delivery import run_settle, settle_world

    instance, root, line = settle_world(tmp_path)
    state = run_settle(instance, root, line)
    assert state.status == "succeeded" and state.terminal_egress[0].settle_outcome == "settled"
    instance_id = instance.descriptor.instance_id
    accepted = instance.accepted_coordinate()
    (tmp_path / "trust").mkdir()
    (tmp_path / "trust" / f"{instance_id}.json").write_bytes(
        canonical_bytes(instance.trust_root.model_dump(mode="json")) + b"\n"
    )
    (tmp_path / "instances").mkdir()
    instance.root.rename(tmp_path / "instances" / instance_id)

    from cruxible_core.runtime.instance import PlaybillInstance

    builder = PlaybillInstance._accepted_query_facts
    requests = []

    def build(source, coordinate, **kwargs):
        history = source.accepted_history()
        assert history[-1].oid == coordinate.git_oid
        assert history[-1].generation_root.tagged == coordinate.generation_root
        requests.append((coordinate.git_oid, kwargs))
        return builder(source, coordinate, **kwargs)

    monkeypatch.setattr(PlaybillInstance, "_accepted_query_facts", staticmethod(build))
    packed = pack_local_world_snapshot(tmp_path, instance_id)
    assert requests
    packed_requests = list(requests)
    requests.clear()
    assert verify_world_snapshot_archive(packed.archive_bytes) == packed.verified
    assert requests == packed_requests
    assert packed.verified.manifest.target_generation.git_oid == accepted.git_oid
    assert packed.verified.manifest.target_generation.generation_root == accepted.generation_root


def test_one_genesis_walk_per_operation_without_serving_state(tmp_path, monkeypatch):
    from cruxible_core.cloud import snapshot
    from cruxible_core.derived.derived_state import SnapshotTree
    from cruxible_core.ledger import recovery

    first = world(tmp_path)
    genesis = snapshot.verify_genesis
    successor = recovery._verify_successor
    calls = []

    def verify_genesis(ledger, oid, **kwargs):
        calls.append("genesis")
        return genesis(ledger, oid, **kwargs)

    def unexpected(*args, **kwargs):
        pytest.fail("offline replay attempted a serving repair or a full tree scan")

    def verify_successor(ledger, oid, **kwargs):
        calls.append(oid)
        # A sealed parent and the exact Git delta suffice, even when checking
        # predecessor receipts and derived cards. No history of forks survives.
        with monkeypatch.context() as patch:
            for name in ("__iter__", "items", "values"):
                patch.setattr(SnapshotTree, name, unexpected)
            previous = kwargs["window"]
            result = successor(ledger, oid, **kwargs)
            assert result.tree.edits_from(previous.tree) is None
            return result

    monkeypatch.setattr(snapshot, "verify_genesis", verify_genesis)
    monkeypatch.setattr(recovery, "_verify_successor", verify_successor)
    monkeypatch.setattr(recovery, "_projection_for_head", unexpected)
    monkeypatch.setattr(recovery.ProjectionAssembler, "assemble", unexpected)
    monkeypatch.setattr(recovery, "_collect_unaccepted", unexpected)
    monkeypatch.setattr(recovery, "_repair_serving", unexpected)
    monkeypatch.setattr(snapshot._Bodies, "flush_cited", unexpected)
    packed = pack_local_world_snapshot(tmp_path, ID)
    walk = ["genesis", first, packed.verified.manifest.target_generation.git_oid]
    assert calls == walk
    calls.clear()
    assert verify_world_snapshot_archive(packed.archive_bytes) == packed.verified
    assert calls == walk


@pytest.mark.parametrize("member", ["manifest.json", "ledger.bundle", "body", "extra", "gzip"])
def test_packer_checks_every_emitted_member_before_publication(tmp_path, monkeypatch, member):
    from cruxible_core.cloud import snapshot
    from cruxible_core.cloud._archive import cas_path

    world(tmp_path)
    output = tmp_path / "export.tar.gz"

    def faulty_writer(files):
        if member == "gzip":
            return pack(files)[:-4]
        if member == "manifest.json":
            # A valid, canonical timestamp replacement is allowed on import,
            # but a packer must return exactly the metadata it just verified.
            manifest = json.loads(files[member])
            manifest["exported_at"] = "2026-12-18T12:34:56Z"
            files[member] = canonical_bytes(manifest) + b"\n"
        elif member == "extra":
            files[cas_path(digest(b"extra"))] = b"extra"
        elif member == "body":
            files[cas_path(digest(b"first\n"))] = b"wrong"
        else:
            files[member] += b"wrong"
        return pack(files)

    monkeypatch.setattr(snapshot, "pack", faulty_writer)
    with pytest.raises(SnapshotError):
        pack_local_world_snapshot(tmp_path, ID, out_path=output)
    assert not output.exists()


def test_generation_notes_are_one_exact_batch_per_export(tmp_path, monkeypatch):
    from cruxible_core.cloud import _git
    from cruxible_core.ledger.git import GitLedger

    world(tmp_path)
    source = GitLedger(
        tmp_path / "instances" / ID / "ledger.git",
        signing_key_path=tmp_path / "absent",
        allowed_signers_path=tmp_path / "absent",
    )
    history = source.main_history()
    git = _git.git
    batches = []

    def counted(repo, *args, **kwargs):
        if "hash-object" in args:
            batches.append(kwargs["data"].decode().splitlines())
        return git(repo, *args, **kwargs)

    monkeypatch.setattr(_git, "git", counted)
    for sequence in (1, 2):
        prefix = history[: sequence + 1]
        packed = pack_local_world_snapshot(tmp_path, ID, at=sequence)
        expected = {oid: source.read_generation_note(oid) for oid in prefix}
        assert batches == [sorted(oid for oid, note in expected.items() if note is not None)]
        batches.clear()
        files = extract(packed.archive_bytes)
        restored = _git.unbundle(
            tmp_path / f"prefix-{sequence}.git", "sha1", files["ledger.bundle"]
        )
        assert {oid: restored.read_generation_note(oid) for oid in prefix} == expected
