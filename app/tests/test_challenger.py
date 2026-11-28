"""US ridge challenger: frozen artifact, train/serve parity, point-in-time live forecasts."""

from __future__ import annotations

import json
import math
from datetime import date

import numpy as np
import pytest

from app.intelligence import challenger as ch
from app.intelligence.benchmark import build_panel
from app.learning.datasets import load_research_dataset
from app.tests.test_intelligence import write_dataset


@pytest.fixture(scope="module")
def frozen(tmp_path_factory):
    d = tmp_path_factory.mktemp("ch")
    ds = load_research_dataset(write_dataset(d / "us", n_sym=6, seed=12))
    return ds, ch.freeze(ds, "test")


def test_artifact_is_complete_and_self_verifying(frozen) -> None:
    ds, art = frozen
    assert art["artifact_sha256"] == ch.artifact_sha(art)
    again = ch.load_artifact(json.dumps(art).encode())
    assert again["model"] == art["model"]
    tampered = dict(art, floor=art["floor"] * 2)
    with pytest.raises(ValueError):
        ch.load_artifact(json.dumps(tampered).encode())
    for k in ("specification", "training_data", "evaluation_plan", "calibration_pool", "rc1_standalone_pool",
              "code_version", "libraries", "universe"):
        assert art[k]
    assert art["training_data"]["dataset_id"] == ds.meta["dataset_id"]
    assert len(art["calibration_pool"]["u"]) >= 250 and len(art["model"]["coef"]) == len(ch.FEATURE_COLS)


def test_non_us_dataset_is_refused(tmp_path) -> None:
    ds = load_research_dataset(write_dataset(tmp_path / "n", market="NGX", n_sym=3, seed=2))
    with pytest.raises(ValueError):
        ch.freeze(ds, "test")


def test_prediction_matches_the_fitted_ridge(frozen) -> None:
    from sklearn.linear_model import Ridge
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler
    ds, art = frozen
    p = build_panel([ds], step=1, min_hist=ch.MIN_HIST, rc1=False)
    y = np.log(np.maximum(p.rv, art["floor"]))
    mdl = make_pipeline(StandardScaler(), Ridge(alpha=ch.RIDGE_ALPHA)).fit(p.X[:, ch.FEATURE_COLS], y)
    np.testing.assert_allclose(ch.predict_sigma(art, p.X[:50]),
                               np.maximum(np.exp(mdl.predict(p.X[:50][:, ch.FEATURE_COLS])), art["floor"]),
                               rtol=1e-9)


