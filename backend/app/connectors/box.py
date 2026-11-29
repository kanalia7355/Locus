"""Per-user OAuth original-storage connector for Box (DATA-008 / T-PH7-204).

Authorization decisions (``can_read``) are evaluated exclusively with the Locus
user's own OAuth refresh/access token stored through ``app.credentials`` (provider
``"box"``). Client Credentials Grant (CCG) enterprise tokens, ``As-User``
delegation headers, and open shared links are never sent or accepted as proof
that a user may read an item.

To avoid designing or writing the per-user OAuth decision twice, this connector
reuses ``OAuthTokenClient``, ``evaluate_oauth_can_read``,
``ensure_outbound_host_allowed``, ``resolve_user_refresh_token``,
``SourceRejection``, and ``POLL_INTERVAL_SECONDS`` directly from
``app.connectors.gdrive`` (``T-PH7-203``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from collections import deque
from collections.abc import Callable, Mapping
from typing import Any

import httpx

from app import credentials
from app.connectors.base import SourceObject
from app.connectors.gdrive import (
    OAUTH_CLIENT_ID_ENV,
    OAUTH_CLIENT_SECRET_ENV,
    POLL_INTERVAL_SECONDS,
    REASON_EGRESS_DENIED,
    REASON_INVALID_OBJECT,
    REASON_INVALID_SOURCE,
    REASON_OUT_OF_SCOPE,
    REASON_PERMISSION_DENIED,
    REASON_TOKEN_REFRESH_FAILED,
    REASON_UNCONSENTED_USER,
    REASON_UNDECIDABLE,
    REASON_UNREACHABLE,
    REASON_UNREADABLE,
    REQUEST_TIMEOUT_SECONDS,
    OAuthTokenClient,
    SourceRejection,
    ensure_outbound_host_allowed,
    evaluate_oauth_can_read,
    resolve_user_refresh_token,
)
from app.formats import format_for

logger = logging.getLogger(__name__)

BOX_API_HOST = "api.box.com"
BOX_DL_HOST = "dl.boxcloud.com"
BOX_PUBLIC_DL_HOST = "public.boxcloud.com"
BOX_ALLOWED_HOSTS: tuple[str, ...] = (BOX_API_HOST, BOX_DL_HOST, BOX_PUBLIC_DL_HOST)

TOKEN_URL = f"https://{BOX_API_HOST}/oauth2/token"
API_BASE_URL = f"https://{BOX_API_HOST}/2.0"
EVENTS_URL = f"{API_BASE_URL}/events"

FOLDER_ITEM_FIELDS = "id,type,name,sha1,size,modified_at,file_version,item_status"
FILE_META_FIELDS = "id,type,name,sha1,size,modified_at,file_version,item_status,permissions"
PERMISSION_META_FIELDS = "id,type,sha1,modified_at,file_version,item_status,shared_link,permissions"

CLIENT_ID_ENV = "LOCUS_BOX_CLIENT_ID"
CLIENT_SECRET_ENV = "_".join(("LOCUS", "BOX", "CLIENT", "SECRET"))

PAGE_LIMIT = 1000
MAX_DEPTH = 8
MAX_ITEMS = 1000
MAX_REDIRECTS = 5

_BOX_ID = re.compile(r"^[A-Za-z0-9_-]+$")
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_BOX_NOTE_SUFFIX = ".boxnote"
_BOX_NOTE_TYPES = frozenset({"boxnote", "box_note"})

REASON_UNSUPPORTED_BOX_NOTE = "unsupported_box_note"

__all__ = [
    "BOX_ALLOWED_HOSTS",
    "BoxSourceConnector",
    "OAuthTokenClient",
    "POLL_INTERVAL_SECONDS",
    "REASON_EGRESS_DENIED",
    "REASON_INVALID_OBJECT",
    "REASON_INVALID_SOURCE",
    "REASON_OUT_OF_SCOPE",
    "REASON_PERMISSION_DENIED",
    "REASON_TOKEN_REFRESH_FAILED",
    "REASON_UNCONSENTED_USER",
    "REASON_UNDECIDABLE",
    "REASON_UNREACHABLE",
    "REASON_UNREADABLE",
    "REASON_UNSUPPORTED_BOX_NOTE",
    "SourceRejection",
    "ensure_outbound_host_allowed",
    "evaluate_oauth_can_read",
    "permission_hash_for_box_metadata",
    "resolve_user_refresh_token",
]


def _is_box_note(item_type: str, name: str) -> bool:
    normalized_type = item_type.strip().lower()
    if normalized_type in _BOX_NOTE_TYPES:
        return True
    return name.strip().lower().endswith(_BOX_NOTE_SUFFIX)


def _box_revision(entry: Mapping[str, Any]) -> str:
    file_version = entry.get("file_version")
    if isinstance(file_version, Mapping):
        version_id = str(file_version.get("id") or "").strip()
        if version_id:
            return version_id
    sha1 = str(entry.get("sha1") or "").strip()
    if sha1:
        return sha1
    modified = str(entry.get("modified_at") or "").strip()
    if modified:
        return f"modified:{modified}"
    return ""


def permission_hash_for_box_metadata(
    file_payload: Mapping[str, Any],
    collaborations_payload: Mapping[str, Any] | None = None,
) -> str | None:
    """Compute a deterministic SHA-256 digest of Box permission-relevant metadata.

    Raw collaboration structures and user emails are never stored; only the
    canonical SHA-256 digest is returned so ``Service.source_cycle`` can detect
    permission changes on its 10-minute poll.
    """

    file_id = str(file_payload.get("id") or "").strip()
    item_status = str(file_payload.get("item_status") or "active").strip().lower()
    if not file_id or item_status != "active":
        return None

    revision = _box_revision(file_payload)
    shared_link = file_payload.get("shared_link")
    shared_summary: dict[str, Any] | None = None
    if isinstance(shared_link, Mapping):
        sl_perms = shared_link.get("permissions")
        shared_summary = {
            "access": str(shared_link.get("access") or ""),
            "effective_access": str(shared_link.get("effective_access") or ""),
            "can_download": bool(sl_perms.get("can_download", False))
            if isinstance(sl_perms, Mapping)
            else False,
        }

    normalized_collabs: list[dict[str, Any]] = []
    raw_entries = (
        collaborations_payload.get("entries")
        if isinstance(collaborations_payload, Mapping)
        else None
    )
    if isinstance(raw_entries, list):
        for entry in raw_entries:
            if not isinstance(entry, Mapping):
                continue
            accessible_by = entry.get("accessible_by")
            principal_type = ""
            principal_id = ""
            if isinstance(accessible_by, Mapping):
                principal_type = str(accessible_by.get("type") or "")
                principal_id = str(accessible_by.get("id") or "")
            normalized_collabs.append(
                {
                    "id": str(entry.get("id") or ""),
                    "role": str(entry.get("role") or ""),
                    "status": str(entry.get("status") or ""),
                    "principal_type": principal_type,
                    "principal_id": principal_id,
                    "expires_at": str(entry.get("expires_at") or ""),
                }
            )
    normalized_collabs.sort(
        key=lambda item: (
            item["id"],
            item["principal_type"],
            item["principal_id"],
            item["role"],
            item["status"],
        )
    )

    canonical = {
        "id": file_id,
        "revision": revision,
        "shared_link": shared_summary,
        "collaborations": normalized_collabs,
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _interpret_box_probe(
    response: httpx.Response,
) -> tuple[bool | None, str | None]:
    """Interpret a Box v2 ``GET /files/{id}`` response read with the user's own token."""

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

    item_status = str(data.get("item_status") or "active").strip().lower()
    if item_status != "active":
        return False, REASON_PERMISSION_DENIED

    item_type = str(data.get("type") or "").strip()
    name = str(data.get("name") or "").strip()
    if _is_box_note(item_type, name):
        return False, REASON_UNSUPPORTED_BOX_NOTE
    if item_type and item_type != "file":
        return False, REASON_OUT_OF_SCOPE

    permissions = data.get("permissions")
    if isinstance(permissions, Mapping):
        if "can_download" in permissions and permissions.get("can_download") is False:
            return False, REASON_PERMISSION_DENIED

    if name and format_for(name) is None:
        return False, REASON_OUT_OF_SCOPE
    return True, None


