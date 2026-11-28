"""RC2 lendable-value attribution: ablations are one-at-a-time against frozen RC1."""
from app.rc2.lendable_value import RELAXATIONS, attribute
from app.tests.test_candidate_engine import _cohort_inputs


def test_attribution_runs_every_relaxation_and_overlap() -> None:
    hs, bars, dates = _cohort_inputs()
    d = dates[400]
    cut = {k: [b for b in v if b["bar_date"] <= d] for k, v in bars.items()}
    prices = {}
    for h in hs:
        ks = [k for k in cut if h.asset_id in k]
        prices[h.asset_id] = next(b["close"] for b in reversed(cut[ks[0]])) if ks else 1.0
    r = attribute(hs, cut, prices, d, {}, 0.1, hs[0].currency, 7, 200)
    names = {"base", "all_relaxed", *RELAXATIONS, *(f"all_but:{n}" for n in RELAXATIONS)}
    assert names <= set(r)
    base = r["base"]
    assert 0 <= base["approved"] <= base["uncapped"] + 1e-12 and base["approved"] <= base["ceiling"] + 1e-12
    # Relaxing every component never lowers risk capacity below RC1's.
    assert r["all_relaxed"]["uncapped"] >= base["uncapped"] - 1e-9
    for n in RELAXATIONS:
        # Not every relaxation is monotone (a longer liquidation horizon also lengthens the
        # simulated price-risk period), so only validity is asserted here.
        assert 0 <= r[n]["uncapped"] < 10 and r[n]["ceiling"] == base["ceiling"], n
    # Frozen RC1 configuration is untouched by the study.
    from app.candidate.rc import RC_OVERRIDES, rc_config
    assert rc_config().capacity_utilisation == dict(RC_OVERRIDES)["capacity_utilisation"]
