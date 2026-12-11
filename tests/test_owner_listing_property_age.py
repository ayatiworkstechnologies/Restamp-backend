"""Regression: POST /owner/listings 422 on property_age_band (production, 11 Dec 2026).

A website build sent property_age_band as codes ("5_10"); the backend only
accepted the canonical labels ("5–10 Years"), so publishing failed with the
generic 422 {"detail": "Invalid request"} and nothing in the logs said why.

Covers: canonical labels, the four legacy aliases (normalised to the canonical
label on write), unknown values still rejected, BUY and RENT creation, invalid
enums and fractional areas, the unchanged generic 422 body, and the new
validation log line (field locations and error types only, no values).
"""
from __future__ import annotations

import logging

import pytest

from tests.conftest import auth_header
from tests.test_add_property_reliability import _base_payload, _setup_owner

CANONICAL = ["0–1 Year", "1–5 Years", "5–10 Years", "10+ Years"]
LEGACY = {"0_1": "0–1 Year", "1_5": "1–5 Years", "5_10": "5–10 Years", "10_PLUS": "10+ Years"}


def _phone() -> str:
    _phone.n += 1
    return f"+916390{_phone.n:06d}"


_phone.n = 410000


def _owner(c) -> dict:
    return auth_header(_setup_owner(c, _phone()))


def _reported_buy_payload(c, **overrides) -> dict:
    """The production request (BUY villa) with the reported field values."""
    payload = _base_payload(
        c,
        title="3 BHK Villa",
        transaction_type="BUY",
        property_type="VILLA",
        property_subtype=None,
        price_rupees=9888772,
        price_period="TOTAL",
        construction_status="UNDER_CONSTRUCTION",
        area_value=2300,
        built_up_area=300,
        super_built_up_area=900,
        total_floors=3,
        floor_on="2",
        property_age_band="5_10",
        rent_terms=None,
    )
    payload.update(overrides)
    return payload


def _create(c, h, payload):
    return c.post("/owner/listings", json=payload, headers=h)


# ---------------------------------------------------------------------------
# The exact failing request
# ---------------------------------------------------------------------------


def test_reported_failing_request_now_publishes_with_canonical_label(client):
    c, _ = client
    h = _owner(c)
    r = _create(c, h, _reported_buy_payload(c))
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["property_age_band"] == "5–10 Years"  # stored canonical, never "5_10"
    assert body["transaction_type"] == "BUY"
    assert body["property_type"] == "VILLA"
    detail = c.get(f"/owner/listings/{body['listing_id']}", headers=h)
    assert detail.status_code == 200
    assert detail.json()["property_age_band"] == "5–10 Years"


# ---------------------------------------------------------------------------
# Property age band: canonical, legacy aliases, unknown
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("label", CANONICAL)
def test_canonical_age_labels_accepted_unchanged(client, label):
    c, _ = client
    h = _owner(c)
    r = _create(c, h, _reported_buy_payload(c, property_age_band=label))
    assert r.status_code == 201, r.text
    assert r.json()["property_age_band"] == label


@pytest.mark.parametrize(("alias", "canonical"), sorted(LEGACY.items()))
def test_legacy_age_aliases_normalised(client, alias, canonical):
    c, _ = client
    h = _owner(c)
    r = _create(c, h, _reported_buy_payload(c, property_age_band=alias))
    assert r.status_code == 201, r.text
    assert r.json()["property_age_band"] == canonical


