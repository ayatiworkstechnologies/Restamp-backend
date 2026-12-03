"""Indian PIN code → State/UT plausibility (India Post postal-circle prefixes).

A six-digit PIN is not valid for every state. India Post allocates PINs by
postal region: the first digit is the zone, the first two digits the
sub-zone/circle, and the first three the sorting district. This module encodes
that public allocation at circle level so the API can refuse an obviously
conflicting pair (e.g. Kerala + 600040) without pretending to know whether a
specific PIN exists.

Design rules:
- Fail OPEN only where the circle genuinely spans several states (UP and
  Uttarakhand share 20-28, Bihar and Jharkhand share 80-85, Telangana and
  Andhra Pradesh share 50-53, and so on); the allowed sets are generous there.
- Small UTs and states served by a neighbour's circle use 3-digit prefixes
  (Goa 403, Sikkim 737, Puducherry 605/607/609/533/673, ...).
- 9xxxxx (Army Postal Service) belongs to no state and is refused.
- An unknown state code returns True (nothing to check against); callers pass
  codes from the seeded `states` table, so this only matters for bad data.

This is a consistency rule, not proof that a PIN exists: the location master
and existing postcode rows stay the source of truth for known PINs.
"""
from __future__ import annotations

# state code (as seeded in `states.code`) -> allowed PIN prefixes (2 or 3 digits)
_STATE_PIN_PREFIXES: dict[str, tuple[str, ...]] = {
    "DL": ("11",),
    "HR": ("12", "13"),
    "PB": ("14", "15", "16"),
    "CH": ("160",),
    "HP": ("17",),
    "JK": ("18", "19"),
    "LA": ("194",),
    "UP": ("20", "21", "22", "23", "24", "25", "26", "27", "28"),
    "UK": ("24", "26"),
    "RJ": ("30", "31", "32", "33", "34"),
    "GJ": ("36", "37", "38", "39"),
    "DN": ("362", "396"),
    "MH": ("40", "41", "42", "43", "44"),
    "GA": ("403",),
    "MP": ("45", "46", "47", "48"),
    "CG": ("49",),
    "TS": ("50",),
    "AP": ("50", "51", "52", "53"),
    "KA": ("56", "57", "58", "59"),
    "TN": ("60", "61", "62", "63", "64"),
    "PY": ("605", "607", "609", "533", "673"),
    "KL": ("67", "68", "69"),
    "LD": ("682",),
    "WB": ("70", "71", "72", "73", "74"),
    "SK": ("737",),
    "AN": ("744",),
    "OD": ("75", "76", "77"),
    "AS": ("78",),
    "AR": ("790", "791", "792"),
    "ML": ("793", "794"),
    "MN": ("795",),
    "MZ": ("796",),
    "NL": ("797", "798"),
    "TR": ("799",),
    "BR": ("80", "81", "82", "83", "84", "85"),
    "JH": ("81", "82", "83"),
}

PINCODE_STATE_MISMATCH = (
    "This PIN code does not belong to the selected state. Please check the state and PIN code."
)


def pincode_matches_state(pincode: str | None, state_code: str | None) -> bool:
    """True when ``pincode`` falls in a postal region serving ``state_code``."""
    pin = str(pincode or "").strip()
    code = str(state_code or "").strip().upper()
    prefixes = _STATE_PIN_PREFIXES.get(code)
    if not prefixes:
        return True
    return any(pin.startswith(p) for p in prefixes)


def state_codes_for_pincode(pincode: str | None) -> list[str]:
    """Every state/UT code whose postal region covers ``pincode`` (sorted)."""
    pin = str(pincode or "").strip()
    return sorted(c for c, ps in _STATE_PIN_PREFIXES.items() if any(pin.startswith(p) for p in ps))
