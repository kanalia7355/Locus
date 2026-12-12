"""Tests for OAuth connector helpers (T-PH7-206)."""

from __future__ import annotations

import pytest
from app.main import create_app
from fastapi.testclient import TestClient

# Synthetic client secret placeholder; pragma keeps secret-scan from flagging the
# keyword+value pair while tests remain deterministic (see scripts/secret_scan.py).
TEST_CLIENT_SECRET = "csec"  # pragma: allowlist secret
GDRIVE_CLIENT_SECRET = "gdrive-csec"  # pragma: allowlist secret
BOX_CLIENT_SECRET = "box-csec"  # pragma: allowlist secret
SHARED_CLIENT_SECRET = "shared-csec"  # pragma: allowlist secret
ORIGIN = {"Origin": "http://127.0.0.1:5174"}


def client_for(service) -> TestClient:
    return TestClient(
        create_app(service=service, start_worker=False),
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 50000),
    )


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


def test_refresh_failure_is_denied_expired() -> None:
    from app.connectors import oauth

    def dest(method, url, body):
        raise RuntimeError("expired/synthetic failure")

    with pytest.raises(RuntimeError):
        oauth.refresh_token(
            refresh_token="sk-synthetic-02-not-a-real-key",  # noqa: S105
            client_id="cid",
            client_secret=TEST_CLIENT_SECRET,
            token_endpoint="http://127.0.0.1/token",
            destination=dest,
        )


def test_refresh_failure_is_denied_revoked() -> None:
    from app.connectors import oauth

    def dest(method, url, body):
        raise RuntimeError("revoked/synthetic failure")

    with pytest.raises(RuntimeError):
        oauth.refresh_token(
            refresh_token="sk-synthetic-03-not-a-real-key",  # noqa: S105
            client_id="cid",
            client_secret=TEST_CLIENT_SECRET,
            token_endpoint="http://127.0.0.1/token",
            destination=dest,
        )


def test_refresh_failure_is_denied_unreachable() -> None:
    from app.connectors import oauth

    def dest(method, url, body):
        raise ConnectionError("unreachable")

    with pytest.raises(ConnectionError):
        oauth.refresh_token(
            refresh_token="sk-synthetic-04-not-a-real-key",  # noqa: S105
            client_id="cid",
            client_secret=TEST_CLIENT_SECRET,
            token_endpoint="http://127.0.0.1/token",
            destination=dest,
        )


def test_redirect_uri_must_be_loopback(service) -> None:
    """AC5: redirect target must be 127.0.0.1 only (from an authenticated session)."""
    client = client_for(service)
    with client:
        login(client)
        res = client.get(
            "/api/oauth/start",
            params={"provider": "gdrive", "redirect_uri": "http://evil.example/cb"},
            headers=ORIGIN,
        )
        assert res.status_code == 400

        res2 = client.get(
            "/api/oauth/start",
            params={"provider": "gdrive", "redirect_uri": "http://127.0.0.1:9876/cb"},
            headers=ORIGIN,
        )
        assert res2.status_code == 200
        assert "authorization_url" in res2.json()


def test_callback_redirect_uri_must_be_loopback(service) -> None:
    """AC5: callback must reject non-loopback redirect targets."""
    client = client_for(service)
    with client:
        login(client)
        res = client.get(
            "/api/oauth/callback",
            params={
                "code": "synthetic-code",
                "redirect_uri": "http://evil.example/cb",
            },
            headers=ORIGIN,
        )
        assert res.status_code == 400


def test_callback_requires_authenticated_principal(service, monkeypatch) -> None:
    """Callback must fail closed before exchange/storage when unauthenticated."""
    import app.main as main_mod

    def fake_exchange(**kwargs):
        raise AssertionError("exchange must not run before authentication")

    monkeypatch.setattr(main_mod, "exchange_code_from_redirect", fake_exchange)

    client = client_for(service)
    with client:
        res = client.get(
            "/api/oauth/callback",
            params={
                "code": "synthetic-code",
                "redirect_uri": "http://127.0.0.1:9876/cb",
            },
            headers=ORIGIN,
        )
        assert res.status_code == 401