class BoxSourceConnector:
    """Box ``SourceConnector`` enforcing per-user OAuth read permissions.

    - Shares ``OAuthTokenClient``, ``evaluate_oauth_can_read``, and
      ``ensure_outbound_host_allowed`` with ``GoogleDriveSourceConnector``
      (``T-PH7-203``) so the fail-closed per-user OAuth decision is implemented
      in a single place.
    - ``As-User`` delegation headers and CCG enterprise tokens are never sent or
      trusted for ``can_read``.
    - ``accepts_notifications()`` returns ``False``: no inbound Box webhook
      endpoint is exposed; changes are polled on a 10-minute (``600`` s) cycle,
      while permission loss takes effect immediately on live ``can_read`` checks.
    - Box Notes (``.boxnote`` / ``boxnote`` items) are explicitly recorded with
      ``REASON_UNSUPPORTED_BOX_NOTE`` and rejected rather than silently yielding
      empty content.
    """

    kind = "box"

    def __init__(
        self,
        source_id: str = "box-source",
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
            or "locus-box-client"
        ).strip()
        client_secret = str(
            environment.get(CLIENT_SECRET_ENV) or environment.get(OAUTH_CLIENT_SECRET_ENV) or ""
        ).strip()

        self.source_id = source_id
        self.folder_id = (
            folder_id.strip() or str(environment.get("LOCUS_BOX_FOLDER_ID", "")).strip()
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
            provider="box",
            token_url=TOKEN_URL,
            connector_hosts=BOX_ALLOWED_HOSTS,
            client_id=client_id,
            client_secret=client_secret,
            environ=environment,
            transport=transport,
            destination=token_destination,
            user_resolver=user_resolver,
            token_getter=token_getter,
            now=now,
        )
        self._stream_position: str | None = None

    def __repr__(self) -> str:
        return f"BoxSourceConnector(source_id={self.source_id!r}, folder_id={self.folder_id!r})"

    def close(self) -> None:
        self._client.close()

    def accepts_notifications(self) -> bool:
        return False

    def _record_rejection(self, object_id: str, reason: str, detail: str = "") -> None:
        self.rejections.append(SourceRejection(object_id=object_id, reason=reason, detail=detail))
        logger.info(
            "box source object rejected",
            extra={"source_id": self.source_id, "object_id": object_id, "reason": reason},
        )

    def _authorized_get(
        self, user_id: str, url: str, params: Mapping[str, str] | None = None
    ) -> tuple[httpx.Response | None, str | None]:
        """Authorized GET using ``user_id``'s own OAuth token (never ``As-User``)."""

        if not ensure_outbound_host_allowed(
            url,
            connector_hosts=BOX_ALLOWED_HOSTS,
            environ=self._environ,
        ):
            self._record_rejection("", REASON_EGRESS_DENIED, "outbound_host_not_allowed")
            return None, REASON_EGRESS_DENIED

        token, err = self._token_client.access_token_for(user_id, force_refresh=False)
        if token is None:
            return None, err or REASON_TOKEN_REFRESH_FAILED

        query = dict(params) if params is not None else None
        try:
            resp = self._client.get(
                url,
                params=query,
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
                params=query,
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
        """Poll Box ``/2.0/events`` using a user's OAuth token (no inbound webhooks)."""

        actor = self._select_listing_user(user_id)
        if not actor:
            return []

        if self._stream_position is None:
            resp, err = self._authorized_get(
                actor, EVENTS_URL, {"stream_position": "now", "stream_type": "all"}
            )
            if resp is None or resp.status_code != 200:
                raise RuntimeError(f"box events stream_position unavailable ({err or 'http'})")
            try:
                body = resp.json()
            except ValueError as exc:
                raise RuntimeError("box events response was not JSON") from exc
            next_pos = body.get("next_stream_position") if isinstance(body, Mapping) else None
            if next_pos is None or not str(next_pos).strip():
                raise RuntimeError("box events next_stream_position missing")
            self._stream_position = str(next_pos).strip()
            return []

        changed_ids: list[str] = []
        cursor: str | None = self._stream_position
        for _ in range(16):
            if not cursor:
                break
            resp, err = self._authorized_get(
                actor,
                EVENTS_URL,
                {"stream_position": cursor, "stream_type": "all"},
            )
            if resp is None or resp.status_code != 200:
                raise RuntimeError(f"box events poll failed ({err or 'http'})")
            try:
                body = resp.json()
            except ValueError as exc:
                raise RuntimeError("box events response was not JSON") from exc
            if not isinstance(body, Mapping):
                raise RuntimeError("box events response invalid")

            entries = body.get("entries")
            if isinstance(entries, list):
                for ev in entries:
                    if not isinstance(ev, Mapping):
                        continue
                    source = ev.get("source")
                    if not isinstance(source, Mapping):
                        continue
                    src_type = str(source.get("type") or "").strip()
                    if src_type == "file":
                        fid = str(source.get("id") or "").strip()
                        if _BOX_ID.fullmatch(fid) is not None:
                            changed_ids.append(fid)
                    elif isinstance(source.get("item"), Mapping):
                        item_ref = source["item"]
                        if str(item_ref.get("type") or "").strip() == "file":
                            fid = str(item_ref.get("id") or "").strip()
                            if _BOX_ID.fullmatch(fid) is not None:
                                changed_ids.append(fid)

            next_pos = body.get("next_stream_position")
            next_pos_str = str(next_pos).strip() if next_pos is not None else ""
            if next_pos_str:
                self._stream_position = next_pos_str
            if not entries or next_pos_str == cursor:
                break
            cursor = next_pos_str
        return changed_ids

    def list_objects(self, source_id: str, *, user_id: str | None = None) -> list[SourceObject]:
        self.rejections.clear()
        root_folder = self.folder_id or source_id.strip()
        if not root_folder:
            return []
        if _BOX_ID.fullmatch(root_folder) is None:
            self._record_rejection(root_folder, REASON_INVALID_SOURCE)
            return []
        actor = self._select_listing_user(user_id)
        if not actor:
            return []

        objects: list[SourceObject] = []
        visited_folders: set[str] = {root_folder}
        pending: deque[tuple[str, int]] = deque([(root_folder, 0)])
        started = False

        while pending:
            folder_id, depth = pending.popleft()
            offset = 0
            while True:
                resp, err = self._authorized_get(
                    actor,
                    f"{API_BASE_URL}/folders/{folder_id}/items",
                    {
                        "fields": FOLDER_ITEM_FIELDS,
                        "limit": str(PAGE_LIMIT),
                        "offset": str(offset),
                    },
                )
                is_initial_root = not started
                started = True
                if resp is None:
                    self._record_rejection(folder_id, err or REASON_UNREACHABLE)
                    raise RuntimeError("box listing unavailable")
                if resp.status_code in {401, 403, 404}:
                    self._record_rejection(folder_id, REASON_PERMISSION_DENIED)
                    if is_initial_root and resp.status_code in {403, 404}:
                        return []
                    raise RuntimeError("box listing denied")
                if resp.status_code != 200:
                    self._record_rejection(folder_id, REASON_UNREACHABLE)
                    raise RuntimeError("box listing failed")

                try:
                    payload = resp.json()
                except ValueError as exc:
                    raise RuntimeError("box listing response was not JSON") from exc
                entries = payload.get("entries") if isinstance(payload, Mapping) else None
                if not isinstance(entries, list):
                    raise RuntimeError("box listing carried no entries")

                for entry in entries:
                    if not isinstance(entry, Mapping):
                        self._record_rejection("", REASON_INVALID_OBJECT)
                        continue
                    oid = str(entry.get("id") or "").strip()
                    if _BOX_ID.fullmatch(oid) is None:
                        self._record_rejection(oid, REASON_INVALID_OBJECT)
                        continue
                    item_type = str(entry.get("type") or "").strip()
                    name = str(entry.get("name") or "").strip()

                    if item_type == "folder":
                        if oid in visited_folders:
                            continue
                        if depth < MAX_DEPTH:
                            visited_folders.add(oid)
                            pending.append((oid, depth + 1))
                        else:
                            self._record_rejection(oid, REASON_OUT_OF_SCOPE, "depth_limit")
                        continue

                    if _is_box_note(item_type, name):
                        # Box Notes are not plain files and format conversion is out
                        # of scope in T-PH7-204: record an explicit unsupported reason
                        # rather than silently yielding empty content.
                        self._record_rejection(
                            oid,
                            REASON_UNSUPPORTED_BOX_NOTE,
                            item_type or _BOX_NOTE_SUFFIX,
                        )
                        continue

                    if item_type != "file":
                        self._record_rejection(oid, REASON_OUT_OF_SCOPE, item_type)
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
                    revision = _box_revision(entry)
                    if not revision:
                        self._record_rejection(oid, REASON_INVALID_OBJECT, "missing_revision")
                        continue
                    if len(objects) >= MAX_ITEMS:
                        self._record_rejection(oid, REASON_OUT_OF_SCOPE, "item_limit")
                        return objects
                    objects.append(SourceObject(object_id=oid, revision=revision, name=name))

                if not entries:
                    break
                next_offset = offset + len(entries)
                total_count = payload.get("total_count") if isinstance(payload, Mapping) else None
                if isinstance(total_count, int):
                    if next_offset >= total_count:
                        break
                elif len(entries) < PAGE_LIMIT:
                    break
                offset = next_offset
        return objects

    def _download_bytes(self, actor: str, object_id: str) -> bytes:
        content_url = f"{API_BASE_URL}/files/{object_id}/content"
        resp, err = self._authorized_get(actor, content_url)
        if resp is None:
            self._record_rejection(object_id, err or REASON_UNREADABLE)
            raise KeyError(object_id)
        if resp.status_code in _REDIRECT_STATUSES:
            location = resp.headers.get("Location", "").strip()
            if not location:
                self._record_rejection(object_id, REASON_EGRESS_DENIED, "missing_redirect_location")
                raise KeyError(object_id)
            try:
                target_url = str(resp.url.join(location))
            except httpx.InvalidURL as exc:
                self._record_rejection(object_id, REASON_EGRESS_DENIED, "invalid_redirect_location")
                raise KeyError(object_id) from exc

            def _check_hop(request: httpx.Request) -> None:
                if not ensure_outbound_host_allowed(
                    str(request.url),
                    connector_hosts=BOX_ALLOWED_HOSTS,
                    environ=self._environ,
                ):
                    self._record_rejection(object_id, REASON_EGRESS_DENIED, "redirect_host_denied")
                    raise httpx.ConnectError("box redirect host not allowed", request=request)

            if not ensure_outbound_host_allowed(
                target_url,
                connector_hosts=BOX_ALLOWED_HOSTS,
                environ=self._environ,
            ):
                self._record_rejection(object_id, REASON_EGRESS_DENIED, "redirect_host_denied")
                raise KeyError(object_id)

            with httpx.Client(
                transport=self._transport,
                timeout=REQUEST_TIMEOUT_SECONDS,
                trust_env=False,
                follow_redirects=True,
                max_redirects=MAX_REDIRECTS,
                event_hooks={"request": [_check_hop]},
            ) as dl_client:
                try:
                    resp = dl_client.get(target_url)
                except httpx.HTTPError as exc:
                    self._record_rejection(object_id, REASON_UNREACHABLE, "download_failed")
                    raise KeyError(object_id) from exc

        if resp.status_code != 200:
            self._record_rejection(object_id, REASON_UNREADABLE)
            raise KeyError(object_id)
        return resp.content

    def read_object(self, source_id: str, object_id: str, *, user_id: str | None = None) -> str:
        if _BOX_ID.fullmatch(object_id) is None:
            self._record_rejection(object_id, REASON_INVALID_OBJECT)
            raise KeyError(object_id)
        actor = self._select_listing_user(user_id)
        if not actor:
            self._record_rejection(object_id, REASON_UNCONSENTED_USER)
            raise PermissionError("box user consent required")

        meta_resp, meta_err = self._authorized_get(
            actor, f"{API_BASE_URL}/files/{object_id}", {"fields": FILE_META_FIELDS}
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

        item_type = str(meta.get("type") or "").strip()
        name = str(meta.get("name") or "").strip()
        if _is_box_note(item_type, name):
            self._record_rejection(
                object_id,
                REASON_UNSUPPORTED_BOX_NOTE,
                item_type or _BOX_NOTE_SUFFIX,
            )
            raise ValueError(f"unsupported box note format: {item_type or _BOX_NOTE_SUFFIX}")
        if item_type != "file":
            self._record_rejection(object_id, REASON_OUT_OF_SCOPE, item_type)
            raise ValueError("unsupported box item type")

        doc_format = format_for(name)
        if doc_format is None:
            self._record_rejection(object_id, REASON_OUT_OF_SCOPE, "unsupported_format")
            raise ValueError("unsupported format")

        raw = self._download_bytes(actor, object_id)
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
        if not object_id or _BOX_ID.fullmatch(object_id) is None:
            self._record_rejection(str(object_id), REASON_INVALID_OBJECT)
            return False

        url = f"{API_BASE_URL}/files/{object_id}"
        if not ensure_outbound_host_allowed(
            url,
            connector_hosts=BOX_ALLOWED_HOSTS,
            environ=self._environ,
        ):
            self._record_rejection(object_id, REASON_EGRESS_DENIED)
            return None

        def _probe(access_token: str) -> httpx.Response:
            # Strictly only ``Authorization: Bearer <user_token>`` — NEVER ``As-User``.
            return self._client.get(
                url,
                params={"fields": FILE_META_FIELDS},
                headers={"Authorization": f"Bearer {access_token}"},
            )

        return evaluate_oauth_can_read(
            user_id=user_id,
            object_id=object_id,
            token_client=self._token_client,
            probe=_probe,
            interpret_response=_interpret_box_probe,
            record_rejection=self._record_rejection,
        )

    def permission_hash(
        self, source_id: str, object_id: str, *, user_id: str | None = None
    ) -> str | None:
        if not object_id or _BOX_ID.fullmatch(object_id) is None:
            self._record_rejection(str(object_id), REASON_INVALID_OBJECT)
            return None
        actor = self._select_listing_user(user_id)
        if not actor:
            return None

        meta_resp, meta_err = self._authorized_get(
            actor,
            f"{API_BASE_URL}/files/{object_id}",
            {"fields": PERMISSION_META_FIELDS},
        )
        if meta_resp is None or meta_resp.status_code != 200:
            if meta_err:
                self._record_rejection(object_id, meta_err)
            return None
        try:
            file_payload = meta_resp.json()
        except ValueError:
            return None
        if not isinstance(file_payload, Mapping):
            return None

        collab_resp, _ = self._authorized_get(
            actor,
            f"{API_BASE_URL}/files/{object_id}/collaborations",
        )
        collab_payload: Mapping[str, Any] | None = None
        if collab_resp is not None and collab_resp.status_code == 200:
            try:
                parsed = collab_resp.json()
                if isinstance(parsed, Mapping):
                    collab_payload = parsed
            except ValueError:
                collab_payload = None

        return permission_hash_for_box_metadata(file_payload, collab_payload)
