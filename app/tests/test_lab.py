"""Lending Lab service: inputs, engine outputs, reproducibility, limits."""
from __future__ import annotations

from datetime import date

import pytest

import app.lab.data as labdata
from app.lab import service
from app.lab.data import LabDataError
from app.tests.test_intelligence import write_dataset


@pytest.fixture()
def lab_data(tmp_path, monkeypatch):
    write_dataset(tmp_path / "US", market="US", n_sym=3, start=date(2024, 1, 2))
    write_dataset(tmp_path / "NGX", market="NGX", n_sym=3, start=date(2024, 1, 2), stale=0.45, seed=5)
    monkeypatch.setenv("CRI_LAB_DATASET_DIR", str(tmp_path))
    labdata._CACHE.clear()
    yield tmp_path
    labdata._CACHE.clear()


def _req(**kw):
    r = {"market": "NGX", "positions": [{"symbol": "S1", "market_value": 50e6}], "as_of": "2026-07-07",
         "methods": ["rc1", "rc2", "fixed_regT_50"], "n_paths": 400, "volume_assumption": "observed_only"}
    r.update(kw)
    return r


def test_meta_and_instruments(lab_data) -> None:
    m = service.meta()
    assert "rc2" in m["methods"] and m["markets"]["NGX"]["sizes"][0] == 500e3
    inst = service.list_instruments("ngx")["instruments"]
    assert [i["symbol"] for i in inst] == ["S0", "S1", "S2"]


def test_evaluate_reports_capacity_ceiling_and_final_separately(lab_data) -> None:
    out = service.evaluate(_req())
    by = {r["method"]: r for r in out["results"]}
    for m in ("rc1", "rc2", "fixed_regT_50"):
        r = by[m]
        assert "error" not in r, r
        assert r["approved_ltv"] == pytest.approx(min(r["risk_supported_ltv"], r["institutional_ceiling_ltv"]))
        assert r["lending_amount"] == pytest.approx(r["approved_ltv"] * r["collateral_value"])
        assert r["reproducibility"]["seed"] and r["reproducibility"]["data_sha256"]
    assert by["rc2"]["risk_supported_ltv"] >= by["rc1"]["risk_supported_ltv"]
    assert by["fixed_regT_50"]["risk_supported_ltv"] == 0.5
    assert by["rc1"]["trace"]["capacity"]["instantaneous"] <= by["rc1"]["trace"]["capacity"]["persistent"]
    assert out["position"]["instruments"]["S1"]["observed_volume_sessions_last60"] > 0
    assert out["position"]["decision_date"] == "2026-07-07"


def test_evaluate_is_reproducible(lab_data) -> None:
    a = service.evaluate(_req(methods=["rc2"]))["results"][0]
    b = service.evaluate(_req(methods=["rc2"]))["results"][0]
    assert a["approved_ltv"] == b["approved_ltv"] and a["reproducibility"] == b["reproducibility"]


def test_contract_terms_change_origination(lab_data) -> None:
    # Lifetime constraints make the contract part of origination: with an appetite for
    # interventions over the term, a one-year capitalised loan gets less credit than a
    # three-month serviced loan on the same collateral and date.
    pol = {"max_intervention_probability_term": 0.3}
    cap = service.evaluate(_req(methods=["rc2"], contract={"template": "one_year_capitalised"}, policy=pol))
    svc = service.evaluate(_req(methods=["rc2"], contract={"template": "short_term_serviced"}, policy=pol))
    a, b = cap["results"][0], svc["results"][0]
    assert a["approved_ltv"] < b["approved_ltv"]
    assert a["lifetime"]["term_sessions"] > b["lifetime"]["term_sessions"]
    assert a["intervention"]["obligation_growth_over_term"] > 1.2 > b["intervention"]["obligation_growth_over_term"]
    tight = service.evaluate(_req(methods=["rc2"], policy={"lifetime_el_budget": 1e-6}))["results"][0]
    assert tight["binding"] == "lifetime expected loss"
    assert tight["approved_ltv"] < service.evaluate(_req(methods=["rc2"]))["results"][0]["approved_ltv"]
    pre = service.evaluate(_req(methods=["rc2"], contract={"template": "one_year_prepaid"}))["results"][0]
    assert pre["disbursement"]["cash_disbursed"] < pre["lending_amount"]