def test_callback_does_not_expose_refresh_token(service, tmp_path, monkeypatch) -> None:
    """AC2: token material must not appear in API response."""
    monkeypatch.setenv("LOCUS_CREDENTIALS_PATH", str(tmp_path / "creds.json"))
    from app.connectors import oauth as oauth_mod

    synthetic_refresh = "sk-synthetic-01-not-a-real-key"  # noqa: S105
    synthetic_access = "sk-synthetic-access-not-a-real-key"  # noqa: S105

    def fake_exchange(**kwargs):
        return {
            "access_token": synthetic_access,
            "refresh_token": synthetic_refresh,
            "expires_in": 3600,
        }

    monkeypatch.setattr(oauth_mod, "exchange_code_from_redirect", fake_exchange)
    # main.py imported exchange_code_from_redirect at module load; patch there too.
    import app.main as main_mod

    monkeypatch.setattr(main_mod, "exchange_code_from_redirect", fake_exchange)

    client = client_for(service)
    with client:
        login(client)
        start_res = client.get(
            "/api/oauth/start",
            params={"provider": "gdrive", "redirect_uri": "http://127.0.0.1:9876/cb"},
            headers=ORIGIN,
        )
        assert start_res.status_code == 200
        issued_state = _state_from_auth_url(start_res.json()["authorization_url"])
        res = client.get(
            "/api/oauth/callback",
            params={
                "code": "synthetic-code",
                "state": issued_state,
                "redirect_uri": "http://127.0.0.1:9876/cb",
                "provider": "gdrive",
            },
            headers=ORIGIN,
        )
        assert res.status_code == 200
        body = res.text
        assert synthetic_refresh not in body
        assert synthetic_access not in body
        data = res.json()
        assert "refresh_token" not in data
        assert "access_token" not in data


def test_callback_stores_refresh_token_under_requested_provider(
    service, tmp_path, monkeypatch
) -> None:
    """Callback must persist refresh token for the requested provider."""
    monkeypatch.setenv("LOCUS_CREDENTIALS_PATH", str(tmp_path / "creds.json"))
    import app.main as main_mod

    saved: list[tuple[str, str, str]] = []

    def fake_exchange(**kwargs):
        return {
            "access_token": "synthetic-access",
            "refresh_token": "sk-synthetic-01-not-a-real-key",  # noqa: S105
            "expires_in": 3600,
        }

    def fake_save(user_id: str, provider: str, refresh_token: str) -> None:
        saved.append((user_id, provider, refresh_token))

    monkeypatch.setattr(main_mod, "exchange_code_from_redirect", fake_exchange)
    monkeypatch.setattr(main_mod, "save_token", fake_save)

    client = client_for(service)
    with client:
        login(client)
        start_res = client.get(
            "/api/oauth/start",
            params={"provider": "box", "redirect_uri": "http://127.0.0.1:9876/cb"},
            headers=ORIGIN,
        )
        assert start_res.status_code == 200
        issued_state = _state_from_auth_url(start_res.json()["authorization_url"])
        res = client.get(
            "/api/oauth/callback",
            params={
                "code": "synthetic-code",
                "state": issued_state,
                "redirect_uri": "http://127.0.0.1:9876/cb",
                "provider": "box",
            },
            headers=ORIGIN,
        )
        assert res.status_code == 200
        assert saved
        assert saved[0][1] == "box"
        assert saved[0][2] == "sk-synthetic-01-not-a-real-key"  # noqa: S105


def test_revoke_token_raises_on_4xx(monkeypatch) -> None:
    import httpx
    from app.connectors import oauth

    token_val = "sk-synthetic-02-not-a-real-key"  # noqa: S105
    transport = httpx.MockTransport(
        lambda request: httpx.Response(400, json={"error": "invalid_token"})
    )
    real_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real_client(transport=transport))

    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        oauth.revoke_token(
            token=token_val,
            token_endpoint="http://127.0.0.1/revoke",
            client_id="cid",
            client_secret=TEST_CLIENT_SECRET,
        )
    assert token_val not in str(exc_info.value)


def test_revoke_token_raises_on_unreachable(monkeypatch) -> None:
    import httpx
    from app.connectors import oauth

    token_val = "sk-synthetic-03-not-a-real-key"  # noqa: S105

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("unreachable", request=request)

    transport = httpx.MockTransport(handler)
    real_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real_client(transport=transport))

    with pytest.raises(httpx.ConnectError) as exc_info:
        oauth.revoke_token(
            token=token_val,
            token_endpoint="http://127.0.0.1/revoke",
            client_id="cid",
            client_secret=TEST_CLIENT_SECRET,
        )
    assert token_val not in str(exc_info.value)


def test_revoke_token_succeeds_on_200(monkeypatch) -> None:
    import httpx
    from app.connectors import oauth

    transport = httpx.MockTransport(lambda request: httpx.Response(200))
    real_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real_client(transport=transport))

    oauth.revoke_token(
        token="sk-synthetic-04-not-a-real-key",  # noqa: S105
        token_endpoint="http://127.0.0.1/revoke",
        client_id="cid",
        client_secret=TEST_CLIENT_SECRET,
    )


