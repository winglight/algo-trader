"""Profile-scoped credential encryption and broker-account identity helpers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from typing import Any, Mapping

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives import hashes


@dataclass(frozen=True, slots=True)
class EncryptedProfileSecrets:
    ciphertext: bytes
    nonce: bytes
    wrapped_data_key: bytes
    kek_version: str
    secret_fields: tuple[str, ...]


class BrokerCredentialCipher:
    """AEAD envelope encryption with one random data key per write/profile."""

    def __init__(self, kek: bytes, *, kek_version: str = "v1", hmac_key: bytes | None = None):
        if len(kek) not in {16, 24, 32}:
            raise ValueError("broker credential KEK must be 16, 24, or 32 bytes")
        self._kek = bytes(kek)
        self.kek_version = str(kek_version or "v1")
        self._hmac_key = hmac_key or HKDF(
            algorithm=hashes.SHA256(), length=32, salt=None, info=b"broker-account-hmac-v1"
        ).derive(self._kek)

    @classmethod
    def from_base64(
        cls, value: str, *, kek_version: str = "v1", hmac_key_base64: str | None = None
    ) -> "BrokerCredentialCipher":
        try:
            kek = base64.urlsafe_b64decode(value.encode("ascii"))
            hmac_key = (
                base64.urlsafe_b64decode(hmac_key_base64.encode("ascii"))
                if hmac_key_base64
                else None
            )
        except Exception as exc:  # noqa: BLE001 - normalized configuration error
            raise ValueError("broker credential keys must be URL-safe base64") from exc
        return cls(kek, kek_version=kek_version, hmac_key=hmac_key)

    def encrypt(self, profile_id: str, secrets: Mapping[str, Any]) -> EncryptedProfileSecrets:
        profile = profile_id.strip()
        if not profile:
            raise ValueError("profile_id is required for credential encryption")
        normalized = {str(key): value for key, value in secrets.items()}
        plaintext = json.dumps(
            normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        data_key = AESGCM.generate_key(bit_length=256)
        nonce = os.urandom(12)
        aad = f"broker-profile-secrets:{profile}:v1".encode("utf-8")
        ciphertext = AESGCM(data_key).encrypt(nonce, plaintext, aad)
        wrap_nonce = os.urandom(12)
        wrapped = wrap_nonce + AESGCM(self._kek).encrypt(wrap_nonce, data_key, aad)
        return EncryptedProfileSecrets(
            ciphertext=ciphertext,
            nonce=nonce,
            wrapped_data_key=wrapped,
            kek_version=self.kek_version,
            secret_fields=tuple(sorted(normalized)),
        )

    def decrypt(self, profile_id: str, encrypted: EncryptedProfileSecrets) -> dict[str, Any]:
        if encrypted.kek_version != self.kek_version:
            raise ValueError("unsupported broker credential KEK version")
        aad = f"broker-profile-secrets:{profile_id.strip()}:v1".encode("utf-8")
        wrap_nonce, wrapped_key = encrypted.wrapped_data_key[:12], encrypted.wrapped_data_key[12:]
        data_key = AESGCM(self._kek).decrypt(wrap_nonce, wrapped_key, aad)
        plaintext = AESGCM(data_key).decrypt(encrypted.nonce, encrypted.ciphertext, aad)
        payload = json.loads(plaintext.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("decrypted broker credentials are invalid")
        return payload

    def account_ref_hash(self, adapter_type: str, broker_account_ref: str) -> str:
        normalized = f"{adapter_type.strip().lower()}\0{broker_account_ref.strip()}".encode("utf-8")
        return hmac.new(self._hmac_key, normalized, hashlib.sha256).hexdigest()

    def encrypt_account_ref(self, profile_id: str, broker_account_ref: str) -> bytes:
        aad = f"broker-account-ref:{profile_id.strip()}:v1".encode("utf-8")
        nonce = os.urandom(12)
        return nonce + AESGCM(self._kek).encrypt(
            nonce, broker_account_ref.strip().encode("utf-8"), aad
        )

    def decrypt_account_ref(self, profile_id: str, ciphertext: bytes) -> str:
        aad = f"broker-account-ref:{profile_id.strip()}:v1".encode("utf-8")
        payload = bytes(ciphertext)
        return AESGCM(self._kek).decrypt(payload[:12], payload[12:], aad).decode("utf-8")


def mask_broker_account_ref(value: str) -> str:
    normalized = value.strip()
    if len(normalized) <= 4:
        return "•" * max(len(normalized), 1)
    visible = 4 if len(normalized) >= 8 else 2
    return f"{'•' * min(len(normalized) - visible, 8)}{normalized[-visible:]}"


def config_fingerprint(config: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        dict(config), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
