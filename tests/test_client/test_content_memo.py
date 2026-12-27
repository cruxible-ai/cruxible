"""Pure artifact parses run once per exact content; digests of sealed artifacts once per object."""

from __future__ import annotations

import copy
import gc
import pickle
import weakref

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError

from cruxible_client.contracts import claim_types
from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.canonical import ArtifactDigest, typed_digest
from cruxible_client.contracts.claim_types import (
    ClaimType,
    ClaimTypeFormatError,
    claim_type_digest,
    claim_type_path,
    parse_claim_type,
    render_claim_type,
)
from cruxible_client.contracts.content_memo import (
    FrozenDict,
    FrozenList,
    ParseMemo,
    ValueMemo,
    artifact_request,
    is_sealed,
    request_derive,
    seal,
    sealed_derive,
    sealed_memo,
)
from cruxible_client.contracts.subjects import (
    SubjectShell,
    parse_subject,
    render_subject,
    subject_digest,
    subject_path,
)
from tests.support.claim_types import claim_type_changes
from tests.test_procedures.test_procedure_proposal_delivery import _claim_type


def _shell(subject_id: str) -> SubjectShell:
    return SubjectShell(
        identity=ArtifactIdentity(kind="Subject", name=f"memo.kind/{subject_id}"),
        subject_kind="memo.kind",
        subject_id=subject_id,
    )


def test_a_parse_runs_once_per_exact_bytes_and_a_refusal_is_never_kept(monkeypatch):
    parsed = []
    real = claim_types._parse_claim_type

    def counted(content, *, path):  # type: ignore[no-untyped-def]
        parsed.append(path)
        return real(content, path=path)

    monkeypatch.setattr(claim_types, "_parse_claim_type", counted)
    claim_types._CLAIM_TYPE_PARSES.clear()
    value = _claim_type("memo.contract-1")
    path = claim_type_path(value.predicate)
    content = render_claim_type(value)
    first = parse_claim_type(content, path=path)
    again = parse_claim_type(bytes(bytearray(content)), path=path)
    # Every caller gets the one sealed parse; it cannot change, at any depth.
    assert first == value == again and again is first and parsed == [path]
    assert is_sealed(first) and is_sealed(first.value)
    with pytest.raises(ValidationError):
        first.identity.name = "poisoned"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        first.value.max_len = 12  # type: ignore[misc]
    assert parse_claim_type(content, path=path) == value
    # A different path is a different parse (and still refuses as before).
    with pytest.raises(ClaimTypeFormatError):
        parse_claim_type(content, path="claim-types/other.json")
    with pytest.raises(ClaimTypeFormatError):
        parse_claim_type(content, path="claim-types/other.json")
    assert parsed == [path, "claim-types/other.json", "claim-types/other.json"]
    # The digest of the remembered value is the one computed afresh.
    assert claim_type_digest(again) == claim_type_digest(value)


def _fresh_digest(value: ClaimType) -> ArtifactDigest:
    """The ClaimType digest computed from its content, bypassing any memo."""

    return typed_digest(ArtifactDigest, "playbill-envelope-v1", value.model_dump(mode="json"))


def test_a_sealed_digest_is_computed_once_and_equals_the_fresh_one(monkeypatch):
    calls = []
    real = _fresh_digest
    hashed = claim_types.typed_digest

    def counted(kind, domain, payload):  # type: ignore[no-untyped-def]
        calls.append(payload)
        return hashed(kind, domain, payload)

    monkeypatch.setattr(claim_types, "typed_digest", counted)
    claim_types._CLAIM_TYPE_PARSES.clear()
    value = _claim_type("memo.contract-2")
    path = claim_type_path(value.predicate)
    sealed = parse_claim_type(render_claim_type(value), path=path)
    digests = {claim_type_digest(sealed) for _ in range(5)}
    assert digests == {real(value)} and len(calls) == 1
    # An unsealed object with the same content digests the same, afresh each time.
    assert claim_type_digest(value) == claim_type_digest(value) == real(value)
    assert len(calls) == 3


def test_copies_of_a_sealed_artifact_are_never_served_its_digest():
    claim_types._CLAIM_TYPE_PARSES.clear()
    from cruxible_client.contracts.shapes import parse_type

    value = _claim_type("memo.contract-3").model_copy(
        update={"value": parse_type("variant{one: test.one@1}")}
    )
    sealed = parse_claim_type(render_claim_type(value), path=claim_type_path(value.predicate))
    digest = claim_type_digest(sealed)
    # model_copy with an update: a new, unsealed object digests its own content.
    changed = sealed.model_copy(update=claim_type_changes(value_type={"type": "integer"}))
    assert not is_sealed(changed)
    assert claim_type_digest(changed) != digest
    assert claim_type_digest(changed) == _fresh_digest(changed)
    # A deep copy or an unpickled copy is plain and mutable again, never sealed;
    # changing it changes its digest and never the sealed original's.
    for duplicate in (copy.deepcopy(sealed), pickle.loads(pickle.dumps(sealed))):
        assert not is_sealed(duplicate) and duplicate == sealed
        assert type(duplicate.value.arms) is dict
        duplicate.value.arms["two"] = duplicate.value.arms["one"]
        assert claim_type_digest(duplicate) == _fresh_digest(duplicate) != digest
    assert claim_type_digest(sealed) == digest
    assert _fresh_digest(sealed) == digest
    # A shallow copy of a sealed container is the caller's own plain container.
    assert type(copy.copy(sealed.value.arms)) is dict
    assert type(dict(sealed.value.arms)) is dict  # type: ignore[arg-type]


