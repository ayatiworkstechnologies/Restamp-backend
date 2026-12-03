"""Server-side Google Maps proxy for the owner property-location picker.

Three operations, each one outbound HTTPS call with the SERVER key
(settings.GOOGLE_MAPS_SERVER_API_KEY), which never leaves this process:

- autocomplete(query, session_token)  -> Places API (New) places:autocomplete,
  restricted to India (includedRegionCodes=["in"]), no location bias (the
  picker never assumes a starting coordinate).
- place_location(place_id, token)     -> Places API (New) place details with a
  minimal field mask (id, formattedAddress, location).
- reverse_geocode(lat, lng)           -> Geocoding API latlng lookup, region in.

Invariants:
- The key is sent only in the outbound request (header for Places, query
  parameter for Geocoding — that API has no header auth). It is never
  logged, never echoed in an exception message, and never part of a result.
- Inputs are validated/sanitized here as well as in the schemas (service
  boundary), so a direct call cannot send arbitrary text/ids to Google.
- Google failures map to PlacesUnavailable / PlacesUpstreamError with STATIC
  messages; Google's response body is never forwarded to the client.
- Nothing is invented: a place without coordinates or a reverse geocode with
  no result is reported as such (None), never filled with a default.
"""
from __future__ import annotations

import logging
import math
import re
import threading
from collections import OrderedDict
import time

import httpx

from ..config import settings

log = logging.getLogger("restamp.google_places")


class _RedactApiKeyFilter(logging.Filter):
    """httpx logs every request URL at INFO ("HTTP Request: GET https://...").
    The Geocoding API only accepts the key as a ``key=`` query parameter, so
    without this filter the server key would land in the logs whenever INFO
    logging is on. Rewrites any ``key=...`` query value to ``key=REDACTED``
    on the httpx/httpcore loggers (other records pass through unchanged)."""

    _KEY_RE = re.compile(r"([?&]key=)[^&\s\"']+", re.IGNORECASE)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover - malformed record: drop args only
            return True
        redacted = self._KEY_RE.sub(r"\1REDACTED", message)
        if redacted != message:
            record.msg, record.args = redacted, ()
        return True


_REDACT_FILTER = _RedactApiKeyFilter()
for _name in ("httpx", "httpcore"):
    _lg = logging.getLogger(_name)
    if not any(isinstance(f, _RedactApiKeyFilter) for f in _lg.filters):
        _lg.addFilter(_REDACT_FILTER)

_AUTOCOMPLETE_URL = "https://places.googleapis.com/v1/places:autocomplete"
_DETAILS_URL = "https://places.googleapis.com/v1/places/"
_GEOCODE_URL = "https://maps.googleapis.com/maps/api/geocode/json"

QUERY_MIN = 2
QUERY_MAX = 200
MAX_SUGGESTIONS = 8

# Google place ids are URL-safe base64-ish tokens; anything else is refused
# before it can be interpolated into the details URL path.
_PLACE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,255}$")
_SESSION_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_GOOG_API_KEY_RE = re.compile(r"AIza[0-9A-Za-z_-]{10,}")
_QUERY_KEY_RE = re.compile(r"([?&]key=)[^&\s\"']+", re.IGNORECASE)


class PlacesUnavailable(Exception):
    """The proxy is not configured (no server key) -> 503."""


class PlacesUpstreamError(Exception):
    """Google could not be reached or refused the request -> 502."""


def is_configured() -> bool:
    return bool((settings.GOOGLE_MAPS_SERVER_API_KEY or "").strip())


def _key() -> str:
    key = (settings.GOOGLE_MAPS_SERVER_API_KEY or "").strip()
    if not key:
        raise PlacesUnavailable()
    return key


def clean_query(raw: str) -> str:
    """Trim, drop control characters, collapse whitespace; ValueError when
    the result is outside QUERY_MIN..QUERY_MAX characters."""
    if not isinstance(raw, str):
        raise ValueError("query must be a string")
    text = " ".join(_CONTROL_RE.sub(" ", raw).split())
    if len(text) < QUERY_MIN or len(text) > QUERY_MAX:
        raise ValueError("query length out of range")
    return text


def clean_place_id(raw: str) -> str:
    if not isinstance(raw, str) or not _PLACE_ID_RE.fullmatch(raw.strip()):
        raise ValueError("invalid place id")
    return raw.strip()


