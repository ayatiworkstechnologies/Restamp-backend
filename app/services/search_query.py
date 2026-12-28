"""Global property search parser, property-type normalization, and SQL relevance ranking.

Used by listings.search_listings (buyer & broker) and search autocomplete so
every search surface interprets keywords, synonyms, BHK, property types, and
multi-term AND conditions identically across India.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import re

from sqlalchemy import case, exists, func, or_

from ..models import (
    AmenityMaster,
    City,
    District,
    ListingAmenity,
    PhysicalProperty,
    Postcode,
    PropertyListing,
    State,
)

STANDARD_PROPERTY_TYPES: tuple[str, ...] = (
    "Apartment",
    "Home / Villa",
    "Builder Floor",
    "Plot",
    "Land",
    "Studio Apartment",
    "Commercial",
)


def escape_like_term(term: str) -> str:
    """Escape SQL LIKE specials (% and _ and \\) so user terms match literally."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def canonical_property_type_label(
    property_type: str | None, property_subtype: str | None = None
) -> str:
    """Map stored DB property_type + property_subtype to the 7 standard labels."""
    pt = (property_type or "").strip().upper()
    sub = (property_subtype or "").strip().lower()
    if pt in {"HOUSE", "VILLA", "HOME", "HOME_VILLA"}:
        return "Home / Villa"
    if pt == "APARTMENT":
        if "builder floor" in sub:
            return "Builder Floor"
        if "studio" in sub:
            return "Studio Apartment"
        return "Apartment"
    if pt == "PLOT":
        return "Plot"
    if pt in {"AGRICULTURAL_LAND", "LAND"}:
        return "Land"
    if pt == "COMMERCIAL":
        return "Commercial"
    return (property_type or "Property").replace("_", " ").title()


def normalize_property_type_filter(raw: str | None) -> tuple[str | None, str | None]:
    """Resolve UI/legacy/synonym property_type strings to (canonical_group, subtype_term)."""
    if raw is None:
        return None, None
    norm = " ".join(str(raw).strip().upper().replace("-", " ").split())
    if not norm or norm in {"ALL", "ALL TYPES", "ALL PROPERTY TYPES"}:
        return None, None
    if norm in {"HOUSE", "VILLA", "VILLAS", "HOME", "HOMES", "HOUSES", "HOME_VILLA", "HOME / VILLA", "HOME VILLA", "INDEPENDENT HOUSE", "INDEPENDENT_HOUSE"}:
        return "HOME_VILLA", None
    if norm in {"BUILDER_FLOOR", "BUILDER FLOOR", "BUILDER FLOORS"}:
        return "BUILDER_FLOOR", "Builder Floor"
    if norm in {"STUDIO_APARTMENT", "STUDIO APARTMENT", "STUDIO", "STUDIO FLAT", "STUDIO FLATS"}:
        return "STUDIO_APARTMENT", "Studio"
    if norm in {"APARTMENT", "APARTMENTS", "FLAT", "FLATS"}:
        return "APARTMENT", None
    if norm in {"PLOT", "PLOTS"}:
        return "PLOT", None
    if norm in {"LAND", "LANDS", "AGRICULTURAL_LAND", "AGRICULTURAL LAND"}:
        return "AGRICULTURAL_LAND", None
    if norm in {"COMMERCIAL"}:
        return "COMMERCIAL", None
    return norm, None


def apply_property_type_condition(q, raw_property_type: str | None):
    """Apply standardized property_type + subtype filter on PropertyListing."""
    group, subtype_term = normalize_property_type_filter(raw_property_type)
    if group is None:
        return q
    if group == "HOME_VILLA":
        return q.filter(PropertyListing.property_type.in_(("HOUSE", "VILLA")))
    if group == "BUILDER_FLOOR":
        like = f"%{escape_like_term(subtype_term or 'Builder Floor')}%"
        return q.filter(
            PropertyListing.property_type == "APARTMENT",
            or_(
                PropertyListing.property_subtype.ilike(like, escape="\\"),
                PropertyListing.title.ilike(like, escape="\\"),
                PropertyListing.description.ilike(like, escape="\\"),
            ),
        )
    if group == "STUDIO_APARTMENT":
        like = f"%{escape_like_term(subtype_term or 'Studio')}%"
        return q.filter(
            PropertyListing.property_type == "APARTMENT",
            or_(
                PropertyListing.property_subtype.ilike(like, escape="\\"),
                PropertyListing.title.ilike(like, escape="\\"),
                PropertyListing.description.ilike(like, escape="\\"),
            ),
        )
    return q.filter(PropertyListing.property_type == group)


