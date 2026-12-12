import base64
import io
import time
import zipfile

import pytest
from app.main import create_app
from app.scanner import CLEAN, REJECTED, UNAVAILABLE, ScanResult
from app.service import ModelBusy, Service
from fastapi.testclient import TestClient

ORIGIN = {"Origin": "http://127.0.0.1:5174"}


def login(client: TestClient, username: str = "alice", number: str = "02") -> None:
    response = client.post(
        "/api/auth/login",
        json={
            "username": username,
            "password": f"Temporary-password-{number}!",
        },
        headers=ORIGIN,
    )
    assert response.status_code == 200, response.text
    response = client.post(
        "/api/auth/password",
        json={
            "current_password": f"Temporary-password-{number}!",
            "new_password": "Changed-password-long-01!",
        },
        headers=ORIGIN,
    )
    assert response.status_code == 200, response.text


def client_for(service: Service) -> TestClient:
    return TestClient(
        create_app(service=service, start_worker=False),
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 50000),
    )


def test_chat_queue_fairness_and_cancelled_jobs(service: Service) -> None:
    clients = [client_for(service), client_for(service)]
    login(clients[0])
    login(clients[1], "bob", "03")
    actors = []
    for client in clients:
        token = client.cookies.get("locus_session")
        assert token
        actors.append((service.authenticate(token), token))

    def enqueue(index: int) -> str:
        actor, token = actors[index]
        conversation = service.new_conversation(actor, "project-a")["id"]
        return service.enqueue_chat(
            actor,
            conversation,
            "合成",
            "all",
            [],
            token=token,
            generate=lambda _text, _citations: ("合成", "fixture"),
            validate=None,
        )

    # Distinct conversations allow two queued entries per user. A cancelled
    # entry must not consume a turn or influence the remaining order.
    first = enqueue(0)
    cancelled = enqueue(1)
    service.cancel_chat_job(actors[1][0], cancelled)
    second = enqueue(0)
    other = enqueue(1)
    for expected in (first, other, second):
        assert service.process_next_chat() is True
        with service.db() as db:
            assert (
                db.execute("SELECT status FROM chat_jobs WHERE id=?", (expected,)).fetchone()[0]
                == "done"
            )
    assert service.chat_job(actors[1][0], cancelled)["status"] == "cancelled"
    assert service.process_next_chat() is False


def test_chat_queue_alternates_with_continuously_waiting_users(service: Service) -> None:
    alice, bob = client_for(service), client_for(service)
    login(alice)
    login(bob, "bob", "03")
    clients = [alice, bob]
    tokens = [client.cookies.get("locus_session") for client in clients]
    principals = [service.authenticate(token) for token in tokens]

    def enqueue(index: int) -> str:
        conversation = service.new_conversation(principals[index], "project-a")["id"]
        return service.enqueue_chat(
            principals[index],
            conversation,
            "合成",
            "all",
            [],
            token=tokens[index] or "",
            generate=lambda _text, _citations: ("合成", "fixture"),
            validate=None,
        )

    remaining = [[enqueue(0), enqueue(0)], [enqueue(1), enqueue(1)]]
    for index in [0, 1, 0, 1, 0, 1]:
        job = remaining[index].pop(0)
        assert service.process_next_chat() is True
        assert service.chat_job(principals[index], job)["status"] == "done"
        remaining[index].append(enqueue(index))
    for index in (0, 1):
        for job in remaining[index]:
            service.cancel_chat_job(principals[index], job)
    assert service.process_next_chat() is False


