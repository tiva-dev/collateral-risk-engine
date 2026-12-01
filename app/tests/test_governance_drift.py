"""F55: assumption drift is measured and reported for human review."""

from __future__ import annotations

import os
import tempfile
from datetime import date
from pathlib import Path

import app.lab.data as labdata
from app.learning.drift import assumption_drift
from app.tests.test_intelligence import write_dataset


def test_drift_report_covers_volatility_volume_and_dependence() -> None:
    d = Path(tempfile.mkdtemp())
    write_dataset(d / "NGX", market="NGX", n_sym=3, start=date(2024, 1, 2), seed=9)
    old = os.environ.get("CRI_LAB_DATASET_DIR")
    os.environ["CRI_LAB_DATASET_DIR"] = str(d)
    labdata._CACHE.clear()
    try:
        r = assumption_drift("NGX", date(2026, 7, 7), ["S0", "S1", "S2"])
    finally:
        if old is None:
            os.environ.pop("CRI_LAB_DATASET_DIR", None)
        else:
            os.environ["CRI_LAB_DATASET_DIR"] = old
        labdata._CACHE.clear()
    assert set(r["instruments"]) == {"S0", "S1", "S2"}
    assert all("volatility_ratio" in v for v in r["instruments"].values())
    assert len(r["pairs"]) == 3 and isinstance(r["material_drift"], list)
    assert "human review" in r["governance"]