def clean_session_token(raw: str | None) -> str | None:
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str) or not _SESSION_TOKEN_RE.fullmatch(raw):
        raise ValueError("invalid session token")
    return raw


def clean_coordinates(lat, lng) -> tuple[float, float]:
    try:
        lat_f, lng_f = float(lat), float(lng)
    except (TypeError, ValueError):
        raise ValueError("invalid coordinates")
    if not (math.isfinite(lat_f) and math.isfinite(lng_f)):
        raise ValueError("invalid coordinates")
    if not (-90.0 <= lat_f <= 90.0 and -180.0 <= lng_f <= 180.0):
        raise ValueError("invalid coordinates")
    return lat_f, lng_f


def _sanitize_log_text(raw: object, max_len: int = 240) -> str:
    """Scrub API keys, query secrets, and control chars before logging."""
    if raw is None:
        return ""
    text = " ".join(_CONTROL_RE.sub(" ", str(raw)).split())
    if not text:
        return ""
    configured_key = (settings.GOOGLE_MAPS_SERVER_API_KEY or "").strip()
    if configured_key:
        text = text.replace(configured_key, "[redacted-key]")
    text = _GOOG_API_KEY_RE.sub("[redacted-key]", text)
    text = _QUERY_KEY_RE.sub(r"\1REDACTED", text)
    return text[:max_len]


def _operation_for_url(url: str) -> str:
    if url == _AUTOCOMPLETE_URL:
        return "autocomplete"
    if url.startswith(_DETAILS_URL):
        return "place_details"
    if url == _GEOCODE_URL:
        return "reverse_geocode"
    return "unknown"


def _extract_google_error(resp: httpx.Response) -> dict[str, str]:
    """Safely extract code, status, reason, and scrubbed message from Google's error payload."""
    out = {"code": str(resp.status_code), "status": "", "reason": "", "message": ""}
    try:
        payload = resp.json()
    except ValueError:
        out["message"] = _sanitize_log_text(getattr(resp, "text", ""))
        return out
    if not isinstance(payload, dict):
        return out
    err = payload.get("error") if isinstance(payload.get("error"), dict) else payload
    if err.get("code") is not None:
        out["code"] = _sanitize_log_text(err.get("code"), max_len=24) or out["code"]
    if isinstance(err.get("status"), str):
        out["status"] = _sanitize_log_text(err.get("status"), max_len=64)
    msg = err.get("message") or err.get("error_message")
    if isinstance(msg, str):
        out["message"] = _sanitize_log_text(msg)
    details = err.get("details")
    if isinstance(details, list):
        for item in details:
            if isinstance(item, dict) and isinstance(item.get("reason"), str) and item["reason"].strip():
                out["reason"] = _sanitize_log_text(item["reason"], max_len=80)
                break
    return out


# Operator-facing hint for the refusal log line. Google often omits an
# ErrorInfo reason: a Cloud project with no active billing answers every
# Places API (New) method with a bare 403 PERMISSION_DENIED "The caller does
# not have permission". Without a hint the log reads "reason=-" and points
# nowhere. These are fixed labels (never Google text), so they cannot leak
# anything and they never change the 502 returned to the client.
_REASON_HINTS = {
    "API_KEY_INVALID": "server_key_invalid",
    "API_KEY_SERVICE_BLOCKED": "key_api_restrictions_block_this_api",
    "API_KEY_ANDROID_APP_BLOCKED": "key_has_android_app_restriction_use_none_or_ip",
    "API_KEY_IOS_APP_BLOCKED": "key_has_ios_app_restriction_use_none_or_ip",
    "API_KEY_HTTP_REFERRER_BLOCKED": "key_has_referrer_restriction_use_none_or_ip",
    "API_KEY_IP_ADDRESS_BLOCKED": "server_ip_not_in_key_ip_allowlist",
    "SERVICE_DISABLED": "api_not_enabled_in_key_project",
    "BILLING_DISABLED": "billing_disabled_on_key_project",
}


def _diagnosis_hint(http_status: int, err: dict[str, str]) -> str:
    hint = _REASON_HINTS.get(err.get("reason") or "")
    if hint:
        return hint
    if http_status == 429 or err.get("status") == "RESOURCE_EXHAUSTED":
        return "quota_or_rate_limit"
    if http_status == 400 and "api key not valid" in (err.get("message") or "").lower():
        return "server_key_invalid"
    if http_status == 403 and err.get("status") == "PERMISSION_DENIED":
        return "check_billing_then_places_api_new_enabled_then_key_restrictions"
    return "-"


