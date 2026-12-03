"""Local CORS & health regression: browser origins receive ACAO headers."""


def test_health_and_ready_endpoints(client):
    c, _ = client
    h = c.get("/health")
    assert h.status_code == 200
    assert h.json() == {"status": "ok"}
    r = c.get("/ready")
    assert r.status_code in (200, 503)


def test_cors_local_origins(client):
    c, _ = client
    for origin in (
        "http://localhost:8081",
        "http://127.0.0.1:8081",
        "http://192.168.0.3:8081",
        "http://localhost:3000",
    ):
        r = c.get("/buyer/listings", headers={"Origin": origin})
        assert r.status_code == 200
        assert r.headers.get("access-control-allow-origin") == origin
        assert r.headers.get("access-control-allow-credentials") == "true"


def test_cors_preflight_allows_auth_and_rejects_untrusted(client):
    c, _ = client
    ok_pre = c.options(
        "/owner/listings",
        headers={
            "Origin": "http://192.168.0.3:8081",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )
    assert ok_pre.status_code == 200
    assert ok_pre.headers.get("access-control-allow-origin") == "http://192.168.0.3:8081"
    assert ok_pre.headers.get("access-control-allow-credentials") == "true"

    bad = c.get("/buyer/listings", headers={"Origin": "https://evil.example.com"})
    assert bad.status_code == 200
    assert bad.headers.get("access-control-allow-origin") is None
    assert bad.headers.get("access-control-allow-credentials") is None
