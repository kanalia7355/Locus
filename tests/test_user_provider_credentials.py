"""Acceptance regressions for the per-user provider credential vault (T-AIC-008)."""

import ast
import base64
import inspect
import json
import logging
import os
import re
import sqlite3
from pathlib import Path

import pytest
from app import provider_credentials
from app.agents.registry import credential_schema_is_presence_only
from app.provider_credentials import (
    PROVIDER_CREDENTIAL_SCHEMA,
    ProviderCredentialAccessDenied,
    ProviderCredentialDecryptError,
    ProviderKekConfigurationError,
    decrypt_user_provider_credential,
    provider_credential_schema_is_ciphertext_only,
    rotate_provider_credentials,
    validate_provider_id,
)
from app.service import Service
from fastapi import HTTPException
from test_api import ORIGIN, client_for, login

ROOT = Path(__file__).resolve().parents[1]
SYNTHETIC_KEYS = [f"sk-synthetic-0{index}-not-a-real-key" for index in range(1, 5)]
METADATA_FIELDS = {
    "id",
    "provider_id",
    "display_label",
    "state",
    "cipher_alg",
    "kek_version",
    "created_at",
    "updated_at",
    "revoked_at",
    "last_used_at",
}


def _b64(key: bytes) -> str:
    return base64.urlsafe_b64encode(key).decode("ascii")


def _clear_kek_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("LOCUS_PROVIDER_KEK"):
            monkeypatch.delenv(name, raising=False)


@pytest.fixture
def kek_key(monkeypatch: pytest.MonkeyPatch) -> bytes:
    key = os.urandom(32)
    _clear_kek_env(monkeypatch)
    monkeypatch.setenv("LOCUS_PROVIDER_KEK", _b64(key))
    return key


def _payload(
    secret: str | None = None,
    *,
    provider_id: str = "openai-compatible",
    label: str = "synthetic",
) -> dict[str, str]:
    return {
        "provider_id": provider_id,
        "display_label": label,
        "secret": secret or SYNTHETIC_KEYS[0],
    }


def _register(
    client: object,
    secret: str | None = None,
    *,
    provider_id: str = "openai-compatible",
    label: str = "synthetic",
):
    return client.post(
        "/api/provider-credentials",
        headers=ORIGIN,
        json=_payload(secret, provider_id=provider_id, label=label),
    )


def _token(client: object) -> str:
    token = client.cookies.get("locus_session")
    assert token
    return token


def _user_id(service: Service, username: str) -> str:
    row = service.conn.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()
    assert row is not None
    return str(row["id"])


def _credential_row(service: Service, credential_id: str):
    row = service.conn.execute(
        "SELECT * FROM user_provider_credentials WHERE id=?", (credential_id,)
    ).fetchone()
    assert row is not None
    return row


def _count_credentials(service: Service) -> int:
    return int(service.conn.execute("SELECT count(*) FROM user_provider_credentials").fetchone()[0])


# --- VT-1 .. VT-5 -----------------------------------------------------------


def test_vt1_ciphertext_storage_and_presence_only_response(service: Service, kek_key: bytes):
    alice = client_for(service)
    login(alice)

    response = _register(alice)

    assert response.status_code == 201, response.text
    body = response.json()
    assert set(body) == METADATA_FIELDS
    assert body["provider_id"] == "openai-compatible"
    assert body["state"] == "active"
    assert body["kek_version"] == 1
    assert SYNTHETIC_KEYS[0] not in response.text
    assert "secret_ciphertext" not in response.text

    row = _credential_row(service, body["id"])
    assert row["state"] == "active"
    assert row["cipher_alg"] == "aes-256-gcm"
    assert row["kek_version"] == 1
    assert len(bytes(row["nonce"])) == 12
    assert bytes(row["secret_ciphertext"]) != SYNTHETIC_KEYS[0].encode("utf-8")

    assert (
        decrypt_user_provider_credential(
            service.conn,
            requester_user_id=_user_id(service, "alice"),
            credential_id=body["id"],
        )
        == SYNTHETIC_KEYS[0]
    )