def test_revoke_token_destination_path() -> None:
    from app.connectors import oauth

    called: list[tuple[str, str, dict]] = []

    def dest(method: str, url: str, body: dict) -> None:
        called.append((method, url, body))

    oauth.revoke_token(
        token="sk-synthetic-01-not-a-real-key",  # noqa: S105
        token_endpoint="http://127.0.0.1/revoke",
        client_id="cid",
        client_secret=TEST_CLIENT_SECRET,
        destination=dest,
    )
    assert len(called) == 1
    assert called[0][0] == "POST"
    assert called[0][1] == "http://127.0.0.1/revoke"


def _state_from_auth_url(url: str) -> str:
    from urllib.parse import parse_qs, urlparse

    parsed = urlparse(url)
    states = parse_qs(parsed.query).get("state", [])
    assert len(states) == 1 and states[0]
    return states[0]


def _query_param(url: str, name: str) -> str:
    from urllib.parse import parse_qs, urlparse

    values = parse_qs(urlparse(url).query).get(name, [])
    assert len(values) == 1 and values[0]
    return values[0]


def test_start_issues_server_state_ignoring_caller_state_and_binds_user_and_provider(
    service, tmp_path, monkeypatch
) -> None:
    """AC1: server issues state (ignores caller-supplied state) bound to (user, provider)."""
    monkeypatch.setenv("LOCUS_CREDENTIALS_PATH", str(tmp_path / "creds.json"))
    from app import credentials
    from app.connectors import oauth as oauth_mod

    dest_calls: list[tuple[str, str, dict]] = []

    def synthetic_dest(method: str, url: str, body: dict) -> dict:
        dest_calls.append((method, url, body))
        return {
            "access_token": "synthetic-access",
            "refresh_token": "sk-synthetic-01-not-a-real-key",  # noqa: S105
            "expires_in": 3600,
        }

    real_exchange = oauth_mod.exchange_code_from_redirect
    import app.main as main_mod

    monkeypatch.setattr(
        main_mod,
        "exchange_code_from_redirect",
        lambda **kw: real_exchange(**{**kw, "destination": synthetic_dest}),
    )

    app = create_app(service=service, start_worker=False)
    alice = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    bob = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50001))
    with alice, bob:
        login(alice, "alice", "02")
        login(bob, "bob", "03")
        alice_id = alice.get("/api/auth/me").json()["id"]
        bob_id = bob.get("/api/auth/me").json()["id"]

        caller_state = "caller-supplied-state-must-not-be-reused"
        start_res = alice.get(
            "/api/oauth/start",
            params={
                "provider": "gdrive",
                "redirect_uri": "http://127.0.0.1:9876/cb",
                "state": caller_state,
            },
            headers=ORIGIN,
        )
        assert start_res.status_code == 200
        issued_state = _state_from_auth_url(start_res.json()["authorization_url"])
        assert issued_state != caller_state
        assert caller_state not in start_res.text

        # Wrong user (bob trying to use alice's issued state) -> rejected before exchange
        res_wrong_user = bob.get(
            "/api/oauth/callback",
            params={
                "code": "synthetic-code",
                "state": issued_state,
                "redirect_uri": "http://127.0.0.1:9876/cb",
                "provider": "gdrive",
            },
            headers=ORIGIN,
        )
        assert res_wrong_user.status_code == 400
        assert dest_calls == []
        assert credentials.get_token(bob_id, "gdrive") is None

        # Wrong provider (alice using gdrive state for box) -> rejected before exchange
        start_res2 = alice.get(
            "/api/oauth/start",
            params={"provider": "gdrive", "redirect_uri": "http://127.0.0.1:9876/cb"},
            headers=ORIGIN,
        )
        state_gdrive = _state_from_auth_url(start_res2.json()["authorization_url"])
        res_wrong_provider = alice.get(
            "/api/oauth/callback",
            params={
                "code": "synthetic-code",
                "state": state_gdrive,
                "redirect_uri": "http://127.0.0.1:9876/cb",
                "provider": "box",
            },
            headers=ORIGIN,
        )
        assert res_wrong_provider.status_code == 400
        assert dest_calls == []
        assert credentials.get_token(alice_id, "box") is None

        # Valid (user, provider) roundtrip succeeds
        start_res3 = alice.get(
            "/api/oauth/start",
            params={"provider": "box", "redirect_uri": "http://127.0.0.1:9876/cb"},
            headers=ORIGIN,
        )
        state_box = _state_from_auth_url(start_res3.json()["authorization_url"])
        res_ok = alice.get(
            "/api/oauth/callback",
            params={
                "code": "synthetic-code",
                "state": state_box,
                "redirect_uri": "http://127.0.0.1:9876/cb",
                "provider": "box",
            },
            headers=ORIGIN,
        )
        assert res_ok.status_code == 200
        assert len(dest_calls) == 1
        assert credentials.get_token(alice_id, "box") == "sk-synthetic-01-not-a-real-key"  # noqa: S105


