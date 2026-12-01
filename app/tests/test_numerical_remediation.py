"""Directive section 4.3: numerical problems are remediated computationally.

* The recovery-surface grids cover the state support of the model's own scenarios, so
  lifecycle states are not clamped at the grid edge.
* States beyond a tabulated grid (other path sets) are resolved by the direct estimator,
  either because the surface's monotone shape already decides the comparison with the
  obligation or by computing the state directly; unresolved states are counted.
* The per-state direct estimator agrees with the established direct estimator.
"""

from __future__ import annotations

import os
import tempfile
from datetime import date
from pathlib import Path

import numpy as np
import pytest

from app.rc2.assess import LenderPolicy
from app.rc2.contract import ContractTerms
from app.rc2.v3 import engine as E
from app.rc2.v3 import lifecycle as lc
from app.rc2.v3.recovery import (
    CARRY_GRID,
    DX_GRID,
    S_GRID,
    _extend,
    recoverable_direct_multi,
    recoverable_direct_states,
)


@pytest.fixture(scope="module")
def model() -> E.Model:
    import app.lab.data as labdata
    from app.lab.data import build_position
    from app.tests.test_intelligence import write_dataset
    d = Path(tempfile.mkdtemp())
    write_dataset(d / "NGX", market="NGX", n_sym=2, start=date(2024, 1, 2), seed=7)
    old = os.environ.get("CRI_LAB_DATASET_DIR")
    os.environ["CRI_LAB_DATASET_DIR"] = str(d)
    labdata._CACHE.clear()
    try:
        pos = build_position("NGX", [{"symbol": "S1", "market_value": 1e8}], date(2026, 7, 7), "observed_only")
        return E.build(pos, ContractTerms(annual_rate=0.25), LenderPolicy(), paths=200, surface_paths=200)
    finally:
        if old is None:
            os.environ.pop("CRI_LAB_DATASET_DIR", None)
        else:
            os.environ["CRI_LAB_DATASET_DIR"] = old
        labdata._CACHE.clear()


def test_extend_covers_the_range_on_a_lattice() -> None:
    g = _extend(DX_GRID, -4.3, 3.6, 1.0, 0.5)
    assert g[0] <= -4.3 and g[-1] >= 3.6
    assert set(DX_GRID.tolist()) <= set(g.tolist())
    assert np.all(np.diff(g) > 0)
    assert _extend(CARRY_GRID, -1.0, 1.0, 1.0, 0.5).tolist() == CARRY_GRID.tolist()   # inside: unchanged


def test_surface_grids_cover_the_scenario_support(model: E.Model) -> None:
    g = model.surface_args["grids"]
    mu = np.array([i.vol.mu for i in model.ins])
    s_rel = model.sc.sigma / model.sigma0
    dx = (model.sc.x - mu) / np.maximum(model.sd_x, 1e-9)
    assert g["s"][0] <= s_rel.min() + 1e-9 and g["s"][-1] >= s_rel.max() - 1e-9
    assert g["dx"][0] <= dx.min() + 1e-9 and g["dx"][-1] >= dx.max() - 1e-9
    if model.sc.carry is not None and "carry" in g:
        assert g["carry"][0] <= model.sc.carry.min() + 1e-9 and g["carry"][-1] >= model.sc.carry.max() - 1e-9
    sf = model.surf_mc
    assert sf.grid_s.tolist() == g["s"] and sf.grid_dx.tolist() == g["dx"]
    r = E.run(model, 0.6 * model.mv, lc.Borrower(), lc.Policy(), lc.Economics())
    assert r.details["surface_beyond_grid_share"] == 0.0          # nothing clamped on the model's own paths


def test_states_beyond_the_grid_are_resolved_not_clamped(model: E.Model) -> None:
    # The same model with the legacy fixed grids: its own paths now reach beyond them.
    from dataclasses import replace
    legacy = E.Model(**{**model.__dict__, "surfaces": {}, "cache": {}, "fallback_state": {},
                        "sc": replace(model.sc, sigma=model.sc.sigma.copy()), "timings": {},
                        "surface_fingerprints": {},
                        "surface_args": {**model.surface_args, "grids": {"s": S_GRID.tolist(), "dx": DX_GRID.tolist(),
                                                                         "carry": CARRY_GRID.tolist()}}})
    s_rel = legacy.sc.sigma / legacy.sigma0
    if s_rel.min() >= S_GRID[0]:
        # Force calmer-than-grid volatility on some paths so the fixed grid is exceeded.
        legacy.sc.sigma[:20] *= 0.4
    r = E.run(legacy, 0.75 * legacy.mv, lc.Borrower(), lc.Policy(), lc.Economics())
    fb = r.details["direct_fallback"]
    assert r.details["surface_beyond_grid_share"] > 0
    assert fb["bracket_decided"] + fb["direct"] + fb["cache_hits"] > 0
    assert fb["unresolved"] == 0
    # Re-running reuses the cached direct results for full-holding states.
    r2 = E.run(legacy, 0.75 * legacy.mv, lc.Borrower(), lc.Policy(), lc.Economics())
    assert r2.details["direct_fallback"]["direct"] <= fb["direct"]
    assert np.allclose(r2.loss, r.loss)


def test_per_state_direct_estimator_matches_the_direct_estimator(model: E.Model) -> None:
    a = model.surface_args
    ins, qty = model.ins, model.qty
    n = len(ins)
    ref = recoverable_direct_multi(ins, qty, np.ones(n), np.array([i.vol.mu for i in ins]), np.zeros(n, dtype=bool),
                                   [2, 6], model.settle, a["gdist"], a["alpha"], 3000, 120, model.impact_k,
                                   np.random.default_rng(5), a["lam"], a["process"])
    got = recoverable_direct_states(ins, qty[None, :], np.ones((1, n)), np.ones((1, n)),
                                    np.array([[i.vol.mu for i in ins]]), np.zeros((1, n), dtype=bool), None, [2, 6],
                                    model.settle, a["gdist"], a["alpha"], 3000, 120, model.impact_k,
                                    np.random.default_rng(9), a["lam"], a["process"])
    assert got[0, 0] == pytest.approx(ref[2], abs=0.03)
    assert got[0, 1] == pytest.approx(ref[6], abs=0.03)
    # Price level enters as value: half the price level, same share of value.
    half = recoverable_direct_states(ins, qty[None, :], np.full((1, n), 0.5), np.ones((1, n)),
                                     np.array([[i.vol.mu for i in ins]]), np.zeros((1, n), dtype=bool), None, [2],
                                     model.settle, a["gdist"], a["alpha"], 3000, 120, model.impact_k,
                                     np.random.default_rng(9), a["lam"], a["process"])
    assert half[0, 0] == pytest.approx(got[0, 0], abs=0.03)
