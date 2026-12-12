"""Per-user OAuth refresh token credential store (T-PH7-206).

Stores refresh tokens keyed by (user_id, provider).
- On Windows, prefers DPAPI (via ctypes) to protect tokens at rest.
- If OS store is unavailable, falls back to cryptography.Fernet encryption
  stored in a JSON file, and RECORDS that fallback (does not silently degrade).

No token values may be logged or raised in exceptions.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cryptography.fernet import Fernet

_LOG = logging.getLogger(__name__)

_FALLBACK_REASON: str | None = None
_META_PATH: Path | None = None


def _get_store_path() -> Path:
    env = os.environ.get("LOCUS_CREDENTIALS_PATH", "").strip()
    if env:
        return Path(env)
    root = os.environ.get("APPDATA") or os.environ.get("LOCALAPPDATA")
    if root:
        return Path(root) / "Locus" / "credentials.json"
    return Path.home() / ".locus" / "credentials.json"


def _meta_path_for(store_path: Path) -> Path:
    return store_path.with_name(store_path.stem + ".meta.json")


def _load_store_file(store_path: Path) -> dict[str, Any]:
    if not store_path.is_file():
        return {"version": 1, "entries": {}}
    try:
        data = json.loads(store_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"version": 1, "entries": {}}
    if not isinstance(data, dict):
        return {"version": 1, "entries": {}}
    data.setdefault("version", 1)
    data.setdefault("entries", {})
    if not isinstance(data["entries"], dict):
        data["entries"] = {}
    return data


def _save_store_file(store_path: Path, data: dict[str, Any]) -> None:
    store_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = store_path.with_name(store_path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    os.replace(tmp, store_path)


def _record_fallback(reason: str) -> None:
    global _FALLBACK_REASON
    if _FALLBACK_REASON is not None:
        return
    _FALLBACK_REASON = reason
    try:
        store_path = _get_store_path()
        meta_path = _meta_path_for(store_path)
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        meta_path.write_text(
            json.dumps(
                {"os_store_fallback": True, "reason": reason}, ensure_ascii=False, sort_keys=True
            ),
            encoding="utf-8",
        )
    except Exception:  # noqa: S110
        # Do not leak details; just best effort record
        pass
    _LOG.warning(
        "credential store: OS store unavailable, using encrypted file fallback (reason recorded)"
    )


def _try_dpapi_protect(data: bytes) -> bytes | None:
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        import ctypes.wintypes

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [
                ("cbData", ctypes.wintypes.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_char)),
            ]

        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        buf = ctypes.create_string_buffer(data)
        in_blob = DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        out_blob = DATA_BLOB()
        ok = crypt32.CryptProtectData(
            ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)
        )
        if not ok:
            return None
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            kernel32.LocalFree(out_blob.pbData)
    except Exception:
        return None


def _try_dpapi_unprotect(blob: bytes) -> bytes | None:
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        import ctypes.wintypes

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [
                ("cbData", ctypes.wintypes.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_char)),
            ]

        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        buf = ctypes.create_string_buffer(blob)
        in_blob = DATA_BLOB(len(blob), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        out_blob = DATA_BLOB()
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)
        )
        if not ok:
            return None
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            kernel32.LocalFree(out_blob.pbData)
    except Exception:
        return None


def _fernet_key_path(store_path: Path) -> Path:
    return store_path.with_name(store_path.stem + ".key")


def _get_fernet(store_path: Path) -> Fernet:
    try:
        from cryptography.fernet import Fernet
    except Exception as e:
        raise RuntimeError("cryptography not available for fallback encryption") from e
    key_path = _fernet_key_path(store_path)
    if key_path.is_file():
        key = key_path.read_bytes().strip()
    else:
        key = Fernet.generate_key()
        key_path.parent.mkdir(parents=True, exist_ok=True)
        key_path.write_bytes(key)
        try:
            key_path.chmod(0o600)
        except Exception:  # noqa: S110
            pass
    return Fernet(key)


def save_token(user_id: str, provider: str, refresh_token: str) -> None:
    """Save a refresh token for (user_id, provider)."""
    store_path = _get_store_path()
    data = _load_store_file(store_path)
    entries = data["entries"]

    key = f"{user_id}\x00{provider}"
    # Try DPAPI first on Windows
    if sys.platform == "win32":
        protected = _try_dpapi_protect(refresh_token.encode("utf-8"))
        if protected is not None:
            entries[key] = {
                "enc": "dpapi",
                "v": base64.b64encode(protected).decode("ascii"),
            }
            _save_store_file(store_path, data)
            return
        else:
            _record_fallback("dpapi_unavailable_or_failed")

    # Fallback to Fernet
    f = _get_fernet(store_path)
    token_enc = f.encrypt(refresh_token.encode("utf-8")).decode("ascii")
    entries[key] = {"enc": "fernet", "v": token_enc}
    _save_store_file(store_path, data)
    if sys.platform != "win32":
        _record_fallback("non_windows_platform")


def get_token(user_id: str, provider: str) -> str | None:
    """Get refresh token for (user_id, provider), or None if not present."""
    store_path = _get_store_path()
    data = _load_store_file(store_path)
    entries = data.get("entries", {})
    key = f"{user_id}\x00{provider}"
    rec = entries.get(key)
    if rec is None or not isinstance(rec, dict):
        return None
    enc = rec.get("enc")
    v = rec.get("v")
    if not isinstance(v, str):
        return None
    try:
        if enc == "dpapi":
            raw = base64.b64decode(v.encode("ascii"))
            out = _try_dpapi_unprotect(raw)
            if out is None:
                return None
            return out.decode("utf-8")
        if enc == "fernet":
            f = _get_fernet(store_path)
            return f.decrypt(v.encode("ascii")).decode("utf-8")
    except Exception:
        return None
    return None


def delete_token(user_id: str, provider: str) -> None:
    """Delete refresh token for (user_id, provider). No-op if absent."""
    store_path = _get_store_path()
    data = _load_store_file(store_path)
    entries = data.get("entries", {})
    key = f"{user_id}\x00{provider}"
    if key in entries:
        del entries[key]
        _save_store_file(store_path, data)


def os_store_fallback_recorded() -> bool:
    """Return True if a fallback from OS store was recorded (for inspection/tests)."""
    try:
        store_path = _get_store_path()
        meta_path = _meta_path_for(store_path)
        if meta_path.is_file():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(meta, dict) and meta.get("os_store_fallback") is True:
                return True
    except Exception:  # noqa: S110
        pass
    return _FALLBACK_REASON is not None


# Aliases
save_refresh_token = save_token
get_refresh_token = get_token
delete_refresh_token = delete_token