def _request(method: str, url: str, **kwargs) -> dict:
    """One outbound call. Logs only sanitized error metadata (never the URL,
    which for Geocoding carries the key, and never the key itself)."""
    op = _operation_for_url(url)
    try:
        resp = httpx.request(method, url, timeout=settings.GOOGLE_MAPS_TIMEOUT_SECONDS, **kwargs)
    except httpx.HTTPError as exc:
        log.warning("google maps request failed: operation=%s error=%s", op, type(exc).__name__)
        raise PlacesUpstreamError() from None
    if resp.status_code != 200:
        err = _extract_google_error(resp)
        log.warning(
            "google maps request refused: operation=%s http_status=%s google_code=%s google_status=%s reason=%s hint=%s message=%s",
            op,
            resp.status_code,
            err["code"] or "-",
            err["status"] or "-",
            err["reason"] or "-",
            _diagnosis_hint(resp.status_code, err),
            err["message"] or "-",
        )
        raise PlacesUpstreamError()
    try:
        data = resp.json()
    except ValueError:
        log.warning("google maps invalid json response: operation=%s", op)
        raise PlacesUpstreamError() from None
    if not isinstance(data, dict):
        log.warning("google maps unexpected response shape: operation=%s", op)
        raise PlacesUpstreamError()
    return data


def _strip_india_suffix(full_text: str) -> str:
    s = " ".join(str(full_text or "").split()).strip()
    if s.lower().endswith(", india"):
        s = s[:-7].strip()
    return s


def _state_name_matches_text(state_name: str, text: str) -> bool:
    norm_state = " ".join(state_name.strip().lower().split())
    norm_text = " ".join(str(text or "").strip().lower().split())
    if not norm_state or not norm_text:
        return False
    return norm_state in norm_text


def clean_state_filter(raw: str) -> str:
    if not isinstance(raw, str):
        raise ValueError("state must be a string")
    text = " ".join(_CONTROL_RE.sub(" ", raw).split())
    if not text or len(text) > 100:
        raise ValueError("state length out of range")
    return text


def clean_short_query(raw: str, min_len: int = 1) -> str:
    if not isinstance(raw, str):
        raise ValueError("query must be a string")
    text = " ".join(_CONTROL_RE.sub(" ", raw).split())
    if len(text) < min_len or len(text) > QUERY_MAX:
        raise ValueError("query length out of range")
    return text


_VERIFIED_PLACE_CACHE_MAX = 2048
_VERIFIED_PLACE_TTL_SECONDS = 3600
_VERIFIED_PLACE_LOCK = threading.Lock()
_VERIFIED_PLACES: OrderedDict[str, tuple[float, dict]] = OrderedDict()
_INFLIGHT_LOOKUPS: dict[str, threading.Event] = {}


def _verified_snapshot(place_id: str, resolved: dict) -> dict[str, str | None]:
    canon_pid = str(resolved.get("google_place_id") or place_id).strip()
    return {
        "google_place_id": canon_pid if _PLACE_ID_RE.fullmatch(canon_pid) else place_id,
        "postal_code": resolved.get("postal_code"),
        "locality": resolved.get("locality"),
        "sub_locality": resolved.get("sub_locality"),
        "city": resolved.get("city"),
        "district": resolved.get("district"),
        "state": resolved.get("state"),
        "state_code": resolved.get("state_code"),
    }


def clear_verified_place_cache() -> None:
    """Clear the process-local verified-place cache (used to simulate worker
    process isolation/restarts cleanly in tests)."""
    with _VERIFIED_PLACE_LOCK:
        _VERIFIED_PLACES.clear()


def record_verified_place(place_id: str | None, resolved: dict | None) -> None:
    """Cache normalized Google Place components keyed by place_id for server-side
    PIN/locality cross-checking during listing creation/update."""
    if not place_id or not isinstance(resolved, dict):
        return
    pid = str(place_id).strip()
    if not _PLACE_ID_RE.fullmatch(pid):
        return
    snapshot = _verified_snapshot(pid, resolved)
    expires_at = time.monotonic() + _VERIFIED_PLACE_TTL_SECONDS
    with _VERIFIED_PLACE_LOCK:
        _VERIFIED_PLACES[pid] = (expires_at, snapshot)
        _VERIFIED_PLACES.move_to_end(pid)
        while len(_VERIFIED_PLACES) > _VERIFIED_PLACE_CACHE_MAX:
            _VERIFIED_PLACES.popitem(last=False)


