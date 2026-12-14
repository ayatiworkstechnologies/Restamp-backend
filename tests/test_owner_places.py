"""Owner property-location proxy (/owner/places/*).

Google is never contacted: app.services.google_places.httpx.request is
replaced by a recorder. Covers auth (guests/buyers refused), input
validation, India restriction, key confinement (never in responses or
logs), reverse geocoding (no stale place id), failure mapping, and the
per-user rate limit. Rollback-isolated.
"""
from __future__ import annotations

import logging

import httpx
import pytest

from app.config import settings
from app.services import google_places as places_svc
from app.services import rate_limit as rl_svc
from tests.conftest import auth_header, grant_test_role, register_phone
from tests.test_owner_update import _setup_owner_with_phone

SECRET_KEY = "server-test-key-SHOULD-NEVER-LEAK-123"

_n = {"i": 0}


def _owner(c) -> dict:
    _n["i"] += 1
    return auth_header(_setup_owner_with_phone(c, f"+91956000{_n['i']:04d}"))


class _Recorder:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        status, body = item
        return httpx.Response(status, json=body, request=httpx.Request(method, url))


@pytest.fixture
def google(monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_MAPS_SERVER_API_KEY", SECRET_KEY)

    def install(*responses):
        rec = _Recorder(responses)
        monkeypatch.setattr(places_svc.httpx, "request", rec)
        return rec

    return install


_SUGGEST = {"suggestions": [
    {"placePrediction": {"placeId": "ChIJ_tnagar", "text": {"text": "T. Nagar, Chennai, Tamil Nadu, India"},
                         "structuredFormat": {"mainText": {"text": "T. Nagar"},
                                              "secondaryText": {"text": "Chennai, Tamil Nadu, India"}}}},
    {"queryPrediction": {"text": {"text": "t nagar shops"}}},
    {"placePrediction": {"placeId": "bad id with spaces", "text": {"text": "x"}}},
]}


# --- access ---------------------------------------------------------------------

def test_guests_and_buyers_cannot_use_the_proxy(client, google):
    c, _ = client
    rec = google()
    assert c.get("/owner/places/autocomplete", params={"q": "T Nagar"}).status_code == 401
    buyer = register_phone(c, "+919560100001")
    h = auth_header(buyer["access_token"])
    assert c.post("/users/me/role", json={"role": "BUYER"}, headers=h).status_code == 403
    grant_test_role(c, h, "BUYER")
    assert c.post("/users/me/role", json={"role": "BUYER"}, headers=h).status_code == 200
    assert c.get("/owner/places/autocomplete", params={"q": "T Nagar"}, headers=h).status_code == 403
    assert c.get("/owner/places/reverse-geocode", params={"latitude": 13, "longitude": 80}, headers=h).status_code == 403
    assert rec.calls == []


# --- autocomplete ---------------------------------------------------------------------

def test_autocomplete_india_only_and_key_stays_server_side(client, google, caplog):
    c, _ = client
    h = _owner(c)
    rec = google((200, _SUGGEST))
    caplog.set_level(logging.DEBUG)
    r = c.get("/owner/places/autocomplete", params={"q": "  T\tNagar \n", "session_token": "abc-123"}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json() == {"items": [{
        "place_id": "ChIJ_tnagar", "primary_text": "T. Nagar",
        "secondary_text": "Chennai, Tamil Nadu, India", "full_text": "T. Nagar, Chennai, Tamil Nadu, India",
        "types": [],
    }]}
    call = rec.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "https://places.googleapis.com/v1/places:autocomplete"
    assert call["headers"]["Content-Type"] == "application/json"
    assert call["json"]["input"] == "T Nagar"  # sanitized: control chars/space collapsed
    assert call["json"]["includedRegionCodes"] == ["in"]
    assert call["json"]["languageCode"] == "en"
    assert "locationBias" not in call["json"] and "locationRestriction" not in call["json"]
    assert call["json"]["sessionToken"] == "abc-123"
    assert call["headers"]["X-Goog-Api-Key"] == SECRET_KEY
    assert SECRET_KEY not in r.text
    assert SECRET_KEY not in caplog.text


@pytest.mark.parametrize("params", [
    {"q": "a"}, {"q": "x" * 201}, {"q": "   \t  "}, {"q": "T Nagar", "session_token": "bad token!"},
    {"q": "T Nagar", "session_token": "x" * 65},
])
def test_autocomplete_rejects_invalid_input_without_calling_google(client, google, params):
    c, _ = client
    h = _owner(c)
    rec = google()
    r = c.get("/owner/places/autocomplete", params=params, headers=h)
    assert r.status_code == 422, r.text
    assert rec.calls == []


# --- details ---------------------------------------------------------------------

def test_place_details_returns_location(client, google):
    c, _ = client
    h = _owner(c)
    rec = google((200, {"id": "ChIJ_tnagar", "formattedAddress": "T. Nagar, Chennai, Tamil Nadu 600017, India",
                        "location": {"latitude": 13.0418, "longitude": 80.2341}}))
    r = c.get("/owner/places/ChIJ_tnagar", params={"session_token": "abc-123"}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json() == {"latitude": 13.0418, "longitude": 80.2341, "google_place_id": "ChIJ_tnagar",
                        "formatted_address": "T. Nagar, Chennai, Tamil Nadu 600017, India",
                        "establishment_name": None, "street_address": None,
                        "locality": None, "sub_locality": None, "city": None,
                        "district": None, "state": None, "state_code": None, "postal_code": None}
    assert rec.calls[0]["headers"]["X-Goog-FieldMask"] == "id,displayName,formattedAddress,location,addressComponents"
    assert rec.calls[0]["url"].endswith("/places/ChIJ_tnagar")
    assert SECRET_KEY not in r.text


def test_place_without_coordinates_is_404_not_a_default(client, google):
    c, _ = client
    h = _owner(c)
    google((200, {"id": "ChIJ_x", "formattedAddress": "Somewhere"}))
    assert c.get("/owner/places/ChIJ_x", headers=h).status_code == 404


def test_place_id_is_validated_before_any_call(client, google):
    c, _ = client
    h = _owner(c)
    rec = google()
    for bad in ("ab%20cd", "x" * 256, "a.b"):
        assert c.get(f"/owner/places/{bad}", headers=h).status_code in (404, 422), bad
    assert rec.calls == []


# --- reverse geocode ---------------------------------------------------------------------

def test_reverse_geocode_resolves_new_address_and_place(client, google):
    c, _ = client
    h = _owner(c)
    rec = google((200, {"status": "OK", "results": [
        {"formatted_address": "12, Usman Rd, T. Nagar, Chennai 600017, India", "place_id": "ChIJ_new"},
        {"formatted_address": "T. Nagar", "place_id": "ChIJ_area"},
    ]}))
    r = c.get("/owner/places/reverse-geocode", params={"latitude": 13.0421, "longitude": 80.2337}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json() == {"latitude": 13.0421, "longitude": 80.2337, "google_place_id": "ChIJ_new",
                        "formatted_address": "12, Usman Rd, T. Nagar, Chennai 600017, India",
                        "establishment_name": None, "street_address": None,
                        "locality": None, "sub_locality": None, "city": None,
                        "district": None, "state": None, "state_code": None, "postal_code": None}
    params = rec.calls[0]["params"]
    assert params["region"] == "in" and params["latlng"] == "13.0421000,80.2337000"
    assert params["key"] == SECRET_KEY and SECRET_KEY not in r.text


def test_reverse_geocode_zero_results_returns_null_place_never_stale(client, google):
    c, _ = client
    h = _owner(c)
    google((200, {"status": "ZERO_RESULTS", "results": []}))
    r = c.get("/owner/places/reverse-geocode", params={"latitude": 13.0, "longitude": 80.3}, headers=h)
    assert r.status_code == 200
    assert r.json() == {"latitude": 13.0, "longitude": 80.3, "google_place_id": None, "formatted_address": None,
                        "establishment_name": None, "street_address": None,
                        "locality": None, "sub_locality": None, "city": None,
                        "district": None, "state": None, "state_code": None, "postal_code": None}


def test_reverse_geocode_validates_coordinates(client, google):
    c, _ = client
    h = _owner(c)
    rec = google()
    for p in ({"latitude": 91, "longitude": 80}, {"latitude": 13, "longitude": -181}, {"latitude": "x", "longitude": 80}, {"latitude": 13}):
        assert c.get("/owner/places/reverse-geocode", params=p, headers=h).status_code == 422, p
    assert rec.calls == []


# --- failures ---------------------------------------------------------------------

def test_upstream_failures_map_to_static_502_and_never_leak(client, google, caplog):
    c, _ = client
    h = _owner(c)
    caplog.set_level(logging.DEBUG)
    leaked_like_key = "AIzaSyTestFakeKeyShouldBeScrubbed12345"
    google(
        (403, {
            "error": {
                "code": 403,
                "status": "PERMISSION_DENIED",
                "message": f"The caller does not have permission for {SECRET_KEY} and {leaked_like_key}",
                "details": [{"reason": "API_KEY_SERVICE_BLOCKED"}],
            }
        }),
        httpx.ConnectTimeout("timeout"),
        (200, {
            "status": "REQUEST_DENIED",
            "error_message": f"You must enable Billing for key {SECRET_KEY}",
        }),
        (429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "Quota exceeded"}}),
    )
    r1 = c.get("/owner/places/autocomplete", params={"q": "T Nagar"}, headers=h)
    r2 = c.get("/owner/places/ChIJ_x", headers=h)
    r3 = c.get("/owner/places/reverse-geocode", params={"latitude": 13, "longitude": 80}, headers=h)
    r4 = c.get("/owner/places/autocomplete", params={"q": "Adyar"}, headers=h)
    for r in (r1, r2, r3, r4):
        assert r.status_code == 502 and r.json() == {"detail": "Location service error"}
        assert SECRET_KEY not in r.text
        assert leaked_like_key not in r.text
    assert SECRET_KEY not in caplog.text
    assert leaked_like_key not in caplog.text
    assert "operation=autocomplete" in caplog.text
    assert "http_status=403" in caplog.text
    assert "google_code=403" in caplog.text
    assert "google_status=PERMISSION_DENIED" in caplog.text
    assert "reason=API_KEY_SERVICE_BLOCKED" in caplog.text
    assert "You must enable Billing" in caplog.text
    assert "google_status=RESOURCE_EXHAUSTED" in caplog.text


def test_unconfigured_key_is_503(client, monkeypatch):
    c, _ = client
    h = _owner(c)
    monkeypatch.setattr(settings, "GOOGLE_MAPS_SERVER_API_KEY", "")

    def boom(*a, **k):  # pragma: no cover - must never be called
        raise AssertionError("google contacted without a key")

    monkeypatch.setattr(places_svc.httpx, "request", boom)
    r = c.get("/owner/places/autocomplete", params={"q": "T Nagar"}, headers=h)
    assert r.status_code == 503 and r.json() == {"detail": "Location service unavailable"}


# --- rate limit ---------------------------------------------------------------------

def test_places_rate_limit_is_enforced_per_user(client, google, monkeypatch):
    c, _ = client
    h = _owner(c)
    monkeypatch.setattr(settings, "COMM_RATE_LIMITS_DISABLED", False)
    monkeypatch.setitem(
        rl_svc.PLACES_POLICY, "places_reverse_geocode",
        ((rl_svc.Limit("user:10m", 2, 600),), (rl_svc.Limit("ip:10m", 100, 600),)),
    )
    ok = (200, {"status": "ZERO_RESULTS", "results": []})
    rec = google(ok, ok, ok)
    p = {"latitude": 13.0, "longitude": 80.2}
    assert c.get("/owner/places/reverse-geocode", params=p, headers=h).status_code == 200
    assert c.get("/owner/places/reverse-geocode", params=p, headers=h).status_code == 200
    r = c.get("/owner/places/reverse-geocode", params=p, headers=h)
    assert r.status_code == 429 and "Retry-After" in r.headers
    assert len(rec.calls) == 2  # the refused call never reached Google


def test_default_policies_exist_for_all_places_endpoints():
    for name in ("places_autocomplete", "places_details", "places_reverse_geocode"):
        user_limits, ip_limits = rl_svc.PLACES_POLICY[name]
        assert user_limits and ip_limits


def test_httpx_request_log_lines_never_contain_the_key(caplog):
    """httpx logs request URLs at INFO; the Geocoding key rides in the query."""
    caplog.set_level(logging.INFO, logger="httpx")
    url = f"https://maps.googleapis.com/maps/api/geocode/json?latlng=13.0%2C80.2&region=in&key={SECRET_KEY}"
    logging.getLogger("httpx").info('HTTP Request: %s %s "%s"', "GET", url, "HTTP/1.1 200 OK")
    assert SECRET_KEY not in caplog.text
    assert "key=REDACTED" in caplog.text and "latlng=13.0" in caplog.text


# --- Google refusal shapes seen in practice (operator hint, static 502) ------------

@pytest.mark.parametrize("status_code,body,hint", [
    # Live shape on 2026-12-01: project without billing -> bare 403, no ErrorInfo.
    (403, {"error": {"code": 403, "status": "PERMISSION_DENIED",
                     "message": "The caller does not have permission"}},
     "hint=check_billing_then_places_api_new_enabled_then_key_restrictions"),
    (400, {"error": {"code": 400, "status": "INVALID_ARGUMENT",
                     "message": "API key not valid. Please pass a valid API key.",
                     "details": [{"reason": "API_KEY_INVALID"}]}},
     "hint=server_key_invalid"),
    (403, {"error": {"code": 403, "status": "PERMISSION_DENIED", "message": "billing",
                     "details": [{"reason": "BILLING_DISABLED"}]}},
     "hint=billing_disabled_on_key_project"),
    (403, {"error": {"code": 403, "status": "PERMISSION_DENIED", "message": "blocked",
                     "details": [{"reason": "API_KEY_ANDROID_APP_BLOCKED"}]}},
     "hint=key_has_android_app_restriction_use_none_or_ip"),
    (429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "Quota exceeded"}},
     "hint=quota_or_rate_limit"),
])
def test_google_refusals_are_502_with_actionable_hint_and_no_key(client, google, caplog, status_code, body, hint):
    c, _ = client
    h = _owner(c)
    caplog.set_level(logging.DEBUG)
    rec = google((status_code, body))
    r = c.get("/owner/places/autocomplete", params={"q": "Anna"}, headers=h)
    assert r.status_code == 502 and r.json() == {"detail": "Location service error"}
    assert hint in caplog.text
    assert SECRET_KEY not in caplog.text and SECRET_KEY not in r.text
    # The key travels only in the header, never in the URL or body.
    call = rec.calls[0]
    assert call["headers"]["X-Goog-Api-Key"] == SECRET_KEY
    assert SECRET_KEY not in call["url"] and SECRET_KEY not in str(call.get("json"))


def test_reverse_geocode_billing_refusal_hint(client, google, caplog):
    c, _ = client
    h = _owner(c)
    caplog.set_level(logging.DEBUG)
    google((200, {"status": "REQUEST_DENIED", "results": [],
                  "error_message": "You must enable Billing on the Google Cloud Project"}))
    r = c.get("/owner/places/reverse-geocode", params={"latitude": 13.08, "longitude": 80.21}, headers=h)
    assert r.status_code == 502
    assert "hint=billing_disabled_on_key_project" in caplog.text


def test_successful_autocomplete_payload_is_places_new_shape(client, google):
    c, _ = client
    h = _owner(c)
    rec = google((200, _SUGGEST))
    r = c.get("/owner/places/autocomplete", params={"q": "Anna"}, headers=h)
    assert r.status_code == 200
    assert [i["place_id"] for i in r.json()["items"]] == ["ChIJ_tnagar"]
    call = rec.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "https://places.googleapis.com/v1/places:autocomplete"
    assert call["json"]["includedRegionCodes"] == ["in"] and call["json"]["languageCode"] == "en"
