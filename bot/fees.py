"""Kalshi fees, read from the series (fee_type + fee_multiplier).

taker fee = 0.07 * contracts * p * (1 - p) * multiplier     (about 1.75 cents at 50 cents)
'quadratic' series charge makers nothing; 'quadratic_with_maker_fees' charges makers 0.0175.
"""
import math
from dataclasses import dataclass


@dataclass
class FeeSchedule:
    taker_rate: float = 0.07
    maker_rate: float = 0.0

    @classmethod
    def from_series(cls, s):
        mult = float(s.get("fee_multiplier", 1) or 1)
        ftype = s.get("fee_type", "quadratic")
        if ftype == "flat":
            return cls(0.0, 0.0)
        maker = 0.0175 * mult if ftype == "quadratic_with_maker_fees" else 0.0
        return cls(0.07 * mult, maker)

    def per_share(self, p):
        return self.taker_rate * p * (1 - p)

    def taker_fee(self, contracts, p):
        return math.ceil(contracts * self.per_share(p) * 10000 - 1e-9) / 10000

    def maker_fee(self, contracts, p):
        return math.ceil(contracts * self.maker_rate * p * (1 - p) * 10000 - 1e-9) / 10000
