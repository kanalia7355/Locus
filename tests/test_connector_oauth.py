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
        res = client.get(
            "/api/oauth/callback",
            params={
                "code": "synthetic-code",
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
        res = client.get(
            "/api/oauth/callback",
            params={
                "code": "synthetic-code",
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
