"""Run the acceptance scenarios and write the H10 scorecard. Same as ``suar evaluate``.

    .venv/bin/python scripts/evaluate.py --out docs/evidence
    .venv/bin/python scripts/model_lock.py -- .venv/bin/python scripts/evaluate.py --real-model

Every scenario runs in a throwaway home; the owner's SUAR home and supervisor are not touched.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from suar.features.evaluation import main

if __name__ == "__main__":
    raise SystemExit(main())