def test_assumed_volume_is_labelled_as_a_scenario(lab_data) -> None:
    obs = service.evaluate(_req(methods=["rc2"]))
    assert obs["position"]["evidence_basis"] == "observed"
    sc = service.evaluate(_req(methods=["rc2", "rc1"], as_of="2025-03-03", volume_assumption="assume_20d"))
    assert sc["position"]["evidence_basis"] == "assumption scenario"
    # Gate #69: the successor's numbers are withheld for hypothetical volume; RC1 keeps its
    # reproducible (frozen) result, labelled as not admissible.
    assert sc["admission"]["admissible"] is False and sc["admission"]["mode"] == "hypothetical_stress"
    assert sc["results"][0]["status"] == "HYPOTHETICAL_STRESS" and "approved_ltv" not in sc["results"][0]
    assert sc["results"][1]["approved_ltv"] is not None and "not an admissible" in sc["results"][1]["label"]


def test_sensitivity_and_attribution(lab_data) -> None:
    s = service.sensitivity(_req(knob="position_value", values=[1e6, 2e9], methods=["rc1"]))
    small, large = (r["rc1"]["risk_supported_ltv"] for r in s["rows"])
    assert large <= small
    with pytest.raises(LabDataError):
        service.sensitivity(_req(knob="position_value", values=[1e6],
                                 positions=[{"symbol": "S1", "market_value": 1e6}, {"symbol": "S2", "quantity": 10}]))
    a = service.run_attribution(_req(method="rc1", n_paths=300))["attribution"]
    assert {r["relaxation"] for r in a["rows"]} >= {"no_stale_suspension_limits", "price_risk_horizon_1"}


def test_inputs_are_validated(lab_data) -> None:
    for bad in ({"market": "XX"}, {"positions": []}, {"positions": [{"symbol": "NOPE", "quantity": 1}]},
                {"n_paths": 5_000_000}, {"methods": ["magic"]}, {"contract": {"interest_treatment": "x"}},
                {"contract": {"bogus": 1}}, {"as_of": "yesterday"}):
        with pytest.raises(LabDataError):
            service.evaluate(_req(**bad))


def test_v3_decision_is_verified_and_serialisable(lab_data) -> None:
    import json
    r = _req(methods=None, n_paths=300, options={"frontier": True, "compare": False, "recovery_validation": False},
             appetite={"expected_loss_lifetime": 0.005}, economics={"funding_rate": 0.2})
    out = service.v3_decision(r)
    json.dumps(out)
    assert out["constraint_satisfaction"]["all_satisfied"]
    assert out["final_amount"] <= out["institutional_ceiling"] + 1e-6
    assert out["status"].startswith("conditional research assessment")
    assert len(out["frontier"]) >= 5 and out["evidence"]["S1"]["volume_model"]["basis"] == "observed"
    assert out["policy"]["monitoring"] == "cri" and "comparator_capacity" in out
    assert set(out["profiles"]) >= {"recommended", "institutional_ceiling"}
    assert out["independent_verification"]["runs"]
    un = service.v3_decision(_req(as_of="2025-03-03"))     # no volume evidence: unsupported, no numbers
    assert un["status"] == "UNSUPPORTED_DATA" and "final_ltv" not in un
    with pytest.raises(LabDataError):                     # liquidity overrides are hypothetical inputs
        service.v3_decision(_req(as_of="2025-03-03", liquidity={"S1": 2e6}))
    sc = service.v3_decision(_req(as_of="2025-03-03", n_paths=300, liquidity={"S1": 2e6}, mode="hypothetical_stress",
                                  options={"frontier": False, "compare": False, "recovery_validation": False,
                                           "comparators": False, "independent_verification": False}))
    assert sc["status"].startswith("HYPOTHETICAL") and sc["mode"] == "hypothetical_stress"
    assert "HYPOTHETICAL" in sc["evidence"]["S1"]["volume_model"]["basis"]


def test_v3_monitor_stage_and_data_outage(lab_data) -> None:
    import json
    r = _req(methods=None, n_paths=300, debt=2e6, remaining_days=200)
    out = service.v3_monitor(r)
    json.dumps(out)
    assert out["advisory_only"] and out["stage"] in (0, 1, 2, 3)
    assert set(out["recoverable_by_action_delay"]) >= {"urgent", "call_and_grace", "next_observation"}
    assert "formal_call" in out["conditional_from_now"]
    stale = service.v3_monitor(_req(as_of="2025-03-03", debt=2e6))
    assert stale["status"] == "DATA_REVIEW" and any("no automatic" in a for a in stale["actions"])