def test_vt2_owner_decrypts_and_use_is_audited(service: Service, kek_key: bytes):
    alice = client_for(service)
    login(alice)
    credential_id = _register(alice).json()["id"]

    value = decrypt_user_provider_credential(
        service.conn,
        requester_user_id=_user_id(service, "alice"),
        credential_id=credential_id,
    )

    assert value == SYNTHETIC_KEYS[0]
    events = service.conn.execute(
        "SELECT actor_id,operation,target_id,outcome FROM audit "
        "WHERE operation='provider_credential.use'"
    ).fetchall()
    assert len(events) == 1
    event = events[0]
    assert event["actor_id"] == _user_id(service, "alice")
    assert event["target_id"] == credential_id
    assert event["outcome"] == "ok"
    assert SYNTHETIC_KEYS[0] not in json.dumps([dict(row) for row in events])
    assert _credential_row(service, credential_id)["last_used_at"] is not None


def test_vt3_kek_rotation_keeps_owner_access_and_renonces(
    service: Service, kek_key: bytes, monkeypatch: pytest.MonkeyPatch
):
    alice = client_for(service)
    login(alice)
    credential_id = _register(alice).json()["id"]
    before = _credential_row(service, credential_id)
    old_nonce, old_ciphertext = bytes(before["nonce"]), bytes(before["secret_ciphertext"])
    alice_id = _user_id(service, "alice")

    new_key = os.urandom(32)
    monkeypatch.setenv("LOCUS_PROVIDER_KEK_V1", _b64(kek_key))
    monkeypatch.setenv("LOCUS_PROVIDER_KEK_V2", _b64(new_key))
    monkeypatch.setenv("LOCUS_PROVIDER_KEK_ACTIVE_VERSION", "2")

    # Both versions coexist: the version-1 row is still readable.
    assert (
        decrypt_user_provider_credential(
            service.conn, requester_user_id=alice_id, credential_id=credential_id
        )
        == SYNTHETIC_KEYS[0]
    )
    with service.db() as db:
        assert rotate_provider_credentials(db) == 1

    after = _credential_row(service, credential_id)
    assert after["kek_version"] == 2
    assert bytes(after["nonce"]) != old_nonce
    assert bytes(after["secret_ciphertext"]) != old_ciphertext

    # Retirement of version 1 must not break the re-encrypted row.
    monkeypatch.delenv("LOCUS_PROVIDER_KEK", raising=False)
    monkeypatch.delenv("LOCUS_PROVIDER_KEK_V1", raising=False)
    assert (
        decrypt_user_provider_credential(
            service.conn, requester_user_id=alice_id, credential_id=credential_id
        )
        == SYNTHETIC_KEYS[0]
    )


def test_vt4_revocation_and_user_disable_block_decrypt(service: Service, kek_key: bytes):
    alice = client_for(service)
    login(alice)
    alice_id = _user_id(service, "alice")
    alice_credential = _register(alice).json()["id"]

    revoked = alice.delete(f"/api/provider-credentials/{alice_credential}", headers=ORIGIN)
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["state"] == "revoked"
    assert revoked.json()["revoked_at"] is not None
    with pytest.raises(ProviderCredentialAccessDenied):
        decrypt_user_provider_credential(
            service.conn, requester_user_id=alice_id, credential_id=alice_credential
        )

    bob = client_for(service)
    login(bob, "bob", "03")
    bob_credential = _register(bob, secret=SYNTHETIC_KEYS[1]).json()["id"]
    admin = client_for(service)
    login(admin, "admin", "01")
    disabled = admin.put(
        f"/api/admin/users/{_user_id(service, 'bob')}/enabled",
        headers=ORIGIN,
        json={"enabled": False},
    )
    assert disabled.status_code == 200, disabled.text
    assert _credential_row(service, bob_credential)["state"] == "revoked"
    with pytest.raises(ProviderCredentialAccessDenied):
        decrypt_user_provider_credential(
            service.conn,
            requester_user_id=_user_id(service, "bob"),
            credential_id=bob_credential,
        )


