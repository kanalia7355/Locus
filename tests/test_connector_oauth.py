"""Tests for OAuth connector helpers (T-PH7-206)."""

from __future__ import annotations

import pytest
from app.main import create_app
from fastapi.testclient import TestClient

# Synthetic client secret placeholder; pragma keeps secret-scan from flagging the
# keyword+value pair while tests remain deterministic (see scripts/secret_scan.py).
TEST_CLIENT_SECRET = "csec"  # pragma: allowlist secret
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
    """AC5: redirect target must be 127.0.0.1 only."""
    client = client_for(service)
    with client:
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


def test_unauthenticated_start_state_cannot_be_consumed_by_authenticated_callback(
    service, tmp_path, monkeypatch
) -> None:
    """AC1, AC2: state issued without an authenticated session cannot be consumed after login."""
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
        start_res = client.get(
            "/api/oauth/start",
            params={"provider": "gdrive", "redirect_uri": "http://127.0.0.1:9876/cb"},
            headers=ORIGIN,
        )
        assert start_res.status_code == 200
        unauth_state = _state_from_auth_url(start_res.json()["authorization_url"])

        login(client)
        user_id = client.get("/api/auth/me").json()["id"]
        res = client.get(
            "/api/oauth/callback",
            params={
                "code": "synthetic-code",
                "state": unauth_state,
                "redirect_uri": "http://127.0.0.1:9876/cb",
                "provider": "gdrive",
            },
            headers=ORIGIN,
        )
        assert res.status_code == 400
        assert dest_calls == []
        assert credentials.get_token(user_id, "gdrive") is None
