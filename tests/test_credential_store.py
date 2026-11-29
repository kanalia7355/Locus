"""Tests for per-user OAuth refresh token credential store (T-PH7-206)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest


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
