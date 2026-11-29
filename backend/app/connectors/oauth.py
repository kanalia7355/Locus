"""OAuth token exchange for gdrive and box connectors (T-PH7-206).

Implements:
  - authorization URL builder (start_oauth)
  - authorization code -> token exchange (exchange_code / exchange_code_from_redirect)
  - token refresh (refresh_token)
  - token revocation (revoke_token)

Token exchange destinations are injectable via the ``destination`` parameter
so tests can provide synthetic HTTP responses without real network calls.
"""

from __future__ import annotations

import urllib.parse
from collections.abc import Mapping
from typing import Any


def _build_authorize_url(
    base_url: str,
    client_id: str,
    redirect_uri: str,
    scope: str = "",
    state: str = "",
) -> str:
    params: dict[str, str] = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
    }
    if scope:
        params["scope"] = scope
    if state:
        params["state"] = state
    query = urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
    return f"{base_url.rstrip('/')}/oauth/authorize?{query}"


def start_oauth(
    *,
    provider: str,
    client_id: str,
    redirect_uri: str,
    auth_base_url: str,
    scope: str = "",
    state: str | None = None,
) -> str:
    """Return the authorization URI the browser should visit.

    ``provider`` is accepted for API symmetry; URL building is provider-agnostic here.
    Caller must enforce redirect_uri is loopback (127.0.0.1).
    """
    return _build_authorize_url(
        base_url=auth_base_url,
        client_id=client_id,
        redirect_uri=redirect_uri,
        scope=scope,
        state=state or "",
    )


def _coerce_token_dict(raw: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {
        "access_token": raw.get("access_token", ""),
    }
    if raw.get("refresh_token") is not None:
        result["refresh_token"] = raw.get("refresh_token")
    if raw.get("expires_in") is not None:
        result["expires_in"] = raw.get("expires_in")
    return result


def exchange_code(
    *,
    code: str,
    redirect_uri: str,
    client_id: str,
    client_secret: str,
    token_endpoint: str,
    destination: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    body = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "client_secret": client_secret,
    }
    if destination is not None:
        # destination may be callable: destination(method, url, body) -> dict
        if callable(destination):
            resp = destination("POST", token_endpoint, body)
        else:
            # allow dict passthrough for simple tests
            resp = destination
        if not isinstance(resp, dict):
            raise ValueError("Synthetic destination must return a dict")
        return _coerce_token_dict(resp)

    import httpx

    with httpx.Client(timeout=30.0) as client:
        resp = client.post(token_endpoint, data=body)
        resp.raise_for_status()
        return _coerce_token_dict(resp.json())


def exchange_code_from_redirect(
    *,
    code: str,
    redirect_uri: str,
    client_id: str,
    client_secret: str,
    token_endpoint: str,
    destination: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return exchange_code(
        code=code,
        redirect_uri=redirect_uri,
        client_id=client_id,
        client_secret=client_secret,
        token_endpoint=token_endpoint,
        destination=destination,
    )


def refresh_token(
    *,
    refresh_token: str,
    client_id: str,
    client_secret: str,
    token_endpoint: str,
    destination: Any = None,
) -> dict[str, Any]:
    body = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
        "client_secret": client_secret,
    }
    if destination is not None:
        if callable(destination):
            resp = destination("POST", token_endpoint, body)
        else:
            resp = destination
        if not isinstance(resp, dict):
            raise ValueError("Synthetic destination must return a dict")
        return _coerce_token_dict(resp)

    import httpx

    with httpx.Client(timeout=30.0) as client:
        resp = client.post(token_endpoint, data=body)
        resp.raise_for_status()
        return _coerce_token_dict(resp.json())


def revoke_token(
    *,
    token: str,
    token_endpoint: str,
    client_id: str,
    client_secret: str,
    destination: Any = None,
) -> None:
    body = {
        "token": token,
        "client_id": client_id,
        "client_secret": client_secret,
        "token_type_hint": "refresh_token",
    }
    if destination is not None:
        if callable(destination):
            destination("POST", token_endpoint, body)
        return
    import httpx

    with httpx.Client(timeout=30.0) as client:
        resp = client.post(token_endpoint, data=body)
        resp.raise_for_status()