def test_chat_queue_busy_retry_does_not_consume_fair_turn(service: Service) -> None:
    alice, bob = client_for(service), client_for(service)
    login(alice)
    login(bob, "bob", "03")
    tokens = [alice.cookies.get("locus_session"), bob.cookies.get("locus_session")]
    assert all(tokens)
    principals = [service.authenticate(token) for token in tokens]
    service.seed_synthetic("alice", "project-a", "shared")
    calls = []
    busy = True

    def generate(text: str, _citations: list[dict]) -> tuple[str, str]:
        calls.append(text)
        if text == "成膜 alice" and busy:
            raise ModelBusy()
        return "合成", "fixture"

    def enqueue(index: int) -> str:
        conversation = service.new_conversation(principals[index], "project-a")["id"]
        return service.enqueue_chat(
            principals[index],
            conversation,
            f"成膜 {principals[index].username}",
            "all",
            [],
            token=tokens[index] or "",
            generate=generate,
            validate=None,
        )

    a = enqueue(0)
    b = enqueue(1)
    assert service.process_next_chat() is False
    assert service.chat_job(principals[0], a)["status"] == "queued"
    busy = False
    assert service.process_next_chat() is True
    assert service.chat_job(principals[0], a)["status"] == "done"
    assert service.chat_job(principals[1], b)["status"] == "queued"
    assert calls == ["成膜 alice", "成膜 alice"]


def test_chat_failed_turn_still_yields_to_another_waiting_user(service: Service) -> None:
    alice, bob = client_for(service), client_for(service)
    login(alice)
    login(bob, "bob", "03")
    tokens = [alice.cookies.get("locus_session"), bob.cookies.get("locus_session")]
    principals = [service.authenticate(token) for token in tokens]

    def fail_validation() -> None:
        raise RuntimeError("synthetic failure")

    def enqueue(index: int, *, fail: bool = False) -> str:
        conversation = service.new_conversation(principals[index], "project-a")["id"]
        return service.enqueue_chat(
            principals[index],
            conversation,
            "合成",
            "all",
            [],
            token=tokens[index] or "",
            generate=lambda _text, _citations: ("合成", "fixture"),
            validate=fail_validation if fail else None,
        )

    failed, next_alice, next_bob = enqueue(0, fail=True), enqueue(0), enqueue(1)
    assert service.process_next_chat() is True
    status = service.chat_job(principals[0], failed)
    assert status["status"] == "failed" and "問題" in status["detail"]
    assert service.process_next_chat() is True
    assert service.chat_job(principals[1], next_bob)["status"] == "done"
    assert service.chat_job(principals[0], next_alice)["status"] == "queued"
    assert service.process_next_chat() is True
    assert service.chat_job(principals[0], next_alice)["status"] == "done"


def test_first_login_rotation_and_revocation(service: Service) -> None:
    client = client_for(service)
    assert client.get("/api/projects").status_code == 401
    first = client.post(
        "/api/auth/login",
        json={
            "username": "alice",
            "password": "Temporary-password-02!",
        },
        headers=ORIGIN,
    )
    assert first.json()["must_rotate"] is True
    cookie = client.cookies.get("locus_session")
    assert "HttpOnly" in first.headers["set-cookie"]
    assert "SameSite=strict" in first.headers["set-cookie"]
    assert client.get("/api/projects").status_code == 403
    repeat = client_for(service).post(
        "/api/auth/login",
        json={
            "username": "alice",
            "password": "Temporary-password-02!",
        },
        headers=ORIGIN,
    )
    assert repeat.status_code == 401
    invalid_short_input = "short"
    assert (
        client.post(
            "/api/auth/password",
            json={
                "current_password": "Temporary-password-02!",
                "new_password": invalid_short_input,
            },
            headers=ORIGIN,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/auth/password",
            json={
                "current_password": "Temporary-password-02!",
                "new_password": "Changed-password-long-01!",
            },
            headers=ORIGIN,
        ).status_code
        == 200
    )
    assert client.cookies.get("locus_session") != cookie
    assert client.get("/api/projects").status_code == 200
    assert client.post("/api/auth/logout", headers=ORIGIN).status_code == 204
    assert client.get("/api/projects").status_code == 401


def test_origin_host_and_body_limits(service: Service) -> None:
    client = client_for(service)
    for headers in ({}, {"Origin": "null"}, {"Origin": "https://hostile.example"}):
        assert client.post("/api/auth/logout", headers=headers).status_code == 403
    assert client.get("/api/health", headers={"Host": "hostile.example"}).status_code == 400
    assert client.post("/api/auth/login", headers=ORIGIN, content="x" * 310_000).status_code == 413
    assert client.get("/api/health").json() == {"status": "ok", "mode": "development-local-only"}


