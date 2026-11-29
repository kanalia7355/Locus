from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from app.connector_box import (
    CLIENT_ID_ENV,
    CLIENT_SECRET_ENV,
    ENTERPRISE_ID_ENV,
    ITEM_FIELDS,
    REASON_DEPTH,
    REASON_INVALID_SOURCE,
    REASON_ITEM_LIMIT,
    REASON_REDIRECT_UNSAFE,
    REASON_SOURCE_UNREACHABLE,
    REASON_UNSUPPORTED_FORMAT,
    TOKEN_URL,
    BoxConnector,
    BoxError,
    BoxUnavailable,
)
from app.service import Principal, Service


def box_env(tag: str = "alpha") -> dict[str, str]:
    return {
        CLIENT_ID_ENV: "box-client-id-1",
        CLIENT_SECRET_ENV: f"box-secret-value-{tag}",
        ENTERPRISE_ID_ENV: "box-enterprise-99",
    }


def connector_for(
    handler: Any,
    *,
    source: str = "0",
    env: dict[str, str] | None = None,
    now: Any = None,
) -> BoxConnector:
    kwargs: dict[str, Any] = {}
    if now is not None:
        kwargs["now"] = now
    return BoxConnector(
        source,
        env=box_env() if env is None else env,
        transport=httpx.MockTransport(handler),
        **kwargs,
    )


def token_response(value: str = "box-bearer-1", expires_in: int = 3600) -> httpx.Response:
    return httpx.Response(200, json={"access_token": value, "expires_in": expires_in})


def admin_actor(service: Service) -> Principal:
    with service.db() as db:
        row = db.execute("SELECT * FROM users WHERE username='admin'").fetchone()
    return Principal(row["id"], row["username"], bool(row["system_admin"]), False)


def box_file(
    file_id: str,
    name: str,
    *,
    sha1: str = "a" * 40,
    version_id: str | None = "ver-1",
    size: int = 5,
    modified_at: str = "2026-01-02T03:04:05-00:00",
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "type": "file",
        "id": file_id,
        "name": name,
        "sha1": sha1,
        "size": size,
        "modified_at": modified_at,
    }
    if version_id is not None:
        entry["file_version"] = {"type": "file_version", "id": version_id, "sha1": sha1}
    return entry


def box_folder(folder_id: str, name: str) -> dict[str, Any]:
    return {
        "type": "folder",
        "id": folder_id,
        "name": name,
    }


def test_token_request_uses_ccg_and_refreshes_on_expiry() -> None:
    assert (CLIENT_ID_ENV, CLIENT_SECRET_ENV, ENTERPRISE_ID_ENV) == (
        "LOCUS_BOX_CLIENT_ID",
        "LOCUS_BOX_CLIENT_SECRET",
        "LOCUS_BOX_ENTERPRISE_ID",
    )
    clock = [1000.0]
    token_requests: list[httpx.Request] = []
    token_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_count
        if str(request.url) == TOKEN_URL:
            token_count += 1
            token_requests.append(request)
            return token_response(f"token-{token_count}", expires_in=3600)
        return httpx.Response(
            200, json={"total_count": 0, "entries": [], "offset": 0, "limit": 100}
        )

    env = box_env("ccg")
    connector = connector_for(handler, env=env, now=lambda: clock[0])
    items, cursor = connector.list_items()
    assert items == []
    assert cursor is None
    assert token_count == 1

    form = dict(httpx.QueryParams(token_requests[0].content.decode("ascii")))
    assert token_requests[0].method == "POST"
    assert form["grant_type"] == "client_credentials"
    assert form["client_id"] == env[CLIENT_ID_ENV]
    assert form["client_secret"] == env[CLIENT_SECRET_ENV]
    assert form["box_subject_type"] == "enterprise"
    assert form["box_subject_id"] == env[ENTERPRISE_ID_ENV]

    # Within lifetime: cached token is reused without calling TOKEN_URL again.
    clock[0] += 1800
    connector.list_items()
    assert token_count == 1

    # Past expiry: token is re-acquired via CCG.
    clock[0] += 1900
    connector.list_items()
    assert token_count == 2


