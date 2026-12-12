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

import hashlib
import ipaddress
import secrets
import threading
import time
import urllib.parse
from collections import OrderedDict
from collections.abc import Mapping
from typing import Any

from app.deployment import DeploymentConfig, is_outbound_allowed, load_deployment_config

_STATE_TTL_SECONDS = 600.0
_MAX_PENDING_STATES = 1024

_EGRESS_DENIED = "outbound token endpoint is not allowed"


def _ensure_token_endpoint_allowed(
    token_endpoint: str, deployment: DeploymentConfig | None
) -> None:
    """Deny a real token exchange before any socket opens unless the host is allowed.

    Loopback destinations are exempt so the existing MockTransport unit tests
    keep exercising the real ``httpx.Client`` code path. Everything else must be
    enumerated by ``ALLOW_CLOUD_EGRESS`` (via ``is_outbound_allowed``); the
    raised message is fixed and never contains tokens or client secrets.
    """
    try:
        host = urllib.parse.urlsplit(token_endpoint).hostname
    except ValueError as exc:
        raise PermissionError(_EGRESS_DENIED) from exc
    if not host:
        raise PermissionError(_EGRESS_DENIED)
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None and address.is_loopback:
        return
    try:
        config = deployment if deployment is not None else load_deployment_config()
    except RuntimeError as exc:
        # A deployment configuration that refuses to load is a denial, never a
        # reason to open the socket.
        raise PermissionError(_EGRESS_DENIED) from exc
    if not is_outbound_allowed(host, config):
        raise PermissionError(_EGRESS_DENIED)


def _hash_state(state: str) -> str:
    return hashlib.sha256(state.encode("utf-8")).hexdigest()


class OAuthStateStore:
    """Process-local server-issued OAuth CSRF state store (keyed by SHA-256 digest)."""

    def __init__(
        self,
        *,
        ttl_seconds: float = _STATE_TTL_SECONDS,
        max_entries: int = _MAX_PENDING_STATES,
    ) -> None:
        self._ttl_seconds = ttl_seconds
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, tuple[str, str, float]] = OrderedDict()

    def _prune_unlocked(self, now: float) -> None:
        while self._entries:
            digest, (_user_id, _provider, expires_at) = next(iter(self._entries.items()))
            if expires_at <= now or len(self._entries) > self._max_entries:
                self._entries.pop(digest, None)
            else:
                break

    def issue(self, *, user_id: str, provider: str) -> str:
        """Issue a fresh server-generated state bound to (user_id, provider)."""
        raw_state = secrets.token_urlsafe(32)
        state_digest = _hash_state(raw_state)
        now = time.monotonic()
        with self._lock:
            self._entries[state_digest] = (user_id, provider, now + self._ttl_seconds)
            self._prune_unlocked(now)
        return raw_state

    def consume(self, *, state: str | None, user_id: str, provider: str) -> bool:
        """Validate and atomically consume state for (user_id, provider)."""
        if not state or not isinstance(state, str):
            return False
        state_digest = _hash_state(state)
        now = time.monotonic()
        with self._lock:
            self._prune_unlocked(now)
            record = self._entries.get(state_digest)
            if record is None:
                return False
            bound_user_id, bound_provider, expires_at = record
            if expires_at <= now:
                self._entries.pop(state_digest, None)
                return False
            if not user_id or bound_user_id != user_id or bound_provider != provider:
                # Burn the state on binding mismatch so a leaked/probed state cannot stay live.
                self._entries.pop(state_digest, None)
                return False
            self._entries.pop(state_digest, None)
            return True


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
    deployment: DeploymentConfig | None = None,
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

    _ensure_token_endpoint_allowed(token_endpoint, deployment)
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
    deployment: DeploymentConfig | None = None,
) -> dict[str, Any]:
    return exchange_code(
        code=code,
        redirect_uri=redirect_uri,
        client_id=client_id,
        client_secret=client_secret,
        token_endpoint=token_endpoint,
        destination=destination,
        deployment=deployment,
    )


def refresh_token(
    *,
    refresh_token: str,
    client_id: str,
    client_secret: str,
    token_endpoint: str,
    destination: Any = None,
    deployment: DeploymentConfig | None = None,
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

    _ensure_token_endpoint_allowed(token_endpoint, deployment)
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
    deployment: DeploymentConfig | None = None,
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

    _ensure_token_endpoint_allowed(token_endpoint, deployment)
    import httpx

    with httpx.Client(timeout=30.0) as client:
        resp = client.post(token_endpoint, data=body)
        resp.raise_for_status()
