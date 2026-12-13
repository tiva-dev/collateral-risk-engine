"""RC2 methodology settings beyond the frozen RC1 parameter set (5-6 Dec).

RC1's CandidateConfig and its source files are frozen (release/CRI-1.0.0-rc1/manifest.json). The
switches below extend it for RC2 only; their defaults reproduce the RC1 estimator exactly."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from app.candidate.config import CandidateConfig


@dataclass(frozen=True)
class RC2Config(CandidateConfig):
    # Layer switches for attribution (defaults are the current methodology): the long-run
    # volatility floor (max of EWMA and 252-session volatility), the variance-ratio
    # multiplier, and suspensions inferred from missing data.
    longrun_vol_floor: bool = True
    variance_ratio_correction: bool = True
    suspension_inference: bool = True
    # "stacked" (current methodology) or "central" (approved 5 Dec): one central volatility
    # estimate; see app.rc2.v3.estimation.
    volatility_method: str = "stacked"


# The approved central-estimate methodology (5 Dec): caution is placed only in the decision's
# stated confidence level, not in the inputs.
CENTRAL_METHOD: dict[str, Any] = {"volatility_method": "central", "uncertainty_z": 0.0,
                                  "suspension_inference": False}


def with_method(cfg: CandidateConfig, **kw: Any) -> RC2Config:
    """An RC2 configuration: `cfg`'s parameters with the given RC2 switches."""
    return RC2Config(**{**asdict(cfg), **kw})