def test_vt5_agent_credentials_stay_presence_only(service: Service):
    client_for(service)  # create_app installs the metadata registry schema.
    assert credential_schema_is_presence_only(service.conn)
    columns = {
        row["name"] for row in service.conn.execute("PRAGMA table_info(adapter_credentials)")
    }
    assert columns == {"runner_instance_id", "adapter_id", "state", "checked_at"}
    for source in (ROOT / "backend" / "app" / "agents").glob("*.py"):
        assert "provider_credentials" not in source.read_text(encoding="utf-8")


# --- 5a: startup schema guard ------------------------------------------------


def test_schema_guard_accepts_the_canonical_schema():
    connection = sqlite3.connect(":memory:")
    try:
        connection.executescript(PROVIDER_CREDENTIAL_SCHEMA)
        assert provider_credential_schema_is_ciphertext_only(connection)
    finally:
        connection.close()


def test_schema_guard_rejects_a_missing_table():
    connection = sqlite3.connect(":memory:")
    try:
        assert not provider_credential_schema_is_ciphertext_only(connection)
    finally:
        connection.close()


@pytest.mark.parametrize("column", ["api_key", "raw_token", "secret_value", "plaintext"])
def test_schema_guard_rejects_plaintext_columns(column: str):
    connection = sqlite3.connect(":memory:")
    try:
        connection.executescript(PROVIDER_CREDENTIAL_SCHEMA)
        connection.execute(f"ALTER TABLE user_provider_credentials ADD COLUMN {column} TEXT")
        assert not provider_credential_schema_is_ciphertext_only(connection)
    finally:
        connection.close()


@pytest.mark.parametrize("replacement", ["'archived'", "'active','revoked'"])
def test_schema_guard_rejects_a_changed_state_domain(replacement: str):
    script = PROVIDER_CREDENTIAL_SCHEMA.replace("'active','revoked','deleted_pending'", replacement)
    connection = sqlite3.connect(":memory:")
    try:
        connection.executescript(script)
        assert not provider_credential_schema_is_ciphertext_only(connection)
    finally:
        connection.close()


def test_service_startup_aborts_when_the_schema_guard_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(
        provider_credentials,
        "provider_credential_schema_is_ciphertext_only",
        lambda connection: False,
    )
    with pytest.raises(RuntimeError, match="ciphertext-only"):
        Service(tmp_path / "bad.sqlite3")


# --- 5b: single decrypt path -------------------------------------------------