_BHK_RE = re.compile(r"\b([1-9]\d?)\s*(\+)?\s*(?:bhk|bed\s?rooms?|bedrooms?|beds?|rk)\b", re.IGNORECASE)

_MULTI_PHRASE_TYPES: tuple[tuple[str, str, str | None], ...] = (
    ("studio apartment", "STUDIO_APARTMENT", "Studio"),
    ("studio apartments", "STUDIO_APARTMENT", "Studio"),
    ("studio flat", "STUDIO_APARTMENT", "Studio"),
    ("studio flats", "STUDIO_APARTMENT", "Studio"),
    ("builder floor", "BUILDER_FLOOR", "Builder Floor"),
    ("builder floors", "BUILDER_FLOOR", "Builder Floor"),
    ("independent house", "HOME_VILLA", None),
    ("independent houses", "HOME_VILLA", None),
    ("independent home", "HOME_VILLA", None),
    ("independent homes", "HOME_VILLA", None),
    ("home / villa", "HOME_VILLA", None),
    ("home/villa", "HOME_VILLA", None),
    ("home villa", "HOME_VILLA", None),
    ("row house", "HOME_VILLA", None),
    ("agricultural land", "AGRICULTURAL_LAND", None),
    ("farm land", "AGRICULTURAL_LAND", None),
    ("commercial building", "COMMERCIAL", "Commercial Building"),
    ("commercial land", "COMMERCIAL", "Commercial Land"),
    ("co-working space", "COMMERCIAL", "Co-working"),
    ("coworking space", "COMMERCIAL", "Co-working"),
    ("office space", "COMMERCIAL", "Office"),
)

_SINGLE_WORD_TYPES: dict[str, tuple[str, str | None]] = {
    "apartment": ("APARTMENT", None),
    "apartments": ("APARTMENT", None),
    "flat": ("APARTMENT", None),
    "flats": ("APARTMENT", None),
    "villa": ("HOME_VILLA", None),
    "villas": ("HOME_VILLA", None),
    "house": ("HOME_VILLA", None),
    "houses": ("HOME_VILLA", None),
    "home": ("HOME_VILLA", None),
    "homes": ("HOME_VILLA", None),
    "bungalow": ("HOME_VILLA", None),
    "bungalows": ("HOME_VILLA", None),
    "plot": ("PLOT", None),
    "plots": ("PLOT", None),
    "land": ("AGRICULTURAL_LAND", None),
    "lands": ("AGRICULTURAL_LAND", None),
    "farmland": ("AGRICULTURAL_LAND", None),
    "commercial": ("COMMERCIAL", None),
    "studio": ("STUDIO_APARTMENT", "Studio"),
    "studios": ("STUDIO_APARTMENT", "Studio"),
}

_FURNISHING_PHRASES: tuple[tuple[str, str], ...] = (
    ("semi-furnished", "SEMI_FURNISHED"),
    ("semi furnished", "SEMI_FURNISHED"),
    ("fully furnished", "FURNISHED"),
    ("unfurnished", "UNFURNISHED"),
    ("furnished", "FURNISHED"),
)

_CONSTRUCTION_PHRASES: tuple[tuple[str, str], ...] = (
    ("ready to move", "READY_TO_MOVE"),
    ("under construction", "UNDER_CONSTRUCTION"),
    ("new launch", "NEW_LAUNCH"),
)

_AMENITY_PHRASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("swimming pool", ("swimming pool", "pool")),
    ("power backup", ("power backup", "backup", "generator")),
    ("covered parking", ("covered parking", "parking")),
    ("car parking", ("parking", "covered parking")),
    ("play area", ("play area", "children")),
    ("rainwater harvesting", ("rainwater",)),
    ("gated community", ("gated",)),
    ("club house", ("clubhouse", "club house")),
    ("sea facing", ("sea facing",)),
)