def _get_cached_verified_place(pid: str) -> dict | None:
    now = time.monotonic()
    with _VERIFIED_PLACE_LOCK:
        entry = _VERIFIED_PLACES.get(pid)
        if entry is None:
            return None
        expires_at, snapshot = entry
        if now >= expires_at:
            _VERIFIED_PLACES.pop(pid, None)
            return None
        _VERIFIED_PLACES.move_to_end(pid)
        return dict(snapshot)


def lookup_verified_place(place_id: str | None, *, force_refresh: bool = False) -> dict | None:
    """Return verified Google Place components for `place_id`.

    Checks the process-local TTL cache first; on a miss (such as a different
    backend worker, process restart, or TTL expiration) re-fetches and
    validates Place Details directly from Google server-side so callers never
    rely on client-supplied address claims or single-worker memory.
    Never raises on upstream errors and never exposes server API keys.
    """
    if not place_id or not isinstance(place_id, str):
        return None
    pid = place_id.strip()
    if not _PLACE_ID_RE.fullmatch(pid):
        return None

    if not force_refresh:
        cached = _get_cached_verified_place(pid)
        if cached is not None:
            return cached

    if not is_configured():
        return None

    owner = False
    with _VERIFIED_PLACE_LOCK:
        if not force_refresh:
            now = time.monotonic()
            entry = _VERIFIED_PLACES.get(pid)
            if entry is not None:
                if now < entry[0]:
                    _VERIFIED_PLACES.move_to_end(pid)
                    return dict(entry[1])
                _VERIFIED_PLACES.pop(pid, None)
        inflight = _INFLIGHT_LOOKUPS.get(pid)
        if inflight is None:
            inflight = threading.Event()
            _INFLIGHT_LOOKUPS[pid] = inflight
            owner = True

    if not owner:
        inflight.wait(timeout=max(float(getattr(settings, "GOOGLE_MAPS_TIMEOUT_SECONDS", 5.0)), 1.0) + 1.0)
        return _get_cached_verified_place(pid)

    try:
        resolved = place_location(pid)
    except (ValueError, PlacesUnavailable, PlacesUpstreamError):
        return None
    finally:
        with _VERIFIED_PLACE_LOCK:
            if _INFLIGHT_LOOKUPS.get(pid) is inflight:
                _INFLIGHT_LOOKUPS.pop(pid, None)
            inflight.set()

    if not isinstance(resolved, dict):
        return None
    return _verified_snapshot(pid, resolved)


def autocomplete(query: str, session_token: str | None = None) -> list[dict]:
    """India-only suggestions: [{place_id, primary_text, secondary_text, full_text, types}]."""
    text = clean_query(query)
    token = clean_session_token(session_token)
    body: dict = {"input": text, "includedRegionCodes": ["in"], "languageCode": "en"}
    if token:
        body["sessionToken"] = token
    data = _request(
        "POST",
        _AUTOCOMPLETE_URL,
        json=body,
        headers={"X-Goog-Api-Key": _key(), "Content-Type": "application/json"},
    )
    out: list[dict] = []
    for s in data.get("suggestions") or []:
        pred = s.get("placePrediction") if isinstance(s, dict) else None
        if not isinstance(pred, dict):
            continue
        pid = pred.get("placeId")
        if not isinstance(pid, str) or not _PLACE_ID_RE.fullmatch(pid):
            continue
        fmt = pred.get("structuredFormat") or {}
        full = (pred.get("text") or {}).get("text") or ""
        types = [t for t in (pred.get("types") or []) if isinstance(t, str)]
        out.append({
            "place_id": pid,
            "primary_text": ((fmt.get("mainText") or {}).get("text") or full)[:300],
            "secondary_text": ((fmt.get("secondaryText") or {}).get("text") or "")[:300],
            "full_text": full[:500],
            "types": types,
        })
        if len(out) >= MAX_SUGGESTIONS:
            break
    return out


_DISALLOWED_REGION_TYPES = {
    "sublocality",
    "sublocality_level_1",
    "sublocality_level_2",
    "sublocality_level_3",
    "sublocality_level_4",
    "sublocality_level_5",
    "neighborhood",
    "postal_code",
    "establishment",
    "point_of_interest",
    "route",
    "street_address",
    "premise",
    "subpremise",
}
_TEST_GARBAGE_RE = re.compile(r"(?:^|\b)(?:e2e|seed|test|dummy)\b", re.IGNORECASE)