def test_callback_rejects_mismatched_state_before_exchange_and_saves_nothing(
    service, tmp_path, monkeypatch
) -> None:
    """AC2, AC5: mismatched state is rejected before exchange_code runs and saves no token."""
    monkeypatch.setenv("LOCUS_CREDENTIALS_PATH", str(tmp_path / "creds.json"))
    from app import credentials
    from app.connectors import oauth as oauth_mod

    dest_calls: list[tuple[str, str, dict]] = []

    def synthetic_dest(method: str, url: str, body: dict) -> dict:
        dest_calls.append((method, url, body))
        return {
            "access_token": "synthetic-access",
            "refresh_token": "sk-synthetic-01-not-a-real-key",  # noqa: S105
            "expires_in": 3600,
        }

    real_exchange = oauth_mod.exchange_code_from_redirect
    import app.main as main_mod

    monkeypatch.setattr(
        main_mod,
        "exchange_code_from_redirect",
        lambda **kw: real_exchange(**{**kw, "destination": synthetic_dest}),
    )

    client = client_for(service)
    with client:
        login(client)
        user_id = client.get("/api/auth/me").json()["id"]
        start_res = client.get(
            "/api/oauth/start",
            params={"provider": "gdrive", "redirect_uri": "http://127.0.0.1:9876/cb"},
            headers=ORIGIN,
        )
        assert start_res.status_code == 200
        _ = _state_from_auth_url(start_res.json()["authorization_url"])

        res = client.get(
            "/api/oauth/callback",
            params={
                "code": "synthetic-code",
                "state": "mismatched-state-value",
                "redirect_uri": "http://127.0.0.1:9876/cb",
                "provider": "gdrive",
            },
            headers=ORIGIN,
        )
        assert res.status_code == 400
        assert dest_calls == []
        assert credentials.get_token(user_id, "gdrive") is None


def test_callback_rejects_replayed_state_before_exchange(service, tmp_path, monkeypatch) -> None:
    """AC3, AC5: consumed state cannot be used a second time (replay rejected)."""
    monkeypatch.setenv("LOCUS_CREDENTIALS_PATH", str(tmp_path / "creds.json"))
    from app import credentials
    from app.connectors import oauth as oauth_mod

    dest_calls: list[tuple[str, str, dict]] = []

    def synthetic_dest(method: str, url: str, body: dict) -> dict:
        dest_calls.append((method, url, body))
        token_val = (
            "sk-synthetic-01-not-a-real-key"  # noqa: S105
            if len(dest_calls) == 1
            else "sk-synthetic-02-not-a-real-key"  # noqa: S105
        )
        return {
            "access_token": "synthetic-access",
            "refresh_token": token_val,
            "expires_in": 3600,
        }

    real_exchange = oauth_mod.exchange_code_from_redirect
    import app.main as main_mod

    monkeypatch.setattr(
        main_mod,
        "exchange_code_from_redirect",
        lambda **kw: real_exchange(**{**kw, "destination": synthetic_dest}),
    )

    client = client_for(service)
    with client:
        login(client)
        user_id = client.get("/api/auth/me").json()["id"]
        start_res = client.get(
            "/api/oauth/start",
            params={"provider": "gdrive", "redirect_uri": "http://127.0.0.1:9876/cb"},
            headers=ORIGIN,
        )
        assert start_res.status_code == 200
        issued_state = _state_from_auth_url(start_res.json()["authorization_url"])

        first = client.get(
            "/api/oauth/callback",
            params={
                "code": "synthetic-code-1",
                "state": issued_state,
                "redirect_uri": "http://127.0.0.1:9876/cb",
                "provider": "gdrive",
            },
            headers=ORIGIN,
        )
        assert first.status_code == 200
        assert len(dest_calls) == 1
        assert credentials.get_token(user_id, "gdrive") == "sk-synthetic-01-not-a-real-key"  # noqa: S105

        # Delete first saved token to verify second replay saves nothing at all
        credentials.delete_token(user_id, "gdrive")
        assert credentials.get_token(user_id, "gdrive") is None

        replay = client.get(
            "/api/oauth/callback",
            params={
                "code": "synthetic-code-2",
                "state": issued_state,
                "redirect_uri": "http://127.0.0.1:9876/cb",
                "provider": "gdrive",
            },
            headers=ORIGIN,
        )
        assert replay.status_code == 400
        assert len(dest_calls) == 1
        assert credentials.get_token(user_id, "gdrive") is None


