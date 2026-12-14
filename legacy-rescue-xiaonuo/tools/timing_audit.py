#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一计时审计入口：python tools/timing_audit.py runs --strict"""
from __future__ import annotations

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
SCORING_DIR = ROOT / "src" / "scoring"
if str(SCORING_DIR) not in sys.path:
    sys.path.insert(0, str(SCORING_DIR))

from timing_audit import audit_runs, main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
