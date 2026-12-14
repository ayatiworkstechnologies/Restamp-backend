"""Regression tests verifying FastAPI payment, CCAvenue, pricing, and multi-role route registration."""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app


def _iter_routes(routes):
    for route in routes:
        if hasattr(route, "path"):
            yield route
        elif hasattr(route, "original_router"):
            yield from _iter_routes(route.original_router.routes)


def _registered_routes() -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for route in _iter_routes(app.routes):
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None) or set()
        if not path:
            continue
        for method in methods:
            out.add((method, path))
    return out


def test_ccavenue_and_payment_routes_registered():
    routes = _registered_routes()
    expected = {
        ("POST", "/payments/cca-avenue/checkout"),
        ("GET", "/payments/cca-avenue/status"),
        ("POST", "/payments/cca-avenue/callback"),
        ("POST", "/payments/cca-avenue/cancel"),
        ("POST", "/payments/cca-avenue/verify"),
        ("POST", "/payments/cca-avenue/webhook"),
        ("GET", "/payments/config"),
        ("GET", "/payments/history"),
        ("GET", "/payments/{payment_id}/invoice"),
        # Owner, Buyer, Dealer pricing, and Multi-role routes
        ("GET", "/subscriptions/plans"),
        ("GET", "/subscriptions/me"),
        ("GET", "/buyer/plan"),
        ("GET", "/buyer/plans"),
        ("GET", "/broker/pricing"),
        ("GET", "/broker/plan"),
        ("GET", "/users/me/capabilities"),
        ("POST", "/users/me/role"),
    }
    missing = expected - routes
    assert not missing, f"Missing expected routes: {sorted(missing)}"


def test_ccavenue_checkout_endpoint_is_reachable_not_404():
    client = TestClient(app)
    resp = client.post("/payments/cca-avenue/checkout", json={})
    assert resp.status_code == 401
    assert resp.json() == {"detail": "Not authenticated"}