def test_callback_rejects_missing_or_empty_state_before_exchange(
    service, tmp_path, monkeypatch
) -> None:
    """AC4, AC5: callback without state (omitted or empty) is rejected before exchange."""
    monkeypatch.setenv("LOCUS_CREDENTIALS_PATH", str(tmp_path / "creds.json"))
    from app import credentials
    from app.connectors import oauth as oauth_mod

    dest_calls: list[tuple[str, str, dict]] = []

    def synthetic_dest(method: str, url: str, body: dict) -> dict:
        dest_calls.append((method, url, body))
        return {
            "access_token": "synthetic-access",
            "refresh_token": "sk-synthetic-01-not-a-real-key",  # noqa: S105
            "expires_in": 3600,
        }

    real_exchange = oauth_mod.exchange_code_from_redirect
    import app.main as main_mod

    monkeypatch.setattr(
        main_mod,
        "exchange_code_from_redirect",
        lambda **kw: real_exchange(**{**kw, "destination": synthetic_dest}),
    )

    client = client_for(service)
    with client:
        login(client)
        user_id = client.get("/api/auth/me").json()["id"]
        start_res = client.get(
            "/api/oauth/start",
            params={"provider": "gdrive", "redirect_uri": "http://127.0.0.1:9876/cb"},
            headers=ORIGIN,
        )
        assert start_res.status_code == 200

        res_omitted = client.get(
            "/api/oauth/callback",
            params={
                "code": "synthetic-code",
                "redirect_uri": "http://127.0.0.1:9876/cb",
                "provider": "gdrive",
            },
            headers=ORIGIN,
        )
        assert res_omitted.status_code == 400
        assert dest_calls == []
        assert credentials.get_token(user_id, "gdrive") is None

        res_empty = client.get(
            "/api/oauth/callback",
            params={
                "code": "synthetic-code",
                "state": "",
                "redirect_uri": "http://127.0.0.1:9876/cb",
                "provider": "gdrive",
            },
            headers=ORIGIN,
        )
        assert res_empty.status_code == 400
        assert dest_calls == []
        assert credentials.get_token(user_id, "gdrive") is None


def test_state_value_never_leaks_to_logs_audit_responses_or_exceptions(
    service, tmp_path, monkeypatch, caplog
) -> None:
    """AC6: raw state value must never appear in audit records, logs, responses, or exceptions."""
    import logging

    caplog.set_level(logging.DEBUG, logger="app")
    monkeypatch.setenv("LOCUS_CREDENTIALS_PATH", str(tmp_path / "creds.json"))
    from app.connectors import oauth as oauth_mod

    def synthetic_dest(method: str, url: str, body: dict) -> dict:
        return {
            "access_token": "synthetic-access",
            "refresh_token": "sk-synthetic-01-not-a-real-key",  # noqa: S105
            "expires_in": 3600,
        }

    real_exchange = oauth_mod.exchange_code_from_redirect
    import app.main as main_mod

    monkeypatch.setattr(
        main_mod,
        "exchange_code_from_redirect",
        lambda **kw: real_exchange(**{**kw, "destination": synthetic_dest}),
    )

    client = client_for(service)
    with client:
        login(client)
        start_res = client.get(
            "/api/oauth/start",
            params={"provider": "gdrive", "redirect_uri": "http://127.0.0.1:9876/cb"},
            headers=ORIGIN,
        )
        assert start_res.status_code == 200
        issued_state = _state_from_auth_url(start_res.json()["authorization_url"])

        bad_state = "untrusted-attacker-state-probe-999"
        res_fail = client.get(
            "/api/oauth/callback",
            params={
                "code": "synthetic-code",
                "state": bad_state,
                "redirect_uri": "http://127.0.0.1:9876/cb",
                "provider": "gdrive",
            },
            headers=ORIGIN,
        )
        assert res_fail.status_code == 400
        assert bad_state not in res_fail.text
        assert issued_state not in res_fail.text

        # Re-issue since failed attempt may or may not have invalidated prior state
        start_res2 = client.get(
            "/api/oauth/start",
            params={"provider": "gdrive", "redirect_uri": "http://127.0.0.1:9876/cb"},
            headers=ORIGIN,
        )
        issued_state2 = _state_from_auth_url(start_res2.json()["authorization_url"])
        res_ok = client.get(
            "/api/oauth/callback",
            params={
                "code": "synthetic-code",
                "state": issued_state2,
                "redirect_uri": "http://127.0.0.1:9876/cb",
                "provider": "gdrive",
            },
            headers=ORIGIN,
        )
        assert res_ok.status_code == 200
        assert issued_state2 not in res_ok.text

        # Verify OAuthStateStore itself never retains raw state values in memory/repr
        state_store = service._oauth_state_store
        probe_state = state_store.issue(user_id="probe-user", provider="gdrive")
        assert probe_state not in repr(state_store._entries)

        with service.db() as db:
            audit_rows = [dict(r) for r in db.execute("SELECT * FROM audit").fetchall()]
        audit_dump = repr(audit_rows)
        app_logs = "\n".join(
            r.getMessage() for r in caplog.records if r.name == "app" or r.name.startswith("app.")
        )
        for s in (issued_state, issued_state2, bad_state, probe_state):
            assert s not in audit_dump
            assert s not in app_logs