def autocomplete_states(query: str, session_token: str | None = None) -> list[dict]:
    """India-only Indian State / UT autocomplete via Google Places API (New)."""
    text = clean_short_query(query, min_len=1)
    token = clean_session_token(session_token)
    body: dict = {
        "input": text,
        "includedRegionCodes": ["in"],
        "includedPrimaryTypes": ["administrative_area_level_1"],
        "languageCode": "en",
    }
    if token:
        body["sessionToken"] = token
    data = _request(
        "POST",
        _AUTOCOMPLETE_URL,
        json=body,
        headers={"X-Goog-Api-Key": _key(), "Content-Type": "application/json"},
    )
    out: list[dict] = []
    seen: set[str] = set()
    for s in data.get("suggestions") or []:
        pred = s.get("placePrediction") if isinstance(s, dict) else None
        if not isinstance(pred, dict):
            continue
        pid = pred.get("placeId")
        if not isinstance(pid, str) or not _PLACE_ID_RE.fullmatch(pid):
            continue
        types = [t for t in (pred.get("types") or []) if isinstance(t, str)]
        if "administrative_area_level_1" not in types:
            continue
        fmt = pred.get("structuredFormat") or {}
        full = (pred.get("text") or {}).get("text") or ""
        name = _strip_india_suffix((fmt.get("mainText") or {}).get("text") or full)[:100]
        if not name or _TEST_GARBAGE_RE.search(name):
            continue
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "place_id": pid,
            "name": name,
            "secondary_text": ((fmt.get("secondaryText") or {}).get("text") or "India")[:300],
            "full_text": full[:500],
        })
        if len(out) >= MAX_SUGGESTIONS:
            break
    return out


def autocomplete_districts(state: str, query: str, session_token: str | None = None) -> list[dict]:
    """Google Places API (New) regional suggestions scoped strictly to `state`,
    filtering out establishments, sublocalities, neighborhoods, and test records.
    """
    state_clean = clean_state_filter(state)
    text = clean_short_query(query, min_len=1)
    token = clean_session_token(session_token)
    body: dict = {
        "input": f"{state_clean} {text}",
        "includedRegionCodes": ["in"],
        "includedPrimaryTypes": ["(regions)"],
        "languageCode": "en",
    }
    if token:
        body["sessionToken"] = token
    data = _request(
        "POST",
        _AUTOCOMPLETE_URL,
        json=body,
        headers={"X-Goog-Api-Key": _key(), "Content-Type": "application/json"},
    )
    q_low = text.lower()
    raw_items: list[tuple[int, dict]] = []
    seen: set[str] = set()
    for s in data.get("suggestions") or []:
        pred = s.get("placePrediction") if isinstance(s, dict) else None
        if not isinstance(pred, dict):
            continue
        pid = pred.get("placeId")
        if not isinstance(pid, str) or not _PLACE_ID_RE.fullmatch(pid):
            continue
        types = [t for t in (pred.get("types") or []) if isinstance(t, str)]
        if any(t in _DISALLOWED_REGION_TYPES for t in types):
            continue
        if not any(t in {"administrative_area_level_2", "administrative_area_level_3", "locality"} for t in types):
            continue
        fmt = pred.get("structuredFormat") or {}
        full = (pred.get("text") or {}).get("text") or ""
        secondary = (fmt.get("secondaryText") or {}).get("text") or ""
        if not _state_name_matches_text(state_clean, secondary or full):
            continue
        name = _strip_india_suffix((fmt.get("mainText") or {}).get("text") or full)[:120]
        if not name or _TEST_GARBAGE_RE.search(name):
            continue
        name_low = name.lower()
        if q_low not in name_low:
            continue
        if name_low in seen:
            continue
        seen.add(name_low)
        rank = 0 if name_low.startswith(q_low) else 1
        raw_items.append((
            rank,
            {
                "place_id": pid,
                "name": name,
                "state": state_clean,
                "secondary_text": secondary[:300],
                "full_text": full[:500],
                "types": types,
            },
        ))
    raw_items.sort(key=lambda pair: (pair[0], pair[1]["name"].lower()))
    return [item for _, item in raw_items[:MAX_SUGGESTIONS]]