_STOP_WORDS = frozenset({
    "in", "at", "on", "near", "with", "for", "and", "or", "the", "of", "to", "a", "an",
    "property", "properties", "listing", "listings",
})

_SINGULAR_MAP: dict[str, str] = {
    "pools": "pool",
    "gardens": "garden",
    "parks": "park",
    "gyms": "gym",
    "lifts": "lift",
    "elevators": "elevator",
    "balconies": "balcony",
    "offices": "office",
    "shops": "shop",
    "showrooms": "showroom",
    "warehouses": "warehouse",
    "godowns": "godown",
    "amenities": "amenity",
    "bedrooms": "bedroom",
    "bathrooms": "bathroom",
}

_SYNONYM_GROUPS: tuple[tuple[str, ...], ...] = (
    ("bangalore", "bengaluru"),
    ("madras", "chennai"),
    ("bombay", "mumbai"),
    ("calcutta", "kolkata"),
    ("poona", "pune"),
    ("pondicherry", "puducherry"),
    ("orissa", "odisha"),
    ("uttaranchal", "uttarakhand"),
    ("gurgaon", "gurugram"),
    ("cochin", "kochi"),
    ("trivandrum", "thiruvananthapuram"),
    ("baroda", "vadodara"),
    ("mysore", "mysuru"),
    ("mangalore", "mangaluru"),
    ("trichy", "tiruchirappalli"),
    ("benares", "banaras", "varanasi"),
    ("calicut", "kozhikode"),
    ("trichur", "thrissur"),
    ("alleppey", "alappuzha"),
    ("allahabad", "prayagraj"),
    ("simla", "shimla"),
    ("lift", "elevator"),
    ("gym", "fitness"),
    ("clubhouse", "club house"),
    ("garden", "landscaped garden"),
    ("parking", "garage"),
)

_SYNONYM_INDEX: dict[str, tuple[str, ...]] = {}
for _group in _SYNONYM_GROUPS:
    for _term in _group:
        _SYNONYM_INDEX[_term] = _group


def expand_location_synonyms(term: str | None) -> list[str]:
    """Return `term` plus known historical/alternate Indian city/state spellings."""
    clean = " ".join(str(term or "").split()).strip()
    if not clean:
        return []
    low = clean.lower()
    out: list[str] = [clean]
    seen = {low}
    for syn in _SYNONYM_INDEX.get(low, ()):
        if syn not in seen:
            seen.add(syn)
            out.append(syn)
    return out


@dataclass
class ParsedSearchQuery:
    raw: str
    bedrooms_exact: int | None = None
    bedrooms_min: int | None = None
    property_type_group: str | None = None
    property_subtype_hint: str | None = None
    furnishing: str | None = None
    construction_status: str | None = None
    amenity_phrases: list[tuple[str, ...]] = field(default_factory=list)
    terms: list[str] = field(default_factory=list)


def _strip_phrase(text: str, phrase: str) -> tuple[str, bool]:
    pat = re.compile(rf"(?<!\w){re.escape(phrase)}(?!\w)", re.IGNORECASE)
    if pat.search(text):
        return pat.sub(" ", text), True
    return text, False


def _normalize_token(raw_token: str) -> str:
    t = raw_token.strip(".,;:!?\"'()[]{}").lower()
    if not t:
        return ""
    if t in _SINGULAR_MAP:
        return _SINGULAR_MAP[t]
    return t