def test_callback_rejects_unsupported_provider(service) -> None:
    """AC7: provider allowlist (gdrive/box only) remains enforced."""
    client = client_for(service)
    with client:
        login(client)
        res = client.get(
            "/api/oauth/callback",
            params={
                "code": "synthetic-code",
                "state": "any-state",
                "redirect_uri": "http://127.0.0.1:9876/cb",
                "provider": "dropbox",
            },
            headers=ORIGIN,
        )
        assert res.status_code == 400


def test_unauthenticated_start_is_rejected_and_issues_no_state(
    service, tmp_path, monkeypatch
) -> None:
    """AC3: unauthenticated /api/oauth/start is refused with 401 before any state exists."""
    monkeypatch.setenv("LOCUS_CREDENTIALS_PATH", str(tmp_path / "creds.json"))

    client = client_for(service)
    with client:
        res = client.get(
            "/api/oauth/start",
            params={"provider": "gdrive", "redirect_uri": "http://127.0.0.1:9876/cb"},
            headers=ORIGIN,
        )
        assert res.status_code == 401
        assert "authorization_url" not in res.text
        assert len(service._oauth_state_store._entries) == 0


def test_unauthenticated_start_flood_cannot_evict_authenticated_state(
    service, tmp_path, monkeypatch
) -> None:
    """AC3: 1,100 unauthenticated starts are 401 and do not push out a valid state."""
    monkeypatch.setenv("LOCUS_CREDENTIALS_PATH", str(tmp_path / "creds.json"))
    from app import credentials

    def fake_exchange(**kwargs):
        return {
            "access_token": "synthetic-access",
            "refresh_token": "sk-synthetic-01-not-a-real-key",  # noqa: S105
            "expires_in": 3600,
        }

    import app.main as main_mod

    monkeypatch.setattr(main_mod, "exchange_code_from_redirect", fake_exchange)

    app = create_app(service=service, start_worker=False)
    alice = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    anonymous = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50001))
    with alice, anonymous:
        login(alice)
        user_id = alice.get("/api/auth/me").json()["id"]
        start_res = alice.get(
            "/api/oauth/start",
            params={"provider": "gdrive", "redirect_uri": "http://127.0.0.1:9876/cb"},
            headers=ORIGIN,
        )
        assert start_res.status_code == 200
        issued_state = _state_from_auth_url(start_res.json()["authorization_url"])
        assert len(service._oauth_state_store._entries) == 1

        for _ in range(1100):
            flood = anonymous.get(
                "/api/oauth/start",
                params={"provider": "gdrive", "redirect_uri": "http://127.0.0.1:9876/cb"},
                headers=ORIGIN,
            )
            assert flood.status_code == 401
        assert len(service._oauth_state_store._entries) == 1

        res = alice.get(
            "/api/oauth/callback",
            params={
                "code": "synthetic-code",
                "state": issued_state,
                "redirect_uri": "http://127.0.0.1:9876/cb",
                "provider": "gdrive",
            },
            headers=ORIGIN,
        )
        assert res.status_code == 200
        assert credentials.get_token(user_id, "gdrive") == "sk-synthetic-01-not-a-real-key"  # noqa: S105