_EMPTY_COMPONENTS = {
    "street_address": None,
    "locality": None,
    "sub_locality": None,
    "city": None,
    "district": None,
    "state": None,
    "state_code": None,
    "postal_code": None,
}


def _clean_comp_text(value: object, max_len: int = 255) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(_CONTROL_RE.sub(" ", value).split())
    return cleaned[:max_len] if cleaned else None


def parse_indian_address_components(components: list | None) -> dict[str, str | None]:
    """Map Google Places/Geocoding address components to Indian location fields.

    Preserves street_number/route as street_address, keeps neighborhood/sublocality
    distinct from establishment names and cities, skips broad "* Division" wrappers,
    and resolves district cleanly across administrative levels.
    """
    out = dict(_EMPTY_COMPONENTS)
    if not isinstance(components, list):
        return out

    by_type: dict[str, tuple[str | None, str | None]] = {}
    untyped_texts: list[str] = []
    for comp in components:
        if not isinstance(comp, dict):
            continue
        types = comp.get("types")
        long_txt = _clean_comp_text(comp.get("longText") or comp.get("long_name"), 255)
        short_txt = _clean_comp_text(comp.get("shortText") or comp.get("short_name"), 64)
        if not isinstance(types, list) or len(types) == 0:
            if long_txt:
                untyped_texts.append(long_txt)
            continue
        for t in types:
            if isinstance(t, str) and t not in by_type and (long_txt or short_txt):
                by_type[t] = (long_txt, short_txt)

    def _long(t: str) -> str | None:
        return by_type[t][0] if t in by_type else None

    def _short(t: str) -> str | None:
        return by_type[t][1] if t in by_type else None

    # Street / premise (kept separate from locality)
    street_parts = [p for p in (untyped_texts[0] if untyped_texts else None, _long("street_number"), _long("route")) if p]
    if street_parts:
        # Avoid duplicating untyped premise when street_number matches
        deduped: list[str] = []
        for p in street_parts:
            if not any(p.lower() == existing.lower() for existing in deduped):
                deduped.append(p)
        out["street_address"] = ", ".join(deduped)[:255]

    # State & state_code
    state_name = _long("administrative_area_level_1")
    if state_name and state_name.lower().startswith("state of "):
        state_name = state_name[9:].strip()
    state_short = _short("administrative_area_level_1")
    out["state"] = state_name[:100] if state_name else None
    if state_short and re.fullmatch(r"[A-Za-z]{2,4}", state_short):
        out["state_code"] = state_short.upper()

    # Postal code
    raw_pin = (_long("postal_code") or _short("postal_code") or "").replace(" ", "")
    if re.fullmatch(r"[1-9]\d{5}", raw_pin):
        out["postal_code"] = raw_pin
    elif raw_pin:
        out["postal_code"] = raw_pin[:10]

    # City: prefer locality / postal_town; only fall back to admin_area levels
    # when locality is absent (e.g. city-state pockets) and never to "* Division".
    admin2 = _long("administrative_area_level_2")
    admin3 = _long("administrative_area_level_3")
    is_division = lambda s: bool(s and s.lower().endswith(" division"))

    city = _long("locality") or _long("postal_town")
    if not city:
        if admin3 and not is_division(admin3):
            city = admin3
        elif admin2 and not is_division(admin2):
            city = admin2
        elif _long("sublocality_level_1"):
            city = _long("sublocality_level_1")
    out["city"] = city

    # District: administrative_area_level_2 unless it is a broad "* Division"
    # wrapper; in that case prefer non-division admin3 or metro city fallback.
    district: str | None = None
    if admin2 and not is_division(admin2):
        district = admin2
    elif admin3 and not is_division(admin3):
        district = admin3
    elif city and out["state"] and city.lower() in {"chandigarh", "new delhi", "delhi", "mumbai", "kolkata", "puducherry"}:
        district = city
    if district and district.lower().endswith(" district"):
        stripped = district[:-9].strip()
        if stripped:
            district = stripped
    out["district"] = district

    # Locality (neighborhood/area — never street/route or establishment) and finer sub_locality
    locality = (
        _long("sublocality_level_1")
        or _long("sublocality")
        or _long("neighborhood")
        or _long("sublocality_level_2")
        or _long("locality")
        or _long("postal_town")
    )
    out["locality"] = locality

    sub_candidates = (
        _long("sublocality_level_2"),
        _long("sublocality_level_3"),
        _long("neighborhood"),
        _long("sublocality_level_4"),
    )
    for cand in sub_candidates:
        if cand and (not locality or cand.lower() != locality.lower()):
            out["sub_locality"] = cand
            break

    return out


