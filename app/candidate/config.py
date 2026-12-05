"""Candidate engine parameters.

Confidence levels and horizons are risk-appetite choices. The values here are
research defaults for shadow evaluation and are NOT approved by Tiva; each is
marked as such in every explanation the engine produces.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

VERSION = "candidate-2026.11.8"


@dataclass(frozen=True)
class CandidateConfig:
    # Margin call: the largest balance at which waiting the grace period and
    # then selling still covers the obligation at this confidence (ES level).
    margin_call_confidence: float = 0.99
    # Forced recovery: the largest balance at which an immediate sale still
    # covers the obligation at this confidence. Above it there is no grace.
    forced_confidence: float = 0.95
    # Initial capacity and restoration target: the balance from which the
    # probability of reaching the margin-call level within the headroom
    # horizon is at most 1 - headroom_confidence.
    headroom_confidence: float = 0.95
    headroom_sessions: int = 5
    # Early warning: a one-session move at this confidence would reach the
    # margin-call level.
    warning_confidence: float = 0.90
    warning_sessions: int = 1
    # Restoration target after a margin call or forced recovery:
    # "initial_capacity" (default) or "early_warning".
    restoration: str = "initial_capacity"
    # Data and uncertainty safeguards.
    min_sessions: int = 20          # below this an instrument has no lending value
    full_tail_sessions: int = 250   # residual count at which the empirical tail is fully trusted
    min_data_quality: float = 0.5
    uncertainty_z: float = 1.0      # one-sided credible bound on log volatility
    multi_session_lag: int = 10     # variance-ratio horizon for stale-price correction
    # Layer switches for attribution of the volatility and suspension assumptions (defaults are
    # the current methodology): the long-run volatility floor (max of EWMA and 252-session
    # volatility), the variance-ratio multiplier, and suspensions inferred from missing data.
    longrun_vol_floor: bool = True
    variance_ratio_correction: bool = True
    suspension_inference: bool = True
    # "stacked" (current methodology) or "central" (5 Dec, approved): one central volatility
    # estimate. Returns spanning missing sessions are scaled to one session; the stale-price
    # variance ratio is estimated without the 1-6 clip and shrunk toward 1 by its sampling
    # noise; the simulation starts at the current (EWMA) level and reverts toward the long-run
    # level instead of using the larger of the two throughout; residuals are centred. Use with
    # uncertainty_z = 0 (see CENTRAL_METHOD).
    volatility_method: str = "stacked"
    max_exit_sessions: int = 60     # lending value only for what can be sold in this many sessions
    # Execution cost model.
    impact_coefficient: float = 0.7
    spread_stress_multiplier: float = 1.5
    # Stressed liquidity in the engine's own scenarios (assumptions, labelled).
    liquidity_noise_sd: float = 0.35          # session-to-session volume variation (log sd)
    liquidity_persistence: float = 0.7        # AR(1) coefficient of log volume
    volume_drawdown_elasticity: float = 2.0   # volume falls by this x the portfolio drawdown
    min_volume_multiplier: float = 0.05
    no_fill_share_of_stale: float = 0.5       # no-fill probability = this x observed stale-price share
    suspension_floor: float = 0.001           # minimum per-session suspension probability
    suspension_mean_sessions: float = 3.0
    # Exchange price limits from the market profile, used as an execution
    # constraint in scenarios (limit-down sessions do not fill; the excess move
    # carries to the next session). Candidate only; not approved methodology.
    price_limit_scenarios: bool = True
    # Data quality: a holding is material at or above this share of securities value.
    material_share: float = 0.02
    max_quote_lag_business_days: int = 1
    max_bar_lag_business_days: int = 2
    # Research switches (27 Nov review). Defaults keep the authorised baseline.
    headroom_mode: str = "fixed"              # fixed | adaptive (price-adjustment speed, liquidity, gaps, uncertainty)
    max_headroom_sessions: int = 30
    restoration_volatility: str = "current"   # current | long_run (restoration target on pre-shock volatility)
    concentration_control: bool = False       # single-name jump add-on on capacity and restoration
    suspension_value: str = "zero"            # zero | delayed (time- and uncertainty-adjusted recovery value)
    permanent_impairment_sessions: int = 60   # no trades for longer: treated as impaired (value 0)
    max_suspension_sessions: int = 40         # cap on the modelled time to resumption
    # Multivariate stress-aware intervention (research, 27 Nov review).
    stress_protection: bool = False           # skip grace when recovery during grace is likely infeasible
    stress_infeasible_prob: float = 0.05      # P(coverage after grace < balance) that triggers urgent protection
    regime_conditioning: bool = False         # recent-weighted joint bootstrap + current liquidity when stressed
    regime_recent_sessions: int = 60
    regime_recent_weight: float = 5.0
    # Calibrated research controls (recalibrated 27 Nov: v2026.11.6 forms were too punitive).
    headroom_cap_sessions: int = 10           # adaptive headroom cap
    concentration_threshold: float = 0.25     # add-on applies only to weight above this share
    # Origination utilisation (risk-appetite proposal, authorised research band 0.85-1.0):
    # the approved credit limit is this share of the capacity level. State thresholds
    # (restriction, warning, margin call, forced recovery) are NOT scaled.
    capacity_utilisation: float = 1.0
    # Simulation.
    n_paths: int = 2000
    history: int = 500
    ewma_lambda: float = 0.94

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["status"] = "research default, not approved by Tiva"
        return out


# The approved central-estimate methodology (5 Dec): caution is placed only in the decision's
# stated confidence level, not in the inputs.
CENTRAL_METHOD: dict[str, object] = {"volatility_method": "central", "uncertainty_z": 0.0,
                                     "suspension_inference": False}