def parse_search_query(raw_query: str | None) -> ParsedSearchQuery:
    """Parse free-text user search into structured constraints + remaining AND terms."""
    cleaned = " ".join(str(raw_query or "").split()).strip()
    if not cleaned:
        return ParsedSearchQuery(raw="")

    working = f" {cleaned} "
    parsed = ParsedSearchQuery(raw=cleaned)

    # 1. Extract BHK / bedroom configuration (e.g. "3 BHK", "3BHK", "4+ BHK").
    bhk_match = _BHK_RE.search(working)
    if bhk_match:
        count = int(bhk_match.group(1))
        if 0 <= count <= 20:
            if bhk_match.group(2) == "+":
                parsed.bedrooms_min = count
            else:
                parsed.bedrooms_exact = count
            working = working[: bhk_match.start()] + " " + working[bhk_match.end() :]

    # 2. Extract multi-word property types.
    for phrase, group, sub_hint in _MULTI_PHRASE_TYPES:
        working, matched = _strip_phrase(working, phrase)
        if matched and parsed.property_type_group is None:
            parsed.property_type_group = group
            parsed.property_subtype_hint = sub_hint

    # 3. Extract furnishing phrases.
    for phrase, furn_code in _FURNISHING_PHRASES:
        working, matched = _strip_phrase(working, phrase)
        if matched and parsed.furnishing is None:
            parsed.furnishing = furn_code

    # 4. Extract construction status phrases.
    for phrase, const_code in _CONSTRUCTION_PHRASES:
        working, matched = _strip_phrase(working, phrase)
        if matched and parsed.construction_status is None:
            parsed.construction_status = const_code

    # 5. Extract multi-word amenity phrases (e.g. "swimming pool").
    for phrase, synonyms in _AMENITY_PHRASES:
        working, matched = _strip_phrase(working, phrase)
        if matched:
            parsed.amenity_phrases.append(synonyms)

    # 6. Process remaining whitespace tokens (preserving % and _ for literal LIKE tests).
    seen_terms: set[str] = set()
    for raw_tok in working.split():
        tok = _normalize_token(raw_tok)
        if not tok or tok in _STOP_WORDS:
            continue
        if parsed.property_type_group is None and tok in _SINGLE_WORD_TYPES:
            group, sub_hint = _SINGLE_WORD_TYPES[tok]
            parsed.property_type_group = group
            parsed.property_subtype_hint = sub_hint
            continue
        if tok not in seen_terms:
            seen_terms.add(tok)
            parsed.terms.append(tok)
            if len(parsed.terms) >= 8:
                break

    return parsed


def _term_variants(term: str) -> tuple[str, ...]:
    if term in _SYNONYM_INDEX:
        return _SYNONYM_INDEX[term]
    return (term,)


def _amenity_exists_expr(term: str):
    like = f"%{escape_like_term(term)}%"
    return exists().where(
        ListingAmenity.property_listing_id == PropertyListing.id,
        AmenityMaster.id == ListingAmenity.amenity_id,
        AmenityMaster.name.ilike(like, escape="\\"),
    )


def _term_match_condition(term: str, effective_loc):
    variants = _term_variants(term)
    clauses = []
    for var in variants:
        like = f"%{escape_like_term(var)}%"
        clauses.extend(
            [
                PropertyListing.title.ilike(like, escape="\\"),
                PropertyListing.description.ilike(like, escape="\\"),
                PropertyListing.property_type.ilike(like, escape="\\"),
                PropertyListing.property_subtype.ilike(like, escape="\\"),
                PropertyListing.transaction_type.ilike(like, escape="\\"),
                PropertyListing.construction_status.ilike(like, escape="\\"),
                effective_loc.ilike(like, escape="\\"),
                PhysicalProperty.sub_locality.ilike(like, escape="\\"),
                PhysicalProperty.address_line.ilike(like, escape="\\"),
                PhysicalProperty.society_name.ilike(like, escape="\\"),
                PhysicalProperty.landmark.ilike(like, escape="\\"),
                PhysicalProperty.furnishing.ilike(like, escape="\\"),
                PhysicalProperty.facing.ilike(like, escape="\\"),
                PhysicalProperty.overlooking.ilike(like, escape="\\"),
                PhysicalProperty.power_backup.ilike(like, escape="\\"),
                City.name.ilike(like, escape="\\"),
                District.name.ilike(like, escape="\\"),
                State.name.ilike(like, escape="\\"),
                Postcode.pincode.ilike(like, escape="\\"),
                _amenity_exists_expr(var),
            ]
        )
        if len(var) in (2, 3) and var.isalpha():
            clauses.append(func.lower(State.code) == var.lower())
    return or_(*clauses)