def _extract_establishment_name(data: dict, parsed: dict) -> str | None:
    """Extract establishment / POI displayName cleanly while keeping it separate
    from city/district/locality geographic levels."""
    display = data.get("displayName")
    text = _clean_comp_text(display.get("text") if isinstance(display, dict) else display, 255)
    if not text:
        return None
    geo_names = {
        str(v).strip().lower()
        for v in (
            parsed.get("locality"),
            parsed.get("sub_locality"),
            parsed.get("city"),
            parsed.get("district"),
            parsed.get("state"),
        )
        if v
    }
    if text.lower() in geo_names:
        return None
    return text


def place_location(place_id: str, session_token: str | None = None) -> dict | None:
    """{google_place_id, formatted_address, establishment_name, latitude, longitude, ...components}
    for a place, or None when Google returns no usable coordinates."""
    pid = clean_place_id(place_id)
    token = clean_session_token(session_token)
    params = {"sessionToken": token} if token else None
    data = _request(
        "GET",
        f"{_DETAILS_URL}{pid}",
        params=params,
        headers={
            "X-Goog-Api-Key": _key(),
            "X-Goog-FieldMask": "id,displayName,formattedAddress,location,addressComponents",
        },
    )
    loc = data.get("location") or {}
    try:
        lat, lng = clean_coordinates(loc.get("latitude"), loc.get("longitude"))
    except ValueError:
        return None
    rid = data.get("id")
    effective_pid = rid if isinstance(rid, str) and _PLACE_ID_RE.fullmatch(rid) else pid
    address = data.get("formattedAddress")
    parsed = parse_indian_address_components(data.get("addressComponents"))
    result = {
        "google_place_id": effective_pid,
        "formatted_address": address[:500] if isinstance(address, str) and address.strip() else None,
        "establishment_name": _extract_establishment_name(data, parsed),
        "latitude": lat,
        "longitude": lng,
        **parsed,
    }
    record_verified_place(effective_pid, result)
    if effective_pid != pid:
        record_verified_place(pid, result)
    return result


def reverse_geocode(latitude, longitude) -> dict:
    """Resolve a pin to an address. Always returns the REQUESTED coordinates
    (the pin is the truth); formatted_address / google_place_id / components
    come from Google's best result and are None when Google has none."""
    lat, lng = clean_coordinates(latitude, longitude)
    data = _request(
        "GET",
        _GEOCODE_URL,
        params={"latlng": f"{lat:.7f},{lng:.7f}", "region": "in", "language": "en", "key": _key()},
    )
    status_ = data.get("status")
    if status_ == "ZERO_RESULTS":
        return {
            "latitude": lat,
            "longitude": lng,
            "formatted_address": None,
            "google_place_id": None,
            "establishment_name": None,
            **_EMPTY_COMPONENTS,
        }
    if status_ != "OK":
        # REQUEST_DENIED / OVER_QUERY_LIMIT / INVALID_REQUEST / UNKNOWN_ERROR.
        err_msg = _sanitize_log_text(data.get("error_message"))
        hint = "-"
        if "billing" in err_msg.lower():
            hint = "billing_disabled_on_key_project"
        elif status_ == "OVER_QUERY_LIMIT":
            hint = "quota_or_rate_limit"
        elif status_ == "REQUEST_DENIED":
            hint = "check_billing_then_geocoding_api_enabled_then_key_restrictions"
        log.warning(
            "google reverse geocode not ok: status=%s hint=%s message=%s",
            status_ if isinstance(status_, str) else "?",
            hint,
            err_msg or "-",
        )
        raise PlacesUpstreamError()
    first = next((r for r in data.get("results") or [] if isinstance(r, dict)), None)
    address = first.get("formatted_address") if first else None
    pid = first.get("place_id") if first else None
    effective_pid = pid if isinstance(pid, str) and _PLACE_ID_RE.fullmatch(pid) else None
    parsed = parse_indian_address_components(first.get("address_components") if first else None)
    result = {
        "latitude": lat,
        "longitude": lng,
        "formatted_address": address[:500] if isinstance(address, str) and address.strip() else None,
        "google_place_id": effective_pid,
        "establishment_name": None,
        **parsed,
    }
    if effective_pid:
        record_verified_place(effective_pid, result)
    return result
