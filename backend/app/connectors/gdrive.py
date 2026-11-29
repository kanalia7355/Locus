"""Per-user OAuth original-storage connector for Google Drive (DATA-008 / T-PH7-203).

Authorization decisions (``can_read``) are evaluated exclusively with the Locus
user's own OAuth refresh/access token stored through ``app.credentials``.
Service-account or delegated credentials are never treated as proof that a user
may read an item, and link-sharing metadata is never accepted without the user
having consented and being able to read the item with their own token.

Reusable OAuth read-decision helpers (``OAuthTokenClient``, ``evaluate_oauth_can_read``,
``ensure_outbound_host_allowed``) live here so subsequent per-user OAuth source
connectors (e.g. Box in T-PH7-204) share the same fail-closed decision shape.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from app import credentials
from app.connectors.base import SourceObject
from app.connectors.oauth import refresh_token as oauth_refresh_token
from app.deployment import DeploymentConfig, is_outbound_allowed, load_deployment_config
from app.formats import format_for

logger = logging.getLogger(__name__)

GOOGLE_OAUTH_HOST = "oauth2.googleapis.com"
GOOGLE_API_HOST = "www.googleapis.com"
GOOGLE_ALLOWED_HOSTS: tuple[str, ...] = (GOOGLE_OAUTH_HOST, GOOGLE_API_HOST)

TOKEN_URL = f"https://{GOOGLE_OAUTH_HOST}/token"
FILES_URL = f"https://{GOOGLE_API_HOST}/drive/v3/files"
CHANGES_URL = f"https://{GOOGLE_API_HOST}/drive/v3/changes"
CHANGES_START_TOKEN_URL = f"{CHANGES_URL}/startPageToken"

LIST_FIELDS = "files(id,name,mimeType,md5Checksum,headRevisionId,size,modifiedTime),nextPageToken"
FILE_META_FIELDS = (
    "id,name,mimeType,trashed,headRevisionId,modifiedTime,md5Checksum,capabilities(canDownload)"
)
PERMISSION_META_FIELDS = (
    "id,trashed,headRevisionId,modifiedTime,shared,"
    "permissions(id,type,role,deleted,expirationTime),permissionIds"
)

GOOGLE_APPS_PREFIX = "application/vnd.google-apps."
FOLDER_MIME = f"{GOOGLE_APPS_PREFIX}folder"
DOCUMENT_MIME = f"{GOOGLE_APPS_PREFIX}document"
SPREADSHEET_MIME = f"{GOOGLE_APPS_PREFIX}spreadsheet"

CLIENT_ID_ENV = "LOCUS_GDRIVE_CLIENT_ID"
CLIENT_SECRET_ENV = "_".join(("LOCUS", "GDRIVE", "CLIENT", "SECRET"))
OAUTH_CLIENT_ID_ENV = "LOCUS_OAUTH_CLIENT_ID"
OAUTH_CLIENT_SECRET_ENV = "_".join(("LOCUS", "OAUTH", "CLIENT", "SECRET"))

TOKEN_LIFETIME_SECONDS = 3600
TOKEN_EXPIRY_SKEW_SECONDS = 60
REQUEST_TIMEOUT_SECONDS = 30.0
POLL_INTERVAL_SECONDS = 600

_DRIVE_ID = re.compile(r"^[A-Za-z0-9_-]+$")

REASON_UNCONSENTED_USER = "unconsented_user"
REASON_TOKEN_REFRESH_FAILED = "token_refresh_failed"  # noqa: S105 — refusal reason code, not a credential
REASON_EGRESS_DENIED = "egress_denied"
REASON_INVALID_OBJECT = "invalid_object"
REASON_INVALID_SOURCE = "invalid_source"
REASON_UNSUPPORTED_NATIVE = "unsupported_google_native"
REASON_OUT_OF_SCOPE = "out_of_scope"
REASON_UNREADABLE = "unreadable"
REASON_UNREACHABLE = "source_unreachable"
REASON_PERMISSION_DENIED = "permission_denied"
REASON_UNDECIDABLE = "undecidable"


@dataclass(frozen=True)
class SourceRejection:
    """Observable refusal record; never carries tokens, keys, or raw responses."""

    object_id: str
    reason: str
    detail: str = ""


def ensure_outbound_host_allowed(
    url: str,
    *,
    connector_hosts: tuple[str, ...],
    environ: Mapping[str, str] | None = None,
    deployment: DeploymentConfig | None = None,
) -> bool:
    """Return True only when ``url`` targets an explicitly enumerated HTTPS host.

    Both the deployment outbound allowlist (``ALLOW_CLOUD_EGRESS`` from T-PH7-207)
    and ``connector_hosts`` must permit the target host. Default deployment
    posture (``ALLOW_CLOUD_EGRESS`` unset or ``false``) denies all outbound hosts
    before any socket is opened.
    """

    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        return False
    if parsed.scheme.lower() != "https":
        return False
    if parsed.username or parsed.password:
        return False
    host = (parsed.host or "").strip().lower().rstrip(".")
    if not host or "*" in host:
        return False
    allowed_connector = {entry.strip().lower() for entry in connector_hosts if entry.strip()}
    if host not in allowed_connector:
        return False
    try:
        cfg = deployment if deployment is not None else load_deployment_config(environ)
    except RuntimeError:
        return False
    return is_outbound_allowed(host, cfg)


def resolve_user_refresh_token(
    user_id: str,
    provider: str,
    *,
    user_resolver: Callable[[str], str | None] | None = None,
    token_getter: Callable[[str, str], str | None] = credentials.get_token,
) -> str | None:
    """Look up a user's stored OAuth refresh token strictly by consented identity.

    No fuzzy or attribute-based matching is performed. If ``user_resolver`` maps a
    Locus username to its exact ``Principal.id`` (the key written at OAuth
    callback time), that exact ID is checked as well; an unconsented user returns
    ``None``.
    """

    candidate = user_id.strip() if isinstance(user_id, str) else ""
    if not candidate:
        return None
    direct = token_getter(candidate, provider)
    if isinstance(direct, str) and direct:
        return direct
    if user_resolver is not None:
        resolved = user_resolver(candidate)
        if isinstance(resolved, str) and resolved and resolved != candidate:
            mapped = token_getter(resolved, provider)
            if isinstance(mapped, str) and mapped:
                return mapped
    return None


class OAuthTokenClient:
    """Per-user OAuth access-token cache + refresh helper without exposing secrets.

    Cached access tokens live inside a closure rather than instance attributes so
    ``vars(...)`` / ``repr(...)`` never leak token material.
    """

    def __init__(
        self,
        *,
        provider: str,
        token_url: str,
        connector_hosts: tuple[str, ...],
        client_id: str,
        client_secret: str,
        environ: Mapping[str, str] | None = None,
        transport: httpx.BaseTransport | None = None,
        destination: Any = None,
        user_resolver: Callable[[str], str | None] | None = None,
        token_getter: Callable[[str, str], str | None] = credentials.get_token,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.provider = provider
        self.token_url = token_url
        self.connector_hosts = connector_hosts
        self._environ = environ
        self._transport = transport
        self._destination = destination
        self._user_resolver = user_resolver
        self._token_getter = token_getter
        self._now = now
        self._lock = threading.Lock()

        def _read_client() -> tuple[str, str]:
            return client_id, client_secret

        cache: dict[tuple[str, str], tuple[str, float]] = {}

        def _get_cached(user_key: str, refresh_digest: str) -> tuple[str | None, float]:
            entry = cache.get((user_key, refresh_digest))
            if entry is None:
                return None, 0.0
            return entry

        def _set_cached(
            user_key: str, refresh_digest: str, access_token: str | None, expires_at: float
        ) -> None:
            stale = [k for k in cache if k[0] == user_key]
            for k in stale:
                cache.pop(k, None)
            if access_token is not None:
                cache[(user_key, refresh_digest)] = (access_token, expires_at)

        self._read_client = _read_client
        self._get_cached = _get_cached
        self._set_cached = _set_cached

    def __repr__(self) -> str:
        return f"OAuthTokenClient(provider={self.provider!r})"

    def has_consent(self, user_id: str) -> bool:
        return (
            resolve_user_refresh_token(
                user_id,
                self.provider,
                user_resolver=self._user_resolver,
                token_getter=self._token_getter,
            )
            is not None
        )

    def invalidate(self, user_id: str) -> None:
        with self._lock:
            self._set_cached(user_id, "", None, 0.0)

    def access_token_for(
        self, user_id: str, *, force_refresh: bool = False
    ) -> tuple[str | None, str | None]:
        """Return ``(access_token, failure_reason)`` for ``user_id``."""

        refresh_tok = resolve_user_refresh_token(
            user_id,
            self.provider,
            user_resolver=self._user_resolver,
            token_getter=self._token_getter,
        )
        if not refresh_tok:
            return None, REASON_UNCONSENTED_USER

        if not ensure_outbound_host_allowed(
            self.token_url,
            connector_hosts=self.connector_hosts,
            environ=self._environ,
        ):
            return None, REASON_EGRESS_DENIED

        refresh_digest = hashlib.sha256(refresh_tok.encode("utf-8")).hexdigest()
        now = self._now()
        if not force_refresh:
            with self._lock:
                cached, expiry = self._get_cached(user_id, refresh_digest)
            if cached is not None and now < expiry:
                return cached, None

        cid, csecret = self._read_client()
        try:
            if self._destination is not None:
                token_data = oauth_refresh_token(
                    refresh_token=refresh_tok,
                    client_id=cid,
                    client_secret=csecret,
                    token_endpoint=self.token_url,
                    destination=self._destination,
                )
            elif self._transport is not None:
                with httpx.Client(
                    transport=self._transport,
                    timeout=REQUEST_TIMEOUT_SECONDS,
                    trust_env=False,
                    follow_redirects=False,
                ) as client:
                    resp = client.post(
                        self.token_url,
                        data={
                            "grant_type": "refresh_token",
                            "refresh_token": refresh_tok,
                            "client_id": cid,
                            "client_secret": csecret,
                        },
                    )
                if resp.status_code != 200:
                    with self._lock:
                        self._set_cached(user_id, refresh_digest, None, 0.0)
                    return None, REASON_TOKEN_REFRESH_FAILED
                payload = resp.json()
                if not isinstance(payload, dict):
                    return None, REASON_TOKEN_REFRESH_FAILED
                token_data = payload
            else:
                token_data = oauth_refresh_token(
                    refresh_token=refresh_tok,
                    client_id=cid,
                    client_secret=csecret,
                    token_endpoint=self.token_url,
                )
        except Exception:
            with self._lock:
                self._set_cached(user_id, refresh_digest, None, 0.0)
            logger.warning(
                "oauth token refresh failed",
                extra={"provider": self.provider},
            )
            return None, REASON_TOKEN_REFRESH_FAILED

        access_tok = token_data.get("access_token") if isinstance(token_data, Mapping) else None
        if not isinstance(access_tok, str) or not access_tok.strip():
            with self._lock:
                self._set_cached(user_id, refresh_digest, None, 0.0)
            return None, REASON_TOKEN_REFRESH_FAILED

        try:
            lifetime = float(token_data.get("expires_in", TOKEN_LIFETIME_SECONDS))
        except (TypeError, ValueError):
            lifetime = float(TOKEN_LIFETIME_SECONDS)
        if lifetime <= 0:
            with self._lock:
                self._set_cached(user_id, refresh_digest, None, 0.0)
            return None, REASON_TOKEN_REFRESH_FAILED

        with self._lock:
            self._set_cached(
                user_id,
                refresh_digest,
                access_tok,
                now + max(lifetime - TOKEN_EXPIRY_SKEW_SECONDS, 0.0),
            )
        return access_tok, None


def evaluate_oauth_can_read(
    *,
    user_id: str,
    object_id: str,
    token_client: OAuthTokenClient,
    probe: Callable[[str], httpx.Response],
    interpret_response: Callable[[httpx.Response], tuple[bool | None, str | None]],
    record_rejection: Callable[[str, str, str], None] | None = None,
) -> bool | None:
    """Shared per-user OAuth ``can_read`` flow (reusable across Drive and Box).

    1. Unconsented user (no stored refresh token) -> ``False``.
    2. Token refresh failure / revoked / expired / egress blocked -> ``None`` / ``False``
       (never ``True``; callers fail closed).
    3. Probes the target object using the user's own bearer token; on HTTP 401
       refreshes once and retries once.
    4. Transport errors or malformed/unexpected statuses return ``None`` (fail closed).
    """

    token, err = token_client.access_token_for(user_id, force_refresh=False)
    if token is None:
        reason = err or REASON_TOKEN_REFRESH_FAILED
        if record_rejection is not None:
            record_rejection(object_id, reason, "")
        if reason == REASON_UNCONSENTED_USER:
            return False
        return None

    try:
        response = probe(token)
    except httpx.HTTPError:
        if record_rejection is not None:
            record_rejection(object_id, REASON_UNREACHABLE, "transport_error")
        return None
    except Exception:
        if record_rejection is not None:
            record_rejection(object_id, REASON_UNDECIDABLE, "probe_error")
        return None

    if response.status_code == 401:
        token_client.invalidate(user_id)
        token, err = token_client.access_token_for(user_id, force_refresh=True)
        if token is None:
            if record_rejection is not None:
                record_rejection(object_id, err or REASON_TOKEN_REFRESH_FAILED, "unauthorized")
            return None
        try:
            response = probe(token)
        except httpx.HTTPError:
            if record_rejection is not None:
                record_rejection(object_id, REASON_UNREACHABLE, "transport_error")
            return None
        except Exception:
            if record_rejection is not None:
                record_rejection(object_id, REASON_UNDECIDABLE, "probe_error")
            return None
        if response.status_code == 401:
            if record_rejection is not None:
                record_rejection(object_id, REASON_TOKEN_REFRESH_FAILED, "unauthorized")
            return False

    decision, refusal_reason = interpret_response(response)
    if decision is not True and refusal_reason and record_rejection is not None:
        record_rejection(object_id, refusal_reason, f"status_{response.status_code}")
    return decision


def permission_hash_for_drive_metadata(payload: Mapping[str, Any]) -> str | None:
    """Compute a deterministic SHA-256 digest of permission-relevant metadata.

    Raw permission structures and user emails are never stored; only the digest is
    returned so ``Service.source_cycle`` can detect changes on its 10-minute poll.
    """

    file_id = str(payload.get("id") or "").strip()
    if not file_id or bool(payload.get("trashed")):
        return None
    revision = (
        str(payload.get("headRevisionId") or "").strip()
        or str(payload.get("modifiedTime") or "").strip()
    )
    normalized_perms: list[dict[str, Any]] = []
    raw_perms = payload.get("permissions")
    if isinstance(raw_perms, list):
        for entry in raw_perms:
            if not isinstance(entry, Mapping):
                continue
            normalized_perms.append(
                {
                    "id": str(entry.get("id") or ""),
                    "type": str(entry.get("type") or ""),
                    "role": str(entry.get("role") or ""),
                    "deleted": bool(entry.get("deleted", False)),
                    "expirationTime": str(entry.get("expirationTime") or ""),
                }
            )
    normalized_perms.sort(key=lambda item: (item["id"], item["type"], item["role"]))
    perm_ids = payload.get("permissionIds")
    sorted_ids = (
        sorted(str(pid) for pid in perm_ids if isinstance(pid, (str, int)))
        if isinstance(perm_ids, list)
        else []
    )
    canonical = {
        "id": file_id,
        "revision": revision,
        "shared": bool(payload.get("shared", False)),
        "permissionIds": sorted_ids,
        "permissions": normalized_perms,
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _drive_revision(entry: Mapping[str, Any]) -> str:
    head = str(entry.get("headRevisionId") or "").strip()
    if head:
        return head
    modified = str(entry.get("modifiedTime") or "").strip()
    if modified:
        return f"modified:{modified}"
    checksum = str(entry.get("md5Checksum") or "").strip()
    if checksum:
        return f"md5:{checksum}"
    return ""


def _interpret_drive_probe(
    response: httpx.Response,
    *,
    record_native: Callable[[str], None] | None = None,
) -> tuple[bool | None, str | None]:
    """Interpret a Drive v3 ``files.get`` response read with the user's own token."""

    if response.status_code in {403, 404}:
        return False, REASON_PERMISSION_DENIED
    if response.status_code != 200:
        return None, REASON_UNDECIDABLE
    try:
        data = response.json()
    except ValueError:
        return None, REASON_UNDECIDABLE
    if not isinstance(data, Mapping):
        return None, REASON_UNDECIDABLE
    if bool(data.get("trashed", False)):
        return False, REASON_PERMISSION_DENIED
    capabilities = data.get("capabilities")
    if isinstance(capabilities, Mapping):
        if "canDownload" in capabilities and capabilities.get("canDownload") is False:
            return False, REASON_PERMISSION_DENIED
    mime_type = str(data.get("mimeType") or "").strip()
    if mime_type == FOLDER_MIME:
        return False, REASON_OUT_OF_SCOPE
    if mime_type.startswith(GOOGLE_APPS_PREFIX):
        if record_native is not None:
            record_native(mime_type)
        return False, REASON_UNSUPPORTED_NATIVE
    name = str(data.get("name") or "").strip()
    if name and format_for(name) is None:
        return False, REASON_OUT_OF_SCOPE
    return True, None


