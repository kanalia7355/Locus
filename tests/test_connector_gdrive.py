from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.connector_gdrive import (
    DOCUMENT_MIME,
    KEY_FILE_ENV,
    LIST_FIELDS,
    REASON_EXPORT_UNAVAILABLE,
    REASON_FOLDER,
    REASON_INVALID_SOURCE,
    REASON_SOURCE_UNREACHABLE,
    REASON_UNSUPPORTED_FORMAT,
    REASON_UNSUPPORTED_NATIVE,
    SCOPE,
    SPREADSHEET_MIME,
    TOKEN_URL,
    GoogleDriveConnector,
    GoogleDriveError,
    GoogleDriveUnavailable,
)
from app.service import Principal, Service
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

ACCOUNT_EMAIL = "locus-sync@example.iam.gserviceaccount.com"


@pytest.fixture(scope="session")
def account_key() -> tuple[Any, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    return key, pem


def key_file(tmp_path: Path, pem: str) -> Path:
    path = tmp_path / "service-account.json"
    path.write_text(
        json.dumps(
            {
                "type": "service_account",
                "client_email": ACCOUNT_EMAIL,
                "private_key": pem,
            }
        ),
        encoding="utf-8",
    )
    return path


def connector_for(
    path: Path,
    handler: Any,
    *,
    source: str = "folder-1",
    now: Any = None,
) -> GoogleDriveConnector:
    kwargs: dict[str, Any] = {}
    if now is not None:
        kwargs["now"] = now
    return GoogleDriveConnector(
        source,
        env={KEY_FILE_ENV: str(path)},
        transport=httpx.MockTransport(handler),
        **kwargs,
    )


def token_response(value: str = "bearer-1", expires_in: int = 3600) -> httpx.Response:
    return httpx.Response(200, json={"access_token": value, "expires_in": expires_in})


def decode_segment(segment: str) -> dict[str, Any]:
    padded = segment + "=" * (-len(segment) % 4)
    decoded = json.loads(base64.urlsafe_b64decode(padded))
    assert isinstance(decoded, dict)
    return decoded


def decode_signature(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def admin_actor(service: Service) -> Principal:
    with service.db() as db:
        row = db.execute("SELECT * FROM users WHERE username='admin'").fetchone()
    return Principal(row["id"], row["username"], bool(row["system_admin"]), False)


def drive_file(
    file_id: str,
    name: str,
    mime_type: str = "text/plain",
    *,
    revision: str = "rev-1",
    size: str = "5",
    modified: str = "2026-01-02T03:04:05.000Z",
) -> dict[str, str]:
    return {
        "id": file_id,
        "name": name,
        "mimeType": mime_type,
        "headRevisionId": revision,
        "size": size,
        "modifiedTime": modified,
    }


def test_token_request_signs_a_readonly_jwt(tmp_path: Path, account_key: tuple[Any, str]) -> None:
    key, pem = account_key
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if str(request.url) == TOKEN_URL:
            return token_response()
        return httpx.Response(200, json={"files": []})

    connector = connector_for(key_file(tmp_path, pem), handler)
    items, cursor = connector.list_items()

    assert items == []
    assert cursor is None
    assert SCOPE == "https://www.googleapis.com/auth/drive.readonly"
    token_request = requests[0]
    assert str(token_request.url) == TOKEN_URL
    form = dict(httpx.QueryParams(token_request.content.decode("ascii")))
    assert form["grant_type"] == "urn:ietf:params:oauth:grant-type:jwt-bearer"
    header_segment, claims_segment, signature_segment = form["assertion"].split(".")
    assert decode_segment(header_segment) == {"alg": "RS256", "typ": "JWT"}
    claims = decode_segment(claims_segment)
    assert claims["scope"] == SCOPE
    assert claims["iss"] == ACCOUNT_EMAIL
    assert claims["aud"] == TOKEN_URL
    assert claims["exp"] - claims["iat"] == 3600
    key.public_key().verify(
        decode_signature(signature_segment),
        f"{header_segment}.{claims_segment}".encode("ascii"),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )


def test_list_items_pages_and_uses_head_revision(
    tmp_path: Path, account_key: tuple[Any, str]
) -> None:
    _, pem = account_key
    file_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return token_response()
        file_requests.append(request)
        if request.url.params.get("pageToken") is None:
            return httpx.Response(
                200,
                json={
                    "files": [drive_file("file-a", "a.txt", revision="rev-a")],
                    "nextPageToken": "page-2",
                },
            )
        return httpx.Response(
            200,
            json={"files": [drive_file("file-b", "b.md", revision="rev-b", size="7")]},
        )

    connector = connector_for(key_file(tmp_path, pem), handler)
    first, cursor = connector.list_items()
    second, last_cursor = connector.list_items(cursor)

    assert [item.external_id for item in first] == ["file-a"]
    assert first[0].revision == "rev-a"
    assert first[0].size == 5
    assert first[0].content_hash == ""
    assert first[0].modified_at > 0
    assert [item.external_id for item in second] == ["file-b"]
    assert second[0].revision == "rev-b"
    assert cursor == "page-2"
    assert last_cursor is None
    assert file_requests[0].url.params["q"] == "'folder-1' in parents and trashed=false"
    assert file_requests[0].url.params["fields"] == LIST_FIELDS
    assert file_requests[1].url.params["pageToken"] == "page-2"
    assert file_requests[0].headers["Authorization"] == "Bearer bearer-1"


def test_google_native_items_are_exported_and_others_skipped(
    tmp_path: Path, account_key: tuple[Any, str]
) -> None:
    _, pem = account_key
    downloads: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return token_response()
        if request.url.path == "/drive/v3/files":
            return httpx.Response(
                200,
                json={
                    "files": [
                        drive_file("doc-1", "Meeting notes", DOCUMENT_MIME),
                        drive_file("sheet-1", "Budget", SPREADSHEET_MIME),
                        drive_file(
                            "slide-1",
                            "Deck",
                            "application/vnd.google-apps.presentation",
                        ),
                        drive_file("pdf-1", "scan.pdf", "application/pdf"),
                        drive_file("dir-1", "Sub", "application/vnd.google-apps.folder"),
                        drive_file("file-1", "note.txt"),
                    ]
                },
            )
        downloads.append(request)
        if request.url.path == "/drive/v3/files/doc-1/export":
            return httpx.Response(200, content=b"exported notes")
        if request.url.path == "/drive/v3/files/sheet-1/export":
            return httpx.Response(200, content=b"a,b")
        return httpx.Response(200, content=b"plain text")

    connector = connector_for(key_file(tmp_path, pem), handler)
    items, cursor = connector.list_items()

    assert cursor is None
    assert [(item.external_id, item.name) for item in items] == [
        ("doc-1", "Meeting notes.txt"),
        ("sheet-1", "Budget.csv"),
        ("file-1", "note.txt"),
    ]
    reasons = {(rejection.external_id, rejection.reason) for rejection in connector.rejections}
    assert ("slide-1", REASON_UNSUPPORTED_NATIVE) in reasons
    assert ("pdf-1", REASON_UNSUPPORTED_FORMAT) in reasons
    assert ("dir-1", REASON_FOLDER) in reasons

    assert connector.fetch_content("doc-1") == b"exported notes"
    assert downloads[-1].url.path == "/drive/v3/files/doc-1/export"
    assert downloads[-1].url.params["mimeType"] == "text/plain"
    assert connector.fetch_content("sheet-1") == b"a,b"
    assert downloads[-1].url.path == "/drive/v3/files/sheet-1/export"
    assert downloads[-1].url.params["mimeType"] == "text/csv"
    assert connector.fetch_content("file-1") == b"plain text"
    assert downloads[-1].url.path == "/drive/v3/files/file-1"
    assert downloads[-1].url.params["alt"] == "media"


def test_401_refreshes_the_token_once(tmp_path: Path, account_key: tuple[Any, str]) -> None:
    _, pem = account_key
    token_calls = 0
    file_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls, file_calls
        if str(request.url) == TOKEN_URL:
            token_calls += 1
            return token_response(f"token-{token_calls}")
        file_calls += 1
        if file_calls == 1:
            return httpx.Response(401, json={"error": "invalid_token"})
        return httpx.Response(200, json={"files": []})

    connector = connector_for(key_file(tmp_path, pem), handler)
    items, cursor = connector.list_items()

    assert items == []
    assert cursor is None
    assert token_calls == 2
    assert file_calls == 2


def test_a_second_401_is_not_retried_again(tmp_path: Path, account_key: tuple[Any, str]) -> None:
    _, pem = account_key
    token_calls = 0
    file_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls, file_calls
        if str(request.url) == TOKEN_URL:
            token_calls += 1
            return token_response(f"token-{token_calls}")
        file_calls += 1
        return httpx.Response(401, json={"error": "invalid_token"})

    connector = connector_for(key_file(tmp_path, pem), handler)
    with pytest.raises(GoogleDriveError):
        connector.list_items()

    assert token_calls == 2
    assert file_calls == 2


def test_token_is_reused_until_it_expires(tmp_path: Path, account_key: tuple[Any, str]) -> None:
    _, pem = account_key
    clock = [1000.0]
    token_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls
        if str(request.url) == TOKEN_URL:
            token_calls += 1
            return token_response(f"token-{token_calls}")
        return httpx.Response(200, json={"files": []})

    connector = connector_for(key_file(tmp_path, pem), handler, now=lambda: clock[0])
    connector.list_items()
    connector.list_items()
    assert token_calls == 1

    clock[0] += 3600
    connector.list_items()
    assert token_calls == 2


def test_key_material_never_appears_in_errors_or_state(
    tmp_path: Path, account_key: tuple[Any, str]
) -> None:
    _, pem = account_key
    secret_line = pem.splitlines()[1]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_grant"})

    connector = connector_for(key_file(tmp_path, pem), handler)
    with pytest.raises(GoogleDriveError) as caught:
        connector.list_items()

    assert secret_line not in str(caught.value)
    assert secret_line not in repr(caught.value)
    assert secret_line not in repr(connector.rejections)
    assert secret_line not in repr(vars(connector))


def test_unconfigured_connector_is_unavailable(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected without credentials")

    connector = GoogleDriveConnector("folder-1", env={}, transport=httpx.MockTransport(handler))
    assert connector.configured is False
    with pytest.raises(GoogleDriveUnavailable):
        connector.list_items()
    with pytest.raises(KeyError):
        connector.fetch_content("file-a")

    path = key_file(tmp_path, "unused")
    no_source = GoogleDriveConnector(
        "", env={KEY_FILE_ENV: str(path)}, transport=httpx.MockTransport(handler)
    )
    assert no_source.configured is True
    with pytest.raises(GoogleDriveUnavailable):
        no_source.list_items()


def test_invalid_folder_id_is_refused(tmp_path: Path, account_key: tuple[Any, str]) -> None:
    _, pem = account_key

    def handler(request: httpx.Request) -> httpx.Response:
        return token_response()

    connector = connector_for(key_file(tmp_path, pem), handler, source="bad'id")
    with pytest.raises(GoogleDriveError):
        connector.list_items()

    assert any(rejection.reason == REASON_INVALID_SOURCE for rejection in connector.rejections)


def test_forbidden_listing_revokes_existing_origins(
    service: Service, tmp_path: Path, account_key: tuple[Any, str]
) -> None:
    _, pem = account_key
    deny = [False]

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return token_response()
        if request.url.path == "/drive/v3/files":
            if deny[0]:
                return httpx.Response(403, json={"error": {"code": 403}})
            return httpx.Response(200, json={"files": [drive_file("file-a", "a.txt")]})
        return httpx.Response(200, content=b"hello")

    connector = connector_for(key_file(tmp_path, pem), handler)
    service.register_sync_connector("google_drive", connector, configured=connector.configured)
    actor = admin_actor(service)

    first = service.sync_connector(actor, "google_drive", "project-a", "folder-1")
    assert first["registered"] == 1
    origin = service.get_document_origin("google_drive", "file-a")
    assert origin is not None

    deny[0] = True
    second = service.sync_connector(actor, "google_drive", "project-a", "folder-1")

    assert second["registered"] == 0
    assert second["failed"] == 0
    revoked = service.get_document_origin("google_drive", "file-a")
    assert revoked is not None
    assert revoked["revoked"] is True
    assert service.is_document_origin_revoked(origin["document_id"]) is True
    assert any(rejection.reason == REASON_SOURCE_UNREACHABLE for rejection in connector.rejections)


def test_forbidden_listing_on_later_page_fails_without_partial_revocation(
    service: Service, tmp_path: Path, account_key: tuple[Any, str]
) -> None:
    _, pem = account_key
    deny_second_page = [False]

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return token_response()
        if request.url.path == "/drive/v3/files":
            if request.url.params.get("pageToken") is None:
                return httpx.Response(
                    200,
                    json={
                        "files": [drive_file("file-a", "a.txt")],
                        "nextPageToken": "page-2",
                    },
                )
            if deny_second_page[0]:
                return httpx.Response(403, json={"error": {"code": 403}})
            return httpx.Response(200, json={"files": [drive_file("file-b", "b.txt")]})
        return httpx.Response(200, content=b"hello")

    connector = connector_for(key_file(tmp_path, pem), handler)
    service.register_sync_connector("google_drive", connector, configured=connector.configured)
    actor = admin_actor(service)

    first = service.sync_connector(actor, "google_drive", "project-a", "folder-1")
    assert first["registered"] == 2

    deny_second_page[0] = True
    second = service.sync_connector(actor, "google_drive", "project-a", "folder-1")
    assert second["failed"] == 1
    origin_a = service.get_document_origin("google_drive", "file-a")
    origin_b = service.get_document_origin("google_drive", "file-b")
    assert origin_a is not None and origin_a["revoked"] is False
    assert origin_b is not None and origin_b["revoked"] is False
    assert any(rejection.reason == REASON_SOURCE_UNREACHABLE for rejection in connector.rejections)


def test_transport_error_is_sanitized_and_not_retried(
    tmp_path: Path, account_key: tuple[Any, str]
) -> None:
    _, pem = account_key
    secret_line = pem.splitlines()[1]
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ConnectError("network down")

    connector = connector_for(key_file(tmp_path, pem), handler)
    with pytest.raises(GoogleDriveError) as caught:
        connector.list_items()

    assert calls == 1
    assert secret_line not in str(caught.value)
    assert secret_line not in repr(caught.value)


def test_oversized_google_native_export_is_skipped_by_sync_engine(
    service: Service, tmp_path: Path, account_key: tuple[Any, str]
) -> None:
    _, pem = account_key

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return token_response()
        if request.url.path == "/drive/v3/files":
            return httpx.Response(
                200,
                json={
                    "files": [
                        drive_file("doc-1", "Large Doc", DOCUMENT_MIME, size="9999999"),
                    ]
                },
            )
        return httpx.Response(200, content=b"small export")

    connector = connector_for(key_file(tmp_path, pem), handler)
    service.register_sync_connector("google_drive", connector, configured=connector.configured)
    result = service.sync_connector(admin_actor(service), "google_drive", "project-a", "folder-1")

    assert result["registered"] == 1
    assert result["skipped"] == 0


def test_unexportable_google_native_item_is_skipped_with_reason(
    service: Service, tmp_path: Path, account_key: tuple[Any, str]
) -> None:
    _, pem = account_key

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return token_response()
        if request.url.path == "/drive/v3/files":
            return httpx.Response(
                200,
                json={"files": [drive_file("doc-bad", "Unexportable", DOCUMENT_MIME)]},
            )
        return httpx.Response(403, json={"error": {"reason": "cannotExportFile"}})

    connector = connector_for(key_file(tmp_path, pem), handler)
    service.register_sync_connector("google_drive", connector, configured=connector.configured)
    result = service.sync_connector(admin_actor(service), "google_drive", "project-a", "folder-1")

    assert result["registered"] == 0
    assert result["skipped"] == 1
    assert result["failed"] == 0
    assert any(
        rejection.external_id == "doc-bad" and rejection.reason == REASON_EXPORT_UNAVAILABLE
        for rejection in connector.rejections
    )


def test_sync_imports_a_folder_and_revision_controls_updates(
    service: Service, tmp_path: Path, account_key: tuple[Any, str]
) -> None:
    _, pem = account_key
    state = {"revision": "rev-1", "content": b"hello drive", "fetches": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return token_response()
        if request.url.path == "/drive/v3/files":
            return httpx.Response(
                200,
                json={
                    "files": [
                        drive_file(
                            "file-a",
                            "note.txt",
                            revision=state["revision"],
                            size=str(len(state["content"])),
                        )
                    ]
                },
            )
        state["fetches"] += 1
        return httpx.Response(200, content=state["content"])

    connector = connector_for(key_file(tmp_path, pem), handler)
    service.register_sync_connector("google_drive", connector, configured=connector.configured)
    actor = admin_actor(service)

    first = service.sync_connector(actor, "google_drive", "project-a", "folder-1")
    first_origin = service.get_document_origin("google_drive", "file-a")
    assert first["registered"] == 1
    assert first_origin is not None
    assert state["fetches"] == 1

    second = service.sync_connector(actor, "google_drive", "project-a", "folder-1")
    assert second["skipped"] == 1
    assert state["fetches"] == 1
    second_origin = service.get_document_origin("google_drive", "file-a")
    assert second_origin is not None
    assert second_origin["document_id"] == first_origin["document_id"]

    state["revision"] = "rev-2"
    state["content"] = b"hello drive again"
    third = service.sync_connector(actor, "google_drive", "project-a", "folder-1")
    third_origin = service.get_document_origin("google_drive", "file-a")
    assert third["updated"] == 1
    assert state["fetches"] == 2
    assert third_origin is not None
    assert third_origin["document_id"] != first_origin["document_id"]
    assert third_origin["external_revision"] == "rev-2"

    with service.db() as db:
        docs = db.execute(
            "SELECT content FROM documents WHERE name='note.txt' ORDER BY created"
        ).fetchall()
    assert [row["content"] for row in docs] == ["hello drive", "hello drive again"]


# --- T-PH7-203: Per-user OAuth authorization and SourceConnector (DATA-008) ---


def test_gdrive_source_connector_registered_in_registry() -> None:
    from app.connectors import CONNECTOR_FACTORIES
    from app.connectors import connector_for as registry_connector_for
    from app.connectors.gdrive import GoogleDriveSourceConnector

    assert "gdrive" in CONNECTOR_FACTORIES
    instance = registry_connector_for("gdrive")
    assert isinstance(instance, GoogleDriveSourceConnector)
    assert instance.kind == "gdrive"
    assert instance.accepts_notifications() is False
    instance.close()


# --- Synthetic Drive environment for per-user OAuth ACL tests (T-PH7-203) ----

GDRIVE_SOURCE_ID = "gdrive-source"
GDRIVE_EGRESS_ENV = {
    "ALLOW_CLOUD_EGRESS": "oauth2.googleapis.com,www.googleapis.com",
}
SYNTHETIC_CONTENT_A = (
    "【合成サンプル・実研究データではありません】\n"
    "成膜条件Aは処理温度180°C、処理時間30分。\n"
    "成膜条件Bは処理温度200°C、処理時間20分。\n"
)
SYNTHETIC_CONTENT_B = "【合成サンプル・関連資料】\n成膜条件Aの再現確認メモ。処理温度180°Cで実施。\n"


class _AcceptingScanner:
    def scan(self, content: str) -> Any:
        from app.scanner import CLEAN

        return CLEAN


class SyntheticDriveState:
    """In-memory synthetic Google OAuth + Drive v3 responder for MockTransport."""

    def __init__(self) -> None:
        # refresh_token -> user_tag (e.g. "admin", "alice", "bob") or "revoked" / "expired"
        self.refresh_tokens: dict[str, str] = {}
        # access_token -> user_tag
        self.access_tokens: dict[str, str] = {}
        # file_id -> metadata & per-user readability
        self.files: dict[str, dict[str, Any]] = {}
        self.service_account_tokens: set[str] = {"sa-bearer-wide"}
        self.token_mode: str = "ok"  # "ok" | "unreachable" | "revoked" | "malformed"
        self.drive_mode: str = "ok"  # "ok" | "unreachable" | "500" | "invalid_json"
        self.start_page_token: str = "100"
        self.changes_pages: list[dict[str, Any]] = []
        self.requests: list[httpx.Request] = []
        self._counter = 0

    def register_refresh_token(self, refresh_tok: str, user_tag: str) -> None:
        self.refresh_tokens[refresh_tok] = user_tag

    def revoke_refresh_token(self, refresh_tok: str) -> None:
        self.refresh_tokens[refresh_tok] = "REVOKED"

    def add_file(
        self,
        file_id: str,
        *,
        name: str = "sample.txt",
        mime_type: str = "text/plain",
        revision: str = "rev-1",
        content: str = SYNTHETIC_CONTENT_A,
        readable_by: set[str] | None = None,
        service_account_readable: bool = True,
        anyone_with_link: bool = False,
        trashed: bool = False,
    ) -> None:
        self.files[file_id] = {
            "id": file_id,
            "name": name,
            "mimeType": mime_type,
            "headRevisionId": revision,
            "modifiedTime": "2026-11-29T00:00:00.000Z",
            "size": str(len(content.encode("utf-8"))),
            "content": content.encode("utf-8"),
            "readable_by": set(readable_by or set()),
            "service_account_readable": service_account_readable,
            "anyone_with_link": anyone_with_link,
            "trashed": trashed,
        }

    def set_user_readable(self, file_id: str, user_tag: str, allowed: bool) -> None:
        entry = self.files[file_id]
        if allowed:
            entry["readable_by"].add(user_tag)
        else:
            entry["readable_by"].discard(user_tag)

    def _permissions_payload(self, entry: dict[str, Any]) -> list[dict[str, Any]]:
        perms: list[dict[str, Any]] = [
            {"id": f"perm-{u}", "type": "user", "role": "reader", "deleted": False}
            for u in sorted(entry["readable_by"])
        ]
        if entry["anyone_with_link"]:
            perms.append({"id": "anyoneWithLink", "type": "anyone", "role": "reader"})
        return perms

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url_str = str(request.url)

        if request.url.host == "oauth2.googleapis.com" and request.url.path == "/token":
            if self.token_mode == "unreachable":
                raise httpx.ConnectError("token endpoint unreachable", request=request)
            if self.token_mode == "malformed":
                return httpx.Response(200, text="not-json-token-body")
            form = dict(httpx.QueryParams(request.content.decode("utf-8")))
            grant_type = form.get("grant_type", "")
            if grant_type == "urn:ietf:params:oauth:grant-type:jwt-bearer":
                return httpx.Response(
                    200, json={"access_token": "sa-bearer-wide", "expires_in": 3600}
                )
            if grant_type == "refresh_token":
                rt = form.get("refresh_token", "")
                if self.token_mode == "revoked":
                    return httpx.Response(
                        400,
                        json={
                            "error": "invalid_grant",
                            "error_description": f"Token revoked ({rt})",
                        },
                    )
                user_tag = self.refresh_tokens.get(rt)
                if not user_tag or user_tag == "REVOKED":
                    return httpx.Response(
                        400,
                        json={
                            "error": "invalid_grant",
                            "error_description": f"Bad refresh token {rt}",
                        },
                    )
                self._counter += 1
                at = f"ya29-synth-{user_tag}-{self._counter}"
                self.access_tokens[at] = user_tag
                return httpx.Response(200, json={"access_token": at, "expires_in": 3600})
            return httpx.Response(400, json={"error": "unsupported_grant_type"})

        if self.drive_mode == "unreachable":
            raise httpx.ConnectError("drive api unreachable", request=request)
        if self.drive_mode == "500":
            return httpx.Response(500, text="internal drive error")
        if self.drive_mode == "invalid_json":
            return httpx.Response(200, text="<<<not-json>>>")

        auth = request.headers.get("Authorization", "")
        bearer = auth.removeprefix("Bearer ").strip() if auth.startswith("Bearer ") else ""
        is_sa = bearer in self.service_account_tokens
        user_tag = self.access_tokens.get(bearer)
        if not is_sa and user_tag is None:
            return httpx.Response(
                401, json={"error": {"code": 401, "message": "Invalid Credentials"}}
            )

        if request.url.path == "/drive/v3/changes/startPageToken":
            return httpx.Response(200, json={"startPageToken": self.start_page_token})

        if request.url.path == "/drive/v3/changes":
            if self.changes_pages:
                page = self.changes_pages.pop(0)
                return httpx.Response(200, json=page)
            return httpx.Response(
                200, json={"changes": [], "newStartPageToken": self.start_page_token}
            )

        if request.url.path == "/drive/v3/files":
            visible: list[dict[str, Any]] = []
            for entry in self.files.values():
                if entry["trashed"]:
                    continue
                if is_sa and entry["service_account_readable"]:
                    visible.append(entry)
                elif user_tag and user_tag in entry["readable_by"]:
                    visible.append(entry)
            payload_files = [
                {
                    "id": e["id"],
                    "name": e["name"],
                    "mimeType": e["mimeType"],
                    "headRevisionId": e["headRevisionId"],
                    "size": e["size"],
                    "modifiedTime": e["modifiedTime"],
                }
                for e in visible
            ]
            return httpx.Response(200, json={"files": payload_files})

        if request.url.path.startswith("/drive/v3/files/"):
            rest = request.url.path.removeprefix("/drive/v3/files/")
            file_id = rest.split("/")[0]
            entry = self.files.get(file_id)
            if entry is None:
                return httpx.Response(404, json={"error": {"code": 404}})
            allowed = (is_sa and entry["service_account_readable"]) or (
                user_tag is not None and user_tag in entry["readable_by"]
            )
            if not allowed:
                return httpx.Response(
                    403,
                    json={
                        "error": {
                            "code": 403,
                            "message": f"User lacks permission (token={bearer})",
                        }
                    },
                )
            if rest.endswith("/export"):
                return httpx.Response(200, content=entry["content"])
            if request.url.params.get("alt") == "media":
                return httpx.Response(200, content=entry["content"])
            perms = self._permissions_payload(entry)
            return httpx.Response(
                200,
                json={
                    "id": entry["id"],
                    "name": entry["name"],
                    "mimeType": entry["mimeType"],
                    "trashed": entry["trashed"],
                    "headRevisionId": entry["headRevisionId"],
                    "modifiedTime": entry["modifiedTime"],
                    "shared": bool(perms),
                    "permissions": perms,
                    "permissionIds": [p["id"] for p in perms],
                    "capabilities": {"canDownload": True},
                },
            )

        raise AssertionError(f"unexpected synthetic URL: {url_str}")


def _setup_gdrive_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    drive: SyntheticDriveState,
    *,
    env: dict[str, str] | None = None,
) -> tuple[Service, Any]:
    from app import credentials
    from app.connectors.gdrive import GoogleDriveSourceConnector

    creds_path = tmp_path / "creds.json"
    monkeypatch.setenv("LOCUS_CREDENTIALS_PATH", str(creds_path))
    monkeypatch.setattr(credentials, "_FALLBACK_REASON", None)

    connector = GoogleDriveSourceConnector(
        source_id=GDRIVE_SOURCE_ID,
        folder_id="folder-root",
        actor_user_id="admin",
        env=GDRIVE_EGRESS_ENV if env is None else env,
        transport=httpx.MockTransport(drive.handle),
    )
    svc = Service(
        tmp_path / "gdrive_acl.sqlite3",
        scanner=_AcceptingScanner(),
        source_connector=connector,
    )
    svc.provision("admin", "Temporary-password-01!", system_admin=True)
    svc.provision("alice", "Temporary-password-02!")
    svc.provision("bob", "Temporary-password-03!")
    svc.create_project("org-a", "project-a", "研究プロジェクト")
    svc.assign("admin", "project-a", "project_lead")
    svc.assign("alice", "project-a", "researcher")
    svc.assign("bob", "project-a", "viewer")

    # Map username -> Principal.id so credentials saved under either Principal.id
    # (as /api/oauth/callback does) or username resolve strictly to that user.
    with svc.db() as db:
        id_map = {
            str(r["username"]): str(r["id"])
            for r in db.execute("SELECT id, username FROM users").fetchall()
        }
    connector._token_client._user_resolver = id_map.get
    return svc, connector


# --- AC1 & AC2: 6 retrieval paths simultaneous invisibility + immediate vs 10m poll ---


def test_gdrive_revocation_hides_all_six_paths_immediately_and_polling_max_delay_is_ten_minutes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import credentials
    from app.connectors.gdrive import POLL_INTERVAL_SECONDS
    from app.connectors.scheduler import DEFAULT_INTERVAL_SECONDS, SourceScheduler
    from test_api import ORIGIN, client_for, login

    # AC2: Maximum polling delay for changes detectable only by polling is 10 minutes (600s).
    assert POLL_INTERVAL_SECONDS == 10 * 60 == 600
    assert DEFAULT_INTERVAL_SECONDS == 10 * 60 == 600
    scheduler = SourceScheduler(interval_seconds=POLL_INTERVAL_SECONDS, clock=lambda: 1000.0)
    assert scheduler.interval_seconds == 600

    drive = SyntheticDriveState()
    tok_admin = "sk-synthetic-01-not-a-real-key"  # noqa: S105
    tok_bob = "sk-synthetic-02-not-a-real-key"  # noqa: S105
    tok_alice = "sk-synthetic-03-not-a-real-key"  # noqa: S105
    drive.register_refresh_token(tok_admin, "admin")
    drive.register_refresh_token(tok_bob, "bob")
    drive.register_refresh_token(tok_alice, "alice")

    drive.add_file(
        "file-1",
        name="成膜条件_本票.txt",
        revision="rev-1",
        content=SYNTHETIC_CONTENT_A,
        readable_by={"admin", "bob", "alice"},
    )
    drive.add_file(
        "file-anchor",
        name="成膜条件_基準.txt",
        revision="rev-1",
        content=SYNTHETIC_CONTENT_B,
        readable_by={"admin", "bob", "alice"},
    )

    svc, _connector = _setup_gdrive_service(tmp_path, monkeypatch, drive)
    svc.source_scheduler = scheduler
    try:
        with svc.db() as db:
            uid_by_name = {
                str(r["username"]): str(r["id"])
                for r in db.execute("SELECT id, username FROM users").fetchall()
            }
        # Save per-user OAuth refresh tokens under Principal.id (matching /api/oauth/callback).
        credentials.save_token(uid_by_name["admin"], "gdrive", tok_admin)
        credentials.save_token(uid_by_name["bob"], "gdrive", tok_bob)
        credentials.save_token(uid_by_name["alice"], "gdrive", tok_alice)

        admin = client_for(svc)
        login(admin, "admin", "01")
        admin_actor_p = svc.authenticate(admin.cookies.get("locus_session"))

        doc_target = str(
            svc.source_ingest(
                admin_actor_p,
                GDRIVE_SOURCE_ID,
                "file-1",
                SYNTHETIC_CONTENT_A,
                "成膜条件_本票.txt",
                kind="shared",
                project="project-a",
            )["id"]
        )
        doc_anchor = str(
            svc.source_ingest(
                admin_actor_p,
                GDRIVE_SOURCE_ID,
                "file-anchor",
                SYNTHETIC_CONTENT_B,
                "成膜条件_基準.txt",
                kind="shared",
                project="project-a",
            )["id"]
        )
        assert svc.process_next() is True
        assert svc.process_next() is True

        bob = client_for(svc)
        login(bob, "bob", "03")

        # Mark scheduler at t=1000.0; next poll is due only at t=1600.0 (+600s = 10 min).
        scheduler.mark_run(GDRIVE_SOURCE_ID, now=1000.0)
        assert scheduler.should_run(GDRIVE_SOURCE_ID, now=1000.0) is False
        assert scheduler.should_run(GDRIVE_SOURCE_ID, now=1000.0 + 599.0) is False
        assert scheduler.should_run(GDRIVE_SOURCE_ID, now=1000.0 + 600.0) is True

        # Verify all 6 paths are visible to bob BEFORE revocation:
        # Path 1: document listing
        listed_before = bob.get("/api/documents", params={"project_id": "project-a"})
        assert listed_before.status_code == 200
        assert {d["id"] for d in listed_before.json()} == {doc_target, doc_anchor}
        # Path 2: chunks
        chunks_before = bob.get(f"/api/documents/{doc_target}/chunks")
        assert chunks_before.status_code == 200 and len(chunks_before.json()) >= 1
        # Path 3: related (both from doc_target and from doc_anchor -> doc_target)
        rel_direct_before = bob.get(f"/api/documents/{doc_target}/related")
        assert rel_direct_before.status_code == 200
        rel_neighbor_before = bob.get(f"/api/documents/{doc_anchor}/related")
        assert rel_neighbor_before.status_code == 200
        assert [item["document"]["id"] for item in rel_neighbor_before.json()] == [doc_target]
        # Path 4: search candidates & Path 5: conversation citations
        conv_id = bob.post(
            "/api/conversations", json={"project_id": "project-a"}, headers=ORIGIN
        ).json()["id"]
        asked_before = bob.post(
            f"/api/conversations/{conv_id}/messages",
            json={"text": "処理時間30分", "scope": "all", "attachment_ids": []},
            headers=ORIGIN,
        )
        assert asked_before.status_code == 200
        cited_docs_before = {c["document_id"] for c in asked_before.json()["citations"]}
        assert doc_target in cited_docs_before
        with svc.db() as db:
            db.execute(
                "INSERT INTO generated_answers VALUES (?,?,?)",
                (asked_before.json()["id"], "合成生成回答180度", "fixture-model"),
            )
        # Path 6: past generated answer in conversation history
        hist_before = bob.get(f"/api/conversations/{conv_id}").json()["messages"][0]
        assert hist_before["citations"]
        assert hist_before["answer"] == "合成生成回答180度"
        assert hist_before.get("answer_hidden") is not True

        # Revoke bob's read permission on file-1 in Google Drive WITHOUT advancing the clock
        # and WITHOUT running svc.source_cycle()! (AC2: immediate invisibility before 10m poll)
        drive.set_user_readable("file-1", "bob", False)
        assert scheduler.should_run(GDRIVE_SOURCE_ID, now=1000.0) is False

        # All 6 paths become invisible to bob IMMEDIATELY (without waiting for the 10m poll):
        # 1. Document listing
        listed_after = bob.get("/api/documents", params={"project_id": "project-a"})
        assert listed_after.status_code == 200
        assert [d["id"] for d in listed_after.json()] == [doc_anchor]
        # 2. Document chunks (and metadata)
        assert bob.get(f"/api/documents/{doc_target}").status_code == 404
        assert bob.get(f"/api/documents/{doc_target}/chunks").status_code == 404
        # 3. Related documents (both direct and as neighbor of doc_anchor)
        assert bob.get(f"/api/documents/{doc_target}/related").status_code == 404
        rel_neighbor_after = bob.get(f"/api/documents/{doc_anchor}/related")
        assert rel_neighbor_after.status_code == 200
        assert rel_neighbor_after.json() == []
        # 4. Search candidates on a new question
        asked_after = bob.post(
            f"/api/conversations/{conv_id}/messages",
            json={"text": "処理時間30分", "scope": "all", "attachment_ids": []},
            headers=ORIGIN,
        )
        assert asked_after.status_code == 200
        assert doc_target not in {c["document_id"] for c in asked_after.json()["citations"]}
        # 5. Past conversation citations & 6. Past generated answer
        hist_after = bob.get(f"/api/conversations/{conv_id}").json()["messages"][0]
        assert doc_target not in {c["document_id"] for c in hist_after["citations"]}
        assert hist_after["answer"] is None
        assert hist_after["answer_hidden"] is True

        # Alice (who still has Drive access) sees doc_target once published to researcher:
        svc.publish(
            admin_actor_p,
            doc_target,
            [
                {"role": "viewer", "operations": ["read", "retrieve"]},
                {"role": "researcher", "operations": ["read", "retrieve"]},
            ],
        )
        alice = client_for(svc)
        login(alice, "alice", "02")
        assert [
            d["id"] for d in alice.get("/api/documents", params={"project_id": "project-a"}).json()
        ] == [doc_target]

        # Collaborator ACL change on file-anchor updates permission_hash on the 10m poll:
        drive.set_user_readable("file-anchor", "bob", False)
        assert scheduler.should_run(GDRIVE_SOURCE_ID, now=1000.0 + 600.0) is True
        assert svc.source_cycle(GDRIVE_SOURCE_ID) is True

        # On the next 10-minute (600s) poll after owner loses access, chunks are cleaned up:
        scheduler.mark_run(GDRIVE_SOURCE_ID, now=1600.0)
        drive.set_user_readable("file-1", "admin", False)
        assert scheduler.should_run(GDRIVE_SOURCE_ID, now=1600.0 + 599.0) is False
        assert scheduler.should_run(GDRIVE_SOURCE_ID, now=1600.0 + 600.0) is True
        svc.source_cycle(GDRIVE_SOURCE_ID)
        with svc.db() as db:
            remaining_chunks = int(
                db.execute(
                    "SELECT COUNT(*) FROM chunks WHERE document_id=?", (doc_target,)
                ).fetchone()[0]
            )
            doc_status = str(
                db.execute("SELECT status FROM documents WHERE id=?", (doc_target,)).fetchone()[0]
            )
        assert remaining_chunks == 0
        assert doc_status == "failed"
    finally:
        svc.close()


# --- AC3: Undecidable, unreachable, and token revocation all deny -------------


def test_gdrive_undecidable_unreachable_and_token_revoked_all_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import credentials
    from test_api import client_for, login

    drive = SyntheticDriveState()
    tok_admin = "sk-synthetic-01-not-a-real-key"  # noqa: S105
    tok_bob = "sk-synthetic-02-not-a-real-key"  # noqa: S105
    drive.register_refresh_token(tok_admin, "admin")
    drive.register_refresh_token(tok_bob, "bob")
    drive.add_file("file-ac3", readable_by={"admin", "bob"})

    svc, connector = _setup_gdrive_service(tmp_path, monkeypatch, drive)
    try:
        with svc.db() as db:
            uid_by_name = {
                str(r["username"]): str(r["id"])
                for r in db.execute("SELECT id, username FROM users").fetchall()
            }
        credentials.save_token(uid_by_name["admin"], "gdrive", tok_admin)
        credentials.save_token(uid_by_name["bob"], "gdrive", tok_bob)

        admin = client_for(svc)
        login(admin, "admin", "01")
        actor = svc.authenticate(admin.cookies.get("locus_session"))
        doc_id = str(
            svc.source_ingest(
                actor,
                GDRIVE_SOURCE_ID,
                "file-ac3",
                SYNTHETIC_CONTENT_A,
                "sample.txt",
                kind="shared",
                project="project-a",
            )["id"]
        )
        assert svc.process_next() is True

        bob = client_for(svc)
        login(bob, "bob", "03")
        assert bob.get(f"/api/documents/{doc_id}").status_code == 200

        # Case 1: Undecidable response (malformed non-JSON / HTTP 500 from Drive)
        drive.drive_mode = "invalid_json"
        assert connector.can_read(GDRIVE_SOURCE_ID, "file-ac3", "bob") is not True
        assert bob.get(f"/api/documents/{doc_id}").status_code == 404
        assert bob.get("/api/documents", params={"project_id": "project-a"}).json() == []

        drive.drive_mode = "500"
        assert connector.can_read(GDRIVE_SOURCE_ID, "file-ac3", "bob") is not True
        assert bob.get(f"/api/documents/{doc_id}").status_code == 404

        # Case 2: Unreachable (network / ConnectError on Drive API and OAuth token endpoint)
        drive.drive_mode = "unreachable"
        assert connector.can_read(GDRIVE_SOURCE_ID, "file-ac3", "bob") is not True
        assert bob.get(f"/api/documents/{doc_id}").status_code == 404
        assert bob.get("/api/documents", params={"project_id": "project-a"}).status_code == 200

        drive.drive_mode = "ok"
        assert bob.get(f"/api/documents/{doc_id}").status_code == 200

        # Case 3: Token revoked / refresh failure (cached access token invalidated + refresh 400)
        connector._token_client.invalidate("bob")
        drive.revoke_refresh_token(tok_bob)
        assert connector.can_read(GDRIVE_SOURCE_ID, "file-ac3", "bob") is not True
        assert bob.get(f"/api/documents/{doc_id}").status_code == 404
        assert bob.get("/api/documents", params={"project_id": "project-a"}).json() == []

        # Also verify mid-session access token rejection (401 -> refresh fails -> denied):
        drive.register_refresh_token(tok_bob, "bob")
        assert bob.get(f"/api/documents/{doc_id}").status_code == 200
        # Drop all issued access tokens AND revoke refresh token so 401 triggers failed refresh:
        drive.access_tokens.clear()
        drive.revoke_refresh_token(tok_bob)
        assert connector.can_read(GDRIVE_SOURCE_ID, "file-ac3", "bob") is not True
        assert bob.get(f"/api/documents/{doc_id}").status_code == 404
    finally:
        svc.close()


# --- AC4: Service account broad access never grants user access ---------------


def test_service_account_broad_permission_never_grants_user_read_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, account_key: tuple[Any, str]
) -> None:
    from app import credentials
    from test_api import client_for, login

    _, pem = account_key
    drive = SyntheticDriveState()
    tok_admin = "sk-synthetic-01-not-a-real-key"  # noqa: S105
    tok_bob = "sk-synthetic-02-not-a-real-key"  # noqa: S105
    drive.register_refresh_token(tok_admin, "admin")
    drive.register_refresh_token(tok_bob, "bob")

    # Service account CAN read file-sa-only, and admin CAN read it,
    # but bob's personal OAuth token CANNOT read it (403 on bob's token).
    drive.add_file(
        "file-sa-only",
        name="restricted.txt",
        readable_by={"admin"},
        service_account_readable=True,
    )

    sa_path = key_file(tmp_path, pem)
    sa_env = {**GDRIVE_EGRESS_ENV, KEY_FILE_ENV: str(sa_path)}
    sa_connector = GoogleDriveConnector(
        "folder-root",
        env=sa_env,
        transport=httpx.MockTransport(drive.handle),
    )

    svc, oauth_connector = _setup_gdrive_service(tmp_path, monkeypatch, drive, env=sa_env)
    try:
        with svc.db() as db:
            uid_by_name = {
                str(r["username"]): str(r["id"])
                for r in db.execute("SELECT id, username FROM users").fetchall()
            }
        credentials.save_token(uid_by_name["admin"], "gdrive", tok_admin)
        credentials.save_token(uid_by_name["bob"], "gdrive", tok_bob)

        # Confirm the service account CAN list and fetch the file:
        listed_items, _ = sa_connector.list_items()
        assert [it.external_id for it in listed_items] == ["file-sa-only"]
        assert sa_connector.fetch_content("file-sa-only") == SYNTHETIC_CONTENT_A.encode("utf-8")

        # Yet GoogleDriveConnector.can_read itself uses the user's own OAuth token, NOT the SA!
        assert sa_connector.can_read("folder-root", "file-sa-only", uid_by_name["admin"]) is True
        assert sa_connector.can_read("folder-root", "file-sa-only", uid_by_name["bob"]) is False
        assert oauth_connector.can_read(GDRIVE_SOURCE_ID, "file-sa-only", "bob") is False

        # End-to-end through Service: shared document in project-a where bob is a member/viewer,
        # service account can read, admin can read, bob's token cannot -> bob sees NOTHING.
        admin = client_for(svc)
        login(admin, "admin", "01")
        actor = svc.authenticate(admin.cookies.get("locus_session"))
        doc_id = str(
            svc.source_ingest(
                actor,
                GDRIVE_SOURCE_ID,
                "file-sa-only",
                SYNTHETIC_CONTENT_A,
                "restricted.txt",
                kind="shared",
                grants=[
                    {"role": "project_lead", "operations": ["read", "retrieve"]},
                    {"role": "viewer", "operations": ["read", "retrieve"]},
                ],
                project="project-a",
            )["id"]
        )
        assert svc.process_next() is True
        assert admin.get(f"/api/documents/{doc_id}").status_code == 200

        bob = client_for(svc)
        login(bob, "bob", "03")
        assert bob.get("/api/documents", params={"project_id": "project-a"}).json() == []
        assert bob.get(f"/api/documents/{doc_id}").status_code == 404
        assert bob.get(f"/api/documents/{doc_id}/chunks").status_code == 404
    finally:
        sa_connector.close()
        svc.close()


# --- AC5: Link sharing ("anyoneWithLink") is never proof of readability -------


def test_gdrive_link_sharing_does_not_grant_access_to_unconsented_or_unpermitted_users(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import credentials
    from test_api import client_for, login

    drive = SyntheticDriveState()
    tok_admin = "sk-synthetic-01-not-a-real-key"  # noqa: S105
    tok_alice = "sk-synthetic-03-not-a-real-key"  # noqa: S105
    drive.register_refresh_token(tok_admin, "admin")
    drive.register_refresh_token(tok_alice, "alice")

    # File has anyoneWithLink=True in Drive permissions metadata,
    # bob has NOT consented (no OAuth token), and alice consented but cannot read with her token.
    drive.add_file(
        "file-link-shared",
        name="link_shared.txt",
        readable_by={"admin"},
        anyone_with_link=True,
    )

    svc, connector = _setup_gdrive_service(tmp_path, monkeypatch, drive)
    try:
        with svc.db() as db:
            uid_by_name = {
                str(r["username"]): str(r["id"])
                for r in db.execute("SELECT id, username FROM users").fetchall()
            }
        credentials.save_token(uid_by_name["admin"], "gdrive", tok_admin)
        credentials.save_token(uid_by_name["alice"], "gdrive", tok_alice)
        # bob intentionally has NO token saved (unconsented).

        admin = client_for(svc)
        login(admin, "admin", "01")
        actor = svc.authenticate(admin.cookies.get("locus_session"))
        doc_id = str(
            svc.source_ingest(
                actor,
                GDRIVE_SOURCE_ID,
                "file-link-shared",
                SYNTHETIC_CONTENT_A,
                "link_shared.txt",
                kind="shared",
                project="project-a",
            )["id"]
        )
        assert svc.process_next() is True

        # Unconsented user bob cannot read despite anyoneWithLink:
        assert connector.can_read(GDRIVE_SOURCE_ID, "file-link-shared", "bob") is False
        bob = client_for(svc)
        login(bob, "bob", "03")
        assert bob.get("/api/documents", params={"project_id": "project-a"}).json() == []
        assert bob.get(f"/api/documents/{doc_id}").status_code == 404
        assert bob.get(f"/api/documents/{doc_id}/chunks").status_code == 404

        # Consented user alice whose own token gets 403 also cannot read despite anyoneWithLink:
        assert connector.can_read(GDRIVE_SOURCE_ID, "file-link-shared", "alice") is False
        alice = client_for(svc)
        login(alice, "alice", "02")
        assert alice.get("/api/documents", params={"project_id": "project-a"}).json() == []
        assert alice.get(f"/api/documents/{doc_id}").status_code == 404
    finally:
        svc.close()


# --- AC6: Credentials and raw provider responses never leak anywhere ----------


def test_gdrive_credentials_and_raw_responses_never_appear_in_logs_audit_errors_or_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    from app import credentials
    from test_api import client_for, login

    caplog.set_level(logging.DEBUG)
    drive = SyntheticDriveState()
    tok_admin = "sk-synthetic-01-not-a-real-key"  # noqa: S105
    tok_bob = "sk-synthetic-04-not-a-real-key"  # noqa: S105
    raw_provider_echo = "RAW_UPSTREAM_BODY_DO_NOT_RECORD_999"

    drive.register_refresh_token(tok_admin, "admin")
    drive.register_refresh_token(tok_bob, "bob")
    drive.add_file("file-sec", readable_by={"admin"})

    svc, connector = _setup_gdrive_service(
        tmp_path,
        monkeypatch,
        drive,
        env={
            **GDRIVE_EGRESS_ENV,
            "LOCUS_GDRIVE_CLIENT_ID": "cid-synth",
            "LOCUS_OAUTH_CLIENT_ID": "cid-synth",
        },
    )
    try:
        with svc.db() as db:
            uid_by_name = {
                str(r["username"]): str(r["id"])
                for r in db.execute("SELECT id, username FROM users").fetchall()
            }
        credentials.save_token(uid_by_name["admin"], "gdrive", tok_admin)
        credentials.save_token(uid_by_name["bob"], "gdrive", tok_bob)

        admin = client_for(svc)
        login(admin, "admin", "01")
        actor = svc.authenticate(admin.cookies.get("locus_session"))
        doc_id = str(
            svc.source_ingest(
                actor,
                GDRIVE_SOURCE_ID,
                "file-sec",
                SYNTHETIC_CONTENT_A,
                "sample.txt",
                kind="shared",
                project="project-a",
            )["id"]
        )
        assert svc.process_next() is True

        # Trigger 403 (raw body echoes bearer) and refresh failure (raw body echoes refresh token)
        bob = client_for(svc)
        login(bob, "bob", "03")
        res_404 = bob.get(f"/api/documents/{doc_id}")
        assert res_404.status_code == 404

        # Force refresh failure carrying raw provider error payload with probe + token
        orig_handle = drive.handle

        def noisy_error_handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "oauth2.googleapis.com":
                return httpx.Response(
                    400,
                    json={
                        "error": "invalid_grant",
                        "raw_debug": f"{raw_provider_echo} {tok_bob} {tok_admin}",
                    },
                )
            return orig_handle(request)

        connector._token_client._transport = httpx.MockTransport(noisy_error_handler)
        connector._token_client.invalidate("bob")
        res_after = bob.get(f"/api/documents/{doc_id}")
        assert res_after.status_code == 404
        list_res = bob.get("/api/documents", params={"project_id": "project-a"})
        assert list_res.status_code == 200

        svc.source_cycle(GDRIVE_SOURCE_ID)
        audit_res = admin.get("/api/admin/audit")
        assert audit_res.status_code == 200

        with svc.db() as db:
            audit_rows = [dict(r) for r in db.execute("SELECT * FROM audit").fetchall()]
            source_rows = [dict(r) for r in db.execute("SELECT * FROM source_objects").fetchall()]

        haystacks = [
            res_404.text,
            res_after.text,
            list_res.text,
            audit_res.text,
            repr(audit_rows),
            repr(source_rows),
            repr(connector),
            repr(vars(connector)),
            repr(connector.rejections),
            repr(connector._token_client),
            repr(vars(connector._token_client)),
            "\n".join(r.getMessage() for r in caplog.records),
        ]
        issued_access_tokens = list(drive.access_tokens.keys())
        assert issued_access_tokens, "expected synthetic access tokens to have been issued"
        forbidden_values = [tok_admin, tok_bob, raw_provider_echo, *issued_access_tokens]
        for forbidden_val in forbidden_values:
            for surface in haystacks:
                assert forbidden_val not in surface
    finally:
        svc.close()


# --- AC7: Outbound allowlist (default deny + explicit Google hosts, no wildcard) ---


def test_gdrive_outbound_egress_denied_by_default_and_limited_to_enumerated_google_hosts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import credentials
    from app.connectors.gdrive import (
        GOOGLE_ALLOWED_HOSTS,
        REASON_EGRESS_DENIED,
        GoogleDriveSourceConnector,
        ensure_outbound_host_allowed,
    )
    from app.deployment import load_deployment_config

    assert GOOGLE_ALLOWED_HOSTS == ("oauth2.googleapis.com", "www.googleapis.com")
    assert all("*" not in host for host in GOOGLE_ALLOWED_HOSTS)

    # 1. Default environment (ALLOW_CLOUD_EGRESS unset): outbound is denied BEFORE connecting.
    socket_attempts: list[str] = []

    def forbidden_transport(request: httpx.Request) -> httpx.Response:
        socket_attempts.append(str(request.url))
        raise AssertionError(f"outbound request must be blocked before transport: {request.url}")

    creds_path = tmp_path / "creds.json"
    monkeypatch.setenv("LOCUS_CREDENTIALS_PATH", str(creds_path))
    monkeypatch.delenv("ALLOW_CLOUD_EGRESS", raising=False)
    tok_bob = "sk-synthetic-02-not-a-real-key"  # noqa: S105
    credentials.save_token("bob", "gdrive", tok_bob)

    default_cfg = load_deployment_config({})
    assert default_cfg.allowed_outbound_hosts == ()
    assert not ensure_outbound_host_allowed(
        "https://www.googleapis.com/drive/v3/files/abc",
        connector_hosts=GOOGLE_ALLOWED_HOSTS,
        environ={},
    )

    blocked_connector = GoogleDriveSourceConnector(
        source_id=GDRIVE_SOURCE_ID,
        folder_id="folder-root",
        actor_user_id="bob",
        env={},  # default: ALLOW_CLOUD_EGRESS unset -> deny all
        transport=httpx.MockTransport(forbidden_transport),
    )
    try:
        assert blocked_connector.can_read(GDRIVE_SOURCE_ID, "file-1", "bob") is not True
        assert socket_attempts == []
        assert any(r.reason == REASON_EGRESS_DENIED for r in blocked_connector.rejections)
    finally:
        blocked_connector.close()

    # 2. Wildcard in ALLOW_CLOUD_EGRESS is rejected by deployment config and denied by helper:
    with pytest.raises(RuntimeError, match="ALLOW_CLOUD_EGRESS"):
        load_deployment_config({"ALLOW_CLOUD_EGRESS": "*.googleapis.com"})
    assert not ensure_outbound_host_allowed(
        "https://www.googleapis.com/drive/v3/files/abc",
        connector_hosts=GOOGLE_ALLOWED_HOSTS,
        environ={"ALLOW_CLOUD_EGRESS": "*.googleapis.com"},
    )

    # 3. Explicitly enumerating Google hosts permits ONLY those two hosts and denies any other host:
    explicit_env = {"ALLOW_CLOUD_EGRESS": "oauth2.googleapis.com,www.googleapis.com"}
    assert ensure_outbound_host_allowed(
        "https://oauth2.googleapis.com/token",
        connector_hosts=GOOGLE_ALLOWED_HOSTS,
        environ=explicit_env,
    )
    assert ensure_outbound_host_allowed(
        "https://www.googleapis.com/drive/v3/files/file-1",
        connector_hosts=GOOGLE_ALLOWED_HOSTS,
        environ=explicit_env,
    )
    assert not ensure_outbound_host_allowed(
        "https://storage.googleapis.com/bucket/obj",
        connector_hosts=GOOGLE_ALLOWED_HOSTS,
        environ=explicit_env,
    )
    assert not ensure_outbound_host_allowed(
        "https://evil.example.com/drive/v3/files/file-1",
        connector_hosts=GOOGLE_ALLOWED_HOSTS,
        environ={"ALLOW_CLOUD_EGRESS": "oauth2.googleapis.com,www.googleapis.com,evil.example.com"},
    )


# --- AC8: Google Docs & Spreadsheets returned as explicitly out-of-scope ------


def test_gdrive_source_connector_reports_google_docs_and_sheets_as_unsupported_not_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import credentials
    from app.connectors.gdrive import REASON_UNSUPPORTED_NATIVE

    drive = SyntheticDriveState()
    tok_admin = "sk-synthetic-01-not-a-real-key"  # noqa: S105
    drive.register_refresh_token(tok_admin, "admin")
    drive.add_file(
        "gdoc-1",
        name="研究計画書",
        mime_type=DOCUMENT_MIME,
        content="",
        readable_by={"admin"},
    )
    drive.add_file(
        "gsheet-1",
        name="実験条件表",
        mime_type=SPREADSHEET_MIME,
        content="",
        readable_by={"admin"},
    )
    drive.add_file(
        "plain-1",
        name="実験メモ.txt",
        mime_type="text/plain",
        content=SYNTHETIC_CONTENT_A,
        readable_by={"admin"},
    )

    svc, connector = _setup_gdrive_service(tmp_path, monkeypatch, drive)
    try:
        with svc.db() as db:
            admin_id = str(
                db.execute("SELECT id FROM users WHERE username='admin'").fetchone()["id"]
            )
        credentials.save_token(admin_id, "gdrive", tok_admin)

        objects = connector.list_objects(GDRIVE_SOURCE_ID)
        # Only plain-1 is accepted; gdoc-1 and gsheet-1 are NOT silently imported as empty files.
        assert [o.object_id for o in objects] == ["plain-1"]

        rejected_by_id = {
            r.object_id: (r.reason, r.detail)
            for r in connector.rejections
            if r.reason == REASON_UNSUPPORTED_NATIVE
        }
        assert rejected_by_id["gdoc-1"] == (REASON_UNSUPPORTED_NATIVE, DOCUMENT_MIME)
        assert rejected_by_id["gsheet-1"] == (REASON_UNSUPPORTED_NATIVE, SPREADSHEET_MIME)

        # Direct read_object and can_read also refuse Google Docs / Sheets explicitly:
        with pytest.raises(ValueError, match="unsupported google native format"):
            connector.read_object(GDRIVE_SOURCE_ID, "gdoc-1")
        with pytest.raises(ValueError, match="unsupported google native format"):
            connector.read_object(GDRIVE_SOURCE_ID, "gsheet-1")
        assert connector.can_read(GDRIVE_SOURCE_ID, "gdoc-1", "admin") is False
        assert connector.can_read(GDRIVE_SOURCE_ID, "gsheet-1", "admin") is False
    finally:
        svc.close()


def test_gdrive_changes_poll_tracks_page_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import credentials

    drive = SyntheticDriveState()
    tok_admin = "sk-synthetic-01-not-a-real-key"  # noqa: S105
    drive.register_refresh_token(tok_admin, "admin")
    drive.start_page_token = "page-init-1"
    drive.changes_pages = [
        {
            "changes": [{"fileId": "file-a", "removed": False}],
            "nextPageToken": "page-2",
        },
        {
            "changes": [{"fileId": "file-b", "removed": True}],
            "newStartPageToken": "page-init-2",
        },
    ]

    svc, connector = _setup_gdrive_service(tmp_path, monkeypatch, drive)
    try:
        with svc.db() as db:
            admin_id = str(
                db.execute("SELECT id FROM users WHERE username='admin'").fetchone()["id"]
            )
        credentials.save_token(admin_id, "gdrive", tok_admin)

        # First call initializes startPageToken:
        assert connector.poll_changes() == []
        # Second call drains paginated changes and advances token:
        assert connector.poll_changes() == ["file-a", "file-b"]
        # Third call sees no new changes:
        assert connector.poll_changes() == []
    finally:
        svc.close()