def test_decrypt_requires_a_mandatory_keyword_requester():
    parameter = inspect.signature(decrypt_user_provider_credential).parameters["requester_user_id"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is inspect.Parameter.empty


def test_decrypt_rejects_empty_or_foreign_requester_before_aead(
    service: Service, kek_key: bytes, monkeypatch: pytest.MonkeyPatch
):
    alice = client_for(service)
    login(alice)
    credential_id = _register(alice).json()["id"]
    bob_id = _user_id(service, "bob")

    used: list[str] = []

    class SpyAESGCM:
        def __init__(self, key: bytes) -> None:
            used.append("init")

        def decrypt(self, *args: object) -> bytes:
            used.append("decrypt")
            raise AssertionError("AEAD must not run before authorization")

    monkeypatch.setattr(provider_credentials, "AESGCM", SpyAESGCM)

    for requester in ("", None, bob_id):
        with pytest.raises(ProviderCredentialAccessDenied):
            decrypt_user_provider_credential(
                service.conn, requester_user_id=requester, credential_id=credential_id
            )
    assert used == []


DECRYPT_MODULE = "backend/app/provider_credentials.py"
DECRYPT_FUNCTION = "decrypt_user_provider_credential"
AESGCM_FUNCTIONS = frozenset({DECRYPT_FUNCTION, "encrypt_provider_secret"})
# The pre-existing OS key store uses Fernet, not AES-GCM. It is unrelated to
# the provider vault and is the only legitimate ``.decrypt`` site outside it.
NON_AEAD_DECRYPT_ALLOWLIST = frozenset({("backend/app/credentials.py", "get_token")})
# Columns a metadata-only projection may name when reading the vault from
# outside the single decrypt path. ``secret_ciphertext`` is deliberately absent.
METADATA_SELECT_COLUMNS = frozenset(
    {
        "id",
        "owner_user_id",
        "provider_id",
        "display_label",
        "state",
        "cipher_alg",
        "kek_version",
        "created_at",
        "updated_at",
        "revoked_at",
        "last_used_at",
    }
)


def _enclosing_functions(tree: ast.AST) -> dict[int, str]:
    owners: dict[int, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in ast.walk(node):
                owners.setdefault(id(child), node.name)
    return owners


def _vault_select_violations(relative: str, owner: str | None, sql: str) -> list[str]:
    if "SELECT" not in sql.upper():
        return []
    in_decrypt_path = relative == DECRYPT_MODULE and owner == DECRYPT_FUNCTION
    offenders: list[str] = []
    if "secret_ciphertext" in sql.lower() and not in_decrypt_path:
        offenders.append(f"{relative}:{owner}:secret_ciphertext")
    for match in re.finditer(
        r"\bselect\b(.*?)\bfrom\s+user_provider_credentials\b",
        sql,
        re.IGNORECASE | re.DOTALL,
    ):
        if in_decrypt_path:
            break
        columns = [part.strip().lower() for part in match.group(1).split(",")]
        if any(column not in METADATA_SELECT_COLUMNS for column in columns):
            offenders.append(f"{relative}:{owner}:vault-select")
            break
    return offenders


def _credential_boundary_violations(
    sources: list[tuple[str, str]],
) -> tuple[list[str], list[str], int]:
    """Mechanical §5b guard: one decrypt path, no ciphertext reads elsewhere."""
    decrypt_offenders: list[str] = []
    select_offenders: list[str] = []
    allowed_decrypt_calls = 0
    for relative, text in sources:
        tree = ast.parse(text)
        owners = _enclosing_functions(tree)
        in_allowed_module = relative == DECRYPT_MODULE
        for node in ast.walk(tree):
            owner = owners.get(id(node))
            if isinstance(node, ast.Name) and node.id == "AESGCM":
                if not in_allowed_module or owner not in AESGCM_FUNCTIONS:
                    decrypt_offenders.append(f"{relative}:{owner}:AESGCM")
            elif isinstance(node, ast.Attribute) and node.attr == "AESGCM":
                if not in_allowed_module or owner not in AESGCM_FUNCTIONS:
                    decrypt_offenders.append(f"{relative}:{owner}:AESGCM")
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                imported = [alias.name for alias in node.names]
                module = getattr(node, "module", None) or ""
                if not in_allowed_module and (
                    module.endswith("aead") or "aead" in imported or "AESGCM" in imported
                ):
                    decrypt_offenders.append(f"{relative}:{owner}:aead-import")
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "decrypt"
            ):
                if relative == DECRYPT_MODULE and owner == DECRYPT_FUNCTION:
                    allowed_decrypt_calls += 1
                elif (relative, owner) not in NON_AEAD_DECRYPT_ALLOWLIST:
                    decrypt_offenders.append(f"{relative}:{owner}:decrypt")
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                select_offenders.extend(_vault_select_violations(relative, owner, node.value))
    return decrypt_offenders, select_offenders, allowed_decrypt_calls


def test_only_one_decrypt_path_and_no_ciphertext_select_outside_it():
    sources = [
        (path.relative_to(ROOT).as_posix(), path.read_text(encoding="utf-8"))
        for path in sorted((ROOT / "backend" / "app").rglob("*.py"))
    ]
    decrypt_offenders, select_offenders, allowed_decrypt_calls = _credential_boundary_violations(
        sources
    )
    assert decrypt_offenders == []
    assert select_offenders == []
    assert allowed_decrypt_calls == 1


def test_guard_rejects_an_aliased_aesgcm_decrypt_path():
    sources = [
        (
            "backend/app/service.py",
            "from cryptography.hazmat.primitives.ciphers.aead import AESGCM as G\n"
            "def read(key, nonce, ciphertext, aad):\n"
            "    return G(key).decrypt(nonce, ciphertext, aad)\n",
        )
    ]
    decrypt_offenders, _, _ = _credential_boundary_violations(sources)
    assert decrypt_offenders


def test_guard_rejects_a_locally_bound_aesgcm_handle():
    sources = [
        (
            "backend/app/service.py",
            "def read(key, nonce, ciphertext, aad):\n"
            "    handle = AESGCM(key)\n"
            "    return handle.decrypt(nonce, ciphertext, aad)\n",
        )
    ]
    decrypt_offenders, _, _ = _credential_boundary_violations(sources)
    assert decrypt_offenders


def test_guard_rejects_any_foreign_decrypt_call():
    sources = [("backend/app/service.py", "def read(cipher):\n    return cipher.decrypt(b'x')\n")]
    decrypt_offenders, _, _ = _credential_boundary_violations(sources)
    assert decrypt_offenders


def test_guard_rejects_a_second_decrypt_inside_the_vault_module():
    sources = [
        (
            DECRYPT_MODULE,
            "from cryptography.hazmat.primitives.ciphers.aead import AESGCM\n"
            "def decrypt_user_provider_credential(connection, key, nonce, ciphertext, aad):\n"
            "    return AESGCM(key).decrypt(nonce, ciphertext, aad)\n"
            "def another_path(connection, key, nonce, ciphertext, aad):\n"
            "    return AESGCM(key).decrypt(nonce, ciphertext, aad)\n",
        )
    ]
    decrypt_offenders, _, allowed_decrypt_calls = _credential_boundary_violations(sources)
    assert allowed_decrypt_calls == 1
    assert decrypt_offenders


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM user_provider_credentials WHERE id=?",
        "SELECT id, secret_ciphertext FROM user_provider_credentials WHERE id=?",
        "SELECT id, (SELECT secret_ciphertext FROM user_provider_credentials) FROM users",
    ],
)
def test_guard_rejects_ciphertext_reads_outside_the_decrypt_path(sql: str):
    source = f"def read(connection):\n    return connection.execute({sql!r}).fetchall()\n"
    _, select_offenders, _ = _credential_boundary_violations([("backend/app/service.py", source)])
    assert select_offenders