class _Leaf(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    tags: list[str]
    meta: dict[str, object]


class _Loose(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str


class _Root(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    leaves: tuple[_Leaf, ...]
    loose: _Loose | None = None


def test_sealing_is_deep_and_all_or_nothing():
    root = _Root(leaves=(_Leaf(tags=["a"], meta={"k": [1, {"z": 2}]}),))
    assert seal(root) and is_sealed(root) and is_sealed(root.leaves[0])
    leaf = root.leaves[0]
    assert isinstance(leaf.tags, FrozenList) and isinstance(leaf.meta["k"], FrozenList)
    nested = leaf.meta["k"][1]  # type: ignore[index]
    with pytest.raises(TypeError):
        nested["z"] = 3
    with pytest.raises(TypeError):
        leaf.tags.append("b")
    # The dumps of a sealed model are the caller's own plain values.
    dumped = root.model_dump(mode="json")
    dumped["leaves"][0]["meta"]["k"].append(3)
    assert root.model_dump(mode="json")["leaves"][0]["meta"] == {"k": [1, {"z": 2}]}
    # One mutable (non-frozen) model anywhere in the tree: nothing changes at all.
    mixed = _Root(leaves=(_Leaf(tags=["a"], meta={}),), loose=_Loose(note="n"))
    assert not seal(mixed)
    assert not is_sealed(mixed) and not is_sealed(mixed.leaves[0])
    assert type(mixed.leaves[0].tags) is list and type(mixed.leaves[0].meta) is dict


def test_a_sealed_memo_is_bounded_by_the_lives_of_its_objects():
    @sealed_memo
    def tag_count(value: _Root) -> int:
        return sum(len(leaf.tags) for leaf in value.leaves)

    roots = [_Root(leaves=(_Leaf(tags=["a"] * n, meta={}),)) for n in range(50)]
    for root in roots:
        seal(root)
    assert [tag_count(root) for root in roots] == list(range(50))

    our_keys = {id(root) for root in roots} | {id(root.leaves[0]) for root in roots}
    assert len(our_keys) == 100
    assert all(is_sealed(root) and is_sealed(root.leaves[0]) for root in roots)

    # Drive the assertion off weakref callbacks on our own objects, not off
    # refcount timing: a callback fires exactly when CPython actually frees
    # the object, whether that happens on `del` or only once gc.collect()
    # breaks a cycle, so there is nothing to race.
    released: set[int] = set()
    watchers = [
        weakref.ref(obj, lambda _ref, key=key: released.add(key))
        for root in roots
        for key, obj in ((id(root), root), (id(root.leaves[0]), root.leaves[0]))
    ]
    del roots, root
    gc.collect()
    assert released == our_keys
    assert watchers  # keep the weakrefs themselves alive until after the asserts
    assert all(watcher() is None for watcher in watchers)


def test_sealing_a_claim_needs_no_registry_or_eager_derivation_dicts():
    from cruxible_client.contracts import content_memo
    from cruxible_client.contracts.claims import ClaimArtifact, claim_statement_digest, render_claim
    from tests.test_claims.test_claims import _claim

    def models(value):
        if isinstance(value, BaseModel):
            yield value
            for item in value.__dict__.values():
                yield from models(item)
        elif isinstance(value, (tuple, list)):
            for item in value:
                yield from models(item)
        elif isinstance(value, dict):
            for item in value.values():
                yield from models(item)

    # Parse fresh copies of even the fixture's shared defaults.
    raw = render_claim(
        _claim(
            claim_id="CLM-" + "a" * 32,
            capture_digest="sha256:" + "b" * 64,
            source_digest="sha256:" + "c" * 64,
            source_length=12,
        )
    )
    claim = ClaimArtifact.model_validate_json(raw)
    assert seal(claim)
    tree = list(models(claim))
    assert len(tree) > 10
    assert all(is_sealed(model) and model.__dict__.derived is None for model in tree)
    assert all(not weakref.getweakrefs(model) for model in tree)
    assert not hasattr(content_memo, "_SEALED")
    digest = claim_statement_digest(claim.statement)
    assert claim_statement_digest(claim.statement) is digest
    assert [model for model in tree if model.__dict__.derived is not None] == [claim.statement]
    refs = [weakref.ref(model) for model in tree]
    del tree, claim
    gc.collect()
    assert all(ref() is None for ref in refs)


def test_nested_seal_preserves_fields_equality_and_hash_but_never_travels_to_copies():
    from cruxible_client.contracts.canonical import model_canonical_bytes
    from cruxible_client.contracts.content_memo import reset_sealed_derivations

    @sealed_memo
    def marker(value):
        return object()

    subject = _shell("seal")
    value = subject.identity
    expected = value.model_dump()
    digest = model_canonical_bytes(value)
    original_hash = hash(value)
    assert seal(subject)
    first = marker(value)
    keyed = sealed_derive(value, ("test.keyed", 1), object)
    assert marker(value) is first
    assert sealed_derive(value, ("test.keyed", 1), object) is keyed
    assert value.model_dump() == expected and model_canonical_bytes(value) == digest
    assert vars(value) == expected and hash(value) == original_hash
    assert value == ArtifactIdentity.model_validate(expected)
    with pytest.raises(ValidationError, match="extra_forbidden"):
        ArtifactIdentity.model_validate({**expected, "derived": {}})
    for duplicate in (
        copy.copy(value),
        copy.deepcopy(value),
        value.model_copy(),
        value.model_copy(deep=True),
        pickle.loads(pickle.dumps(value)),
    ):
        assert duplicate == value and not is_sealed(duplicate)
        assert marker(duplicate) is not first and marker(duplicate) is not marker(duplicate)
        assert sealed_derive(duplicate, ("test.keyed", 1), object) is not keyed
    reset_sealed_derivations({"test.keyed"})
    assert marker(value) is first
    assert sealed_derive(value, ("test.keyed", 1), object) is not keyed


def test_digests_follow_the_current_content_of_shallowly_frozen_models():
    """Review F-001: a nested container changed in place changes the digest.

    Frozen models are frozen only shallowly (``ClaimType.literal_schema`` is a
    dict), so no digest is remembered for an unsealed model object: each digest
    is computed from the content the model holds when asked, and equal content
    in distinct objects digests the same. Only a sealed (deeply immutable)
    object has its digest remembered.
    """

    from cruxible_client.contracts.shapes import parse_type

    value = _claim_type("memo.contract-1").model_copy(
        update={"value": parse_type("variant{one: test.one@1}")}
    )
    before = claim_type_digest(value)
    value.value.arms["two"] = value.value.arms["one"]
    after = claim_type_digest(value)
    assert after != before
    assert after == _fresh_digest(value)
    shell = parse_subject(render_subject(_shell("a")), path=subject_path("memo.kind", "a"))
    assert subject_digest(shell) == subject_digest(_shell("a"))


def test_the_genesis_digest_memo_is_keyed_by_the_identity_strings():
    from cruxible_core.exhaust import records
    from cruxible_core.exhaust.records import (
        PROCEDURE_EXHAUST_JOURNAL_FAMILY,
        JournalStreamIdentityV1,
        journal_genesis_digest,
    )

    stream = JournalStreamIdentityV1(
        instance_id="memo-instance",
        journal_family=PROCEDURE_EXHAUST_JOURNAL_FAMILY,
        stream_id="memo",
    )
    first = journal_genesis_digest(stream, "p-1")
    assert first == records._journal_genesis_digest(stream, "p-1")
    other = stream.model_copy(update={"stream_id": "memo-other"})
    assert journal_genesis_digest(other, "p-1") == records._journal_genesis_digest(other, "p-1")
    assert journal_genesis_digest(other, "p-1") != first
    assert all(isinstance(part, str) for key in records._GENESIS_DIGESTS._entries for part in key)


def test_memos_are_bounded():
    parses: ParseMemo[int] = ParseMemo(capacity=2, max_bytes=1 << 20)
    for number in range(5):
        parses.parse(str(number).encode(), "p", None, lambda number=number: number)
    assert len(parses._entries) == 2
    small: ParseMemo[int] = ParseMemo(capacity=10, max_bytes=256)
    small.parse(b"x" * 64, "p", None, lambda: 1)
    assert not small._entries  # one entry may never take a sixteenth of the budget
    values: ValueMemo[int] = ValueMemo(capacity=2)
    for number in range(4):
        values.derive(("k", number), lambda number=number: number)
    assert len(values._entries) == 2
    assert values.derive(["unhashable"], lambda: 7) == 7


def test_concurrent_misses_and_their_requests_share_the_published_parse():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    memo = ParseMemo(capacity=2, max_bytes=1 << 20)
    both_parsing = Barrier(2, timeout=10)

    def build():
        both_parsing.wait()
        return _Leaf(tags=["shared"], meta={})

    def read():
        with artifact_request():
            value = memo.parse(b"body", "path", None, build)
            assert memo.parse(b"body", "path", None, build) is value
            return value

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(read), pool.submit(read)
        assert first.result() is second.result() is memo.parse(b"body", "path", None, build)


@pytest.mark.parametrize("surplus", ["entries", "bytes"])
def test_a_recent_working_set_can_warm_after_an_unrelated_scan(surplus):
    # Hit both limits independently. A single cold slot would discard each of
    # the new, related parses as soon as its neighbour arrived.
    memo = ParseMemo(
        capacity=16 if surplus == "entries" else 64,
        max_bytes=1 << 20,
        scan_resistant=True,
    )

    def read(i):
        raw = str(i).zfill(4).encode()
        return memo.parse(raw, "path", None, lambda: _Leaf(tags=[str(i)], meta={}))

    read(0)
    if surplus == "bytes":
        memo._max_bytes = 16 * memo._bytes
    for i in range(1, 16):
        read(i)
    recent = [read(i) for i in range(16, 20)]
    for i, value in enumerate(recent, 16):
        assert read(i) is value
    assert len(memo._entries) == 16 and memo._bytes <= memo._max_bytes
    memo.clear()
    assert not memo._entries and not memo._window and memo._window_bytes == 0


def test_a_byte_limited_scan_reuses_most_of_the_resident_set():
    # Size the budget from one real entry. The scan is a quarter larger than
    # the budget and never repeats a key within a pass.
    memo = ParseMemo(capacity=256, max_bytes=1 << 20, scan_resistant=True)
    parses = 0

    def build():
        nonlocal parses
        parses += 1
        return _Leaf(tags=[], meta={})

    memo.parse(b"0000", "path", None, build)
    memo = ParseMemo(capacity=256, max_bytes=64 * memo._bytes, scan_resistant=True)
    for attempt in range(2):
        parses = 0
        for i in range(80):
            memo.parse(str(i).zfill(4).encode(), "path", None, build)
        assert len(memo._entries) == 64
        if attempt == 0:
            assert parses == 80
        else:
            # Sixteen misses are unavoidable. At least seven eighths of
            # resident entries must survive long enough for a second use.
            assert 16 <= parses <= 24


def test_native_contracts_are_frozen_so_procedures_can_be_sealed():
    from cruxible_client.contracts.shapes import Contract

    contract = Contract.model_validate(
        {"name": "test.sealed", "version": 1, "fields": {"name": "string"}}
    )
    assert seal(contract) and isinstance(contract.fields, FrozenDict)
    with pytest.raises(TypeError):
        contract.fields.clear()
    with pytest.raises(ValidationError):
        contract.fields["name"].optional = True


def test_a_keyed_derivation_is_remembered_per_sealed_object_and_key():
    calls = []

    def derive(label: str) -> str:
        calls.append(label)
        return label.upper()

    sealed = _Leaf(tags=["a"], meta={})
    assert seal(sealed)
    first = sealed_derive(sealed, ("test.keyed", "x"), lambda: derive("x"))
    again = sealed_derive(sealed, ("test.keyed", "x"), lambda: derive("x"))
    other = sealed_derive(sealed, ("test.keyed", "y"), lambda: derive("y"))
    assert (first, again, other) == ("X", "X", "Y") and calls == ["x", "y"]
    # An unsealed object, or a copy of a sealed one, derives afresh every time.
    plain = _Leaf(tags=["a"], meta={})
    copied = sealed.model_copy()
    for value in (plain, plain, copied):
        sealed_derive(value, ("test.keyed", "x"), lambda: derive("x"))
    assert calls == ["x", "y", "x", "x", "x"]


def test_a_sealed_model_is_encoded_once_and_a_copy_afresh(monkeypatch):
    from cruxible_client.contracts import canonical

    encoded = []
    real = canonical.canonical_bytes

    def counted(value):  # type: ignore[no-untyped-def]
        encoded.append(value)
        return real(value)

    monkeypatch.setattr(canonical, "canonical_bytes", counted)
    sealed = _Leaf(tags=["é", "b"], meta={"k": [1, None]})
    assert seal(sealed)
    expected = real(sealed.model_dump(mode="json"))
    assert {canonical.model_canonical_bytes(sealed) for _ in range(3)} == {expected}
    assert len(encoded) == 1
    copied = sealed.model_copy(update={"tags": ["c"]})
    assert canonical.model_canonical_bytes(copied) == real(copied.model_dump(mode="json"))
    assert len(encoded) == 2


def test_composed_digests_and_cheap_comparisons_equal_the_canonical_ones():
    from cruxible_client.contracts.candidates import (
        DependencyProofReference,
        dependency_proof_order,
    )
    from cruxible_client.contracts.canonical import (
        canonical_bytes,
        canonical_digest,
        canonical_equal,
        canonical_list_bytes,
        canonical_list_digest,
        composed_canonical_digest,
    )
    from cruxible_client.contracts.errors import CanonicalEncodingError

    items = [{"b": "é", "a": [1, "x", None]}, {"z": True}, {}]
    payload = {"sequence": 3, "alpha": "ç", "nested": {"y": [False, None]}}
    encoded = [canonical_bytes(item) for item in items]
    assert canonical_list_digest("dom-é", "members", encoded) == canonical_digest(
        "dom-é", {"members": items}
    )
    assert composed_canonical_digest(
        "d",
        payload,
        {
            "members": canonical_list_bytes(encoded),
            "law_evidence": canonical_list_bytes([]),
            "whole": canonical_bytes(items[0]),
        },
    ) == canonical_digest("d", {**payload, "members": items, "law_evidence": [], "whole": items[0]})
    with pytest.raises(CanonicalEncodingError):
        canonical_list_digest("d", "tag", encoded)
    with pytest.raises(CanonicalEncodingError):
        composed_canonical_digest("d", {"members": 1}, {"members": canonical_list_bytes(encoded)})
    for path in ("claims/ab/CLM-1.json", "subjects/kïnd/é.json"):
        reference = DependencyProofReference(
            source_path=path,
            source_artifact_digest="sha256:" + "1" * 64,
            target_path="claim-types/x.json",
            target_artifact_digest="sha256:" + "2" * 64,
            pin_role="claim-type",
        )
        assert dependency_proof_order(reference) == canonical_bytes(
            reference.model_dump(mode="json")
        )
    for left, right in (
        ({"a": "x", "b": [1, None]}, {"a": "x", "b": [1, None]}),
        ({"a": 1}, {"a": True}),
        ({"a": "é"}, {"a": "é"}),
        ({"a": "x"}, {"a": "y"}),
        (FrozenDict({"a": FrozenList(["x"])}), {"a": ["x"]}),
    ):
        assert canonical_equal(left, right) is (canonical_bytes(left) == canonical_bytes(right))


def test_a_memo_of_few_large_records_may_keep_an_entry_over_a_sixteenth():
    large: ParseMemo[_Leaf] = ParseMemo(capacity=2, max_bytes=4096, max_entry_bytes=2048)
    content = b"y" * 300
    first = large.parse(content, "p", None, lambda: _Leaf(tags=["a"], meta={}))
    assert large.parse(content, "p", None, lambda: _Leaf(tags=["b"], meta={})) is first
    assert is_sealed(first)
    small: ParseMemo[_Leaf] = ParseMemo(capacity=2, max_bytes=4096)
    small.parse(content, "p", None, lambda: _Leaf(tags=["a"], meta={}))
    assert not small._entries


def test_a_member_file_digest_is_taken_once_per_exact_bytes(monkeypatch):
    import hashlib

    from cruxible_client.contracts import canonical

    hashed: list[bytes] = []
    real = hashlib.sha256

    def counted(content=b""):  # type: ignore[no-untyped-def]
        hashed.append(bytes(content))
        return real(content)

    monkeypatch.setattr(canonical.hashlib, "sha256", counted)
    canonical._FILE_DIGESTS.clear()
    content = b'{"member": "first"}\n'
    first = canonical.file_digest(content)
    # The same object, and equal bytes read back elsewhere, reuse the one digest.
    assert canonical.file_digest(content) is first
    assert canonical.file_digest(bytes(bytearray(content))) is first
    assert first.value == real(content).hexdigest() and hashed == [content]

    class Tricky(bytes):
        pass

    # A bytes subclass is never kept: it is hashed afresh every time.
    canonical.file_digest(Tricky(content))
    canonical.file_digest(Tricky(content))
    assert len(hashed) == 3
    assert canonical.file_digest(b"other").value == real(b"other").hexdigest()
    canonical._FILE_DIGESTS.clear()


def test_claim_type_derived_rules_and_digests_are_taken_once_per_sealed_claim_type(
    monkeypatch,
):
    from cruxible_client.contracts import claim_verdicts

    claim_types._CLAIM_TYPE_PARSES.clear()
    value = _claim_type("memo.contract-4")
    sealed = parse_claim_type(render_claim_type(value), path=claim_type_path(value.predicate))
    digest = claim_type_digest(sealed).tagged
    hashed: list[str] = []
    real = claim_verdicts.typed_digest

    def counted(kind, domain, payload):  # type: ignore[no-untyped-def]
        hashed.append(domain)
        return real(kind, domain, payload)

    monkeypatch.setattr(claim_verdicts, "typed_digest", counted)
    rules = [
        claim_verdicts.claim_adjudication_rule(sealed, claim_type_digest=digest) for _ in range(3)
    ]
    assert rules[0] is rules[1] is rules[2] and is_sealed(rules[0])
    digests = {claim_verdicts.claim_adjudication_rule_digest(rule) for rule in rules}
    assert len(digests) == 1 and len(hashed) == 2  # the policy digest, then the rule's
    # Another argument is another rule; an unsealed ClaimType compiles afresh, equal.
    other = claim_verdicts.claim_adjudication_rule(
        sealed, claim_type_digest=digest, origin_supports=True
    )
    assert other is not rules[0] and other.origin_supports and not rules[0].origin_supports
    fresh = claim_verdicts.claim_adjudication_rule(value, claim_type_digest=digest)
    assert fresh == rules[0] and fresh is not rules[0]


class _Stamped(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: str
    meta: dict[str, object]


class _Stamp(_Stamped):
    extra: str = "x"


class _Holder(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    tag: str = "holder"
    one: _Stamped
    many: tuple[_Stamped, ...]
    maybe: _Stamped | None = None
    plain: dict[str, str]


def test_a_model_holding_sealed_models_composes_their_encodings(monkeypatch):
    import warnings

    from cruxible_client.contracts import canonical

    first = _Stamped(name="é", meta={"z": [1, None], "a": "b"})
    second = _Stamped(name="b", meta={})
    assert seal(first) and seal(second)
    holder = _Holder(one=first, many=(first, second), plain={"k": "v"})
    expected = canonical.canonical_bytes(holder.model_dump(mode="json"))
    assert canonical.model_canonical_bytes(first)  # remembered on the sealed member
    encoded: list[object] = []
    real = canonical.canonical_bytes
    monkeypatch.setattr(
        canonical, "canonical_bytes", lambda value: encoded.append(value) or real(value)
    )
    # The unsealed holder is composed: only its new member is encoded, never the
    # remembered one, and the bytes are exactly the whole dump's.
    assert canonical.model_canonical_bytes(holder) == expected
    assert len(encoded) == 1 and encoded[0] == second.model_dump(mode="json")
    # A subclass is dumped as its declared class, so it is never composed.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        subclassed = _Stamp(name="q", meta={})
        assert seal(subclassed)
        other = _Holder(one=subclassed, many=(first,), plain={})
        assert canonical.model_canonical_bytes(other) == real(other.model_dump(mode="json"))


def test_the_direct_encoder_writes_exactly_the_normalizing_encoders_bytes():
    import random

    from cruxible_client.contracts import canonical
    from cruxible_client.contracts.errors import CanonicalEncodingError
    from cruxible_client.contracts.primitives import canonical_json, pretty_json

    def outcome(encode, value):  # type: ignore[no-untyped-def]
        try:
            return encode(value)
        except CanonicalEncodingError as exc:
            return (type(exc), str(exc))

    def normalizing(value):  # type: ignore[no-untyped-def]
        return canonical_json(canonical.normalize_canonical(value)).encode("utf-8")

    def normalizing_pretty(value):  # type: ignore[no-untyped-def]
        return pretty_json(canonical.normalize_canonical(value)).encode("utf-8") + b"\n"

    # NFC and decomposed spellings (which collide as keys), surrogates, escapes,
    # astral characters, big integers, bools, sealed containers, and refusals.
    strings = ["", "a", "é", "é", "Å", "\ud800", "x\udfffy", "😀", '\x00\n"\\', "ß"]
    scalars: list[object] = [*strings, 0, -5, 10**30, True, False, None]
    random_values = random.Random(1015)

    def value(depth: int = 0) -> object:
        roll = random_values.random()
        if depth > 3 or roll < 0.3:
            return random_values.choice(scalars)
        if roll < 0.6:
            return [value(depth + 1) for _ in range(random_values.randint(0, 4))]
        return {
            random_values.choice(strings): value(depth + 1)
            for _ in range(random_values.randint(0, 4))
        }

    fixed: list[object] = [
        1.5,
        b"x",
        (1, 2),
        {1: "x"},
        FrozenDict({"b": FrozenList([1, "é"]), "a": None}),
        {"é": 1, "é": 2},
    ]
    for item in [*fixed, *(value() for _ in range(5000))]:
        assert outcome(canonical.canonical_bytes, item) == outcome(normalizing, item)
        assert outcome(canonical.pretty_canonical_bytes, item) == outcome(normalizing_pretty, item)


@pytest.mark.parametrize("shape", ["lists", "dicts", "mixed"])
def test_deeply_nested_values_encode_and_refuse_exactly_as_the_normalizing_encoder(shape):
    """The direct encoder's readiness check (and ``canonical_equal``'s identity
    check) hand any value nested past ``_DIRECT_DEPTH`` to the normalizing path:
    on every supported Python, a value the original accepts gets its exact
    bytes, and one too deep for the original still raises RecursionError."""

    import sys

    from cruxible_client.contracts import canonical
    from cruxible_client.contracts.primitives import canonical_json, pretty_json

    def nested(depth: int) -> object:
        value: object = 1
        for level in range(depth):
            if shape == "lists" or (shape == "mixed" and level % 2):
                value = [value]
            else:
                value = {"k": value}
        return value

    def outcome(encode, value):  # type: ignore[no-untyped-def]
        try:
            return encode(value)
        except RecursionError:
            return RecursionError

    encoders = (
        (
            canonical.canonical_bytes,
            lambda value: canonical_json(canonical.normalize_canonical(value)).encode("utf-8"),
        ),
        (
            canonical.pretty_canonical_bytes,
            lambda value: pretty_json(canonical.normalize_canonical(value)).encode("utf-8") + b"\n",
        ),
    )
    limit = sys.getrecursionlimit()
    threshold = canonical._DIRECT_DEPTH
    # Within the threshold the direct path stands; past it the original path
    # decides, so every outcome (bytes or RecursionError) is the original's on
    # the running Python. 600 is the reviewer's case: refused on 3.11.
    assert canonical._canonical_ready(nested(threshold)) is True
    assert canonical._canonical_ready(nested(threshold + 1)) is False
    accepted = 0
    for depth in (threshold - 1, threshold, threshold + 1, limit // 4, 400, 600, 2 * limit):
        value = nested(depth)
        for encode, original in encoders:
            expected = outcome(original, value)
            accepted += expected is not RecursionError
            assert outcome(encode, value) == expected, (depth, encode.__name__)
        old = encoders[0][1]
        for other in (nested(depth), nested(depth - 1)):
            pair = (value, other)
            equal = outcome(lambda both: canonical.canonical_equal(*both), pair)
            same = outcome(lambda both: old(both[0]) == old(both[1]), pair)
            assert equal == same, depth
    assert accepted >= 2


@pytest.mark.parametrize("sealed", [True, False])
def test_request_carrier_outlives_lru_eviction_and_keeps_detached_values_independent(sealed):
    memo = ParseMemo(capacity=1, max_bytes=1)
    calls = []

    def parsed(body):
        calls.append(body)
        return _Leaf(tags=[body.decode()], meta={}) if sealed else _Loose(note=body.decode())

    with artifact_request():
        first = memo.parse(b"first", "a", "codec", lambda: parsed(b"first"))
        memo.parse(b"second", "b", "codec", lambda: parsed(b"second"))
        memo.clear()  # process eviction cannot evict what the request owns
        with artifact_request():
            again = memo.parse(b"first", "a", "codec", lambda: parsed(b"first"))
        assert first == again
        assert (first is again) is sealed
        if not sealed:
            again.note = "changed"
            assert memo.parse(b"first", "a", "codec", lambda: parsed(b"first")).note == "first"
        assert calls == [b"first", b"second"]
    # Oversized entries were never retained process-wide; a new request is cold.
    with artifact_request():
        assert memo.parse(b"first", "a", "codec", lambda: parsed(b"first")) == first
    assert calls == [b"first", b"second", b"first"]


def test_request_carrier_bounds_parse_bytes_and_suspends_cleanly(monkeypatch):
    import contextvars
    import threading

    from cruxible_client.contracts import content_memo

    monkeypatch.setattr(content_memo, "_REQUEST_CARRIER_MAX_PARSE_BYTES", 200)
    memo = ParseMemo(capacity=1, max_bytes=1)
    calls = []

    def parsed(body):
        calls.append(body)
        return _Leaf(tags=[body.decode()], meta={})

    with artifact_request():
        # One oversized artifact exceeding the carrier byte cap stays pinned even
        # across intervening small parses in the same request.
        big_body = b"x" * 100
        big = memo.parse(big_body, "big", "codec", lambda: parsed(big_body))
        small_body = b"s"
        small = memo.parse(small_body, "small", "codec", lambda: parsed(small_body))
        assert memo.parse(big_body, "big", "codec", lambda: parsed(big_body)) is big
        assert memo.parse(small_body, "small", "codec", lambda: parsed(small_body)) is small
        assert len(calls) == 2

        # A second oversized artifact replaces the first instead of growing unboundedly.
        big2_body = b"y" * 100
        big2 = memo.parse(big2_body, "big2", "codec", lambda: parsed(big2_body))
        assert memo.parse(big2_body, "big2", "codec", lambda: parsed(big2_body)) is big2

        # Ordinary parses above the byte cap evict older ordinary entries while
        # keeping the dedicated oversized slot intact.
        for idx in range(10):
            body = f"p{idx:02d}".encode()
            memo.parse(body, f"p{idx}", "codec", lambda b=body: parsed(b))
        carrier = content_memo._REQUEST_CARRIER.get()
        assert carrier is not None
        assert carrier._parse_bytes <= 200
        assert carrier._parse_bytes == sum(weight for _, weight in carrier.parses.values())
        assert memo.parse(big2_body, "big2", "codec", lambda: parsed(big2_body)) is big2

        # Suspending the request carrier pauses retention for whole-history passes
        # without losing what the enclosing request already carried.
        before_count = len(carrier.parses)
        with content_memo.suspend_artifact_request():
            assert content_memo._REQUEST_CARRIER.get() is None
            memo.parse(b"scan", "scan", "codec", lambda: parsed(b"scan"))
        assert content_memo._REQUEST_CARRIER.get() is carrier
        assert len(carrier.parses) == before_count
        assert memo.parse(big2_body, "big2", "codec", lambda: parsed(big2_body)) is big2

    # Copied contexts share the same carrier across worker threads: concurrent
    # reads, updates and evictions must not raise KeyError or corrupt accounting.
    monkeypatch.setattr(content_memo, "_REQUEST_CARRIER_MAX_PARSE_BYTES", 256)
    concurrent_memo = ParseMemo(capacity=1, max_bytes=1)
    errors: list[BaseException] = []
    barrier = threading.Barrier(6)

    with artifact_request():
        shared_carrier = content_memo._REQUEST_CARRIER.get()
        assert shared_carrier is not None

        def worker(worker_id: int) -> None:
            try:
                barrier.wait(timeout=5.0)
                for step in range(200):
                    slot = (worker_id + step) % 12
                    payload = f"w{slot:02d}-{'z' * 8}".encode()
                    value = concurrent_memo.parse(
                        payload,
                        f"k{slot}",
                        "codec",
                        lambda p=payload: _Leaf(tags=[p.decode()], meta={}),
                    )
                    assert value.tags == [payload.decode()]
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        threads = [
            threading.Thread(target=contextvars.copy_context().run, args=(worker, idx))
            for idx in range(6)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15.0)
            assert not thread.is_alive()
        assert not errors
        assert shared_carrier._parse_bytes <= 256
        assert shared_carrier._parse_bytes == sum(
            weight for _, weight in shared_carrier.parses.values()
        )


def test_request_carrier_keys_include_parser_path_codec_and_exact_bytes():
    memo = ParseMemo(capacity=1, max_bytes=1)
    other = ParseMemo(capacity=1, max_bytes=1)
    calls = []

    def parsed():
        calls.append(1)
        return _Leaf(tags=[], meta={})

    with artifact_request():
        first = memo.parse(b"a", "path", "codec", parsed)
        assert memo.parse(b"a", "path", "codec", parsed) is first
        assert memo.parse(b"b", "path", "codec", parsed) is not first
        assert memo.parse(b"a", "other", "codec", parsed) is not first
        assert memo.parse(b"a", "path", "other", parsed) is not first
        assert other.parse(b"a", "path", "codec", parsed) is not first
    assert len(calls) == 5


def test_request_carrier_releases_values_and_never_retains_refusals():
    def refused():
        raise ValueError("refused")

    memo = ParseMemo(capacity=1, max_bytes=1)
    with pytest.raises(RuntimeError), artifact_request():
        first = memo.parse(b"a", "path", "codec", lambda: _Leaf(tags=[], meta={}))
        reference = weakref.ref(first)
        derived = request_derive(("test.leaf",), lambda: _Leaf(tags=[], meta={}))
        derived_reference = weakref.ref(derived)
        for _ in range(2):
            with pytest.raises(ValueError, match="refused"):
                memo.parse(b"refused", "path", "codec", refused)
            with pytest.raises(ValueError, match="refused"):
                request_derive(("test.refused",), refused)
        del first, derived
        raise RuntimeError("release on error")
    gc.collect()
    assert reference() is derived_reference() is None


def test_request_carrier_does_not_remember_returned_refusals():
    calls = []

    def derive():
        calls.append(1)
        return "refused"

    with artifact_request():
        for _ in range(2):
            assert (
                request_derive(("test.refusal_value",), derive, retain=lambda v: v != "refused")
                == "refused"
            )
    assert len(calls) == 2


def test_statement_address_carrier_keeps_validation_and_subclass_behavior():
    from cruxible_client.contracts.semantic import SemanticAddress, SemanticSelector

    path = "claims/aa/CLM-" + "a" * 32 + ".json"
    expected = SemanticAddress(
        artifact_path=path, selector=SemanticSelector(scheme="claim-statement-v1", value="")
    )
    with artifact_request():
        first = SemanticAddress.claim_statement(path)
        assert first == expected
        assert SemanticAddress.claim_statement(path) is first
        assert SemanticAddress.claim_statement("claims/bb/other.json") is not first
        with pytest.raises(ValueError):
            SemanticAddress.claim_statement("../bad.json")

    class Address(SemanticAddress):
        pass

    assert type(Address.claim_statement(path)) is Address


def test_subject_identity_comparison_preserves_the_exact_contract_type():
    from cruxible_client.contracts.artifacts import ArtifactIdentity
    from cruxible_client.contracts.subjects import SubjectShell

    class ExtendedIdentity(ArtifactIdentity):
        pass

    with pytest.raises(ValueError, match="Subject identity must equal"):
        SubjectShell(
            identity=ExtendedIdentity(kind="Subject", name="work/item"),
            subject_kind="work",
            subject_id="item",
        )


def test_intrinsic_proof_bytes_survive_copies_without_hiding_changed_values(monkeypatch):
    from cruxible_client.contracts import candidates, canonical

    reference = candidates.DependencyProofReference(
        source_path="subjects/kïnd/é.json",
        source_artifact_digest="sha256:" + "1" * 64,
        target_path="claim-types/x.json",
        target_artifact_digest="sha256:" + "2" * 64,
        pin_role="claim-type",
    )
    candidates._PROOF_ENCODINGS.clear()
    encoded = []
    original = canonical.canonical_bytes

    def counted(value):
        encoded.append(value)
        return original(value)

    monkeypatch.setattr(candidates, "canonical_bytes", counted)
    expected = original(reference.model_dump(mode="json"))
    for value in (reference, copy.deepcopy(reference), reference.model_copy()):
        assert canonical.model_canonical_bytes(value) == expected
    assert len(encoded) == 1
    changed = reference.model_copy(update={"pin_role": "subject"})
    assert canonical.model_canonical_bytes(changed) == original(changed.model_dump(mode="json"))
    assert len(encoded) == 2

    class ExtendedProof(candidates.DependencyProofReference):
        extra: str = "additional wire field"

    extended = ExtendedProof(**reference.model_dump())
    assert candidates.dependency_proof_order(extended) == original(extended.model_dump(mode="json"))


def test_reused_proof_set_validation_still_refuses_reordered_and_duplicate_copies():
    from cruxible_client.contracts.candidates import (
        DependencyProofReference,
        _sorted_unique_proofs,
        dependency_proof_order,
    )

    first = DependencyProofReference(
        source_path="subjects/kind/one.json",
        source_artifact_digest="sha256:" + "3" * 64,
        target_path="subjects/kind/two.json",
        target_artifact_digest="sha256:" + "4" * 64,
        pin_role="subject",
    )
    second = first.model_copy(update={"target_artifact_digest": "sha256:" + "5" * 64})
    values = tuple(sorted((first, second), key=dependency_proof_order))
    with artifact_request():
        assert _sorted_unique_proofs(values, message="invalid") == values
        detached = copy.deepcopy(values)
        assert _sorted_unique_proofs(detached, message="invalid") is detached
        for bad in (tuple(reversed(detached)), (detached[0], detached[0])):
            with pytest.raises(ValueError, match="invalid"):
                _sorted_unique_proofs(bad, message="invalid")


@pytest.mark.parametrize("field", ["pin_role", "source_path", "target_artifact_digest"])
def test_unhashable_proof_copies_raise_validation_errors(field):
    from cruxible_client.contracts.candidates import DependencyProofReference, _sorted_unique_proofs

    proof = DependencyProofReference(
        source_path="subjects/kind/one.json",
        source_artifact_digest="sha256:" + "3" * 64,
        target_path="subjects/kind/two.json",
        target_artifact_digest="sha256:" + "4" * 64,
        pin_role="subject",
    )
    with artifact_request(), pytest.raises(ValueError):
        _sorted_unique_proofs((proof.model_copy(update={field: []}),), message="invalid")


def test_member_law_digest_keeps_its_frozen_preimage_for_sealed_and_copied_records():
    from cruxible_client.contracts.candidates import (
        DependencyProofReference,
        LawEvaluationCoordinate,
        MemberLawEvaluation,
        member_law_evidence_digest,
    )
    from cruxible_client.contracts.canonical import Sha256Value

    digest = "sha256:" + "6" * 64
    evidence = MemberLawEvaluation(
        path="subjects/kind/one.json",
        law_identifier="playbill.subject.v1",
        law_digest=digest,
        evaluation_time="2026-10-01T12:00:00.000000Z",
        evaluation_coordinate=LawEvaluationCoordinate(
            git_oid="1" * 64,
            semantic_root=digest,
            generation_root=digest,
            compiler_digest=digest,
        ),
        dependency_proof_refs=(
            DependencyProofReference(
                source_path="subjects/kind/one.json",
                source_artifact_digest=digest,
                target_path="subjects/kind/two.json",
                target_artifact_digest=digest,
                pin_role="subject",
            ),
        ),
        result={"label": "é", "nested": [1, None, True]},
    )
    for value in (evidence, copy.deepcopy(evidence), evidence.model_copy(update={"tag": "other"})):
        payload = value.model_dump(mode="json")
        payload.pop("tag")
        expected = typed_digest(Sha256Value, "playbill-member-law-evaluation-v2", payload).tagged
        assert member_law_evidence_digest(value) == expected


def test_parse_memo_window_bytes_decouples_warming_space_from_single_entry_cap():
    from cruxible_client.contracts import captures, claims

    probe = ParseMemo(capacity=256, max_bytes=1 << 20, scan_resistant=True)
    probe.parse(b"0000", "path", None, lambda: _Leaf(tags=["0000"], meta={}))
    unit = probe._bytes

    # 32-unit budget, 2-unit single-entry cap (1/16), 6-unit recent window (3/16).
    # A 4-unit working set exceeds max_entry_bytes and would thrash in a 2-unit window,
    # yet warms cleanly inside window_bytes without allowing a 3-unit single entry.
    memo = ParseMemo(
        capacity=256,
        max_bytes=32 * unit,
        max_entry_bytes=2 * unit,
        scan_resistant=True,
        window_bytes=6 * unit,
    )
    assert memo._max_entry_bytes == 2 * unit
    assert memo._window_max_bytes == 6 * unit

    for i in range(32):
        memo.parse(
            str(i).zfill(4).encode(), "path", None, lambda i=i: _Leaf(tags=[str(i)], meta={})
        )
    assert len(memo._entries) == 32

    recent = [
        memo.parse(
            str(i).zfill(4).encode(), "path", None, lambda i=i: _Leaf(tags=[str(i)], meta={})
        )
        for i in range(32, 36)
    ]
    for i, value in enumerate(recent, 32):
        assert (
            memo.parse(
                str(i).zfill(4).encode(), "path", None, lambda: _Leaf(tags=["miss"], meta={})
            )
            is value
        )

    # Single entry above max_entry_bytes is still not retained in the process memo.
    oversized_bytes = b"x" * (3 * unit)
    first_big = memo.parse(oversized_bytes, "big", None, lambda: _Leaf(tags=["big"], meta={}))
    second_big = memo.parse(oversized_bytes, "big", None, lambda: _Leaf(tags=["big"], meta={}))
    assert first_big is not second_big

    # window_bytes is capped at max_bytes // 4 to preserve scan resistance.
    clamped = ParseMemo(
        capacity=64,
        max_bytes=64 * unit,
        scan_resistant=True,
        window_bytes=32 * unit,
    )
    assert clamped._window_max_bytes == 16 * unit

    # Production Claim and Capture envelope parse memos keep 1/8 recent windows.
    assert claims._CLAIM_PARSES._max_bytes == 64 * 1024 * 1024
    assert claims._CLAIM_PARSES._max_entry_bytes == 4 * 1024 * 1024
    assert claims._CLAIM_PARSES._window_max_bytes == 8 * 1024 * 1024
    assert captures._CAPTURE_ENVELOPE_PARSES._max_bytes == 24 * 1024 * 1024
    assert captures._CAPTURE_ENVELOPE_PARSES._window_max_bytes == 3 * 1024 * 1024