def apply_parsed_text_query(
    q,
    raw_query: str | None,
    effective_loc,
    *,
    has_explicit_property_type: bool = False,
    has_explicit_bedrooms: bool = False,
    has_explicit_furnishing: bool = False,
    has_explicit_construction_status: bool = False,
):
    """Apply parsed AND conditions without silently dropping meaningful terms."""
    parsed = parse_search_query(raw_query)
    if not parsed.raw:
        return q, parsed

    if parsed.bedrooms_exact is not None:
        if not has_explicit_bedrooms:
            q = q.filter(PhysicalProperty.bedrooms == parsed.bedrooms_exact)
        else:
            q = q.filter(PhysicalProperty.bedrooms == parsed.bedrooms_exact)
    elif parsed.bedrooms_min is not None:
        q = q.filter(PhysicalProperty.bedrooms >= parsed.bedrooms_min)

    if parsed.property_type_group is not None:
        # Always honor keyword property type too (AND with any explicit filter:
        # e.g. explicit Apartment + keyword Villa -> empty, never dropped).
        q = apply_property_type_condition(q, parsed.property_type_group)
        if parsed.property_subtype_hint and parsed.property_type_group == "COMMERCIAL":
            like_sub = f"%{escape_like_term(parsed.property_subtype_hint)}%"
            q = q.filter(
                or_(
                    PropertyListing.property_subtype.ilike(like_sub, escape="\\"),
                    PropertyListing.title.ilike(like_sub, escape="\\"),
                    PropertyListing.description.ilike(like_sub, escape="\\"),
                )
            )

    if parsed.furnishing is not None:
        q = q.filter(PhysicalProperty.furnishing == parsed.furnishing)

    if parsed.construction_status is not None:
        q = q.filter(PropertyListing.construction_status == parsed.construction_status)

    for synonyms in parsed.amenity_phrases:
        phrase_clauses = []
        for syn in synonyms:
            like_syn = f"%{escape_like_term(syn)}%"
            phrase_clauses.extend(
                [
                    _amenity_exists_expr(syn),
                    PropertyListing.title.ilike(like_syn, escape="\\"),
                    PropertyListing.description.ilike(like_syn, escape="\\"),
                    PhysicalProperty.overlooking.ilike(like_syn, escape="\\"),
                ]
            )
            if "power" in syn or "backup" in syn:
                phrase_clauses.append(PhysicalProperty.power_backup.in_(("PARTIAL", "FULL")))
            if "parking" in syn:
                phrase_clauses.append(PhysicalProperty.covered_parking > 0)
                phrase_clauses.append(PhysicalProperty.open_parking > 0)
        q = q.filter(or_(*phrase_clauses))

    for term in parsed.terms:
        q = q.filter(_term_match_condition(term, effective_loc))

    return q, parsed


def relevance_score_expr(parsed: ParsedSearchQuery, effective_loc):
    """SQL CASE-based relevance score so stronger/exact matches rank before weaker ones."""
    if not parsed.raw:
        return None
    full_esc = escape_like_term(parsed.raw.lower())
    score = case(
        (func.lower(PropertyListing.title) == parsed.raw.lower(), 100),
        (func.lower(PropertyListing.title).like(f"{full_esc}%", escape="\\"), 70),
        (PropertyListing.title.ilike(f"%{full_esc}%", escape="\\"), 50),
        else_=0,
    )
    for term in parsed.terms[:4]:
        esc = escape_like_term(term)
        score = score + case(
            (func.lower(effective_loc) == term, 40),
            (func.lower(City.name) == term, 38),
            (func.lower(District.name) == term, 35),
            (func.lower(State.name) == term, 32),
            (Postcode.pincode == term, 42),
            (func.lower(PropertyListing.title).like(f"{esc}%", escape="\\"), 30),
            (PropertyListing.title.ilike(f"%{esc}%", escape="\\"), 24),
            (effective_loc.ilike(f"%{esc}%", escape="\\"), 20),
            (City.name.ilike(f"%{esc}%", escape="\\"), 18),
            (District.name.ilike(f"%{esc}%", escape="\\"), 16),
            (State.name.ilike(f"%{esc}%", escape="\\"), 14),
            (PropertyListing.property_subtype.ilike(f"%{esc}%", escape="\\"), 14),
            (_amenity_exists_expr(term), 12),
            else_=4,
        )
    if parsed.property_type_group is not None:
        score = score + 15
    if parsed.bedrooms_exact is not None or parsed.bedrooms_min is not None:
        score = score + 15
    if parsed.amenity_phrases:
        score = score + 12
    return score
