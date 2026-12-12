"""Encrypted per-user provider API key vault (T-AIC-008).

This module owns the only path that decrypts a user provider credential.  The
key encryption key (KEK) lives outside the database in the process environment
and is never written to a file or returned to a caller.  Any configuration or
authentication failure is fail-closed: no plaintext fallback and no fixed
default key.
"""

from __future__ import annotations

import base64
import binascii
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.storage import StorageConnection

PROVIDER_CREDENTIAL_COLUMNS = frozenset(
    {
        "id",
        "owner_user_id",
        "provider_id",
        "display_label",
        "secret_ciphertext",
        "cipher_alg",
        "kek_version",
        "nonce",
        "aad_scope",
        "state",
        "created_at",
        "updated_at",
        "revoked_at",
        "last_used_at",
    }
)
STATE_CHECK_DOMAIN = frozenset({"active", "revoked", "deleted_pending"})
# Only provider kinds for which the server itself issues HTTP calls may be
# stored here.  Agent CLI login state (claude-code, codex, ...) belongs to the
# presence-only adapter_credentials table and must never be accepted here.
ALLOWED_PROVIDER_IDS = frozenset({"openai-compatible"})
FORBIDDEN_COLUMN_MARKERS = (
    "token",
    "secret",
    "password",
    "credential",
    "value",
    "material",
    "api_key",
    "plaintext",
    "raw",
)
CIPHER_ALG = "aes-256-gcm"
KEK_BYTES = 32
NONCE_BYTES = 12
MAX_SECRET_LENGTH = 4096
MAX_LABEL_LENGTH = 128