def test_legacy_alias_on_patch_is_normalised_too(client):
    c, _ = client
    h = _owner(c)
    created = _create(c, h, _reported_buy_payload(c, property_age_band="0–1 Year"))
    assert created.status_code == 201, created.text
    lid = created.json()["listing_id"]
    r = c.patch(f"/owner/listings/{lid}", json={"property_age_band": "10_PLUS"}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["property_age_band"] == "10+ Years"


@pytest.mark.parametrize("bad", ["5_11", "5-10", "10", "new", "", "5–10 years old", "0_1_5", "10 PLUS"])
def test_unknown_age_values_still_rejected(client, bad):
    c, _ = client
    h = _owner(c)
    r = _create(c, h, _reported_buy_payload(c, property_age_band=bad))
    assert r.status_code == 422
    assert r.json() == {"detail": "Invalid request"}


# ---------------------------------------------------------------------------
# BUY / RENT creation
# ---------------------------------------------------------------------------


def test_rent_listing_with_rent_terms(client):
    c, _ = client
    h = _owner(c)
    payload = _base_payload(
        c,
        property_age_band="1–5 Years",
        rent_terms={
            "security_deposit_rupees": 75000,
            "maintenance_rupees": 2500,
            "maintenance_period": "Monthly",
            "is_negotiable": True,
            "available_from": "Immediately",
            "tenant_preference": "Family",
            "lock_in_months": "6 Months",
            "agreement_months": "11 Months",
        },
    )
    r = _create(c, h, payload)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["transaction_type"] == "RENT"
    assert body["price_period"] == "MONTHLY"
    assert body["property_age_band"] == "1–5 Years"
    terms = body["rent_terms"]
    assert terms["security_deposit_paise"] == 7_500_000
    assert terms["maintenance_paise"] == 250_000
    assert terms["lock_in_months"] == 6
    assert terms["agreement_months"] == 11


def test_buy_listing_rejects_non_empty_rent_terms(client):
    c, _ = client
    h = _owner(c)
    r = _create(c, h, _reported_buy_payload(c, property_age_band="5–10 Years",
                                            rent_terms={"security_deposit_rupees": 50000}))
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# Enum / type validation (generic 422 body unchanged)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        {"property_type": "CASTLE"},
        {"transaction_type": "SWAP"},
        {"construction_status": "HALF_BUILT"},
        {"price_period": "WEEKLY"},
        {"built_up_area": 300.5},
        {"super_built_up_area": 900.25},
        {"area_value": 2300.75},
        {"price_rupees": "lots"},
        {"floor_on": "5", "total_floors": 3},
        {"rent_terms": {"tenant_preference": "Aliens"}},
    ],
)
def test_invalid_fields_return_generic_422(client, bad):
    c, _ = client
    h = _owner(c)
    payload = _reported_buy_payload(c, property_age_band="5–10 Years")
    if "rent_terms" in bad:
        payload.update(transaction_type="RENT", price_period="MONTHLY")
    payload.update(bad)
    r = _create(c, h, payload)
    assert r.status_code == 422
    assert r.json() == {"detail": "Invalid request"}


# ---------------------------------------------------------------------------
# Validation observability
# ---------------------------------------------------------------------------


def test_validation_log_names_field_and_type_without_values(client, caplog):
    c, _ = client
    h = _owner(c)
    payload = _reported_buy_payload(c, property_age_band="5_11", built_up_area=300.5)
    token = h["Authorization"].split()[1]
    with caplog.at_level(logging.WARNING, logger="restamp"):
        r = c.post("/owner/listings?debug_token=SECRET_QS_VALUE", json=payload, headers=h)
    assert r.status_code == 422
    assert r.json() == {"detail": "Invalid request"}  # client sees nothing more

    lines = [rec.getMessage() for rec in caplog.records if "Request validation failed" in rec.getMessage()]
    assert len(lines) == 1
    line = lines[0]
    assert "POST /owner/listings " in line
    assert "body.property_age_band:value_error" in line
    assert "body.built_up_area:int_from_float" in line
    # Never the submitted values, the query string, or credentials.
    for leaked in ("5_11", "300.5", "SECRET_QS_VALUE", "debug_token", token, "Bearer",
                   payload["contact_phone"], "9888772"):
        assert leaked not in line, leaked


def test_validation_log_for_otp_request_has_no_phone_or_code(client, caplog):
    c, _ = client
    with caplog.at_level(logging.WARNING, logger="restamp"):
        r = c.post("/auth/otp/verify", json={"phone": "+919876543210", "code": {"x": "349086"}})
    assert r.status_code == 422
    assert r.json() == {"detail": "Invalid request"}
    text_ = caplog.text
    assert "Request validation failed: POST /auth/otp/verify" in text_
    assert "9876543210" not in text_ and "349086" not in text_