def test_project_document_and_history_isolation(service: Service) -> None:
    alice, bob, eve, admin = [client_for(service) for _ in range(4)]
    login(alice)
    login(bob, "bob", "03")
    login(eve, "eve", "04")
    login(admin, "admin", "01")
    private = service.seed_synthetic("alice", "project-a", "personal")
    shared = service.seed_synthetic("alice", "project-a", "shared")
    for outsider in (bob, eve, admin):
        assert outsider.get(f"/api/documents/{private}").status_code == 404
    assert bob.get(f"/api/documents/{shared}").status_code == 200
    assert eve.get(f"/api/documents/{shared}").status_code == 404
    response = alice.post("/api/conversations", json={"project_id": "project-a"}, headers=ORIGIN)
    conversation_id = response.json()["id"]
    result = alice.post(
        f"/api/conversations/{conversation_id}/messages",
        json={
            "text": "成膜",
            "scope": "all",
            "attachment_ids": [],
        },
        headers=ORIGIN,
    )
    assert result.status_code == 200, result.text
    assert result.json()["citations"]
    for outsider in (bob, eve, admin):
        assert outsider.get(f"/api/conversations/{conversation_id}").status_code == 404
    service.assign("alice", "project-a", None)
    assert alice.get(f"/api/conversations/{conversation_id}").status_code == 404
    assert alice.get(f"/api/documents/{shared}").status_code == 404


def test_upload_quarantine_and_validation(service: Service) -> None:
    client = client_for(service)
    login(client)
    for name, content in (("../../x.txt", "text"), ("x.exe", "text"), ("x.txt", "a\x00b")):
        assert (
            client.post(
                "/api/documents",
                json={
                    "project_id": "project-a",
                    "name": name,
                    "content": content,
                    "kind": "personal",
                },
                headers=ORIGIN,
            ).status_code
            == 422
        )
    response = client.post(
        "/api/documents",
        json={
            "project_id": "project-a",
            "name": "sample.txt",
            "content": "synthetic sample",
            "kind": "personal",
        },
        headers=ORIGIN,
    )
    assert response.status_code == 201, response.text
    document_id = response.json()["id"]
    service.process_next()
    stored = client.get(f"/api/documents/{document_id}").json()
    assert stored["status"] == "quarantined"
    # Without a configured scanner the reason names the unavailable check itself,
    # not an unsupported scan verdict; ingestion still fails closed either way.
    unscanned_reason = "安全検査を実行できないため隔離中です（既定拒否）。本文は検索に使いません"
    assert stored["reason"] == unscanned_reason
    assert client.get(f"/api/documents/{document_id}/chunks").status_code == 409
    admin = client_for(service)
    login(admin, "admin", "01")
    principal = service.authenticate(admin.cookies.get("locus_session"))
    assert service.storage_status(principal)["scanner_configured"] is False


def _build_docx_of_size(target: int) -> bytes:
    """Build a valid minimal .docx (ZIP_STORED) whose total size is exactly target bytes."""
    base_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>{pad}</w:t></w:r></w:p></w:body></w:document>"
    )

    def make(pad: str) -> bytes:
        xml = base_xml.format(pad=pad)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
            zf.writestr("[Content_Types].xml", "<Types/>")
            zf.writestr("word/document.xml", xml)
        return buf.getvalue()

    current = make("A")
    delta = target - len(current)
    assert delta >= 0
    result = make("A" * (1 + delta))
    assert len(result) == target
    return result


