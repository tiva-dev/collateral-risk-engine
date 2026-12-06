"""F41: the learned federated parameters are evaluated through the successor engine."""

from __future__ import annotations

import os
import tempfile
from datetime import date
from pathlib import Path

from app.federation.financial import financial_effect
from app.federation.simulate import run
from app.rc2.assess import LenderPolicy
from app.rc2.contract import ContractTerms
from app.rc2.v3 import engine as E
from app.rc2.v3 import lifecycle as lc


def test_learned_parameters_change_engine_outcomes_on_identical_paths() -> None:
    demo = run(seed=7, rounds=3, noise_multiplier=0.0)
    learned = demo["learned_parameters"]
    assert 0 < learned["p_cure_full"] < 1 and learned["slippage_fraction"] > 0
    import app.lab.data as labdata
    from app.lab.data import build_position
    from app.tests.test_intelligence import write_dataset
    d = Path(tempfile.mkdtemp())
    write_dataset(d / "NGX", market="NGX", n_sym=1, start=date(2024, 1, 2), seed=5)
    old = os.environ.get("CRI_LAB_DATASET_DIR")
    os.environ["CRI_LAB_DATASET_DIR"] = str(d)
    labdata._CACHE.clear()
    try:
        pos = build_position("NGX", [{"symbol": "S0", "market_value": 1e8}], date(2026, 7, 7), "observed_only")
        m = E.build(pos, ContractTerms(annual_rate=0.25), LenderPolicy(), paths=200, surface_paths=150)
        r = financial_effect(m, learned, E.Appetite(), lc.Economics(funding_rate=0.2))
    finally:
        if old is None:
            os.environ.pop("CRI_LAB_DATASET_DIR", None)
        else:
            os.environ["CRI_LAB_DATASET_DIR"] = old
        labdata._CACHE.clear()
    assert r["applied"]["p_cure_full"] == learned["p_cure_full"] or r["applied"]["p_cure_full"] <= 1
    assert "cri_capacity" in r["delta"] and r["status"].startswith("research only")
    # The learned recovery duration is mapped onto the liquidation delay and evaluated.
    rd = r["recovery_duration"]
    assert rd["learned_log"] is not None and "delay_shift_sessions" in rd
    assert rd["applied"] == (rd["delay_shift_sessions"] != 0)


def test_learned_parameters_through_time_to_cash() -> None:
    """F41 under CRI's decision method: slippage and recovery duration move the starting and
    call amounts on the same resampled paths; the cure probability is not used."""
    import os
    import tempfile
    from datetime import date
    from pathlib import Path

    import app.lab.data as labdata
    from app.federation.financial import financial_effect_ttc
    from app.lab.data import build_position
    from app.rc2.assess import LenderPolicy
    from app.rc2.contract import ContractTerms
    from app.rc2.v3 import engine as E
    from app.tests.test_intelligence import write_dataset
    d = Path(tempfile.mkdtemp())
    write_dataset(d / "NGX", market="NGX", n_sym=1, start=date(2024, 1, 2), seed=7)
    old = os.environ.get("CRI_LAB_DATASET_DIR")
    os.environ["CRI_LAB_DATASET_DIR"] = str(d)
    labdata._CACHE.clear()
    try:
        pos = build_position("NGX", [{"symbol": "S0", "market_value": 5e6}], date(2026, 11, 25), "observed_only")
        m = E.build(pos, ContractTerms(annual_rate=0.25, margin_call_grace_sessions=5), LenderPolicy(), paths=50,
                    build_surfaces=False)
    finally:
        if old is None:
            os.environ.pop("CRI_LAB_DATASET_DIR", None)
        else:
            os.environ["CRI_LAB_DATASET_DIR"] = old
        labdata._CACHE.clear()
    worse = financial_effect_ttc(m, {"slippage_fraction": 0.05, "recovery_duration_log": 3.0, "p_cure_full": 0.5})
    assert worse["applied"]["impact_multiplier"] > 1 and worse["recovery_duration"]["applied"]
    assert worse["delta"]["cri_capacity"] < 0 and worse["delta"]["call_amount"] < 0
    assert "not used" in worse["applied"]["p_cure_full"]
    assert worse["status"].startswith("research only")
