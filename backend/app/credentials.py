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
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from filelock import FileLock

if TYPE_CHECKING:
    from cryptography.fernet import Fernet

_LOG = logging.getLogger(__name__)

_FALLBACK_REASON: str | None = None
_META_PATH: Path | None = None

# Threads of this process share the file lock too: FileLock alone only excludes
# other processes, so a thread-level RLock keeps concurrent read-modify-write
# cycles from interleaving on the same handle.
_LOCAL_STORE_LOCK = threading.RLock()


class CredentialStoreCorruptedError(RuntimeError):
    """Raised when an existing credential store cannot be read or is malformed.

    The message never contains token values or the file's raw content; callers
    must treat it as a refusal to touch (and therefore overwrite) the store.
    """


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


@contextmanager
def _store_lock(store_path: Path) -> Iterator[None]:
    """Serialise a whole read-modify-write cycle across threads and processes.

    The lock file lives next to the store (``<store>.lock``) and is opened only
    after the parent directory exists, so first-run initialisation is safe too.
    """
    store_path.parent.mkdir(parents=True, exist_ok=True)
    with _LOCAL_STORE_LOCK:
        with FileLock(str(store_path) + ".lock", timeout=30):
            yield


def _load_store_file(store_path: Path) -> dict[str, Any]:
    if not store_path.is_file():
        # Only a missing store may initialise: an unreadable or malformed one
        # must never collapse to ``{}`` or the next save would erase every
        # other user's token.
        return {"version": 1, "entries": {}}
    try:
        data = json.loads(store_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CredentialStoreCorruptedError(
            f"credential store {store_path} is unreadable; refusing to overwrite it"
        ) from exc
    if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
        raise CredentialStoreCorruptedError(
            f"credential store {store_path} is malformed; refusing to overwrite it"
        )
    data.setdefault("version", 1)
    return data


def _save_store_file(store_path: Path, data: dict[str, Any]) -> None:
    store_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=store_path.parent,
            prefix=store_path.name + ".",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, store_path)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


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
    with _store_lock(store_path):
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
    with _store_lock(store_path):
        data = _load_store_file(store_path)
        entries = data["entries"]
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
    with _store_lock(store_path):
        data = _load_store_file(store_path)
        entries = data["entries"]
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