def test_upload_accepts_10mib_docx_and_enforces_size_boundaries(service: Service) -> None:
    client = client_for(service)
    login(client)

    # AC3: 10 MiB valid .docx (ZIP_STORED) accepted over real HTTP POST.
    docx_bytes = _build_docx_of_size(10_485_760)
    assert len(docx_bytes) == 10_485_760
    encoded = base64.b64encode(docx_bytes).decode("ascii")
    response = client.post(
        "/api/documents",
        json={
            "project_id": "project-a",
            "name": "big.docx",
            "content": encoded,
            "kind": "personal",
        },
        headers=ORIGIN,
    )
    assert response.status_code == 201, response.text
    assert response.status_code not in {413, 422}
    body = response.json()
    assert body["name"] == "big.docx"

    # AC4: content over MAX_UPLOAD_CONTENT_CHARS but HTTP body <= 15_000_000 => 422.
    too_long_content = "A" * 14_680_065
    over_limit = client.post(
        "/api/documents",
        json={
            "project_id": "project-a",
            "name": "too-long.docx",
            "content": too_long_content,
            "kind": "personal",
        },
        headers=ORIGIN,
    )
    assert over_limit.status_code == 422, over_limit.text

    # AC4: HTTP body over MAX_UPLOAD_REQUEST_BYTES for /api/documents => 413.
    huge_body = b"x" * 15_000_001
    too_big = client.post(
        "/api/documents",
        content=huge_body,
        headers={**ORIGIN, "Content-Type": "application/json"},
    )
    assert too_big.status_code == 413, too_big.text

    # AC4: non-upload endpoint still enforces 300_000-byte limit.
    assert client.post("/api/auth/logout", headers=ORIGIN, content="x" * 310_000).status_code == 413

    # AC5: format-specific limit still enforced (txt > 10,485,760 bytes rejected).
    txt_too_large = "A" * 10_485_761
    txt_response = client.post(
        "/api/documents",
        json={
            "project_id": "project-a",
            "name": "big.txt",
            "content": txt_too_large,
            "kind": "personal",
        },
        headers=ORIGIN,
    )
    assert txt_response.status_code == 422, txt_response.text


class AcceptingScanner:
    def scan(self, content: str) -> ScanResult:
        return CLEAN


def test_configured_scanner_ingests_and_reports_state(tmp_path) -> None:
    svc = Service(tmp_path / "scan.sqlite3", scanner=AcceptingScanner())
    try:
        svc.provision("admin", "Temporary-password-01!", system_admin=True)
        svc.provision("alice", "Temporary-password-02!")
        svc.create_project("org-a", "project-a", "研究プロジェクト")
        svc.assign("alice", "project-a", "researcher")
        client = client_for(svc)
        login(client)
        response = client.post(
            "/api/documents",
            json={
                "project_id": "project-a",
                "name": "sample.txt",
                "content": "synthetic sample",
                "kind": "personal",
            },
            headers=ORIGIN,
        )
        assert response.status_code == 201, response.text
        document_id = response.json()["id"]
        assert svc.process_next()
        assert client.get(f"/api/documents/{document_id}").json()["status"] == "ready"
        admin = client_for(svc)
        login(admin, "admin", "01")
        principal = svc.authenticate(admin.cookies.get("locus_session"))
        status = svc.storage_status(principal)
        assert status["scanner_configured"] is True
        assert status["scanner_last_outcome"] == "clean"
    finally:
        svc.close()


class UnreachableScanner:
    """Configured adapter whose operational check raises (timeout / outage)."""

    def scan(self, content: str) -> ScanResult:
        raise TimeoutError("scanner unreachable")


class UnavailableResultScanner:
    """Configured adapter that reports the check could not complete."""

    def scan(self, content: str) -> ScanResult:
        return UNAVAILABLE