def test_provider_specific_oauth_settings_are_used_and_fall_back(
    service, tmp_path, monkeypatch
) -> None:
    """AC4: gdrive and box each use their own client config, else LOCUS_OAUTH_*."""
    monkeypatch.setenv("LOCUS_CREDENTIALS_PATH", str(tmp_path / "creds.json"))
    provider_settings = {
        "gdrive": (
            "gdrive-client-id",
            GDRIVE_CLIENT_SECRET,
            "http://127.0.0.1/gdrive-auth",
            "http://127.0.0.1/gdrive-token",
        ),
        "box": (
            "box-client-id",
            BOX_CLIENT_SECRET,
            "http://127.0.0.1/box-auth",
            "http://127.0.0.1/box-token",
        ),
    }
    suffixes = {
        "CLIENT_ID": 0,
        "CLIENT_SECRET": 1,
        "AUTH_BASE": 2,
        "TOKEN_ENDPOINT": 3,
    }
    for provider, values in provider_settings.items():
        prefix = f"LOCUS_{provider.upper()}"
        for suffix, index in suffixes.items():
            monkeypatch.setenv(f"{prefix}_{suffix}", values[index])
    for suffix in suffixes:
        monkeypatch.delenv(f"LOCUS_OAUTH_{suffix}", raising=False)

    captured: list[dict] = []

    def fake_exchange(**kwargs):
        captured.append(kwargs)
        return {
            "access_token": "synthetic-access",
            "refresh_token": "sk-synthetic-01-not-a-real-key",  # noqa: S105
            "expires_in": 3600,
        }

    import app.main as main_mod

    monkeypatch.setattr(main_mod, "exchange_code_from_redirect", fake_exchange)

    client = client_for(service)
    with client:
        login(client)
        for provider, (
            client_id,
            client_secret,
            auth_base,
            token_endpoint,
        ) in provider_settings.items():
            start_res = client.get(
                "/api/oauth/start",
                params={"provider": provider, "redirect_uri": "http://127.0.0.1:9876/cb"},
                headers=ORIGIN,
            )
            assert start_res.status_code == 200
            auth_url = start_res.json()["authorization_url"]
            assert auth_url.startswith(auth_base)
            assert _query_param(auth_url, "client_id") == client_id
            state = _state_from_auth_url(auth_url)

            callback = client.get(
                "/api/oauth/callback",
                params={
                    "code": "synthetic-code",
                    "state": state,
                    "redirect_uri": "http://127.0.0.1:9876/cb",
                    "provider": provider,
                },
                headers=ORIGIN,
            )
            assert callback.status_code == 200
            assert captured[-1]["client_id"] == client_id
            assert captured[-1]["client_secret"] == client_secret
            assert captured[-1]["token_endpoint"] == token_endpoint

        # Removing the provider-specific variables falls back to LOCUS_OAUTH_*.
        for provider in provider_settings:
            prefix = f"LOCUS_{provider.upper()}"
            for suffix in suffixes:
                monkeypatch.delenv(f"{prefix}_{suffix}", raising=False)
        monkeypatch.setenv("LOCUS_OAUTH_CLIENT_ID", "shared-client-id")
        monkeypatch.setenv("LOCUS_OAUTH_CLIENT_SECRET", SHARED_CLIENT_SECRET)
        monkeypatch.setenv("LOCUS_OAUTH_AUTH_BASE", "http://127.0.0.1/shared-auth")
        monkeypatch.setenv("LOCUS_OAUTH_TOKEN_ENDPOINT", "http://127.0.0.1/shared-token")

        start_res = client.get(
            "/api/oauth/start",
            params={"provider": "gdrive", "redirect_uri": "http://127.0.0.1:9876/cb"},
            headers=ORIGIN,
        )
        assert start_res.status_code == 200
        auth_url = start_res.json()["authorization_url"]
        assert auth_url.startswith("http://127.0.0.1/shared-auth")
        assert _query_param(auth_url, "client_id") == "shared-client-id"
        state = _state_from_auth_url(auth_url)

        callback = client.get(
            "/api/oauth/callback",
            params={
                "code": "synthetic-code",
                "state": state,
                "redirect_uri": "http://127.0.0.1:9876/cb",
                "provider": "gdrive",
            },
            headers=ORIGIN,
        )
        assert callback.status_code == 200
        assert captured[-1]["client_id"] == "shared-client-id"
        assert captured[-1]["client_secret"] == SHARED_CLIENT_SECRET
        assert captured[-1]["token_endpoint"] == "http://127.0.0.1/shared-token"