PROVIDER_CREDENTIAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS user_provider_credentials (
    id TEXT PRIMARY KEY,
    owner_user_id TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    display_label TEXT,
    secret_ciphertext BLOB NOT NULL,
    cipher_alg TEXT NOT NULL,
    kek_version INTEGER NOT NULL,
    nonce BLOB NOT NULL,
    aad_scope TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('active','revoked','deleted_pending')),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    revoked_at REAL,
    last_used_at REAL
)
"""


class ProviderCredentialError(Exception):
    """Base class for fixed-category credential errors (never carry secrets)."""


class ProviderCredentialNotFound(ProviderCredentialError):
    """The requested credential does not exist for the requester."""


class ProviderCredentialAccessDenied(ProviderCredentialError):
    """The requester is not the active owner of the credential."""


class ProviderCredentialDecryptError(ProviderCredentialError):
    """AEAD authentication or decoding failed; no plaintext is available."""


class ProviderKekConfigurationError(ProviderCredentialError):
    """The KEK is absent or malformed; encryption and decryption fail closed."""


@dataclass(frozen=True)
class EncryptedProviderSecret:
    ciphertext: bytes
    nonce: bytes
    aad_scope: str
    kek_version: int
    cipher_alg: str


def _state_check_domain(sql: str) -> frozenset[str]:
    match = re.search(
        r"CHECK\s*\(\s*state\s+IN\s*\(([^)]*)\)\s*\)",
        sql,
        re.IGNORECASE,
    )
    if match is None:
        return frozenset()
    return frozenset(re.findall(r"'([^']*)'", match.group(1)))


def provider_credential_schema_is_ciphertext_only(connection: sqlite3.Connection) -> bool:
    """Regression guard: the schema has one ciphertext column and nothing else.

    Three checks must hold before startup continues: the exact column set, no
    forbidden value-bearing column name outside ``secret_ciphertext``, and the
    fixed ``state`` CHECK domain.  A missing table (including a database that
    never ran the additive migration) is a failure, not a warning.
    """
    try:
        columns = connection.execute("PRAGMA table_xinfo(user_provider_credentials)").fetchall()
    except Exception:  # noqa: BLE001 - any introspection failure is a guard failure
        return False
    if not columns:
        return False
    names = frozenset(str(row[1]) for row in columns)
    if names != PROVIDER_CREDENTIAL_COLUMNS:
        return False
    for name in names:
        if name == "secret_ciphertext":
            continue
        lowered = name.lower()
        if any(marker in lowered for marker in FORBIDDEN_COLUMN_MARKERS):
            return False
    try:
        row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='user_provider_credentials'"
        ).fetchone()
    except Exception:  # noqa: BLE001 - any introspection failure is a guard failure
        return False
    if row is None:
        return False
    return _state_check_domain(str(row[0] or "")) == STATE_CHECK_DOMAIN


def validate_provider_id(provider_id: str) -> None:
    """Reject non-(A) provider identifiers such as agent CLI runner kinds."""
    if not isinstance(provider_id, str) or provider_id not in ALLOWED_PROVIDER_IDS:
        raise ValueError("unsupported provider_id")


def aad_scope_for(owner_user_id: str, provider_id: str, credential_id: str) -> str:
    """Deterministic AAD binding a ciphertext to its owner, provider and record."""
    return (
        f"owner_user_id={owner_user_id}\x00"
        f"provider_id={provider_id}\x00"
        f"credential_id={credential_id}"
    )


def active_kek_version() -> int:
    raw = os.environ.get("LOCUS_PROVIDER_KEK_ACTIVE_VERSION", "").strip()
    if not raw:
        return 1
    try:
        version = int(raw)
    except ValueError as exc:
        raise ProviderKekConfigurationError("provider_kek_invalid") from exc
    if version < 1:
        raise ProviderKekConfigurationError("provider_kek_invalid")
    return version


def _kek_raw(version: int) -> str:
    raw = os.environ.get(f"LOCUS_PROVIDER_KEK_V{version}", "").strip()
    if not raw and version == 1:
        raw = os.environ.get("LOCUS_PROVIDER_KEK", "").strip()
    if not raw:
        raise ProviderKekConfigurationError("provider_kek_not_configured")
    return raw


def _decode_kek(raw: str) -> bytes:
    candidates: list[bytes] = []
    try:
        candidates.append(bytes.fromhex(raw))
    except ValueError:
        pass
    try:
        padded = raw + "=" * (-len(raw) % 4)
        candidates.append(base64.urlsafe_b64decode(padded.encode("ascii")))
    except (binascii.Error, ValueError):
        pass
    for candidate in candidates:
        if len(candidate) == KEK_BYTES:
            return candidate
    raise ProviderKekConfigurationError("provider_kek_invalid")


def load_kek(version: int | None = None) -> bytes:
    """Read a KEK version from the environment and fail closed if unusable."""
    resolved = active_kek_version() if version is None else int(version)
    if resolved < 1:
        raise ProviderKekConfigurationError("provider_kek_invalid")
    return _decode_kek(_kek_raw(resolved))


def encrypt_provider_secret(
    secret: str,
    *,
    owner_user_id: str,
    provider_id: str,
    credential_id: str,
    kek_version: int | None = None,
) -> EncryptedProviderSecret:
    """Encrypt one provider secret with a fresh nonce and row-bound AAD."""
    version = active_kek_version() if kek_version is None else int(kek_version)
    key = load_kek(version)
    nonce = os.urandom(NONCE_BYTES)
    aad_scope = aad_scope_for(owner_user_id, provider_id, credential_id)
    ciphertext = AESGCM(key).encrypt(nonce, secret.encode("utf-8"), aad_scope.encode("utf-8"))
    return EncryptedProviderSecret(
        ciphertext=ciphertext,
        nonce=nonce,
        aad_scope=aad_scope,
        kek_version=version,
        cipher_alg=CIPHER_ALG,
    )


def decrypt_user_provider_credential(
    connection: StorageConnection,
    *,
    requester_user_id: str,
    credential_id: str | None = None,
    provider_id: str | None = None,
) -> str:
    """Decrypt a credential for its owner; the only AES-GCM decrypt path.

    ``requester_user_id`` is a mandatory keyword argument.  Empty, missing or
    foreign requesters are rejected before any AEAD call, and there is no
    administrator bypass argument or branch.  The audit row written on success
    contains only non-secret identifiers.
    """
    if not isinstance(requester_user_id, str) or not requester_user_id:
        raise ProviderCredentialAccessDenied("credential_access_denied")
    if credential_id is not None:
        if not isinstance(credential_id, str) or not credential_id:
            raise ProviderCredentialNotFound("credential_not_found")
        row = connection.execute(
            "SELECT id,owner_user_id,provider_id,secret_ciphertext,nonce,"
            "aad_scope,kek_version,state FROM user_provider_credentials WHERE id=?",
            (credential_id,),
        ).fetchone()
        if row is not None and provider_id is not None and row["provider_id"] != provider_id:
            row = None
    elif provider_id is not None:
        row = connection.execute(
            "SELECT id,owner_user_id,provider_id,secret_ciphertext,nonce,"
            "aad_scope,kek_version,state FROM user_provider_credentials "
            "WHERE owner_user_id=? AND provider_id=? AND state='active' "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (requester_user_id, provider_id),
        ).fetchone()
    else:
        raise ProviderCredentialNotFound("credential_not_found")
    if row is None:
        raise ProviderCredentialNotFound("credential_not_found")
    if row["owner_user_id"] != requester_user_id:
        raise ProviderCredentialAccessDenied("credential_access_denied")
    if row["state"] != "active":
        raise ProviderCredentialAccessDenied("credential_access_denied")
    expected_aad = aad_scope_for(str(row["owner_user_id"]), str(row["provider_id"]), str(row["id"]))
    if str(row["aad_scope"]) != expected_aad:
        raise ProviderCredentialDecryptError("credential_decrypt_failed")
    key = load_kek(int(row["kek_version"]))
    try:
        plaintext = (
            AESGCM(key)
            .decrypt(
                bytes(row["nonce"]),
                bytes(row["secret_ciphertext"]),
                expected_aad.encode("utf-8"),
            )
            .decode("utf-8")
        )
    except (InvalidTag, ValueError, UnicodeDecodeError) as exc:
        raise ProviderCredentialDecryptError("credential_decrypt_failed") from exc
    now = time.time()
    connection.execute(
        "UPDATE user_provider_credentials SET last_used_at=? WHERE id=?",
        (now, row["id"]),
    )
    connection.execute(
        "INSERT INTO audit VALUES (?,?,?,?,?,?)",
        (uuid4().hex, now, requester_user_id, "provider_credential.use", row["id"], "ok"),
    )
    return plaintext


def rotate_provider_credentials(
    connection: StorageConnection, *, new_version: int | None = None
) -> int:
    """Re-encrypt active rows from their old KEK to the active KEK version.

    The caller owns the transaction boundary so a failure leaves every row at
    its previous version and nonce.  Rotation reaches the single decrypt path;
    this function itself never calls AES-GCM directly.
    """
    target = active_kek_version() if new_version is None else int(new_version)
    rows = connection.execute(
        "SELECT id,owner_user_id,provider_id,kek_version FROM user_provider_credentials "
        "WHERE state='active' AND kek_version<>? ORDER BY created_at, id",
        (target,),
    ).fetchall()
    rotated = 0
    for row in rows:
        plaintext = decrypt_user_provider_credential(
            connection,
            requester_user_id=str(row["owner_user_id"]),
            credential_id=str(row["id"]),
        )
        material = encrypt_provider_secret(
            plaintext,
            owner_user_id=str(row["owner_user_id"]),
            provider_id=str(row["provider_id"]),
            credential_id=str(row["id"]),
            kek_version=target,
        )
        connection.execute(
            "UPDATE user_provider_credentials SET secret_ciphertext=?, cipher_alg=?, "
            "kek_version=?, nonce=?, aad_scope=?, updated_at=? WHERE id=?",
            (
                material.ciphertext,
                material.cipher_alg,
                material.kek_version,
                material.nonce,
                material.aad_scope,
                time.time(),
                row["id"],
            ),
        )
        rotated += 1
    return rotated


def credential_metadata(row: Any) -> dict[str, Any]:
    """Presence metadata safe to return from the user-facing API."""
    return {
        "id": row["id"],
        "provider_id": row["provider_id"],
        "display_label": row["display_label"],
        "state": row["state"],
        "cipher_alg": row["cipher_alg"],
        "kek_version": row["kek_version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "revoked_at": row["revoked_at"],
        "last_used_at": row["last_used_at"],
    }