def test_list_items_pages_recurses_with_limits_and_uses_version_or_sha1() -> None:
    folder_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return token_response()
        assert request.method == "GET"
        folder_requests.append(request)
        offset = int(request.url.params.get("offset", "0"))
        if request.url.path == "/2.0/folders/0/items":
            if offset == 0:
                return httpx.Response(
                    200,
                    json={
                        "total_count": 3,
                        "offset": 0,
                        "limit": 2,
                        "entries": [
                            box_file("101", "root.txt", sha1="1" * 40, version_id="v101", size=10),
                            box_folder("200", "SubFolder"),
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "total_count": 3,
                    "offset": 2,
                    "limit": 2,
                    "entries": [
                        box_file("102", "binary.pdf", sha1="2" * 40, version_id="v102", size=20),
                    ],
                },
            )
        if request.url.path == "/2.0/folders/200/items":
            return httpx.Response(
                200,
                json={
                    "total_count": 1,
                    "offset": 0,
                    "limit": 100,
                    "entries": [
                        box_file("301", "nested.md", sha1="3" * 40, version_id=None, size=15),
                    ],
                },
            )
        raise AssertionError(f"unexpected path: {request.url.path}")

    connector = connector_for(handler, source="0")
    items, cursor = connector.list_items()

    assert cursor is None
    assert [item.external_id for item in items] == ["101", "301"]
    assert items[0].name == "root.txt"
    assert items[0].revision == "v101"
    assert items[0].content_hash == "1" * 40
    assert items[0].size == 10
    assert items[0].modified_at > 0

    assert items[1].name == "nested.md"
    assert items[1].revision == "3" * 40
    assert items[1].content_hash == "3" * 40
    assert items[1].size == 15

    assert folder_requests[0].url.params["fields"] == ITEM_FIELDS
    assert folder_requests[0].headers["Authorization"] == "Bearer box-bearer-1"
    assert ("102", REASON_UNSUPPORTED_FORMAT) in {
        (r.external_id, r.reason) for r in connector.rejections
    }


def test_list_items_enforces_depth_and_item_limits() -> None:
    def depth_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return token_response()
        folder_id = int(request.url.path.split("/")[3])
        return httpx.Response(
            200,
            json={
                "total_count": 2,
                "offset": 0,
                "limit": 100,
                "entries": [
                    box_file(f"f{folder_id}", f"doc-{folder_id}.txt"),
                    box_folder(str(folder_id + 1), f"sub-{folder_id + 1}"),
                ],
            },
        )

    deep_connector = connector_for(depth_handler, source="0")
    deep_items, cursor = deep_connector.list_items()
    assert cursor is None
    # Root (depth 0) + 8 nested levels (depths 1..8) = 9 folders; depth 9 folder is rejected.
    assert len(deep_items) == 9
    assert any(r.reason == REASON_DEPTH for r in deep_connector.rejections)

    def many_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return token_response()
        offset = int(request.url.params.get("offset", "0"))
        batch = [
            box_file(str(offset + idx + 1), f"item-{offset + idx + 1}.txt") for idx in range(600)
        ]
        return httpx.Response(
            200,
            json={"total_count": 1200, "offset": offset, "limit": 600, "entries": batch},
        )

    many_connector = connector_for(many_handler, source="0")
    many_items, many_cursor = many_connector.list_items()
    assert many_cursor is None
    assert len(many_items) == 1000
    assert any(r.reason == REASON_ITEM_LIMIT for r in many_connector.rejections)


def test_fetch_content_follows_box_download_redirect_without_leaking_bearer() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if str(request.url) == TOKEN_URL:
            return token_response("box-access-xyz")
        if str(request.url) == "https://api.box.com/2.0/files/555/content":
            assert request.headers.get("Authorization") == "Bearer box-access-xyz"
            return httpx.Response(
                302,
                headers={"Location": "https://dl.boxcloud.com/d/1/signed-download-token/download"},
            )
        if str(request.url) == "https://dl.boxcloud.com/d/1/signed-download-token/download":
            assert "Authorization" not in request.headers
            return httpx.Response(200, content=b"downloaded from boxcloud")
        raise AssertionError(f"unexpected request: {request.url}")

    connector = connector_for(handler)
    content = connector.fetch_content("555")

    assert content == b"downloaded from boxcloud"
    assert [r.method for r in requests] == ["POST", "GET", "GET"]


def test_fetch_content_validates_chained_redirects() -> None:
    visited: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        visited.append(str(request.url))
        if str(request.url) == TOKEN_URL:
            return token_response("box-access-xyz")
        if str(request.url) == "https://api.box.com/2.0/files/556/content":
            return httpx.Response(302, headers={"Location": "https://dl.boxcloud.com/hop-1"})
        if str(request.url) == "https://dl.boxcloud.com/hop-1":
            return httpx.Response(302, headers={"Location": "https://evil.example.com/hop-2"})
        raise AssertionError(f"must not follow chained unsafe redirect: {request.url}")

    connector = connector_for(handler)
    with pytest.raises(BoxError):
        connector.fetch_content("556")

    assert "https://evil.example.com/hop-2" not in visited
    assert any(
        r.external_id == "556" and r.reason == REASON_REDIRECT_UNSAFE for r in connector.rejections
    )


@pytest.mark.parametrize(
    "bad_location",
    [
        "https://evil.example.com/payload",
        "http://dl.boxcloud.com/insecure",
        "https://notboxcloud.com/dl.boxcloud.com",
        "https://evil-boxcloud.com/file",
        "http://127.0.0.1:8080/internal",
    ],
)
def test_fetch_content_refuses_redirect_to_unexpected_or_insecure_host(bad_location: str) -> None:
    visited: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        visited.append(str(request.url))
        if str(request.url) == TOKEN_URL:
            return token_response()
        if str(request.url) == "https://api.box.com/2.0/files/555/content":
            return httpx.Response(302, headers={"Location": bad_location})
        raise AssertionError(f"must not follow unsafe redirect: {request.url}")

    connector = connector_for(handler)
    with pytest.raises(BoxError):
        connector.fetch_content("555")

    assert bad_location not in visited
    assert any(
        r.external_id == "555" and r.reason == REASON_REDIRECT_UNSAFE for r in connector.rejections
    )


def test_list_items_does_not_follow_redirects() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return token_response()
        if request.url.path == "/2.0/folders/0/items":
            return httpx.Response(302, headers={"Location": "https://dl.boxcloud.com/unexpected"})
        raise AssertionError(f"listing must not follow redirects: {request.url}")

    connector = connector_for(handler)
    with pytest.raises(BoxError):
        connector.list_items()


def test_401_refreshes_token_once_and_does_not_loop() -> None:
    token_calls = 0
    api_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls, api_calls
        if str(request.url) == TOKEN_URL:
            token_calls += 1
            return token_response(f"tok-{token_calls}")
        api_calls += 1
        if api_calls == 1:
            return httpx.Response(401, json={"type": "error", "status": 401})
        return httpx.Response(
            200, json={"total_count": 0, "entries": [], "offset": 0, "limit": 100}
        )

    connector = connector_for(handler)
    items, cursor = connector.list_items()
    assert items == []
    assert cursor is None
    assert token_calls == 2
    assert api_calls == 2

    # Persistent 401 must fail after one refresh without infinite retries.
    always_401_tokens = 0
    always_401_api = 0

    def always_401(request: httpx.Request) -> httpx.Response:
        nonlocal always_401_tokens, always_401_api
        if str(request.url) == TOKEN_URL:
            always_401_tokens += 1
            return token_response(f"tok-{always_401_tokens}")
        always_401_api += 1
        return httpx.Response(401, json={"type": "error", "status": 401})

    failing = connector_for(always_401)
    with pytest.raises(BoxError):
        failing.list_items()
    assert always_401_tokens == 2
    assert always_401_api == 2


@pytest.mark.parametrize("loss_status", [403, 404])
def test_root_permission_loss_revokes_existing_origins_and_mid_listing_loss_aborts(
    service: Service, loss_status: int
) -> None:
    deny_root = [False]

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return token_response()
        if request.url.path == "/2.0/folders/10/items":
            if deny_root[0]:
                return httpx.Response(loss_status, json={"type": "error", "status": loss_status})
            return httpx.Response(
                200,
                json={
                    "total_count": 1,
                    "offset": 0,
                    "limit": 100,
                    "entries": [box_file("901", "shared.txt")],
                },
            )
        if request.url.path == "/2.0/files/901/content":
            return httpx.Response(
                302, headers={"Location": "https://dl.boxcloud.com/d/1/901/download"}
            )
        return httpx.Response(200, content=b"box content")

    connector = connector_for(handler, source="10")
    service.register_sync_connector("box", connector, configured=connector.configured)
    actor = admin_actor(service)

    first = service.sync_connector(actor, "box", "project-a", "10")
    assert first["registered"] == 1
    origin = service.get_document_origin("box", "901")
    assert origin is not None and origin["revoked"] is False

    deny_root[0] = True
    second = service.sync_connector(actor, "box", "project-a", "10")
    assert second["registered"] == 0
    assert second["failed"] == 0
    revoked = service.get_document_origin("box", "901")
    assert revoked is not None and revoked["revoked"] is True
    assert any(r.reason == REASON_SOURCE_UNREACHABLE for r in connector.rejections)


def test_mid_pagination_error_does_not_partially_revoke(service: Service) -> None:
    fail_second_page = [False]

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return token_response()
        if request.url.path == "/2.0/folders/10/items":
            offset = int(request.url.params.get("offset", "0"))
            if offset == 0:
                return httpx.Response(
                    200,
                    json={
                        "total_count": 2,
                        "offset": 0,
                        "limit": 1,
                        "entries": [box_file("901", "first.txt")],
                    },
                )
            if fail_second_page[0]:
                return httpx.Response(403, json={"type": "error", "status": 403})
            return httpx.Response(
                200,
                json={
                    "total_count": 2,
                    "offset": 1,
                    "limit": 1,
                    "entries": [box_file("902", "second.txt")],
                },
            )
        if request.url.path.endswith("/content"):
            return httpx.Response(302, headers={"Location": "https://dl.boxcloud.com/d/1/dl"})
        return httpx.Response(200, content=b"page text")

    connector = connector_for(handler, source="10")
    service.register_sync_connector("box", connector, configured=connector.configured)
    actor = admin_actor(service)

    first = service.sync_connector(actor, "box", "project-a", "10")
    assert first["registered"] == 2

    fail_second_page[0] = True
    second = service.sync_connector(actor, "box", "project-a", "10")
    assert second["failed"] == 1
    origin_1 = service.get_document_origin("box", "901")
    origin_2 = service.get_document_origin("box", "902")
    assert origin_1 is not None and origin_1["revoked"] is False
    assert origin_2 is not None and origin_2["revoked"] is False


def test_sync_imports_and_tracks_sha1_and_version_diffs(service: Service) -> None:
    state: dict[str, Any] = {
        "sha1": "a" * 40,
        "version_id": None,
        "content": b"version one",
        "downloads": 0,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return token_response()
        if request.url.path == "/2.0/folders/0/items":
            return httpx.Response(
                200,
                json={
                    "total_count": 1,
                    "offset": 0,
                    "limit": 100,
                    "entries": [
                        box_file(
                            "777",
                            "report.txt",
                            sha1=state["sha1"],
                            version_id=state["version_id"],
                            size=len(state["content"]),
                        )
                    ],
                },
            )
        if request.url.path == "/2.0/files/777/content":
            return httpx.Response(302, headers={"Location": "https://public.boxcloud.com/d/1/777"})
        state["downloads"] += 1
        return httpx.Response(200, content=state["content"])

    connector = connector_for(handler, source="0")
    service.register_sync_connector("box", connector, configured=connector.configured)
    actor = admin_actor(service)

    first = service.sync_connector(actor, "box", "project-a", "0")
    first_origin = service.get_document_origin("box", "777")
    assert first["registered"] == 1
    assert state["downloads"] == 1
    assert first_origin is not None
    assert first_origin["external_revision"] == "a" * 40
    assert first_origin["content_hash"] == "a" * 40

    # Unchanged sha1 -> skipped without downloading content.
    second = service.sync_connector(actor, "box", "project-a", "0")
    assert second["skipped"] == 1
    assert state["downloads"] == 1

    # Changed sha1 -> updated and new document recorded with new sha1.
    state["sha1"] = "b" * 40
    state["content"] = b"version two"
    third = service.sync_connector(actor, "box", "project-a", "0")
    third_origin = service.get_document_origin("box", "777")
    assert third["updated"] == 1
    assert state["downloads"] == 2
    assert third_origin is not None
    assert third_origin["document_id"] != first_origin["document_id"]
    assert third_origin["external_revision"] == "b" * 40
    assert third_origin["content_hash"] == "b" * 40


def test_unconfigured_or_invalid_source_handling() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no HTTP call expected when unconfigured")

    missing = BoxConnector(
        "0", env={CLIENT_ID_ENV: "id-only"}, transport=httpx.MockTransport(handler)
    )
    assert missing.configured is False
    with pytest.raises(BoxUnavailable):
        missing.list_items()
    with pytest.raises(KeyError):
        missing.fetch_content("123")

    no_source = BoxConnector("", env=box_env(), transport=httpx.MockTransport(handler))
    assert no_source.configured is True
    with pytest.raises(BoxUnavailable):
        no_source.list_items()

    bad_source = BoxConnector("bad/id", env=box_env(), transport=httpx.MockTransport(handler))
    with pytest.raises(BoxError):
        bad_source.list_items()
    assert any(r.reason == REASON_INVALID_SOURCE for r in bad_source.rejections)


def test_client_secret_never_appears_in_exceptions_state_or_sync_results(
    service: Service,
) -> None:
    env = box_env("do-not-leak-98765")
    secret_marker = env[CLIENT_SECRET_ENV]
    enterprise_marker = env[ENTERPRISE_ID_ENV]

    def failing_token_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text=f"invalid_client: {secret_marker}")

    connector = connector_for(failing_token_handler, env=env)
    with pytest.raises(BoxError) as caught:
        connector.list_items()

    assert secret_marker not in str(caught.value)
    assert secret_marker not in repr(caught.value)
    assert secret_marker not in repr(connector)
    assert secret_marker not in repr(vars(connector))
    assert secret_marker not in repr(connector.rejections)
    assert enterprise_marker not in str(caught.value)

    service.register_sync_connector("box", connector, configured=connector.configured)
    sync_result = service.sync_connector(admin_actor(service), "box", "project-a", "0")
    assert sync_result["failed"] == 1
    assert secret_marker not in repr(sync_result)

    calls = 0

    def transport_error_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ConnectError(f"proxy error with {secret_marker}")

    net_connector = connector_for(transport_error_handler, env=env)
    with pytest.raises(BoxError) as net_caught:
        net_connector.list_items()
    assert calls == 1
    assert secret_marker not in str(net_caught.value)
    assert secret_marker not in repr(net_caught.value)


# --- T-PH7-204: Per-user OAuth authorization and BoxSourceConnector (DATA-008) ---


def test_box_source_connector_registered_and_reuses_gdrive_oauth_helpers() -> None:
    from app.connectors import CONNECTOR_FACTORIES
    from app.connectors import box as box_oauth
    from app.connectors import connector_for as registry_connector_for
    from app.connectors import gdrive as gdrive_oauth
    from app.connectors.box import BoxSourceConnector

    assert "box" in CONNECTOR_FACTORIES
    instance = registry_connector_for("box")
    assert isinstance(instance, BoxSourceConnector)
    assert instance.kind == "box"
    assert instance.accepts_notifications() is False
    # AC10: Verify BoxSourceConnector shares OAuth helpers/classes directly from T-PH7-203.
    assert isinstance(instance._token_client, gdrive_oauth.OAuthTokenClient)
    assert box_oauth.OAuthTokenClient is gdrive_oauth.OAuthTokenClient
    assert box_oauth.evaluate_oauth_can_read is gdrive_oauth.evaluate_oauth_can_read
    assert box_oauth.ensure_outbound_host_allowed is gdrive_oauth.ensure_outbound_host_allowed
    assert box_oauth.resolve_user_refresh_token is gdrive_oauth.resolve_user_refresh_token
    assert box_oauth.SourceRejection is gdrive_oauth.SourceRejection
    assert box_oauth.POLL_INTERVAL_SECONDS is gdrive_oauth.POLL_INTERVAL_SECONDS
    instance.close()


# --- Synthetic Box environment for per-user OAuth ACL tests (T-PH7-204) -------

BOX_SOURCE_ID = "box-source"
BOX_EGRESS_ENV = {
    "ALLOW_CLOUD_EGRESS": "api.box.com,dl.boxcloud.com,public.boxcloud.com",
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


class SyntheticBoxState:
    """In-memory synthetic Box OAuth2 + v2 REST responder for MockTransport."""

    def __init__(self) -> None:
        # refresh_token -> user_tag (e.g. "admin", "alice", "bob") or "REVOKED"
        self.refresh_tokens: dict[str, str] = {}
        # access_token -> user_tag
        self.access_tokens: dict[str, str] = {}
        # Enterprise CCG / admin tokens capable of As-User delegation
        self.ccg_tokens: set[str] = {"ccg-enterprise-wide"}
        # Users for whom As-User delegation succeeds at enterprise level
        self.as_user_delegatable: set[str] = {"admin", "alice", "bob"}
        # file_id -> metadata & per-user readability
        self.files: dict[str, dict[str, Any]] = {}
        # file_id -> list of collaboration dicts
        self.collaborations: dict[str, list[dict[str, Any]]] = {}
        self.token_mode: str = "ok"  # "ok" | "unreachable" | "revoked" | "malformed"
        self.box_mode: str = "ok"  # "ok" | "unreachable" | "500" | "invalid_json"
        self.next_stream_position: str = "pos-100"
        self.events_pages: list[dict[str, Any]] = []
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
        item_type: str = "file",
        sha1: str = "a" * 40,
        version_id: str = "ver-1",
        content: str = SYNTHETIC_CONTENT_A,
        readable_by: set[str] | None = None,
        ccg_readable: bool = True,
        as_user_readable: bool = False,
        shared_link_open: bool = False,
        item_status: str = "active",
        can_download: bool = True,
    ) -> None:
        readers = set(readable_by or set())
        self.files[file_id] = {
            "id": file_id,
            "type": item_type,
            "name": name,
            "sha1": sha1,
            "file_version": {"type": "file_version", "id": version_id, "sha1": sha1},
            "modified_at": "2026-11-29T00:00:00-00:00",
            "size": len(content.encode("utf-8")),
            "content": content.encode("utf-8"),
            "readable_by": readers,
            "ccg_readable": ccg_readable,
            "as_user_readable": as_user_readable,
            "shared_link_open": shared_link_open,
            "item_status": item_status,
            "can_download": can_download,
        }
        self._sync_collaborations(file_id)

    def _sync_collaborations(self, file_id: str) -> None:
        entry = self.files[file_id]
        self.collaborations[file_id] = [
            {
                "type": "collaboration",
                "id": f"collab-{u}",
                "role": "viewer",
                "status": "accepted",
                "accessible_by": {"type": "user", "id": f"box-uid-{u}"},
            }
            for u in sorted(entry["readable_by"])
        ]

    def set_user_readable(self, file_id: str, user_tag: str, allowed: bool) -> None:
        entry = self.files[file_id]
        if allowed:
            entry["readable_by"].add(user_tag)
        else:
            entry["readable_by"].discard(user_tag)
        self._sync_collaborations(file_id)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)

        if request.url.host in {"dl.boxcloud.com", "public.boxcloud.com"}:
            file_id = request.url.path.rstrip("/").split("/")[-1]
            entry = self.files.get(file_id)
            if entry is None:
                return httpx.Response(404)
            return httpx.Response(200, content=entry["content"])

        if request.url.host == "api.box.com" and request.url.path == "/oauth2/token":
            if self.token_mode == "unreachable":
                raise httpx.ConnectError("box token endpoint unreachable", request=request)
            if self.token_mode == "malformed":
                return httpx.Response(200, text="not-json-box-token")
            form = dict(httpx.QueryParams(request.content.decode("utf-8")))
            grant_type = form.get("grant_type", "")
            if grant_type == "client_credentials":
                return httpx.Response(
                    200, json={"access_token": "ccg-enterprise-wide", "expires_in": 3600}
                )
            if grant_type == "refresh_token":
                rt = form.get("refresh_token", "")
                if self.token_mode == "revoked":
                    return httpx.Response(
                        400,
                        json={
                            "error": "invalid_grant",
                            "error_description": f"Refresh token revoked ({rt})",
                        },
                    )
                user_tag = self.refresh_tokens.get(rt)
                if not user_tag or user_tag == "REVOKED":
                    return httpx.Response(
                        400,
                        json={
                            "error": "invalid_grant",
                            "error_description": f"Invalid refresh token {rt}",
                        },
                    )
                self._counter += 1
                at = f"box-user-at-{user_tag}-{self._counter}"
                self.access_tokens[at] = user_tag
                return httpx.Response(200, json={"access_token": at, "expires_in": 3600})
            return httpx.Response(400, json={"error": "unsupported_grant_type"})

        if self.box_mode == "unreachable":
            raise httpx.ConnectError("box api unreachable", request=request)
        if self.box_mode == "500":
            return httpx.Response(500, text="internal box error")
        if self.box_mode == "invalid_json":
            return httpx.Response(200, text="<<<not-json-box>>>")

        auth = request.headers.get("Authorization", "")
        bearer = auth.removeprefix("Bearer ").strip() if auth.startswith("Bearer ") else ""
        as_user_header = request.headers.get("As-User") or request.headers.get("as-user")
        is_ccg = bearer in self.ccg_tokens
        user_tag = self.access_tokens.get(bearer)
        if not is_ccg and user_tag is None:
            return httpx.Response(401, json={"type": "error", "status": 401})

        if request.url.path == "/2.0/events":
            stream_pos = request.url.params.get("stream_position", "")
            if stream_pos == "now":
                return httpx.Response(
                    200,
                    json={"next_stream_position": self.next_stream_position, "entries": []},
                )
            if self.events_pages:
                page = self.events_pages.pop(0)
                return httpx.Response(200, json=page)
            return httpx.Response(
                200,
                json={"next_stream_position": self.next_stream_position, "entries": []},
            )

        if request.url.path.startswith("/2.0/folders/") and request.url.path.endswith("/items"):
            visible: list[dict[str, Any]] = []
            for entry in self.files.values():
                if entry["item_status"] != "active":
                    continue
                if is_ccg and entry["ccg_readable"]:
                    visible.append(entry)
                elif user_tag and user_tag in entry["readable_by"]:
                    visible.append(entry)
            entries_json = [
                {
                    "type": e["type"],
                    "id": e["id"],
                    "name": e["name"],
                    "sha1": e["sha1"],
                    "size": e["size"],
                    "modified_at": e["modified_at"],
                    "file_version": e["file_version"],
                    "item_status": e["item_status"],
                }
                for e in visible
            ]
            return httpx.Response(
                200,
                json={
                    "total_count": len(entries_json),
                    "offset": 0,
                    "limit": 1000,
                    "entries": entries_json,
                },
            )

        if request.url.path.startswith("/2.0/files/"):
            rest = request.url.path.removeprefix("/2.0/files/")
            parts = rest.split("/")
            file_id = parts[0]
            entry = self.files.get(file_id)
            if entry is None:
                return httpx.Response(404, json={"type": "error", "status": 404})

            # Synthetic danger model for AC4:
            # An enterprise/admin token with As-User header WOULD be allowed by Box
            # when as_user_readable=True, whereas the user's OWN personal OAuth token
            # is only allowed when user_tag in entry["readable_by"].
            as_user_would_succeed = (
                is_ccg
                and bool(as_user_header)
                and as_user_header in self.as_user_delegatable
                and entry["as_user_readable"]
            )
            allowed = (
                as_user_would_succeed
                or (is_ccg and not as_user_header and entry["ccg_readable"])
                or (
                    user_tag is not None and not as_user_header and user_tag in entry["readable_by"]
                )
            )
            if not allowed:
                return httpx.Response(
                    403,
                    json={
                        "type": "error",
                        "status": 403,
                        "message": f"Access denied for bearer={bearer}",
                    },
                )

            if len(parts) == 2 and parts[1] == "collaborations":
                return httpx.Response(
                    200,
                    json={
                        "total_count": len(self.collaborations.get(file_id, [])),
                        "entries": self.collaborations.get(file_id, []),
                    },
                )

            if len(parts) == 2 and parts[1] == "content":
                return httpx.Response(
                    302,
                    headers={"Location": f"https://dl.boxcloud.com/d/1/{file_id}"},
                )

            shared_link = (
                {"access": "open", "permissions": {"can_download": True}}
                if entry["shared_link_open"]
                else None
            )
            return httpx.Response(
                200,
                json={
                    "type": entry["type"],
                    "id": entry["id"],
                    "name": entry["name"],
                    "sha1": entry["sha1"],
                    "size": entry["size"],
                    "modified_at": entry["modified_at"],
                    "item_status": entry["item_status"],
                    "file_version": entry["file_version"],
                    "shared_link": shared_link,
                    "permissions": {"can_download": entry["can_download"], "can_preview": True},
                },
            )

        raise AssertionError(f"unexpected synthetic Box URL: {request.url}")


