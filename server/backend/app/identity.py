"""Identity keys and signatures.

Both sides use ECDSA over P-256 with SHA-256, because the iPhone Secure Enclave
only supports P-256. Public keys travel as X9.63 uncompressed points (65 bytes),
signatures as DER — the formats CryptoKit's P256.Signing produces and accepts.

Signed messages are built by `signed_message`: a fixed context label followed by
newline-separated fields. Only the last field may contain newlines (it is the SDP),
so the encoding is unambiguous.
"""

from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

# Context labels: a signature made for one purpose can never be replayed for another.
CTX_PAIR = "LB-PAIR-v1"        # device -> server: proves possession of the new device key
CTX_PAIRED = "LB-PAIRED-v1"    # server -> device: proves the pairing was answered by the pinned server
CTX_AUTH = "LB-AUTH-v1"        # device -> server: answer to the signaling challenge
CTX_SDP = "LB-SDP-v1"          # both: binds the SDP (and its DTLS fingerprint) to an identity


def b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64u_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def signed_message(context: str, *fields: str) -> bytes:
    for field in fields[:-1]:
        if "\n" in field:
            raise ValueError("only the last field may contain newlines")
    return "\n".join((context, *fields)).encode("utf-8")


def load_public_key(x963: bytes) -> ec.EllipticCurvePublicKey:
    if len(x963) != 65 or x963[0] != 0x04:
        raise ValueError("expected an uncompressed P-256 point (65 bytes)")
    return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), x963)


def verify(public_key_x963: bytes, message: bytes, signature_der: bytes) -> bool:
    try:
        load_public_key(public_key_x963).verify(signature_der, message, ec.ECDSA(hashes.SHA256()))
        return True
    except (InvalidSignature, ValueError):
        return False


def fingerprint(public_key_x963: bytes) -> str:
    """Short human-readable fingerprint, shown on both the CLI and the phone."""
    digest = hashlib.sha256(public_key_x963).hexdigest()[:16].upper()
    return " ".join(digest[i:i + 4] for i in range(0, 16, 4))


class ServerIdentity:
    def __init__(self, private_key: ec.EllipticCurvePrivateKey):
        self._key = private_key
        self.public_key_x963 = private_key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )

    @classmethod
    def load_or_create(cls, path: Path) -> "ServerIdentity":
        if path.exists():
            key = serialization.load_pem_private_key(path.read_bytes(), password=None)
            if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != "secp256r1":
                raise ValueError(f"{path} is not a P-256 private key")
            return cls(key)

        key = ec.generate_private_key(ec.SECP256R1())
        pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        # Create with 0600 from the start so the key is never world-readable, even briefly.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(pem)
        return cls(key)

    def sign(self, message: bytes) -> bytes:
        return self._key.sign(message, ec.ECDSA(hashes.SHA256()))

    @property
    def fingerprint(self) -> str:
        return fingerprint(self.public_key_x963)
