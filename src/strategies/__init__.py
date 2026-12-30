from .s01_trend import TrendFollowing
from .s02_mean_reversion import MeanReversion
from .s03_vol_target import VolatilityTargeting
from .s04_funding_carry import FundingCarry
from .s06_dual_momentum import DualMomentum
from .s07_mvrv import OnChainMVRV
from .s08_fear_greed import FearAndGreed
from .s09_top3_momentum import Top3Momentum
from .s10_pairs import PairsTrading

# The active strategy set. Number 5 is missing on purpose: News trading was archived (src/strategies/archive/), and the others keep their numbers.
ALL = [TrendFollowing, MeanReversion, VolatilityTargeting, FundingCarry,
       DualMomentum, OnChainMVRV, FearAndGreed, Top3Momentum, PairsTrading]
ARCHIVED = {5: "News trading"}          # number -> name: not active, not imported here, never run


def get(ids=None, include_skipped: bool = False):
    """The strategies to run. An archived strategy is never returned. One that is in the set but switched off (a `skip_reason`; none today)
    is only returned with include_skipped=True."""
    return [cls() for cls in ALL if (ids is None or cls.id in ids) and (include_skipped or not cls.skip_reason)]
