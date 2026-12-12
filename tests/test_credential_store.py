"""Tests for per-user OAuth refresh token credential store (T-PH7-206)."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest


def _synthetic_token(index: int) -> str:
    """A synthetic, scan-allowlisted token value (never a real credential)."""
    return f"sk-synthetic-0{index % 4 + 1}-not-a-real-key"


def test_save_get_delete_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCUS_CREDENTIALS_PATH", str(tmp_path / "creds.json"))
    from app import credentials

    for attr in ("_store", "_default_store"):
        if hasattr(credentials, attr):
            try:
                delattr(credentials, attr)
            except Exception:  # noqa: S110
                pass

    user_id = "user-1"
    provider = "gdrive"
    token = "sk-synthetic-01-not-a-real-key"  # noqa: S105

    got0 = credentials.get_token(user_id, provider)
    assert got0 is None

    credentials.save_token(user_id, provider, token)

    got = credentials.get_token(user_id, provider)
    assert got == token

    credentials.delete_token(user_id, provider)

    got2 = credentials.get_token(user_id, provider)
    assert got2 is None


def test_fallback_recorded_when_os_store_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC4: if OS store unavailable, fallback fact is recorded (not silent)."""
    monkeypatch.setenv("LOCUS_CREDENTIALS_PATH", str(tmp_path / "creds.json"))
    from app import credentials

    # Force DPAPI unavailable to exercise fallback path deterministically.
    monkeypatch.setattr(credentials, "_try_dpapi_protect", lambda data: None)
    monkeypatch.setattr(credentials, "_try_dpapi_unprotect", lambda blob: None)
    # Reset recorded state
    monkeypatch.setattr(credentials, "_FALLBACK_REASON", None)

    credentials.save_token("u1", "gdrive", "sk-synthetic-01-not-a-real-key")  # noqa: S105

    # Fallback must be recorded in meta file or module state.
    meta_path = tmp_path / "creds.meta.json"
    recorded = credentials.os_store_fallback_recorded()
    if meta_path.is_file():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        recorded = recorded or meta.get("os_store_fallback") is True
    assert recorded is True


def test_concurrent_saves_and_deletes_lose_no_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC1: parallel save/delete cycles neither collide nor drop entries."""
    monkeypatch.setenv("LOCUS_CREDENTIALS_PATH", str(tmp_path / "creds.json"))
    from app import credentials

    seeded = 6
    saved = 10
    threads: list[threading.Thread] = []
    errors: list[BaseException] = []

    for index in range(seeded):
        credentials.save_token(f"seeded-{index}", "gdrive", _synthetic_token(index))

    def delete_worker(index: int) -> None:
        try:
            credentials.delete_token(f"seeded-{index}", "gdrive")
        except BaseException as exc:  # noqa: BLE001 — surfaced by the assertion below
            errors.append(exc)

    def save_worker(index: int) -> None:
        try:
            credentials.save_token(f"new-{index}", "box", _synthetic_token(index))
        except BaseException as exc:  # noqa: BLE001 — surfaced by the assertion below
            errors.append(exc)

    for index in range(seeded):
        threads.append(threading.Thread(target=delete_worker, args=(index,)))
    for index in range(saved):
        threads.append(threading.Thread(target=save_worker, args=(index,)))

    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert not errors
    assert not any(thread.is_alive() for thread in threads)
    for index in range(seeded):
        assert credentials.get_token(f"seeded-{index}", "gdrive") is None
    for index in range(saved):
        assert credentials.get_token(f"new-{index}", "box") == _synthetic_token(index)
    # The successful saves must be in one well-formed store, not several copies.
    data = json.loads((tmp_path / "creds.json").read_text(encoding="utf-8"))
    assert isinstance(data.get("entries"), dict)
    assert len(data["entries"]) == saved


def test_corrupted_store_is_rejected_without_overwriting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC2: broken JSON is never collapsed to ``{}`` and then overwritten."""
    monkeypatch.setenv("LOCUS_CREDENTIALS_PATH", str(tmp_path / "creds.json"))
    from app import credentials

    store_path = tmp_path / "creds.json"
    broken = b'{"version": 1, "entries": {"user-1\\u0000gdrive": {"enc": "dp'
    store_path.write_bytes(broken)

    with pytest.raises(credentials.CredentialStoreCorruptedError) as save_error:
        credentials.save_token("user-1", "gdrive", _synthetic_token(0))
    assert store_path.read_bytes() == broken
    assert _synthetic_token(0) not in str(save_error.value)
    assert broken.decode("utf-8", "replace") not in str(save_error.value)

    with pytest.raises(credentials.CredentialStoreCorruptedError):
        credentials.delete_token("user-1", "gdrive")
    assert store_path.read_bytes() == broken

    with pytest.raises(credentials.CredentialStoreCorruptedError):
        credentials.get_token("user-1", "gdrive")
    assert store_path.read_bytes() == broken


@pytest.mark.parametrize(
    "payload",
    [
        b"[]",
        b'{"version": 1, "entries": []}',
        b'{"version": 1}',
    ],
)
def test_malformed_store_structure_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: bytes
) -> None:
    """AC2: a store whose top level or ``entries`` is not a dict is not rewritten."""
    monkeypatch.setenv("LOCUS_CREDENTIALS_PATH", str(tmp_path / "creds.json"))
    from app import credentials

    store_path = tmp_path / "creds.json"
    store_path.write_bytes(payload)

    with pytest.raises(credentials.CredentialStoreCorruptedError):
        credentials.save_token("user-1", "gdrive", _synthetic_token(0))

    assert store_path.read_bytes() == payload