def _setup_box_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    box: SyntheticBoxState,
    *,
    env: dict[str, str] | None = None,
) -> tuple[Service, Any]:
    from app import credentials
    from app.connectors.box import BoxSourceConnector

    creds_path = tmp_path / "creds.json"
    monkeypatch.setenv("LOCUS_CREDENTIALS_PATH", str(creds_path))
    monkeypatch.setattr(credentials, "_FALLBACK_REASON", None)

    connector = BoxSourceConnector(
        source_id=BOX_SOURCE_ID,
        folder_id="0",
        actor_user_id="admin",
        env=BOX_EGRESS_ENV if env is None else env,
        transport=httpx.MockTransport(box.handle),
    )
    svc = Service(
        tmp_path / "box_acl.sqlite3",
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

    with svc.db() as db:
        id_map = {
            str(r["username"]): str(r["id"])
            for r in db.execute("SELECT id, username FROM users").fetchall()
        }
    connector._token_client._user_resolver = id_map.get
    return svc, connector


# --- AC1 & AC2: 6 retrieval paths simultaneous invisibility + immediate vs 10m poll ---


def test_box_revocation_hides_all_six_paths_immediately_and_polling_max_delay_is_ten_minutes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import credentials
    from app.connectors.box import POLL_INTERVAL_SECONDS
    from app.connectors.scheduler import DEFAULT_INTERVAL_SECONDS, SourceScheduler
    from test_api import ORIGIN, client_for, login

    # AC2: Maximum polling delay for changes detectable only by polling is 10 minutes (600s).
    assert POLL_INTERVAL_SECONDS == 10 * 60 == 600
    assert DEFAULT_INTERVAL_SECONDS == 10 * 60 == 600
    scheduler = SourceScheduler(interval_seconds=POLL_INTERVAL_SECONDS, clock=lambda: 1000.0)
    assert scheduler.interval_seconds == 600

    box = SyntheticBoxState()
    tok_admin = "sk-synthetic-01-not-a-real-key"  # noqa: S105
    tok_bob = "sk-synthetic-02-not-a-real-key"  # noqa: S105
    tok_alice = "sk-synthetic-03-not-a-real-key"  # noqa: S105
    box.register_refresh_token(tok_admin, "admin")
    box.register_refresh_token(tok_bob, "bob")
    box.register_refresh_token(tok_alice, "alice")

    box.add_file(
        "box-file-1",
        name="成膜条件_本票.txt",
        version_id="ver-1",
        content=SYNTHETIC_CONTENT_A,
        readable_by={"admin", "bob", "alice"},
    )
    box.add_file(
        "box-file-anchor",
        name="成膜条件_基準.txt",
        version_id="ver-1",
        content=SYNTHETIC_CONTENT_B,
        readable_by={"admin", "bob", "alice"},
    )

    svc, _connector = _setup_box_service(tmp_path, monkeypatch, box)
    svc.source_scheduler = scheduler
    try:
        with svc.db() as db:
            uid_by_name = {
                str(r["username"]): str(r["id"])
                for r in db.execute("SELECT id, username FROM users").fetchall()
            }
        credentials.save_token(uid_by_name["admin"], "box", tok_admin)
        credentials.save_token(uid_by_name["bob"], "box", tok_bob)
        credentials.save_token(uid_by_name["alice"], "box", tok_alice)

        admin = client_for(svc)
        login(admin, "admin", "01")
        admin_actor_p = svc.authenticate(admin.cookies.get("locus_session"))

        doc_target = str(
            svc.source_ingest(
                admin_actor_p,
                BOX_SOURCE_ID,
                "box-file-1",
                SYNTHETIC_CONTENT_A,
                "成膜条件_本票.txt",
                kind="shared",
                project="project-a",
            )["id"]
        )
        doc_anchor = str(
            svc.source_ingest(
                admin_actor_p,
                BOX_SOURCE_ID,
                "box-file-anchor",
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
        scheduler.mark_run(BOX_SOURCE_ID, now=1000.0)
        assert scheduler.should_run(BOX_SOURCE_ID, now=1000.0) is False
        assert scheduler.should_run(BOX_SOURCE_ID, now=1000.0 + 599.0) is False
        assert scheduler.should_run(BOX_SOURCE_ID, now=1000.0 + 600.0) is True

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

        # Revoke bob's read permission on box-file-1 in Box WITHOUT advancing the clock
        # and WITHOUT running svc.source_cycle()! (AC2: immediate invisibility before 10m poll)
        box.set_user_readable("box-file-1", "bob", False)
        assert scheduler.should_run(BOX_SOURCE_ID, now=1000.0) is False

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

        # Alice (who still has Box access) sees doc_target once published to researcher:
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

        # Collaborator ACL change on box-file-anchor updates permission_hash on the 10m poll:
        box.set_user_readable("box-file-anchor", "bob", False)
        assert scheduler.should_run(BOX_SOURCE_ID, now=1000.0 + 600.0) is True
        assert svc.source_cycle(BOX_SOURCE_ID) is True

        # On the next 10-minute (600s) poll after owner loses access, chunks are cleaned up:
        scheduler.mark_run(BOX_SOURCE_ID, now=1600.0)
        box.set_user_readable("box-file-1", "admin", False)
        assert scheduler.should_run(BOX_SOURCE_ID, now=1600.0 + 599.0) is False
        assert scheduler.should_run(BOX_SOURCE_ID, now=1600.0 + 600.0) is True
        svc.source_cycle(BOX_SOURCE_ID)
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


def test_box_undecidable_unreachable_and_token_revoked_all_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import credentials
    from test_api import client_for, login

    box = SyntheticBoxState()
    tok_admin = "sk-synthetic-01-not-a-real-key"  # noqa: S105
    tok_bob = "sk-synthetic-02-not-a-real-key"  # noqa: S105
    box.register_refresh_token(tok_admin, "admin")
    box.register_refresh_token(tok_bob, "bob")
    box.add_file("box-ac3", readable_by={"admin", "bob"})

    svc, connector = _setup_box_service(tmp_path, monkeypatch, box)
    try:
        with svc.db() as db:
            uid_by_name = {
                str(r["username"]): str(r["id"])
                for r in db.execute("SELECT id, username FROM users").fetchall()
            }
        credentials.save_token(uid_by_name["admin"], "box", tok_admin)
        credentials.save_token(uid_by_name["bob"], "box", tok_bob)

        admin = client_for(svc)
        login(admin, "admin", "01")
        actor = svc.authenticate(admin.cookies.get("locus_session"))
        doc_id = str(
            svc.source_ingest(
                actor,
                BOX_SOURCE_ID,
                "box-ac3",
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

        # Case 1: Undecidable response (malformed non-JSON / HTTP 500 from Box)
        box.box_mode = "invalid_json"
        assert connector.can_read(BOX_SOURCE_ID, "box-ac3", "bob") is not True
        assert bob.get(f"/api/documents/{doc_id}").status_code == 404
        assert bob.get("/api/documents", params={"project_id": "project-a"}).json() == []

        box.box_mode = "500"
        assert connector.can_read(BOX_SOURCE_ID, "box-ac3", "bob") is not True
        assert bob.get(f"/api/documents/{doc_id}").status_code == 404

        # Case 2: Unreachable (network / ConnectError on Box API and OAuth token endpoint)
        box.box_mode = "unreachable"
        assert connector.can_read(BOX_SOURCE_ID, "box-ac3", "bob") is not True
        assert bob.get(f"/api/documents/{doc_id}").status_code == 404
        listed_unreachable = bob.get("/api/documents", params={"project_id": "project-a"})
        assert listed_unreachable.status_code == 200
        assert listed_unreachable.json() == []

        # OAuth token endpoint itself unreachable when refreshing also fails closed:
        box.box_mode = "ok"
        connector._token_client.invalidate("bob")
        box.token_mode = "unreachable"
        assert connector.can_read(BOX_SOURCE_ID, "box-ac3", "bob") is not True
        assert bob.get(f"/api/documents/{doc_id}").status_code == 404
        box.token_mode = "ok"
        box.box_mode = "unreachable"

        # Sync / poll failure is also never treated as proof of permission:
        with pytest.raises(RuntimeError):
            svc.source_cycle(BOX_SOURCE_ID)
        assert bob.get(f"/api/documents/{doc_id}").status_code == 404

        box.box_mode = "ok"
        assert bob.get(f"/api/documents/{doc_id}").status_code == 200

        # Case 3: Token revoked / refresh failure (cached access token invalidated + refresh 400)
        connector._token_client.invalidate("bob")
        box.revoke_refresh_token(tok_bob)
        assert connector.can_read(BOX_SOURCE_ID, "box-ac3", "bob") is not True
        assert bob.get(f"/api/documents/{doc_id}").status_code == 404
        assert bob.get("/api/documents", params={"project_id": "project-a"}).json() == []

        # Mid-session access token rejection (401 -> refresh fails -> denied):
        box.register_refresh_token(tok_bob, "bob")
        assert bob.get(f"/api/documents/{doc_id}").status_code == 200
        box.access_tokens.clear()
        box.revoke_refresh_token(tok_bob)
        assert connector.can_read(BOX_SOURCE_ID, "box-ac3", "bob") is not True
        assert bob.get(f"/api/documents/{doc_id}").status_code == 404
    finally:
        svc.close()


# --- AC4: Box As-User delegation is NEVER treated as proof of user permission --


def test_box_as_user_delegation_never_grants_user_read_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import credentials
    from test_api import ORIGIN, client_for, login

    box = SyntheticBoxState()
    tok_admin = "sk-synthetic-01-not-a-real-key"  # noqa: S105
    tok_bob = "sk-synthetic-02-not-a-real-key"  # noqa: S105
    box.register_refresh_token(tok_admin, "admin")
    box.register_refresh_token(tok_bob, "bob")

    # Central AC4 scenario:
    # - Enterprise CCG token CAN list/download the file (ccg_readable=True)
    # - Admin token WITH ``As-User: bob`` header CAN read the file (as_user_readable=True)
    # - Admin's own personal OAuth token CAN read the file (readable_by={"admin"})
    # - Bob's OWN personal OAuth token CANNOT read the file (403 on bob's token)!
    box.add_file(
        "box-as-user-only",
        name="delegation_trap.txt",
        readable_by={"admin"},
        ccg_readable=True,
        as_user_readable=True,
    )

    # Prove the synthetic setup genuinely allows As-User delegation for bob when called directly:
    with httpx.Client(transport=httpx.MockTransport(box.handle)) as raw_probe:
        delegated_resp = raw_probe.get(
            "https://api.box.com/2.0/files/box-as-user-only",
            headers={"Authorization": "Bearer ccg-enterprise-wide", "As-User": "bob"},
        )
        assert delegated_resp.status_code == 200

    ccg_env = {**BOX_EGRESS_ENV, **box_env("ac4")}
    ccg_connector = BoxConnector(
        "0",
        env=ccg_env,
        transport=httpx.MockTransport(box.handle),
    )

    svc, oauth_connector = _setup_box_service(tmp_path, monkeypatch, box, env=ccg_env)
    try:
        with svc.db() as db:
            uid_by_name = {
                str(r["username"]): str(r["id"])
                for r in db.execute("SELECT id, username FROM users").fetchall()
            }
        credentials.save_token(uid_by_name["admin"], "box", tok_admin)
        credentials.save_token(uid_by_name["bob"], "box", tok_bob)

        # Confirm CCG connector CAN list and fetch the file:
        listed_items, _ = ccg_connector.list_items()
        assert [it.external_id for it in listed_items] == ["box-as-user-only"]
        assert ccg_connector.fetch_content("box-as-user-only") == SYNTHETIC_CONTENT_A.encode(
            "utf-8"
        )

        # Clear synthetic request log before testing can_read so we can assert
        # NO connector request ever sends an ``As-User`` header:
        box.requests.clear()

        # BoxConnector.can_read and BoxSourceConnector.can_read evaluate ONLY with
        # the user's own OAuth token — never CCG and never As-User delegation!
        assert ccg_connector.can_read("0", "box-as-user-only", uid_by_name["admin"]) is True
        assert ccg_connector.can_read("0", "box-as-user-only", uid_by_name["bob"]) is False
        assert oauth_connector.can_read(BOX_SOURCE_ID, "box-as-user-only", "bob") is False
        assert all("as-user" not in {k.lower() for k in req.headers} for req in box.requests)

        # End-to-end through Service: shared document in project-a where bob is a viewer,
        # As-User delegation would succeed, CCG succeeds, admin succeeds, bob's own token
        # gets 403 -> bob sees NOTHING on any endpoint.
        admin = client_for(svc)
        login(admin, "admin", "01")
        actor = svc.authenticate(admin.cookies.get("locus_session"))
        doc_id = str(
            svc.source_ingest(
                actor,
                BOX_SOURCE_ID,
                "box-as-user-only",
                SYNTHETIC_CONTENT_A,
                "delegation_trap.txt",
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
        assert bob.get(f"/api/documents/{doc_id}/related").status_code == 404
        conv_id = bob.post(
            "/api/conversations", json={"project_id": "project-a"}, headers=ORIGIN
        ).json()["id"]
        asked = bob.post(
            f"/api/conversations/{conv_id}/messages",
            json={"text": "処理時間30分", "scope": "all", "attachment_ids": []},
            headers=ORIGIN,
        )
        assert asked.status_code == 200
        assert asked.json()["citations"] == []
        assert all("as-user" not in {k.lower() for k in req.headers} for req in box.requests)
    finally:
        ccg_connector.close()
        svc.close()


# --- AC5: Shared link ("open") is never proof of readability -------------------


def test_box_shared_link_does_not_grant_access_to_unconsented_or_unpermitted_users(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import credentials
    from test_api import client_for, login

    box = SyntheticBoxState()
    tok_admin = "sk-synthetic-01-not-a-real-key"  # noqa: S105
    tok_alice = "sk-synthetic-03-not-a-real-key"  # noqa: S105
    box.register_refresh_token(tok_admin, "admin")
    box.register_refresh_token(tok_alice, "alice")

    # File has an open Box shared_link, bob has NOT consented (no OAuth token),
    # and alice consented but cannot read with her own token.
    box.add_file(
        "box-shared-link",
        name="link_shared.txt",
        readable_by={"admin"},
        shared_link_open=True,
    )

    svc, connector = _setup_box_service(tmp_path, monkeypatch, box)
    try:
        with svc.db() as db:
            uid_by_name = {
                str(r["username"]): str(r["id"])
                for r in db.execute("SELECT id, username FROM users").fetchall()
            }
        credentials.save_token(uid_by_name["admin"], "box", tok_admin)
        credentials.save_token(uid_by_name["alice"], "box", tok_alice)
        # bob intentionally has NO token saved (unconsented).

        admin = client_for(svc)
        login(admin, "admin", "01")
        actor = svc.authenticate(admin.cookies.get("locus_session"))
        doc_id = str(
            svc.source_ingest(
                actor,
                BOX_SOURCE_ID,
                "box-shared-link",
                SYNTHETIC_CONTENT_A,
                "link_shared.txt",
                kind="shared",
                project="project-a",
            )["id"]
        )
        assert svc.process_next() is True

        # Unconsented user bob cannot read despite shared_link={"access": "open"}:
        assert connector.can_read(BOX_SOURCE_ID, "box-shared-link", "bob") is False
        bob = client_for(svc)
        login(bob, "bob", "03")
        assert bob.get("/api/documents", params={"project_id": "project-a"}).json() == []
        assert bob.get(f"/api/documents/{doc_id}").status_code == 404
        assert bob.get(f"/api/documents/{doc_id}/chunks").status_code == 404

        # Consented user alice whose own token gets 403 also cannot read despite shared_link:
        assert connector.can_read(BOX_SOURCE_ID, "box-shared-link", "alice") is False
        alice = client_for(svc)
        login(alice, "alice", "02")
        assert alice.get("/api/documents", params={"project_id": "project-a"}).json() == []
        assert alice.get(f"/api/documents/{doc_id}").status_code == 404
    finally:
        svc.close()


# --- AC6: Credentials and raw provider responses never leak anywhere ----------


def test_box_credentials_and_raw_responses_never_appear_in_logs_audit_errors_or_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    from app import credentials
    from test_api import client_for, login

    caplog.set_level(logging.DEBUG)
    box = SyntheticBoxState()
    tok_admin = "sk-synthetic-01-not-a-real-key"  # noqa: S105
    tok_bob = "sk-synthetic-04-not-a-real-key"  # noqa: S105
    raw_provider_echo = "RAW_BOX_UPSTREAM_BODY_DO_NOT_RECORD_777"

    box.register_refresh_token(tok_admin, "admin")
    box.register_refresh_token(tok_bob, "bob")
    box.add_file("box-sec", readable_by={"admin"})

    svc, connector = _setup_box_service(
        tmp_path,
        monkeypatch,
        box,
        env={
            **BOX_EGRESS_ENV,
            "LOCUS_BOX_CLIENT_ID": "box-cid-synth",
            "LOCUS_OAUTH_CLIENT_ID": "box-cid-synth",
        },
    )
    try:
        with svc.db() as db:
            uid_by_name = {
                str(r["username"]): str(r["id"])
                for r in db.execute("SELECT id, username FROM users").fetchall()
            }
        credentials.save_token(uid_by_name["admin"], "box", tok_admin)
        credentials.save_token(uid_by_name["bob"], "box", tok_bob)

        admin = client_for(svc)
        login(admin, "admin", "01")
        actor = svc.authenticate(admin.cookies.get("locus_session"))
        doc_id = str(
            svc.source_ingest(
                actor,
                BOX_SOURCE_ID,
                "box-sec",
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

        orig_handle = box.handle

        def noisy_error_handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "api.box.com" and request.url.path == "/oauth2/token":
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

        svc.source_cycle(BOX_SOURCE_ID)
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
        issued_access_tokens = list(box.access_tokens.keys())
        assert issued_access_tokens, "expected synthetic access tokens to have been issued"
        forbidden_values = [tok_admin, tok_bob, raw_provider_echo, *issued_access_tokens]
        for forbidden_val in forbidden_values:
            for surface in haystacks:
                assert forbidden_val not in surface
    finally:
        svc.close()


# --- AC7: Outbound allowlist (default deny + explicit Box hosts, no wildcard) --


def test_box_outbound_egress_denied_by_default_and_limited_to_enumerated_box_hosts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import credentials
    from app.connectors.box import (
        BOX_ALLOWED_HOSTS,
        REASON_EGRESS_DENIED,
        BoxSourceConnector,
        ensure_outbound_host_allowed,
    )
    from app.deployment import load_deployment_config

    assert BOX_ALLOWED_HOSTS == ("api.box.com", "dl.boxcloud.com", "public.boxcloud.com")
    assert all("*" not in host for host in BOX_ALLOWED_HOSTS)

    # 1. Default environment (ALLOW_CLOUD_EGRESS unset): outbound is denied BEFORE connecting.
    socket_attempts: list[str] = []

    def forbidden_transport(request: httpx.Request) -> httpx.Response:
        socket_attempts.append(str(request.url))
        raise AssertionError(f"outbound request must be blocked before transport: {request.url}")

    creds_path = tmp_path / "creds.json"
    monkeypatch.setenv("LOCUS_CREDENTIALS_PATH", str(creds_path))
    monkeypatch.delenv("ALLOW_CLOUD_EGRESS", raising=False)
    tok_bob = "sk-synthetic-02-not-a-real-key"  # noqa: S105
    credentials.save_token("bob", "box", tok_bob)

    default_cfg = load_deployment_config({})
    assert default_cfg.allowed_outbound_hosts == ()
    assert not ensure_outbound_host_allowed(
        "https://api.box.com/2.0/files/123",
        connector_hosts=BOX_ALLOWED_HOSTS,
        environ={},
    )

    blocked_connector = BoxSourceConnector(
        source_id=BOX_SOURCE_ID,
        folder_id="0",
        actor_user_id="bob",
        env={},  # default: ALLOW_CLOUD_EGRESS unset -> deny all
        transport=httpx.MockTransport(forbidden_transport),
    )
    try:
        assert blocked_connector.can_read(BOX_SOURCE_ID, "box-1", "bob") is not True
        assert socket_attempts == []
        assert any(r.reason == REASON_EGRESS_DENIED for r in blocked_connector.rejections)
    finally:
        blocked_connector.close()

    # 2. Wildcard in ALLOW_CLOUD_EGRESS is rejected by deployment config and denied by helper:
    with pytest.raises(RuntimeError, match="ALLOW_CLOUD_EGRESS"):
        load_deployment_config({"ALLOW_CLOUD_EGRESS": "*.box.com"})
    with pytest.raises(RuntimeError, match="ALLOW_CLOUD_EGRESS"):
        load_deployment_config({"ALLOW_CLOUD_EGRESS": "*.boxcloud.com"})
    assert not ensure_outbound_host_allowed(
        "https://api.box.com/2.0/files/123",
        connector_hosts=BOX_ALLOWED_HOSTS,
        environ={"ALLOW_CLOUD_EGRESS": "*.box.com"},
    )

    # 3. Explicitly enumerating Box hosts permits ONLY those hosts and denies any other host:
    explicit_env = {"ALLOW_CLOUD_EGRESS": "api.box.com,dl.boxcloud.com,public.boxcloud.com"}
    assert ensure_outbound_host_allowed(
        "https://api.box.com/oauth2/token",
        connector_hosts=BOX_ALLOWED_HOSTS,
        environ=explicit_env,
    )
    assert ensure_outbound_host_allowed(
        "https://api.box.com/2.0/files/123",
        connector_hosts=BOX_ALLOWED_HOSTS,
        environ=explicit_env,
    )
    assert ensure_outbound_host_allowed(
        "https://dl.boxcloud.com/d/1/123",
        connector_hosts=BOX_ALLOWED_HOSTS,
        environ=explicit_env,
    )
    assert not ensure_outbound_host_allowed(
        "https://account.box.com/api/oauth2/authorize",
        connector_hosts=BOX_ALLOWED_HOSTS,
        environ=explicit_env,
    )
    assert not ensure_outbound_host_allowed(
        "https://evil.example.com/2.0/files/123",
        connector_hosts=BOX_ALLOWED_HOSTS,
        environ={
            "ALLOW_CLOUD_EGRESS": "api.box.com,dl.boxcloud.com,public.boxcloud.com,evil.example.com"
        },
    )


# --- AC8: Box Notes returned as explicitly out-of-scope, never silently empty --


def test_box_source_connector_reports_box_notes_as_unsupported_not_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import credentials
    from app.connectors.box import REASON_UNSUPPORTED_BOX_NOTE

    box = SyntheticBoxState()
    tok_admin = "sk-synthetic-01-not-a-real-key"  # noqa: S105
    box.register_refresh_token(tok_admin, "admin")
    box.add_file(
        "boxnote-file-1",
        name="議事録.boxnote",
        item_type="file",
        content="",
        readable_by={"admin"},
    )
    box.add_file(
        "boxnote-item-2",
        name="研究ノート",
        item_type="boxnote",
        content="",
        readable_by={"admin"},
    )
    box.add_file(
        "plain-1",
        name="実験メモ.txt",
        item_type="file",
        content=SYNTHETIC_CONTENT_A,
        readable_by={"admin"},
    )

    svc, connector = _setup_box_service(tmp_path, monkeypatch, box)
    try:
        with svc.db() as db:
            admin_id = str(
                db.execute("SELECT id FROM users WHERE username='admin'").fetchone()["id"]
            )
        credentials.save_token(admin_id, "box", tok_admin)

        objects = connector.list_objects(BOX_SOURCE_ID)
        # Only plain-1 is accepted; Box Notes are NOT silently imported as empty files.
        assert [o.object_id for o in objects] == ["plain-1"]

        rejected_by_id = {
            r.object_id: (r.reason, r.detail)
            for r in connector.rejections
            if r.reason == REASON_UNSUPPORTED_BOX_NOTE
        }
        assert "boxnote-file-1" in rejected_by_id
        assert "boxnote-item-2" in rejected_by_id

        # Direct read_object and can_read also refuse Box Notes explicitly:
        with pytest.raises(ValueError, match="unsupported box note format"):
            connector.read_object(BOX_SOURCE_ID, "boxnote-file-1")
        with pytest.raises(ValueError, match="unsupported box note format"):
            connector.read_object(BOX_SOURCE_ID, "boxnote-item-2")
        connector.rejections.clear()
        assert connector.can_read(BOX_SOURCE_ID, "boxnote-file-1", "admin") is False
        assert connector.can_read(BOX_SOURCE_ID, "boxnote-item-2", "admin") is False
        assert [r.object_id for r in connector.rejections] == [
            "boxnote-file-1",
            "boxnote-item-2",
        ]
        assert all(r.reason == REASON_UNSUPPORTED_BOX_NOTE for r in connector.rejections)
    finally:
        svc.close()


def test_box_events_poll_tracks_stream_position(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import credentials

    box = SyntheticBoxState()
    tok_admin = "sk-synthetic-01-not-a-real-key"  # noqa: S105
    box.register_refresh_token(tok_admin, "admin")
    box.next_stream_position = "pos-init-1"
    box.events_pages = [
        {
            "entries": [
                {"event_type": "ITEM_MODIFY", "source": {"type": "file", "id": "box-a"}},
                {
                    "event_type": "COLLABORATION_REMOVE",
                    "source": {"type": "collaboration", "item": {"type": "file", "id": "box-b"}},
                },
            ],
            "next_stream_position": "pos-2",
        },
        {
            "entries": [],
            "next_stream_position": "pos-2",
        },
    ]

    svc, connector = _setup_box_service(tmp_path, monkeypatch, box)
    try:
        with svc.db() as db:
            admin_id = str(
                db.execute("SELECT id FROM users WHERE username='admin'").fetchone()["id"]
            )
        credentials.save_token(admin_id, "box", tok_admin)

        # First call initializes stream_position=now:
        assert connector.poll_changes() == []
        assert connector._stream_position == "pos-init-1"

        # Second call drains changed file IDs and advances stream_position:
        assert connector.poll_changes() == ["box-a", "box-b"]
        assert connector._stream_position == "pos-2"
    finally:
        svc.close()