@pytest.mark.parametrize(
    "scanner",
    [UnreachableScanner(), UnavailableResultScanner()],
    ids=["exception", "unavailable-result"],
)
def test_configured_scanner_failure_still_quarantines_and_reports_unavailable(
    tmp_path, scanner
) -> None:
    """A configured scanner that cannot run stays fail-closed, but the status
    names the unavailable check instead of claiming a failed verdict."""
    svc = Service(tmp_path / "scan.sqlite3", scanner=scanner)
    try:
        svc.provision("admin", "Temporary-password-01!", system_admin=True)
        svc.provision("alice", "Temporary-password-02!")
        svc.create_project("org-a", "project-a", "研究プロジェクト")
        svc.assign("alice", "project-a", "researcher")
        client = client_for(svc)
        login(client)
        response = client.post(
            "/api/documents",
            json={
                "project_id": "project-a",
                "name": "sample.txt",
                "content": "synthetic sample",
                "kind": "personal",
            },
            headers=ORIGIN,
        )
        assert response.status_code == 201, response.text
        document_id = response.json()["id"]
        assert svc.process_next()
        stored = client.get(f"/api/documents/{document_id}").json()
        assert stored["status"] == "quarantined"
        assert (
            stored["reason"]
            == "安全検査を実行できないため隔離中です（既定拒否）。本文は検索に使いません"
        )
        assert client.get(f"/api/documents/{document_id}/chunks").status_code == 409
        admin = client_for(svc)
        login(admin, "admin", "01")
        principal = svc.authenticate(admin.cookies.get("locus_session"))
        status = svc.storage_status(principal)
        assert status["scanner_configured"] is True
        assert status["scanner_last_outcome"] == "unavailable"
    finally:
        svc.close()


class RejectingScanner:
    """Configured adapter that explicitly rejects the content."""

    def scan(self, content: str) -> ScanResult:
        return REJECTED


def test_configured_scanner_explicit_rejection_still_quarantines_as_rejected(
    tmp_path,
) -> None:
    """An explicit rejection keeps fail-closed ingestion with the rejected
    status, distinct from a check that could not run."""
    svc = Service(tmp_path / "scan.sqlite3", scanner=RejectingScanner())
    try:
        svc.provision("admin", "Temporary-password-01!", system_admin=True)
        svc.provision("alice", "Temporary-password-02!")
        svc.create_project("org-a", "project-a", "研究プロジェクト")
        svc.assign("alice", "project-a", "researcher")
        client = client_for(svc)
        login(client)
        response = client.post(
            "/api/documents",
            json={
                "project_id": "project-a",
                "name": "sample.txt",
                "content": "synthetic sample",
                "kind": "personal",
            },
            headers=ORIGIN,
        )
        assert response.status_code == 201, response.text
        document_id = response.json()["id"]
        assert svc.process_next()
        stored = client.get(f"/api/documents/{document_id}").json()
        assert stored["status"] == "quarantined"
        assert stored["reason"] == "安全検査を通過していないため隔離中です。本文は検索に使いません"
        assert client.get(f"/api/documents/{document_id}/chunks").status_code == 409
        admin = client_for(svc)
        login(admin, "admin", "01")
        principal = svc.authenticate(admin.cookies.get("locus_session"))
        status = svc.storage_status(principal)
        assert status["scanner_configured"] is True
        assert status["scanner_last_outcome"] == "rejected"
    finally:
        svc.close()


def test_roles_denied_by_default_and_audit_redaction(service: Service) -> None:
    client = client_for(service)
    login(client)
    assert client.get("/api/admin/users").status_code == 403
    assert client.get("/api/admin/audit").status_code == 403
    assert (
        client.post(
            "/api/projects/project-a/roles",
            json={
                "name": "escalate",
                "permissions": ["manage_roles"],
            },
            headers=ORIGIN,
        ).status_code
        == 403
    )
    assert client.post("/api/admin/delegations", json={}, headers=ORIGIN).status_code == 422
    assert (
        client.post(
            "/api/admin/delegations",
            json={
                "project_id": "project-a",
                "recipient_id": service.provision("delegation-recipient", "Temporary-password-06!"),
                "permissions": ["read"],
            },
            headers=ORIGIN,
        ).status_code
        == 403
    )
    admin = client_for(service)
    login(admin, "admin", "01")
    assert (
        admin.post(
            "/api/projects/project-a/roles",
            json={
                "name": "invent",
                "permissions": ["root"],
            },
            headers=ORIGIN,
        ).status_code
        == 422
    )
    assert (
        admin.post(
            "/api/projects/project-a/roles",
            json={
                "name": "readers",
                "permissions": ["read", "retrieve"],
            },
            headers=ORIGIN,
        ).status_code
        == 201
    )
    log = admin.get("/api/admin/audit").text
    assert "password" not in log.lower()
    assert "Temporary" not in log
    assert "Changed" not in log