def test_guard_allows_a_metadata_only_projection():
    source = (
        "def read(connection):\n"
        "    return connection.execute(\n"
        "        'SELECT id,provider_id,state FROM user_provider_credentials WHERE id=?',\n"
        "        ('x',),\n"
        "    ).fetchone()\n"
    )
    _, select_offenders, _ = _credential_boundary_violations([("backend/app/service.py", source)])
    assert select_offenders == []


# --- 5c: no administrator bypass --------------------------------------------


def test_system_admin_sees_only_own_metadata_and_cannot_touch_other_keys(
    service: Service, kek_key: bytes
):
    alice = client_for(service)
    login(alice)
    alice_credential = _register(alice).json()["id"]

    admin = client_for(service)
    login(admin, "admin", "01")
    admin_id = _user_id(service, "admin")
    assert admin.get("/api/provider-credentials").json() == []

    with pytest.raises(ProviderCredentialAccessDenied):
        decrypt_user_provider_credential(
            service.conn, requester_user_id=admin_id, credential_id=alice_credential
        )
    with pytest.raises(HTTPException) as error:
        service.decrypt_provider_credential(_token(admin), credential_id=alice_credential)
    assert error.value.status_code == 404
    denied = service.conn.execute(
        "SELECT 1 FROM audit WHERE operation='provider_credential.use' "
        "AND actor_id=? AND outcome='denied'",
        (admin_id,),
    ).fetchone()
    assert denied is not None

    revoked = admin.delete(f"/api/provider-credentials/{alice_credential}", headers=ORIGIN)
    assert revoked.status_code == 404
    assert _credential_row(service, alice_credential)["state"] == "active"

    own = _register(admin, secret=SYNTHETIC_KEYS[2])
    assert own.status_code == 201
    own_id = own.json()["id"]
    listed = admin.get("/api/provider-credentials")
    assert listed.status_code == 200
    assert {item["id"] for item in listed.json()} == {own_id}
    assert alice_credential not in listed.text


# --- API boundary -----------------------------------------------------------