def test_token_exchange_denies_non_allowlisted_host_before_network(monkeypatch) -> None:
    """AC5: no HTTP client is built for a denied non-loopback token endpoint."""
    import httpx
    from app.connectors import oauth
    from app.deployment import load_deployment_config

    created: list[str] = []

    def forbidden_client(**kwargs):
        created.append("client")
        raise AssertionError("network client must not be created")

    monkeypatch.setattr(httpx, "Client", forbidden_client)
    deployment = load_deployment_config({"ALLOW_CLOUD_EGRESS": "false"})
    token_endpoint = "https://oauth2.example.invalid/token"

    with pytest.raises(PermissionError) as exchange_error:
        oauth.exchange_code(
            code="synthetic-code",
            redirect_uri="http://127.0.0.1:9876/cb",
            client_id="cid",
            client_secret=TEST_CLIENT_SECRET,
            token_endpoint=token_endpoint,
            deployment=deployment,
        )
    with pytest.raises(PermissionError):
        oauth.exchange_code_from_redirect(
            code="synthetic-code",
            redirect_uri="http://127.0.0.1:9876/cb",
            client_id="cid",
            client_secret=TEST_CLIENT_SECRET,
            token_endpoint=token_endpoint,
            deployment=deployment,
        )
    with pytest.raises(PermissionError):
        oauth.refresh_token(
            refresh_token="sk-synthetic-02-not-a-real-key",  # noqa: S105
            client_id="cid",
            client_secret=TEST_CLIENT_SECRET,
            token_endpoint=token_endpoint,
            deployment=deployment,
        )
    with pytest.raises(PermissionError) as revoke_error:
        oauth.revoke_token(
            token="sk-synthetic-03-not-a-real-key",  # noqa: S105
            token_endpoint=token_endpoint,
            client_id="cid",
            client_secret=TEST_CLIENT_SECRET,
            deployment=deployment,
        )

    assert created == []
    for error in (exchange_error.value, revoke_error.value):
        message = str(error)
        assert TEST_CLIENT_SECRET not in message
        assert "sk-synthetic-0" not in message
        assert "synthetic-code" not in message


def test_token_exchange_allows_allowlisted_host(monkeypatch) -> None:
    """AC5 control: an explicitly allowed host still reaches the HTTP client."""
    import httpx
    from app.connectors import oauth
    from app.deployment import load_deployment_config

    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            json={
                "access_token": "synthetic-access",
                "refresh_token": "sk-synthetic-01-not-a-real-key",  # noqa: S105
            },
        )
    )
    real_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real_client(transport=transport))
    deployment = load_deployment_config({"ALLOW_CLOUD_EGRESS": "oauth2.example.invalid"})

    tokens = oauth.exchange_code(
        code="synthetic-code",
        redirect_uri="http://127.0.0.1:9876/cb",
        client_id="cid",
        client_secret=TEST_CLIENT_SECRET,
        token_endpoint="https://oauth2.example.invalid/token",
        deployment=deployment,
    )
    assert tokens["access_token"] == "synthetic-access"


def test_callback_denies_non_allowlisted_token_endpoint_before_network(
    service, tmp_path, monkeypatch
) -> None:
    """AC5: the API answers 403 without calling httpx or leaking secret material."""
    monkeypatch.setenv("LOCUS_CREDENTIALS_PATH", str(tmp_path / "creds.json"))
    monkeypatch.setenv("LOCUS_OAUTH_TOKEN_ENDPOINT", "https://oauth2.example.invalid/token")
    monkeypatch.setenv("LOCUS_OAUTH_CLIENT_SECRET", TEST_CLIENT_SECRET)
    monkeypatch.delenv("ALLOW_CLOUD_EGRESS", raising=False)

    import httpx
    from app import credentials

    created: list[str] = []

    def forbidden_client(**kwargs):
        created.append("client")
        raise AssertionError("network client must not be created")

    monkeypatch.setattr(httpx, "Client", forbidden_client)

    client = client_for(service)
    with client:
        login(client)
        user_id = client.get("/api/auth/me").json()["id"]
        start_res = client.get(
            "/api/oauth/start",
            params={"provider": "gdrive", "redirect_uri": "http://127.0.0.1:9876/cb"},
            headers=ORIGIN,
        )
        assert start_res.status_code == 200
        state = _state_from_auth_url(start_res.json()["authorization_url"])

        res = client.get(
            "/api/oauth/callback",
            params={
                "code": "synthetic-code",
                "state": state,
                "redirect_uri": "http://127.0.0.1:9876/cb",
                "provider": "gdrive",
            },
            headers=ORIGIN,
        )
        assert res.status_code == 403
        assert TEST_CLIENT_SECRET not in res.text
        assert "synthetic-code" not in res.text
        assert credentials.get_token(user_id, "gdrive") is None

    assert created == []
