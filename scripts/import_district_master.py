"""Load an authoritative India district list into district_master.

Usage:
  python scripts/import_district_master.py districts.csv            # dry run
  python scripts/import_district_master.py districts.csv --apply    # write

CSV columns: state, district[, lgd_code]  (header row required). Use an
official source, e.g. the Local Government Directory (lgdirectory.gov.in)
district list. ``state`` may be the state/UT name or its code as stored in
``states``. Additive and idempotent: existing districts are skipped, nothing
is updated or deleted, unknown states are reported, never guessed.

Reads RESTAMP_DATABASE_URL from the environment. Run against local/staging
databases only after a backup; never point it at production without approval.
"""
from __future__ import annotations

import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import SessionLocal  # noqa: E402
from app.services import dealer_coverage as cov_svc  # noqa: E402


def _normalize_row(raw: dict[str, str]) -> dict[str, str]:
    state = (raw.get("state") or raw.get("state name") or "").strip()
    if state.upper().startswith("THE "):
        state = state[4:].strip()
    district = (raw.get("district") or raw.get("district name") or "").strip()
    if district and district.isupper():
        district = district.title()
    lgd_code = (raw.get("lgd_code") or raw.get("district code") or "").strip()
    return {"state": state, "district": district, "lgd_code": lgd_code}


def main(argv: list[str]) -> int:
    if not argv or argv[0].startswith("-"):
        print(__doc__)
        return 2
    path, apply = Path(argv[0]), "--apply" in argv
    with path.open(newline="", encoding="utf-8-sig") as fh:
        rows = [
            _normalize_row({k.strip().lower(): (v or "").strip() for k, v in r.items() if k})
            for r in csv.DictReader(fh)
        ]
    db = SessionLocal()
    try:
        out = cov_svc.import_district_master(db, rows, source="IMPORT")
        if apply:
            db.commit()
        else:
            db.rollback()
        print(f"{'APPLIED' if apply else 'DRY RUN'}: added={out['added']} "
              f"skipped_existing={out['skipped_existing']} errors={len(out['errors'])}")
        for e in out["errors"][:50]:
            print(f"  row {e['row']}: {e['reason']}")
        return 0 if not out["errors"] else 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