def test_provider_credential_api_requires_a_session_and_csrf_origin(
    service: Service, kek_key: bytes
):
    anonymous = client_for(service)
    assert anonymous.get("/api/provider-credentials").status_code == 401
    assert (
        anonymous.post("/api/provider-credentials", headers=ORIGIN, json=_payload()).status_code
        == 401
    )
    assert (
        anonymous.post(
            "/api/provider-credentials",
            headers={"Origin": "https://evil.example"},
            json=_payload(),
        ).status_code
        == 403
    )

    alice = client_for(service)
    login(alice)
    assert alice.post("/api/provider-credentials", json=_payload()).status_code == 403
    credential_id = _register(alice).json()["id"]
    assert (
        alice.delete(
            f"/api/provider-credentials/{credential_id}",
            headers={"Origin": "https://evil.example"},
        ).status_code
        == 403
    )


# --- NV-1 .. NV-5 -----------------------------------------------------------


def test_nv1_record_swap_is_detected_by_aad(service: Service, kek_key: bytes):
    alice = client_for(service)
    login(alice)
    alice_credential = _register(alice, secret=SYNTHETIC_KEYS[0]).json()["id"]

    bob = client_for(service)
    login(bob, "bob", "03")
    bob_credential = _register(bob, secret=SYNTHETIC_KEYS[1]).json()["id"]

    alice_row = _credential_row(service, alice_credential)
    # Copy the ciphertext bytes between owners exactly as the design's NV-1 does.
    service.conn.execute(
        "UPDATE user_provider_credentials SET secret_ciphertext=?, nonce=? WHERE id=?",
        (alice_row["secret_ciphertext"], alice_row["nonce"], bob_credential),
    )

    with pytest.raises(ProviderCredentialDecryptError):
        decrypt_user_provider_credential(
            service.conn,
            requester_user_id=_user_id(service, "bob"),
            credential_id=bob_credential,
        )


def test_nv2_missing_or_short_kek_fails_closed(service: Service, monkeypatch: pytest.MonkeyPatch):
    alice = client_for(service)
    login(alice)
    _clear_kek_env(monkeypatch)

    missing = _register(alice)
    assert missing.status_code == 503
    assert _count_credentials(service) == 0

    monkeypatch.setenv("LOCUS_PROVIDER_KEK", "too-short")
    short = _register(alice)
    assert short.status_code == 503
    assert _count_credentials(service) == 0

    monkeypatch.setenv("LOCUS_PROVIDER_KEK", _b64(os.urandom(32)))
    credential_id = _register(alice).json()["id"]
    _clear_kek_env(monkeypatch)
    with pytest.raises(ProviderKekConfigurationError):
        decrypt_user_provider_credential(
            service.conn,
            requester_user_id=_user_id(service, "alice"),
            credential_id=credential_id,
        )


def test_nv3_each_write_gets_a_fresh_nonce_and_ciphertext(service: Service, kek_key: bytes):
    alice = client_for(service)
    login(alice)
    first = _register(alice, secret=SYNTHETIC_KEYS[0]).json()["id"]
    second = _register(alice, secret=SYNTHETIC_KEYS[0]).json()["id"]

    first_row = _credential_row(service, first)
    second_row = _credential_row(service, second)
    assert bytes(first_row["nonce"]) != bytes(second_row["nonce"])
    assert bytes(first_row["secret_ciphertext"]) != bytes(second_row["secret_ciphertext"])


def test_nv4_agent_runner_kinds_are_rejected(service: Service, kek_key: bytes):
    alice = client_for(service)
    login(alice)
    for provider_id in ("claude-code", "codex"):
        response = _register(alice, provider_id=provider_id)
        assert response.status_code == 422
    assert _count_credentials(service) == 0
    with pytest.raises(ValueError):
        validate_provider_id("claude-code")

    assert credential_schema_is_presence_only(service.conn)
    service.conn.execute("ALTER TABLE adapter_credentials ADD COLUMN raw_token TEXT")
    assert not credential_schema_is_presence_only(service.conn)


def test_nv5_audit_failure_rolls_back_credential_mutations(service: Service, kek_key: bytes):
    alice = client_for(service)
    login(alice)
    original = service._audit

    def failing_audit(db, actor, operation, target, outcome="ok"):
        if operation.startswith("provider_credential"):
            raise RuntimeError("synthetic audit failure")
        original(db, actor, operation, target, outcome)

    service._audit = failing_audit
    try:
        with pytest.raises(RuntimeError, match="synthetic audit failure"):
            _register(alice)
    finally:
        service._audit = original
    assert _count_credentials(service) == 0

    credential_id = _register(alice).json()["id"]
    service._audit = failing_audit
    try:
        with pytest.raises(RuntimeError, match="synthetic audit failure"):
            alice.delete(f"/api/provider-credentials/{credential_id}", headers=ORIGIN)
    finally:
        service._audit = original
    assert _credential_row(service, credential_id)["state"] == "active"


