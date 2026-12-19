"""WebAuthn fixtures for live approval and historical replay."""

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature


def sign_es256(
    private_key: ec.EllipticCurvePrivateKey, data: bytes, *, legacy_high_s: bool = False
) -> bytes:
    """Generate genuine assertions in the form required by the test."""
    for _ in range(128):
        signature = private_key.sign(data, ec.ECDSA(hashes.SHA256()))
        high_s = decode_dss_signature(signature)[1] > ec.SECP256R1().group_order // 2
        if high_s == legacy_high_s:
            return signature
    raise AssertionError("test signer did not produce the requested ES256 encoding")