def test_citations_deleted_and_revoked_are_not_retained(service: Service) -> None:
    client = client_for(service)
    login(client)
    document_id = service.seed_synthetic("alice", "project-a", "personal")
    cid = client.post(
        "/api/conversations", json={"project_id": "project-a"}, headers=ORIGIN
    ).json()["id"]
    sent = client.post(
        f"/api/conversations/{cid}/messages",
        json={
            "text": "成膜",
            "scope": "all",
            "attachment_ids": [],
        },
        headers=ORIGIN,
    ).json()
    assert sent["citations"]
    assert client.delete(f"/api/documents/{document_id}", headers=ORIGIN).status_code == 204
    history = client.get(f"/api/conversations/{cid}").json()
    assert history["messages"][0]["citations"] == []
    assert client.get(f"/api/documents/{document_id}/chunks").status_code == 404


def test_production_startup_is_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "production")
    with pytest.raises(RuntimeError, match="LOCUS_TLS_TERMINATION"):
        create_app()


def test_admin_web_provisioning_is_one_time_and_forces_rotation(
    service: Service, caplog: pytest.LogCaptureFixture
) -> None:
    admin = client_for(service)
    login(admin, "admin", "01")
    admin_id = admin.get("/api/auth/me").json()["id"]
    response = admin.post("/api/admin/users", json={"username": "new.researcher-1"}, headers=ORIGIN)
    assert response.status_code == 201, response.text
    created = response.json()
    assert created["username"] == "new.researcher-1"
    assert created["must_rotate"] is True
    temporary_password = created["temporary_password"]
    assert 14 <= len(temporary_password) <= 128
    assert set(created) == {"id", "username", "temporary_password", "must_rotate"}

    with service.db() as db:
        stored = db.execute(
            "SELECT password_hash,must_rotate,temp_expires FROM users WHERE id=?",
            (created["id"],),
        ).fetchone()
        audit = db.execute(
            "SELECT actor_id,operation,target_id FROM audit "
            "WHERE operation='account.provision' AND target_id=?",
            (created["id"],),
        ).fetchone()
    assert stored["password_hash"] != temporary_password
    assert stored["must_rotate"] == 1
    assert stored["temp_expires"] > time.time()
    assert audit["actor_id"] == admin_id
    assert audit["operation"] == "account.provision"
    assert audit["target_id"] == created["id"]
    assert temporary_password not in repr(dict(audit))
    assert temporary_password not in admin.get("/api/admin/audit").text
    assert temporary_password not in caplog.text
    assert "temporary_password" not in str(admin.get("/api/admin/users").json())

    created_user = client_for(service)
    first_login = created_user.post(
        "/api/auth/login",
        json={"username": created["username"], "password": temporary_password},
        headers=ORIGIN,
    )
    assert first_login.status_code == 200, first_login.text
    assert first_login.json()["must_rotate"] is True
    assert created_user.get("/api/projects").status_code == 403
    rotated = created_user.post(
        "/api/auth/password",
        json={
            "current_password": temporary_password,
            "new_password": "Changed-synthetic-password-01!",
        },
        headers=ORIGIN,
    )
    assert rotated.status_code == 200, rotated.text
    assert created_user.get("/api/auth/me").json()["must_rotate"] is False


def test_admin_web_provisioning_validation_and_duplicates(service: Service) -> None:
    admin = client_for(service)
    login(admin, "admin", "01")
    invalid = admin.post("/api/admin/users", json={"username": "alice' OR '1'='1"}, headers=ORIGIN)
    assert invalid.status_code == 422
    assert invalid.json()["detail"] == "利用者IDは3〜64文字の英数字・_.-で指定してください"
    duplicate = admin.post("/api/admin/users", json={"username": "alice"}, headers=ORIGIN)
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"] == "利用者IDは使用済みです"
    assert [row["username"] for row in admin.get("/api/admin/users").json()] == [
        "admin",
        "alice",
        "bob",
        "eve",
    ]


