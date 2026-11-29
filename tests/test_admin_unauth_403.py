"""T-PH7-216: all /api/admin/* endpoints return 403 when unauthenticated.

This test enumerates admin routes from the live app so that a newly added
admin endpoint fails here until it follows the same 403-on-unauth policy.
"""

from __future__ import annotations

import re

from app.service import Service
from starlette.routing import Route

from tests.test_api import ORIGIN, client_for


def _admin_routes(service: Service) -> list[tuple[str, str]]:
    app = client_for(service).app
    routes: list[tuple[str, str]] = []
    for route in app.routes:
        if not isinstance(route, Route):
            continue
        if not route.path.startswith("/api/admin/"):
            continue
        methods = sorted(m for m in (route.methods or set()) if m not in {"HEAD", "OPTIONS"})
        for method in methods:
            routes.append((method, route.path))
    return sorted(routes)


def _fill_path(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "test-id", path)


def test_all_admin_endpoints_reject_unauthenticated_with_403(service: Service) -> None:
    routes = _admin_routes(service)
    # Guard: if route discovery breaks, fail loudly rather than passing vacuously.
    assert len(routes) >= 30, f"expected >=30 admin routes, found {len(routes)}: {routes}"

    anon = client_for(service)
    failures: list[str] = []
    for method, path in routes:
        url = _fill_path(path)
        kwargs = {"headers": ORIGIN}
        if method in {"POST", "PUT", "PATCH"}:
            kwargs["json"] = {}
        response = anon.request(method, url, **kwargs)
        if response.status_code != 403:
            failures.append(f"{method} {path} -> {response.status_code}")
    assert failures == [], "Unauthenticated admin routes must return 403:\n" + "\n".join(failures)