# --- 5d: zero leakage -------------------------------------------------------


def test_zero_leak_across_api_audit_logs_and_exceptions(
    service: Service,
    kek_key: bytes,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
):
    caplog.set_level(logging.DEBUG)
    alice = client_for(service)
    login(alice)
    bob = client_for(service)
    login(bob, "bob", "03")
    admin = client_for(service)
    login(admin, "admin", "01")

    outputs: list[str] = []
    created = _register(alice, secret=SYNTHETIC_KEYS[0])
    outputs.append(created.text)
    credential_id = created.json()["id"]
    outputs.append(alice.get("/api/provider-credentials").text)
    assert (
        service.decrypt_provider_credential(_token(alice), credential_id=credential_id)
        == SYNTHETIC_KEYS[0]
    )

    outputs.append(bob.get("/api/provider-credentials").text)
    outputs.append(bob.delete(f"/api/provider-credentials/{credential_id}", headers=ORIGIN).text)
    outputs.append(admin.delete(f"/api/provider-credentials/{credential_id}", headers=ORIGIN).text)

    # Validation failures must not echo the submitted secret back.
    invalid_payloads = [
        {"provider_id": "openai-compatible", "secret": "x" * 4097},
        {"provider_id": "openai-compatible", "secret": {"nested": SYNTHETIC_KEYS[2]}},
        {
            "provider_id": "openai-compatible",
            "secret": SYNTHETIC_KEYS[3],
            "raw_token": SYNTHETIC_KEYS[2],
        },
    ]
    for payload in invalid_payloads:
        invalid = alice.post("/api/provider-credentials", headers=ORIGIN, json=payload)
        assert invalid.status_code == 422
        outputs.append(invalid.text)
    try:
        service.decrypt_provider_credential(_token(admin), credential_id=credential_id)
    except HTTPException as exc:
        outputs.extend([str(exc), str(exc.detail), repr(exc)])

    # AAD/AEAD failure path: copy the ciphertext to another owner's record.
    bob_credential = _register(bob, secret=SYNTHETIC_KEYS[1]).json()["id"]
    alice_row = _credential_row(service, credential_id)
    service.conn.execute(
        "UPDATE user_provider_credentials SET secret_ciphertext=?, nonce=? WHERE id=?",
        (alice_row["secret_ciphertext"], alice_row["nonce"], bob_credential),
    )
    try:
        service.decrypt_provider_credential(_token(bob), credential_id=bob_credential)
    except HTTPException as exc:
        outputs.extend([str(exc), str(exc.detail), repr(exc)])

    # Wrong-KEK decryption failure path.
    monkeypatch.setenv("LOCUS_PROVIDER_KEK", _b64(os.urandom(32)))
    try:
        service.decrypt_provider_credential(_token(alice), credential_id=credential_id)
    except HTTPException as exc:
        outputs.extend([str(exc), str(exc.detail), repr(exc)])

    ciphertext_encodings: set[str] = set()
    for row in service.conn.execute(
        "SELECT secret_ciphertext FROM user_provider_credentials"
    ).fetchall():
        blob = bytes(row["secret_ciphertext"])
        ciphertext_encodings.update(
            {
                blob.hex(),
                base64.b64encode(blob).decode("ascii"),
                base64.urlsafe_b64encode(blob).decode("ascii"),
            }
        )
    haystacks = list(outputs)
    haystacks.append(caplog.text)
    haystacks.extend(
        str(dict(row)) for row in service.conn.execute("SELECT * FROM audit").fetchall()
    )
    forbidden = {*SYNTHETIC_KEYS, "secret_ciphertext", *ciphertext_encodings}
    for haystack in haystacks:
        for value in forbidden:
            assert value not in haystack