class GoogleDriveSourceConnector:
    """Google Drive ``SourceConnector`` enforcing per-user OAuth read permissions.

    - ``accepts_notifications()`` returns ``False``: inbound webhooks are not
      exposed; changes are polled on the 10-minute (600 s) ``SourceScheduler``
      cycle, while any loss of permission takes effect immediately on live
      ``can_read`` checks without waiting for the next poll.
    - Google Docs / Spreadsheets and other ``application/vnd.google-apps.*``
      items are not converted here; they are recorded in ``self.rejections`` with
      ``REASON_UNSUPPORTED_NATIVE`` so callers/operators can observe why they are
      out of scope rather than silently recording empty content.
    """

    kind = "gdrive"

    def __init__(
        self,
        source_id: str = "gdrive-source",
        *,
        folder_id: str = "",
        actor_user_id: str = "",
        env: Mapping[str, str] | None = None,
        transport: httpx.BaseTransport | None = None,
        token_destination: Any = None,
        user_resolver: Callable[[str], str | None] | None = None,
        token_getter: Callable[[str, str], str | None] = credentials.get_token,
        now: Callable[[], float] = time.time,
    ) -> None:
        environment = os.environ if env is None else env
        client_id = str(
            environment.get(CLIENT_ID_ENV)
            or environment.get(OAUTH_CLIENT_ID_ENV)
            or "locus-gdrive-client"
        ).strip()
        client_secret = str(
            environment.get(CLIENT_SECRET_ENV) or environment.get(OAUTH_CLIENT_SECRET_ENV) or ""
        ).strip()

        self.source_id = source_id
        self.folder_id = (
            folder_id.strip() or str(environment.get("LOCUS_GDRIVE_FOLDER_ID", "")).strip()
        )
        self.actor_user_id = actor_user_id.strip()
        self.poll_interval_seconds = POLL_INTERVAL_SECONDS
        self.rejections: list[SourceRejection] = []
        self._environ = environment
        self._transport = transport
        self._client = httpx.Client(
            transport=transport,
            timeout=REQUEST_TIMEOUT_SECONDS,
            trust_env=False,
            follow_redirects=False,
        )
        self._token_client = OAuthTokenClient(
            provider="gdrive",
            token_url=TOKEN_URL,
            connector_hosts=GOOGLE_ALLOWED_HOSTS,
            client_id=client_id,
            client_secret=client_secret,
            environ=environment,
            transport=transport,
            destination=token_destination,
            user_resolver=user_resolver,
            token_getter=token_getter,
            now=now,
        )
        self._page_token: str | None = None

    def __repr__(self) -> str:
        return (
            f"GoogleDriveSourceConnector(source_id={self.source_id!r}, "
            f"folder_id={self.folder_id!r})"
        )

    def close(self) -> None:
        self._client.close()

    def accepts_notifications(self) -> bool:
        return False

    def _record_rejection(self, object_id: str, reason: str, detail: str = "") -> None:
        self.rejections.append(SourceRejection(object_id=object_id, reason=reason, detail=detail))
        logger.info(
            "gdrive source object rejected",
            extra={"source_id": self.source_id, "object_id": object_id, "reason": reason},
        )

    def _authorized_get(
        self, user_id: str, url: str, params: Mapping[str, str]
    ) -> tuple[httpx.Response | None, str | None]:
        if not ensure_outbound_host_allowed(
            url,
            connector_hosts=GOOGLE_ALLOWED_HOSTS,
            environ=self._environ,
        ):
            self._record_rejection("", REASON_EGRESS_DENIED, "outbound_host_not_allowed")
            return None, REASON_EGRESS_DENIED

        token, err = self._token_client.access_token_for(user_id, force_refresh=False)
        if token is None:
            return None, err or REASON_TOKEN_REFRESH_FAILED

        try:
            resp = self._client.get(
                url,
                params=dict(params),
                headers={"Authorization": f"Bearer {token}"},
            )
        except httpx.HTTPError:
            return None, REASON_UNREACHABLE

        if resp.status_code != 401:
            return resp, None

        self._token_client.invalidate(user_id)
        token, err = self._token_client.access_token_for(user_id, force_refresh=True)
        if token is None:
            return None, err or REASON_TOKEN_REFRESH_FAILED
        try:
            resp = self._client.get(
                url,
                params=dict(params),
                headers={"Authorization": f"Bearer {token}"},
            )
        except httpx.HTTPError:
            return None, REASON_UNREACHABLE
        return resp, None

    def _select_listing_user(self, explicit_user_id: str | None = None) -> str:
        if explicit_user_id and explicit_user_id.strip():
            return explicit_user_id.strip()
        return self.actor_user_id

    def poll_changes(self, *, user_id: str | None = None) -> list[str]:
        """Poll the Drive v3 ``changes`` endpoint using a user's OAuth token.

        Returns changed file IDs observed since the previous page token (or initializes
        the start page token on first call). Raises ``RuntimeError`` with sanitized
        detail if outbound egress is disallowed or the endpoint fails.
        """

        actor = self._select_listing_user(user_id)
        if not actor:
            return []
        if self._page_token is None:
            resp, err = self._authorized_get(actor, CHANGES_START_TOKEN_URL, {})
            if resp is None or resp.status_code != 200:
                raise RuntimeError(f"gdrive changes startPageToken unavailable ({err or 'http'})")
            try:
                body = resp.json()
            except ValueError as exc:
                raise RuntimeError("gdrive changes startPageToken was not JSON") from exc
            start_tok = body.get("startPageToken") if isinstance(body, Mapping) else None
            if not isinstance(start_tok, str) or not start_tok.strip():
                raise RuntimeError("gdrive changes startPageToken missing")
            self._page_token = start_tok.strip()
            return []

        changed_ids: list[str] = []
        cursor: str | None = self._page_token
        while cursor:
            resp, err = self._authorized_get(
                actor,
                CHANGES_URL,
                {
                    "pageToken": cursor,
                    "fields": "nextPageToken,newStartPageToken,changes(fileId,removed)",
                },
            )
            if resp is None or resp.status_code != 200:
                raise RuntimeError(f"gdrive changes poll failed ({err or 'http'})")
            try:
                body = resp.json()
            except ValueError as exc:
                raise RuntimeError("gdrive changes response was not JSON") from exc
            if not isinstance(body, Mapping):
                raise RuntimeError("gdrive changes response invalid")
            changes = body.get("changes")
            if isinstance(changes, list):
                for item in changes:
                    if isinstance(item, Mapping):
                        fid = str(item.get("fileId") or "").strip()
                        if _DRIVE_ID.fullmatch(fid) is not None:
                            changed_ids.append(fid)
            new_start = body.get("newStartPageToken")
            next_page = body.get("nextPageToken")
            if isinstance(next_page, str) and next_page.strip():
                cursor = next_page.strip()
            else:
                if isinstance(new_start, str) and new_start.strip():
                    self._page_token = new_start.strip()
                cursor = None
        return changed_ids

    def list_objects(self, source_id: str, *, user_id: str | None = None) -> list[SourceObject]:
        self.rejections.clear()
        folder = self.folder_id or source_id.strip()
        if not folder:
            return []
        if _DRIVE_ID.fullmatch(folder) is None:
            self._record_rejection(folder, REASON_INVALID_SOURCE)
            return []
        actor = self._select_listing_user(user_id)
        if not actor:
            return []

        objects: list[SourceObject] = []
        cursor: str | None = None
        while True:
            params: dict[str, str] = {
                "q": f"'{folder}' in parents and trashed=false",
                "fields": LIST_FIELDS,
            }
            if cursor:
                params["pageToken"] = cursor
            resp, err = self._authorized_get(actor, FILES_URL, params)
            if resp is None:
                self._record_rejection(folder, err or REASON_UNREACHABLE)
                raise RuntimeError("google drive listing unavailable")
            if resp.status_code in {401, 403, 404}:
                self._record_rejection(folder, REASON_PERMISSION_DENIED)
                if cursor is None and resp.status_code in {403, 404}:
                    return []
                raise RuntimeError("google drive listing denied")
            if resp.status_code != 200:
                self._record_rejection(folder, REASON_UNREACHABLE)
                raise RuntimeError("google drive listing failed")
            try:
                payload = resp.json()
            except ValueError as exc:
                raise RuntimeError("google drive listing response was not JSON") from exc
            files = payload.get("files") if isinstance(payload, Mapping) else None
            if not isinstance(files, list):
                raise RuntimeError("google drive listing carried no files")

            for entry in files:
                if not isinstance(entry, Mapping):
                    self._record_rejection("", REASON_INVALID_OBJECT)
                    continue
                oid = str(entry.get("id") or "").strip()
                if _DRIVE_ID.fullmatch(oid) is None:
                    self._record_rejection(oid, REASON_INVALID_OBJECT)
                    continue
                name = str(entry.get("name") or "").strip()
                mime_type = str(entry.get("mimeType") or "").strip()
                if mime_type == FOLDER_MIME:
                    self._record_rejection(oid, REASON_OUT_OF_SCOPE, "folder")
                    continue
                if mime_type.startswith(GOOGLE_APPS_PREFIX):
                    # Format conversion is out of scope for T-PH7-203: record
                    # Google Docs / Spreadsheets / Slides explicitly as unsupported
                    # rather than silently returning empty content.
                    self._record_rejection(oid, REASON_UNSUPPORTED_NATIVE, mime_type)
                    continue
                doc_format = format_for(name)
                if doc_format is None:
                    self._record_rejection(oid, REASON_OUT_OF_SCOPE, "unsupported_format")
                    continue
                try:
                    size = max(int(str(entry.get("size") or "0")), 0)
                except ValueError:
                    size = 0
                if size > doc_format.max_bytes:
                    self._record_rejection(oid, REASON_OUT_OF_SCOPE, "too_large")
                    continue
                revision = _drive_revision(entry)
                if not revision:
                    self._record_rejection(oid, REASON_INVALID_OBJECT, "missing_revision")
                    continue
                objects.append(SourceObject(object_id=oid, revision=revision, name=name))

            next_cursor = payload.get("nextPageToken") if isinstance(payload, Mapping) else None
            if isinstance(next_cursor, str) and next_cursor.strip():
                cursor = next_cursor.strip()
            else:
                break
        return objects

    def read_object(self, source_id: str, object_id: str, *, user_id: str | None = None) -> str:
        if _DRIVE_ID.fullmatch(object_id) is None:
            self._record_rejection(object_id, REASON_INVALID_OBJECT)
            raise KeyError(object_id)
        actor = self._select_listing_user(user_id)
        if not actor:
            self._record_rejection(object_id, REASON_UNCONSENTED_USER)
            raise PermissionError("google drive user consent required")

        meta_resp, meta_err = self._authorized_get(
            actor, f"{FILES_URL}/{object_id}", {"fields": FILE_META_FIELDS}
        )
        if meta_resp is None or meta_resp.status_code != 200:
            self._record_rejection(object_id, meta_err or REASON_UNREADABLE)
            raise KeyError(object_id)
        try:
            meta = meta_resp.json()
        except ValueError as exc:
            self._record_rejection(object_id, REASON_UNREADABLE, "invalid_json")
            raise KeyError(object_id) from exc
        if not isinstance(meta, Mapping):
            self._record_rejection(object_id, REASON_UNREADABLE)
            raise KeyError(object_id)
        mime_type = str(meta.get("mimeType") or "").strip()
        if mime_type.startswith(GOOGLE_APPS_PREFIX):
            self._record_rejection(object_id, REASON_UNSUPPORTED_NATIVE, mime_type)
            raise ValueError(f"unsupported google native format: {mime_type}")
        name = str(meta.get("name") or "").strip()
        doc_format = format_for(name)
        if doc_format is None:
            self._record_rejection(object_id, REASON_OUT_OF_SCOPE, "unsupported_format")
            raise ValueError("unsupported format")

        media_resp, media_err = self._authorized_get(
            actor, f"{FILES_URL}/{object_id}", {"alt": "media"}
        )
        if media_resp is None or media_resp.status_code != 200:
            self._record_rejection(object_id, media_err or REASON_UNREADABLE)
            raise KeyError(object_id)
        raw = media_resp.content
        if len(raw) > doc_format.max_bytes:
            self._record_rejection(object_id, REASON_OUT_OF_SCOPE, "too_large")
            raise ValueError("object exceeds format byte limit")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            self._record_rejection(object_id, REASON_OUT_OF_SCOPE, "not_utf8")
            raise ValueError("object is not utf-8 text") from exc
        if not text.strip():
            self._record_rejection(object_id, REASON_OUT_OF_SCOPE, "empty")
            raise ValueError("object content is empty")
        return text

    def can_read(self, source_id: str, object_id: str, user_id: str) -> bool | None:
        if not object_id or _DRIVE_ID.fullmatch(object_id) is None:
            self._record_rejection(str(object_id), REASON_INVALID_OBJECT)
            return False

        url = f"{FILES_URL}/{object_id}"
        if not ensure_outbound_host_allowed(
            url,
            connector_hosts=GOOGLE_ALLOWED_HOSTS,
            environ=self._environ,
        ):
            self._record_rejection(object_id, REASON_EGRESS_DENIED)
            return None

        def _probe(access_token: str) -> httpx.Response:
            return self._client.get(
                url,
                params={"fields": FILE_META_FIELDS},
                headers={"Authorization": f"Bearer {access_token}"},
            )

        def _interpret(resp: httpx.Response) -> tuple[bool | None, str | None]:
            return _interpret_drive_probe(
                resp,
                record_native=lambda mime: self._record_rejection(
                    object_id, REASON_UNSUPPORTED_NATIVE, mime
                ),
            )

        return evaluate_oauth_can_read(
            user_id=user_id,
            object_id=object_id,
            token_client=self._token_client,
            probe=_probe,
            interpret_response=_interpret,
            record_rejection=self._record_rejection,
        )

    def permission_hash(
        self, source_id: str, object_id: str, *, user_id: str | None = None
    ) -> str | None:
        if not object_id or _DRIVE_ID.fullmatch(object_id) is None:
            self._record_rejection(str(object_id), REASON_INVALID_OBJECT)
            return None
        actor = self._select_listing_user(user_id)
        if not actor:
            return None
        resp, err = self._authorized_get(
            actor,
            f"{FILES_URL}/{object_id}",
            {"fields": PERMISSION_META_FIELDS},
        )
        if resp is None or resp.status_code != 200:
            if err:
                self._record_rejection(object_id, err)
            return None
        try:
            payload = resp.json()
        except ValueError:
            return None
        if not isinstance(payload, Mapping):
            return None
        return permission_hash_for_drive_metadata(payload)
