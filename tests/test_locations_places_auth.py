"""Authorization and rate-limit regression tests for /locations/places/*."""
from __future__ import annotations

import httpx
import pytest

from app.config import settings
from app.models import User
from app.services import google_places as places_svc
from app.services import rate_limit as rl_svc
from tests.conftest import auth_header, register_phone

_SUGGEST = {
    "suggestions": [
        {
            "placePrediction": {
                "placeId": "ChIJ_tnagar",
                "text": {"text": "T. Nagar, Chennai, Tamil Nadu, India"},
                "structuredFormat": {
                    "mainText": {"text": "T. Nagar"},
                    "secondaryText": {"text": "Chennai, Tamil Nadu, India"},
                },
            }
        }
    ]
}

_PLACE_DETAILS = {
    "id": "ChIJ_tnagar",
    "formattedAddress": "T. Nagar, Chennai, Tamil Nadu 600017, India",
    "location": {"latitude": 13.0418, "longitude": 80.2341},
    "addressComponents": [
        {"longText": "T. Nagar", "shortText": "T. Nagar", "types": ["sublocality_level_1"]},
        {"longText": "Chennai", "shortText": "Chennai", "types": ["locality"]},
        {"longText": "Tamil Nadu", "shortText": "TN", "types": ["administrative_area_level_1"]},
        {"longText": "600017", "shortText": "600017", "types": ["postal_code"]},
    ],
}

_REVERSE_GEOCODE = {
    "status": "OK",
    "results": [
        {
            "formatted_address": "T. Nagar, Chennai, Tamil Nadu 600017, India",
            "geometry": {"location": {"lat": 13.0418, "lng": 80.2341}},
            "address_components": [
                {"long_name": "T. Nagar", "short_name": "T. Nagar", "types": ["sublocality_level_1"]},
                {"long_name": "Chennai", "short_name": "Chennai", "types": ["locality"]},
                {"long_name": "Tamil Nadu", "short_name": "TN", "types": ["administrative_area_level_1"]},
                {"long_name": "600017", "short_name": "600017", "types": ["postal_code"]},
            ],
        }
    ],
}


class _Recorder:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        status_code, body = self.responses.pop(0)
        return httpx.Response(status_code, json=body, request=httpx.Request(method, url))


@pytest.fixture
def google(monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_MAPS_SERVER_API_KEY", "server-test-key-locations-places")

    def install(*responses):
        rec = _Recorder(responses)
        monkeypatch.setattr(places_svc.httpx, "request", rec)
        return rec

    return install


@pytest.mark.parametrize(
    "path,params,google_resp",
    [
        ("/locations/places/autocomplete", {"q": "T Nagar"}, (200, _SUGGEST)),
        ("/locations/places/reverse-geocode", {"latitude": 13.0418, "longitude": 80.2341}, (200, _REVERSE_GEOCODE)),
        ("/locations/places/ChIJ_tnagar", {}, (200, _PLACE_DETAILS)),
    ],
)
def test_locations_places_allows_active_user(client, google, path, params, google_resp):
    c, _ = client
    token = register_phone(c, "+919560100001")["access_token"]
    rec = google(google_resp)
    r = c.get(path, params=params, headers=auth_header(token))
    assert r.status_code == 200
    assert len(rec.calls) == 1


@pytest.mark.parametrize(
    "path,params",
    [
        ("/locations/places/autocomplete", {"q": "T Nagar"}),
        ("/locations/places/reverse-geocode", {"latitude": 13.0418, "longitude": 80.2341}),
        ("/locations/places/ChIJ_tnagar", {}),
    ],
)
def test_locations_places_rejects_unauthenticated_user(client, google, path, params):
    c, _ = client
    rec = google((200, _SUGGEST))
    r = c.get(path, params=params)
    assert r.status_code == 401
    assert len(rec.calls) == 0


@pytest.mark.parametrize(
    "path,params",
    [
        ("/locations/places/autocomplete", {"q": "T Nagar"}),
        ("/locations/places/reverse-geocode", {"latitude": 13.0418, "longitude": 80.2341}),
        ("/locations/places/ChIJ_tnagar", {}),
    ],
)
def test_locations_places_rejects_suspended_user_with_valid_jwt(client, google, path, params):
    c, db = client
    token = register_phone(c, "+919560100002")["access_token"]
    me = c.get("/auth/me", headers=auth_header(token)).json()
    user = db.get(User, me["id"])
    user.status = "suspended"
    db.commit()

    rec = google((200, _SUGGEST))
    r = c.get(path, params=params, headers=auth_header(token))
    assert r.status_code == 403
    assert r.json() == {"detail": "Account disabled"}
    assert len(rec.calls) == 0


def test_locations_places_rate_limit_still_applies(client, google, monkeypatch):
    c, _ = client
    token = register_phone(c, "+919560100003")["access_token"]
    headers = auth_header(token)
    monkeypatch.setattr(settings, "COMM_RATE_LIMITS_DISABLED", False)
    monkeypatch.setitem(
        rl_svc.PLACES_POLICY,
        "places_autocomplete",
        ((rl_svc.Limit("user:10m", 2, 600),), (rl_svc.Limit("ip:10m", 100, 600),)),
    )
    rec = google((200, _SUGGEST), (200, _SUGGEST), (200, _SUGGEST))
    assert c.get("/locations/places/autocomplete", params={"q": "Anna"}, headers=headers).status_code == 200
    assert c.get("/locations/places/autocomplete", params={"q": "Adyar"}, headers=headers).status_code == 200
    blocked = c.get("/locations/places/autocomplete", params={"q": "Velachery"}, headers=headers)
    assert blocked.status_code == 429
    assert "Retry-After" in blocked.headers
    assert len(rec.calls) == 2