def test_admin_web_provisioning_requires_system_admin(service: Service) -> None:
    user = client_for(service)
    login(user)
    response = user.post("/api/admin/users", json={"username": "unauthorized-user"}, headers=ORIGIN)
    assert response.status_code == 403
    assert response.json()["detail"] == "管理権限が必要です"


def test_admin_web_provisioning_is_rate_limited(service: Service) -> None:
    admin = client_for(service)
    login(admin, "admin", "01")
    for index in range(10):
        response = admin.post(
            "/api/admin/users",
            json={"username": f"rate-user-{index:02d}"},
            headers=ORIGIN,
        )
        assert response.status_code == 201, response.text
    limited = admin.post("/api/admin/users", json={"username": "rate-user-last"}, headers=ORIGIN)
    assert limited.status_code == 429
    assert limited.json()["detail"] == "試行回数が多いため、1分後に再試行してください"


def test_document_list_search_filters_by_name(service: Service) -> None:
    client = client_for(service)
    login(client)
    svc = service
    # seed two personal docs with distinct names
    doc_a = svc.seed_synthetic("alice", "project-a", "personal")
    # rename not directly available; create via upload path for controlled names
    with svc.db() as db:
        db.execute("UPDATE documents SET name=? WHERE id=?", ("alpha-notes.txt", doc_a))
    res = client.post(
        "/api/documents",
        json={
            "project_id": "project-a",
            "name": "beta-report.txt",
            "content": "synthetic beta",
            "kind": "personal",
        },
        headers=ORIGIN,
    )
    assert res.status_code == 201, res.text
    doc_b = res.json()["id"]
    assert svc.process_next()

    all_docs = client.get("/api/documents", params={"project_id": "project-a"}).json()
    names = {d["name"] for d in all_docs}
    assert "alpha-notes.txt" in names and "beta-report.txt" in names

    filtered = client.get("/api/documents", params={"project_id": "project-a", "q": "alpha"}).json()
    assert [d["name"] for d in filtered] == ["alpha-notes.txt"]

    filtered_ci = client.get(
        "/api/documents", params={"project_id": "project-a", "q": "BETA"}
    ).json()
    assert [d["id"] for d in filtered_ci] == [doc_b]

    none_match = client.get(
        "/api/documents", params={"project_id": "project-a", "q": "nomatch"}
    ).json()
    assert none_match == []


def test_document_list_search_respects_visibility(service: Service) -> None:
    alice = client_for(service)
    bob = client_for(service)
    login(alice)
    login(bob, "bob", "03")
    private = service.seed_synthetic("alice", "project-a", "personal")
    shared = service.seed_synthetic("alice", "project-a", "shared")
    with service.db() as db:
        db.execute("UPDATE documents SET name=? WHERE id=?", ("alpha-private.txt", private))
        db.execute("UPDATE documents SET name=? WHERE id=?", ("alpha-shared.txt", shared))

    alice_hits = alice.get(
        "/api/documents", params={"project_id": "project-a", "q": "alpha"}
    ).json()
    assert {d["id"] for d in alice_hits} == {private, shared}

    bob_hits = bob.get("/api/documents", params={"project_id": "project-a", "q": "alpha"}).json()
    assert [d["id"] for d in bob_hits] == [shared]
    assert all(d["name"] == "alpha-shared.txt" for d in bob_hits)


def test_conversation_list_includes_preview(service: Service) -> None:
    client = client_for(service)
    login(client)
    conv = client.post(
        "/api/conversations", json={"project_id": "project-a"}, headers=ORIGIN
    ).json()["id"]
    res = client.post(
        f"/api/conversations/{conv}/messages",
        json={"text": "量子ドットの合成条件を確認したい", "scope": "all", "attachment_ids": []},
        headers=ORIGIN,
    )
    assert res.status_code == 200, res.text

    items = client.get("/api/conversations", params={"project_id": "project-a"}).json()
    match = [item for item in items if item["id"] == conv]
    assert match, items
    assert "量子ドットの合成条件" in match[0].get("preview", "")
