"""Tests for signature crypto-agility, WebAuthn ES256 offline verification, and SQLite schema."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import struct

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import ValidationError

from cruxible_client.contracts.principal_rendering import render_principal
from cruxible_client.contracts.types import PrincipalRecord, TrustRoot
from cruxible_client.contracts.webauthn import (
    WebAuthnAssertionEvidence,
    WebAuthnCredentialBinding,
    b64url_encode,
    p256_public_key_hex_from_public_key,
    p256_public_key_hex_from_spki,
    validate_p256_der_signature_b64url,
    validate_p256_public_key_hex,
    validate_rp_id,
    validate_webauthn_origin,
    verify_webauthn_es256_assertion,
    webauthn_challenge,
)
from cruxible_core.indexes.typed_state import principal_registry, schema_sql


def _make_p256_key() -> tuple[ec.EllipticCurvePrivateKey, str]:
    private = ec.generate_private_key(ec.SECP256R1())
    return private, p256_public_key_hex_from_public_key(private.public_key())


def _make_webauthn_assertion(
    *,
    private_key: ec.EllipticCurvePrivateKey,
    statement_bytes: bytes,
    rp_id: str = "app.cruxible.ai",
    origin: str = "https://app.cruxible.ai",
    credential_id: str | None = None,
    flags: int = 0x05,  # UP | UV
    sign_count: int = 0,
    extensions: bytes = b"",
    client_data_override: dict[str, object] | None = None,
) -> tuple[WebAuthnAssertionEvidence, str]:
    cred_id = credential_id or b64url_encode(b"test-webauthn-credential-id-0001")
    rp_hash = hashlib.sha256(rp_id.encode("ascii")).digest()
    auth_data = rp_hash + bytes([flags]) + struct.pack(">I", sign_count) + extensions
    client_data: dict[str, object] = {
        "type": "webauthn.get",
        "challenge": webauthn_challenge(statement_bytes),
        "origin": origin,
        "crossOrigin": False,
    }
    if client_data_override is not None:
        client_data = client_data_override
    client_data_raw = json.dumps(client_data, separators=(",", ":")).encode("utf-8")
    signed_data = auth_data + hashlib.sha256(client_data_raw).digest()
    der_sig = private_key.sign(signed_data, ec.ECDSA(hashes.SHA256()))
    return (
        WebAuthnAssertionEvidence(
            credential_id=cred_id,
            authenticator_data=b64url_encode(auth_data),
            client_data_json=b64url_encode(client_data_raw),
        ),
        b64url_encode(der_sig),
    )


def test_ed25519_v1_principal_record_preserves_frozen_canonical_bytes() -> None:
    pub_hex = Ed25519PrivateKey.generate().public_key().public_bytes_raw().hex()
    record = PrincipalRecord(
        principal_id="alice",
        public_key=pub_hex,
        kind="ordinary",
    )
    rendered = render_principal(record)
    parsed = json.loads(rendered)
    assert parsed == {
        "algorithm": "ed25519-v1",
        "kind": "ordinary",
        "principal_id": "alice",
        "public_key": pub_hex,
        "status": "active",
        "tag": "playbill-principal-v1",
    }
    assert "webauthn" not in parsed
    expected_digest = f"sha256:{hashlib.sha256(bytes.fromhex(pub_hex)).hexdigest()}"
    assert record.public_key_digest == expected_digest


def test_webauthn_es256_principal_record_and_spki_conversion() -> None:
    private, pub_hex = _make_p256_key()
    spki_der = private.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    assert p256_public_key_hex_from_spki(spki_der) == pub_hex
    assert len(pub_hex) == 130 and pub_hex.startswith("04")

    binding = WebAuthnCredentialBinding(
        rp_id="cruxible.ai",
        origin="https://app.cruxible.ai",
        credential_id=b64url_encode(b"passkey-cred-123456"),
    )
    record = PrincipalRecord(
        principal_id="alice-passkey",
        algorithm="webauthn-es256-v1",
        public_key=pub_hex,
        kind="ordinary",
        webauthn=binding,
    )
    rendered = render_principal(record)
    reparsed = PrincipalRecord.model_validate_json(rendered)
    assert reparsed == record
    assert reparsed.webauthn == binding

    # Recovery principal may also use WebAuthn ES256 (e.g. hardware YubiKey).
    recovery = PrincipalRecord(
        principal_id="recovery-passkey",
        algorithm="webauthn-es256-v1",
        public_key=pub_hex,
        kind="recovery",
        webauthn=binding,
    )
    assert recovery.kind == "recovery"


def test_principal_record_rejects_invalid_algorithm_combinations() -> None:
    _, pub_hex = _make_p256_key()
    ed_pub = Ed25519PrivateKey.generate().public_key().public_bytes_raw().hex()
    binding = WebAuthnCredentialBinding(
        rp_id="app.cruxible.ai",
        origin="https://app.cruxible.ai",
        credential_id=b64url_encode(b"cred-01"),
    )

    # Daemon cannot use WebAuthn.
    with pytest.raises(ValidationError, match="daemon"):
        PrincipalRecord(
            principal_id="daemon",
            algorithm="webauthn-es256-v1",
            public_key=pub_hex,
            kind="daemon",
            webauthn=binding,
        )

    # Ed25519 cannot carry webauthn metadata.
    with pytest.raises(ValidationError, match="must not carry webauthn"):
        PrincipalRecord(
            principal_id="alice",
            algorithm="ed25519-v1",
            public_key=ed_pub,
            kind="ordinary",
            webauthn=binding,
        )

    # WebAuthn requires webauthn metadata.
    with pytest.raises(ValidationError, match="require webauthn"):
        PrincipalRecord(
            principal_id="alice",
            algorithm="webauthn-es256-v1",
            public_key=pub_hex,
            kind="ordinary",
        )

    # WebAuthn rejects Ed25519 32-byte key and off-curve P-256 point.
    with pytest.raises(ValidationError):
        PrincipalRecord(
            principal_id="alice",
            algorithm="webauthn-es256-v1",
            public_key=ed_pub,
            kind="ordinary",
            webauthn=binding,
        )
    with pytest.raises(ValueError, match="NIST P-256"):
        validate_p256_public_key_hex("04" + "00" * 64)


def test_webauthn_rp_id_and_origin_validation() -> None:
    assert validate_rp_id("app.cruxible.ai") == "app.cruxible.ai"
    assert validate_rp_id("localhost") == "localhost"
    assert (
        validate_webauthn_origin("https://app.cruxible.ai", rp_id="cruxible.ai")
        == "https://app.cruxible.ai"
    )
    assert (
        validate_webauthn_origin("https://app.cruxible.ai:8443", rp_id="app.cruxible.ai")
        == "https://app.cruxible.ai:8443"
    )
    assert (
        validate_webauthn_origin("http://localhost:3000", rp_id="localhost")
        == "http://localhost:3000"
    )

    for bad_rp in ("", "APP.CRUXIBLE.AI", "https://app.cruxible.ai", "-bad.example", "a..b"):
        with pytest.raises(ValueError):
            validate_rp_id(bad_rp)

    for bad_origin, rp_id in (
        ("http://app.cruxible.ai", "app.cruxible.ai"),  # non-localhost http
        ("https://app.cruxible.ai/", "app.cruxible.ai"),  # trailing slash
        ("https://app.cruxible.ai:443", "app.cruxible.ai"),  # default port
        ("http://localhost:80", "localhost"),  # default port
        ("https://evil.example", "cruxible.ai"),  # unrelated host
        ("https://evilcruxible.ai", "cruxible.ai"),  # suffix without dot boundary
        ("https://app.cruxible.ai/approve", "app.cruxible.ai"),  # path
        ("https://user@app.cruxible.ai", "app.cruxible.ai"),  # userinfo
        ("https://APP.CRUXIBLE.AI", "app.cruxible.ai"),  # non-canonical uppercase
    ):
        with pytest.raises(ValueError):
            validate_webauthn_origin(bad_origin, rp_id=rp_id)


def test_offline_webauthn_es256_assertion_valid_and_negative_cases() -> None:
    private, pub_hex = _make_p256_key()
    cred_id = b64url_encode(b"passkey-credential-xyz")
    binding = WebAuthnCredentialBinding(
        rp_id="app.cruxible.ai",
        origin="https://app.cruxible.ai",
        credential_id=cred_id,
        require_user_verification=True,
    )
    statement_bytes = (
        b'{"payload_digest":"sha256:abc","signer_id":"alice","tag":"playbill-attest-v1"}'
    )

    # Valid assertion (UP | UV | BE | BS).
    evidence, sig = _make_webauthn_assertion(
        private_key=private,
        statement_bytes=statement_bytes,
        credential_id=cred_id,
        flags=0x1D,  # UP | UV | BE | BS
    )
    verify_webauthn_es256_assertion(
        statement_bytes=statement_bytes,
        signature_b64url=sig,
        evidence=evidence,
        public_key_hex=pub_hex,
        binding=binding,
    )

    # Valid assertion with ED flag and CBOR extension bytes.
    ext_evidence, ext_sig = _make_webauthn_assertion(
        private_key=private,
        statement_bytes=statement_bytes,
        credential_id=cred_id,
        flags=0x85,  # UP | UV | ED
        extensions=b"\xa1\x63foo\x01",
    )
    verify_webauthn_es256_assertion(
        statement_bytes=statement_bytes,
        signature_b64url=ext_sig,
        evidence=ext_evidence,
        public_key_hex=pub_hex,
        binding=binding,
    )

    # Negative: wrong credential_id
    bad_cred, bad_cred_sig = _make_webauthn_assertion(
        private_key=private,
        statement_bytes=statement_bytes,
        credential_id=b64url_encode(b"different-credential"),
    )
    with pytest.raises(ValueError, match="credential_id"):
        verify_webauthn_es256_assertion(
            statement_bytes=statement_bytes,
            signature_b64url=bad_cred_sig,
            evidence=bad_cred,
            public_key_hex=pub_hex,
            binding=binding,
        )

    # Negative: wrong rp_id hash in authenticatorData
    bad_rp, bad_rp_sig = _make_webauthn_assertion(
        private_key=private,
        statement_bytes=statement_bytes,
        rp_id="evil.cruxible.ai",
        credential_id=cred_id,
    )
    with pytest.raises(ValueError, match="rpIdHash"):
        verify_webauthn_es256_assertion(
            statement_bytes=statement_bytes,
            signature_b64url=bad_rp_sig,
            evidence=bad_rp,
            public_key_hex=pub_hex,
            binding=binding,
        )

    # Negative: missing UP flag
    no_up, no_up_sig = _make_webauthn_assertion(
        private_key=private,
        statement_bytes=statement_bytes,
        credential_id=cred_id,
        flags=0x04,  # UV only, no UP
    )
    with pytest.raises(ValueError, match="User Present"):
        verify_webauthn_es256_assertion(
            statement_bytes=statement_bytes,
            signature_b64url=no_up_sig,
            evidence=no_up,
            public_key_hex=pub_hex,
            binding=binding,
        )

    # Negative: missing UV flag when require_user_verification=True
    no_uv, no_uv_sig = _make_webauthn_assertion(
        private_key=private,
        statement_bytes=statement_bytes,
        credential_id=cred_id,
        flags=0x01,  # UP only
    )
    with pytest.raises(ValueError, match="User Verified"):
        verify_webauthn_es256_assertion(
            statement_bytes=statement_bytes,
            signature_b64url=no_uv_sig,
            evidence=no_uv,
            public_key_hex=pub_hex,
            binding=binding,
        )

    # Allowed ONLY when explicitly governed require_user_verification=False
    uv_optional = binding.model_copy(update={"require_user_verification": False})
    verify_webauthn_es256_assertion(
        statement_bytes=statement_bytes,
        signature_b64url=no_uv_sig,
        evidence=no_uv,
        public_key_hex=pub_hex,
        binding=uv_optional,
    )

    # Negative: AT flag set on assertion
    at_ev, at_sig = _make_webauthn_assertion(
        private_key=private,
        statement_bytes=statement_bytes,
        credential_id=cred_id,
        flags=0x45,
    )
    with pytest.raises(ValueError, match="attested credential data"):
        verify_webauthn_es256_assertion(
            statement_bytes=statement_bytes,
            signature_b64url=at_sig,
            evidence=at_ev,
            public_key_hex=pub_hex,
            binding=binding,
        )

    # Negative: BS=1 without BE=1
    bs_ev, bs_sig = _make_webauthn_assertion(
        private_key=private,
        statement_bytes=statement_bytes,
        credential_id=cred_id,
        flags=0x15,
    )
    with pytest.raises(ValueError, match="Backup Eligibility"):
        verify_webauthn_es256_assertion(
            statement_bytes=statement_bytes,
            signature_b64url=bs_sig,
            evidence=bs_ev,
            public_key_hex=pub_hex,
            binding=binding,
        )

    # Negative: trailing bytes without ED flag
    trail_ev, trail_sig = _make_webauthn_assertion(
        private_key=private,
        statement_bytes=statement_bytes,
        credential_id=cred_id,
        flags=0x05,
        extensions=b"\x00",
    )
    with pytest.raises(ValueError, match="trailing bytes"):
        verify_webauthn_es256_assertion(
            statement_bytes=statement_bytes,
            signature_b64url=trail_sig,
            evidence=trail_ev,
            public_key_hex=pub_hex,
            binding=binding,
        )

    # Negative: wrong clientDataJSON.type
    create_ev, create_sig = _make_webauthn_assertion(
        private_key=private,
        statement_bytes=statement_bytes,
        credential_id=cred_id,
        client_data_override={
            "type": "webauthn.create",
            "challenge": webauthn_challenge(statement_bytes),
            "origin": "https://app.cruxible.ai",
        },
    )
    with pytest.raises(ValueError, match="webauthn.get"):
        verify_webauthn_es256_assertion(
            statement_bytes=statement_bytes,
            signature_b64url=create_sig,
            evidence=create_ev,
            public_key_hex=pub_hex,
            binding=binding,
        )

    # Negative: wrong origin
    wrong_origin_ev, wrong_origin_sig = _make_webauthn_assertion(
        private_key=private,
        statement_bytes=statement_bytes,
        origin="https://other.cruxible.ai",
        credential_id=cred_id,
    )
    with pytest.raises(ValueError, match="origin"):
        verify_webauthn_es256_assertion(
            statement_bytes=statement_bytes,
            signature_b64url=wrong_origin_sig,
            evidence=wrong_origin_ev,
            public_key_hex=pub_hex,
            binding=binding,
        )

    # Negative: crossOrigin=true and topOrigin present
    for extra in (
        {"crossOrigin": True},
        {"crossOrigin": False, "topOrigin": "https://top.example"},
    ):
        co_ev, co_sig = _make_webauthn_assertion(
            private_key=private,
            statement_bytes=statement_bytes,
            credential_id=cred_id,
            client_data_override={
                "type": "webauthn.get",
                "challenge": webauthn_challenge(statement_bytes),
                "origin": "https://app.cruxible.ai",
                **extra,
            },
        )
        with pytest.raises(ValueError):
            verify_webauthn_es256_assertion(
                statement_bytes=statement_bytes,
                signature_b64url=co_sig,
                evidence=co_ev,
                public_key_hex=pub_hex,
                binding=binding,
            )

    # Negative: tampered statement (challenge mismatch)
    with pytest.raises(ValueError, match="challenge"):
        verify_webauthn_es256_assertion(
            statement_bytes=statement_bytes + b" ",
            signature_b64url=sig,
            evidence=evidence,
            public_key_hex=pub_hex,
            binding=binding,
        )

    # Negative: wrong P-256 key
    _, other_pub_hex = _make_p256_key()
    with pytest.raises(ValueError, match="does not verify"):
        verify_webauthn_es256_assertion(
            statement_bytes=statement_bytes,
            signature_b64url=sig,
            evidence=evidence,
            public_key_hex=other_pub_hex,
            binding=binding,
        )

    # Negative: non-canonical DER signature (trailing zero byte appended)
    raw_der = validate_p256_der_signature_b64url(sig)
    with pytest.raises(ValueError, match="ASN.1 DER"):
        verify_webauthn_es256_assertion(
            statement_bytes=statement_bytes,
            signature_b64url=b64url_encode(raw_der + b"\x00"),
            evidence=evidence,
            public_key_hex=pub_hex,
            binding=binding,
        )


def test_sqlite_principals_table_relaxes_algorithm_check_and_round_trips_webauthn() -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(schema_sql())

    daemon_pub = Ed25519PrivateKey.generate().public_key().public_bytes_raw().hex()
    _, passkey_pub = _make_p256_key()
    binding = WebAuthnCredentialBinding(
        rp_id="app.cruxible.ai",
        origin="https://app.cruxible.ai",
        credential_id=b64url_encode(b"cred-sqlite-1"),
    )
    for idx, path in enumerate(
        (
            "principals/daemon.json",
            "principals/alice.json",
            "principals/future-pqc.json",
            "principals/bad.json",
        )
    ):
        conn.execute(
            "INSERT INTO members(path, git_blob_oid, file_digest, byte_length) VALUES (?,?,?,?)",
            (path, f"{idx:040x}", f"sha256:{idx:064x}", 100),
        )

    insert_principal_sql = (
        "INSERT INTO principals("
        "principal_id,path,format_tag,algorithm,public_key,kind,status,webauthn_json"
        ") VALUES (?,?,?,?,?,?,?,?)"
    )
    conn.execute(
        insert_principal_sql,
        (
            "daemon",
            "principals/daemon.json",
            "playbill-principal-v1",
            "ed25519-v1",
            daemon_pub,
            "daemon",
            "active",
            None,
        ),
    )
    conn.execute(
        insert_principal_sql,
        (
            "alice",
            "principals/alice.json",
            "playbill-principal-v1",
            "webauthn-es256-v1",
            passkey_pub,
            "ordinary",
            "active",
            json.dumps(binding.model_dump(mode="json"), separators=(",", ":"), sort_keys=True),
        ),
    )

    # Round-trip through principal_registry preserves webauthn binding verbatim.
    snapshot = principal_registry(conn, "sha256:" + "a" * 64)
    alice = snapshot.require_active("alice")
    assert alice.algorithm == "webauthn-es256-v1"
    assert alice.public_key == passkey_pub
    assert alice.webauthn == binding

    # Future PQC / hybrid algorithm identifiers pass SQLite CHECK without migration.
    conn.execute(
        insert_principal_sql,
        (
            "future-pqc",
            "principals/future-pqc.json",
            "playbill-principal-v1",
            "hybrid-ed25519-mldsa65-v1",
            "ab" * 64,
            "ordinary",
            "active",
            None,
        ),
    )

    # Invalid/empty/uppercase algorithm identifiers are still rejected by SQLite CHECK.
    for bad_alg in ("", "ED25519-V1", "bad algorithm", "a" * 65):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                insert_principal_sql,
                (
                    "bad",
                    "principals/bad.json",
                    "playbill-principal-v1",
                    bad_alg,
                    "cd" * 32,
                    "ordinary",
                    "active",
                    None,
                ),
            )

    # TrustRoot supports a WebAuthn ordinary principal alongside an Ed25519 daemon.
    trust_root = TrustRoot(
        instance_id="inst_test",
        daemon_public_key=daemon_pub,
        principals=(
            alice,
            PrincipalRecord(principal_id="daemon", public_key=daemon_pub, kind="daemon"),
        ),
    )
    assert len(trust_root.principals) == 2


def test_webauthn_non_ascii_client_data_raises_value_error_not_type_error() -> None:
    private = ec.generate_private_key(ec.SECP256R1())
    pub_hex = p256_public_key_hex_from_public_key(private.public_key())
    cred_id = b64url_encode(b"non-ascii-cred-id")
    binding = WebAuthnCredentialBinding(
        rp_id="app.cruxible.ai",
        origin="https://app.cruxible.ai",
        credential_id=cred_id,
    )
    statement_bytes = b'{"tag":"playbill-attest-v1","signer_id":"alice"}'

    bad_origin_ev, bad_origin_sig = _make_webauthn_assertion(
        private_key=private,
        statement_bytes=statement_bytes,
        origin="https://app.cruxibl\u00e9.ai",
        credential_id=cred_id,
    )
    with pytest.raises(ValueError, match="origin"):
        verify_webauthn_es256_assertion(
            statement_bytes=statement_bytes,
            signature_b64url=bad_origin_sig,
            evidence=bad_origin_ev,
            public_key_hex=pub_hex,
            binding=binding,
        )

    bad_challenge_ev, bad_challenge_sig = _make_webauthn_assertion(
        private_key=private,
        statement_bytes=statement_bytes,
        credential_id=cred_id,
        client_data_override={
            "type": "webauthn.get",
            "challenge": "not-ascii-\u2603",
            "origin": "https://app.cruxible.ai",
            "crossOrigin": False,
        },
    )
    with pytest.raises(ValueError, match="challenge"):
        verify_webauthn_es256_assertion(
            statement_bytes=statement_bytes,
            signature_b64url=bad_challenge_sig,
            evidence=bad_challenge_ev,
            public_key_hex=pub_hex,
            binding=binding,
        )
