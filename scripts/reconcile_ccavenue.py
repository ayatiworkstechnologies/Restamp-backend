#!/usr/bin/env python3
"""Run ONE CCAvenue reconciliation batch (ops / cron).

Re-checks INITIATED CCAvenue payments aged 15 minutes .. 5 days via the
orderStatusTracker S2S API and applies the same activation/failure rules as
the browser return. Idempotent; safe to run while the in-process worker
(RESTAMP_DISABLE_CCAVENUE_RECONCILE unset) is also running.

This calls the real CCAvenue Status API configured in the environment, so it
must run from the whitelisted server IP with the Status API credentials set.
Prints counts only (no order data, no credentials).

    cd Restamp-backend && set -a && source .env && set +a
    python3 scripts/reconcile_ccavenue.py
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.worker import ccavenue_reconcile_once  # noqa: E402


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    counts = asyncio.run(ccavenue_reconcile_once())
    print(json.dumps(counts, sort_keys=True))
    return 0 if counts.get("errors", 0) == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