def test_live_features_equal_training_features(frozen) -> None:
    """Train/serve parity: the live path reproduces the panel's features at a date."""
    ds, art = frozen
    p = build_panel([ds], step=1, min_hist=ch.MIN_HIST, rc1=False)
    d = sorted(set(p.day))[len(set(p.day)) // 2]
    rec = ch.forecast_day(art, ds.bars, __import__("datetime").date.fromordinal(int(d)), [], rc1_full=False)
    for sym, f in rec["instruments"].items():
        j = np.where((p.day == d) & (p.sym == f"US:{sym}"))[0]
        assert j.size == 1
        assert f["challenger"]["sigma"] == pytest.approx(float(ch.predict_sigma(art, p.X[j])[0]), rel=1e-9)


def test_live_forecast_uses_no_future_rows(frozen) -> None:
    ds, art = frozen
    days = sorted({r["date"] for v in ds.bars.values() for r in v})
    decision = days[-30]
    truncated = {s: [r for r in v if r["date"] <= decision] for s, v in ds.bars.items()}
    a = ch.forecast_day(art, ds.bars, decision, [], rc1_full=False)
    b = ch.forecast_day(art, truncated, decision, [], rc1_full=False)
    assert a["instruments"] == b["instruments"]
    for f in a["instruments"].values():
        assert f["challenger"]["ltv"] == pytest.approx(math.exp(f["challenger"]["q"]))
        assert f["challenger"]["q"] < 0 and f["rc1_standalone"]["q"] < 0


def test_pool_rule_counts_only_completed_outcomes() -> None:
    rng = np.random.default_rng(0)
    e = np.arange(1000, 1600).astype(float)
    u = rng.normal(0, 1, e.size)
    z = ch.z_from_pool(e, u, 1500)
    u2 = u.copy()
    u2[e > 1500] = -50.0
    assert ch.z_from_pool(e, u2, 1500) == z
    assert ch.z_from_pool(e[:100], u[:100], 1500) is None         # fewer than CAL_MIN outcomes


def test_realised_return(frozen) -> None:
    ds, _ = frozen
    rows = next(iter(ds.bars.values()))
    end, r = ch.realised(rows, rows[100]["date"])
    assert end == rows[110]["date"]
    assert r == pytest.approx(math.log(rows[110]["adj_close"] / rows[100]["adj_close"]))
    assert ch.realised(rows, rows[-5]["date"]) is None


class _Store:
    """In-memory GCS with generation preconditions."""

    def __init__(self) -> None:
        self.objs: dict[str, tuple[bytes, int]] = {}
        self.fail_next_registry = False

    def read(self, uri: str):
        return self.objs.get(uri)

    def write(self, uri: str, data: bytes, if_generation: int = 0) -> bool:
        if uri.endswith("models.jsonl") and self.fail_next_registry:
            self.fail_next_registry = False
            return False
        gen = self.objs.get(uri, (b"", 0))[1]
        if gen != if_generation:
            return False
        self.objs[uri] = (data, gen + 1)
        return True


def test_freeze_resumes_registration_after_artifact_upload(tmp_path, monkeypatch, frozen) -> None:
    import argparse

    from app.learning.governance import ModelRegistry
    path = write_dataset(tmp_path / "us", n_sym=6, seed=12)
    st = _Store()
    monkeypatch.setattr(ch, "gcs_read", st.read)
    monkeypatch.setattr(ch, "gcs_write", st.write)
    a = argparse.Namespace(dataset=str(path), out="gs://b/p", code_version="t")
    st.fail_next_registry = True
    with pytest.raises(SystemExit, match="re-run registration"):
        ch.cmd_freeze(a)
    art_uri = f"{ch._base('gs://b/p')}/artifact.json"
    first = st.objs[art_uri][0]
    ch.cmd_freeze(a)                                      # resumes: same artifact, now registered
    assert st.objs[art_uri][0] == first
    reg_file = tmp_path / "r.jsonl"
    reg_file.write_bytes(st.objs["gs://b/p/registry/models.jsonl"][0])
    rec = ModelRegistry(reg_file).records()[f"{ch.CHALLENGER_ID}@{ch.VERSION}"]
    assert rec.stage.value == "shadow" and rec.config_hash == json.loads(first)["artifact_sha256"]
    ch.cmd_freeze(a)                                      # idempotent
    other = write_dataset(tmp_path / "us2", n_sym=6, seed=13)
    with pytest.raises(SystemExit, match="immutable"):
        ch.cmd_freeze(argparse.Namespace(dataset=str(other), out="gs://b/p", code_version="t"))


def test_fetch_window_covers_calibration_outcomes() -> None:
    from app.intelligence.exante import CAL_YEARS
    assert ch.FETCH_DAYS >= round(365.25 * CAL_YEARS) + 2 * ch.H


def test_inputs_digest_covers_every_feature_field(frozen) -> None:
    from datetime import date
    rows = {"AAA": [{"date": date(2026, 1, 2), "open": 1.0, "high": 1.2, "low": 0.9, "close": 1.1,
                     "adj_close": 1.1, "volume": 10.0, "range_reported": True, "volume_reported": True}]}
    d0 = ch.inputs_digest(rows, date(2026, 1, 2))
    for k, v in (("open", 1.01), ("high", 1.3), ("low", 0.8), ("range_reported", False), ("volume_reported", False)):
        changed = {"AAA": [{**rows["AAA"][0], k: v}]}
        assert ch.inputs_digest(changed, date(2026, 1, 2)) != d0, k


def test_default_decision_day_respects_the_close_and_sip_embargo() -> None:
    from datetime import UTC, date, datetime
    assert ch.last_completed_session_day(datetime(2026, 11, 30, 18, 0, tzinfo=UTC)) == date(2026, 11, 27)  # 13:00 NY Mon -> Fri
    assert ch.last_completed_session_day(datetime(2026, 11, 30, 21, 25, tzinfo=UTC)) == date(2026, 11, 30)  # 16:25 NY
    assert ch.last_completed_session_day(datetime(2026, 7, 1, 20, 10, tzinfo=UTC)) == date(2026, 6, 30)     # 16:10 EDT
    # Early closes (13:00 NY): Black Friday 2026 is 27 Nov; Christmas Eve 2026 is a Thursday.
    assert ch.us_early_close(date(2026, 11, 27)) and ch.us_early_close(date(2026, 12, 24))
    assert not ch.us_early_close(date(2026, 11, 26)) and not ch.us_early_close(date(2026, 11, 30))
    assert ch.last_completed_session_day(datetime(2026, 11, 27, 18, 25, tzinfo=UTC)) == date(2026, 11, 27)  # 13:25 NY
    assert ch.last_completed_session_day(datetime(2026, 11, 27, 18, 10, tzinfo=UTC)) == date(2026, 11, 25)  # 13:10 NY; 26th is Thanksgiving


def test_decision_days_are_exchange_sessions() -> None:
    """Report 18 review: 26 Nov 2026 was Thanksgiving. Holidays and weekends are never
    decision days, and provider bars dated on non-sessions are excluded."""
    from datetime import UTC, date, datetime
    assert ch.last_completed_session_day(datetime(2026, 11, 26, 23, 0, tzinfo=UTC)) == date(2026, 11, 25)
    assert ch.last_completed_session_day(datetime(2026, 11, 28, 15, 0, tzinfo=UTC)) == date(2026, 11, 27)
    rows = {"AAA": [{"date": date(2026, 11, d)} for d in (24, 25, 26, 27, 28)]}
    kept, excluded = ch.session_rows(rows)
    assert [r["date"].day for r in kept["AAA"]] == [24, 25, 27]
    assert excluded == ["AAA@2026-11-26", "AAA@2026-11-28"]


def test_only_records_generated_before_the_next_open_are_prospective() -> None:
    from app.intelligence.challenger import is_prospective, next_session_open_utc
    # 25 Nov 2026: 26 Nov is Thanksgiving; 27 Nov opens at 09:30 New York (14:30 UTC)
    assert next_session_open_utc(date(2026, 11, 25)).isoformat() == "2026-11-27T14:30:00+00:00"
    # a manual dispatch during the next session is not prospective, even before its close
    assert not is_prospective({"decision_date": "2026-11-25", "generated_at": "2026-11-27T15:00:00+00:00"},
                              "2026-11-25T20:00:00+00:00")
    frozen = "2026-11-25T20:00:00+00:00"
    rec = {"decision_date": "2026-11-25", "generated_at": "2026-11-25T22:45:00+00:00"}
    assert is_prospective(rec, frozen)
    # the backdated record actually written on 28 Nov, after the model was frozen that day
    late = {"decision_date": "2026-11-25", "generated_at": "2026-11-28T12:55:40+00:00"}
    assert not is_prospective(late, "2026-11-28T12:49:22+00:00")
    # generated before the artifact existed, or with no timestamp: never prospective
    assert not is_prospective(rec, "2026-11-26T00:00:00+00:00")
    assert not is_prospective({"decision_date": "2026-11-25"}, frozen)
