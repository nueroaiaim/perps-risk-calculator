"""
Position-size math for perpetual-futures prop accounts.

Everything here is plain arithmetic with no network calls, so it can be tested and reused on its own.
P&L on a perp is size x price move, so 1 unit moving 1 point is $1.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import List, Optional


@dataclass
class Market:
    symbol: str
    price: float
    max_leverage: float          # the account's leverage cap for this market (e.g. 12x)
    size_step: float = 0.001
    min_size: float = 0.001
    min_notional: float = 10.0


@dataclass
class Account:
    equity: float
    daily_loss_room: Optional[float] = None    # $ left before the daily loss limit
    max_loss_room: Optional[float] = None      # $ left above the max-loss floor


@dataclass
class SizeResult:
    stop_pts: float
    wanted_risk: float           # the $ you asked to risk
    size: float                  # units to order (0 = can't trade this)
    risk: float                  # $ you actually lose at the stop, slippage and fees included
    capped_by_leverage: bool
    max_size: float              # largest size the leverage cap allows
    notional: float
    leverage_used: float
    fees_round_trip: float
    note: str = ""

    @property
    def risk_share(self) -> float:
        return self.risk / self.wanted_risk if self.wanted_risk > 0 else 0.0


def floor_step(x: float, step: float) -> float:
    if step <= 0:
        return x
    n = math.floor(x / step + 1e-9)
    return round(n * step, 10)


def max_size(acc: Account, mkt: Market, lev_use: float = 1.0) -> float:
    """Largest position the leverage cap allows, rounded down to the size step."""
    if mkt.price <= 0 or acc.equity <= 0:
        return 0.0
    return floor_step(acc.equity * mkt.max_leverage * lev_use / mkt.price, mkt.size_step)


def size_for(acc: Account, mkt: Market, stop_pts: float, risk: float, slip_pts: float = 0.0,
             fee_rate: float = 0.0, lev_use: float = 1.0) -> SizeResult:
    """Size so that hitting the stop (plus slip_pts of slippage and fees on both sides) loses about `risk` dollars,
    never more than the leverage cap allows."""
    if stop_pts <= 0:
        raise ValueError("the stop distance must be more than 0 points")
    if risk <= 0:
        raise ValueError("the risk must be more than $0")
    cap = max_size(acc, mkt, lev_use)
    per_unit = stop_pts + slip_pts + 2 * fee_rate * mkt.price      # $ lost per unit at the stop
    want = risk / per_unit
    size = floor_step(min(want, cap), mkt.size_step)
    note = ""
    if size < mkt.min_size or size * mkt.price < mkt.min_notional:
        note = (f"below the market minimum (min size {mkt.min_size:g}, min order ${mkt.min_notional:g})"
                if size > 0 else "no size fits")
        size = 0.0
    fees = 2 * fee_rate * mkt.price * size
    actual = size * (stop_pts + slip_pts) + fees
    capped = want > cap + 1e-12
    notional = size * mkt.price
    return SizeResult(stop_pts, risk, size, actual, capped, cap, notional,
                      notional / acc.equity if acc.equity > 0 else 0.0, fees, note)


def full_risk_min_stop(acc: Account, mkt: Market, risk: float, slip_pts: float = 0.0, fee_rate: float = 0.0,
                       lev_use: float = 1.0) -> float:
    """Smallest stop (points) at which the leverage cap still lets you risk the full amount."""
    cap = max_size(acc, mkt, lev_use)
    if cap <= 0:
        return math.inf
    return max(0.0, risk / cap - slip_pts - 2 * fee_rate * mkt.price)


def risk_from_room(acc: Account, pct: float) -> Optional[float]:
    """pct (e.g. 25 for 25%) of the smaller of the daily-loss room and the max-loss room."""
    rooms = [r for r in (acc.daily_loss_room, acc.max_loss_room) if r is not None]
    if not rooms:
        return None
    return max(0.0, min(rooms)) * pct / 100.0


def room_warnings(acc: Account, risk: float) -> List[str]:
    out = []
    if acc.daily_loss_room is not None and risk >= acc.daily_loss_room:
        out.append(f"a stop-out (${risk:.2f}) would hit your daily loss limit (${acc.daily_loss_room:.2f} left today)")
    if acc.max_loss_room is not None and risk >= acc.max_loss_room:
        out.append(f"a stop-out (${risk:.2f}) would breach your max-loss floor (${acc.max_loss_room:.2f} left)")
    for name, room in (("daily loss", acc.daily_loss_room), ("max loss", acc.max_loss_room)):
        if room is not None and 0 < risk < room and room / risk < 2.0:
            out.append(f"one loss uses {risk / room:.0%} of your {name} room")
    return out


def target_price(entry: float, stop: float, r_multiple: float) -> float:
    return entry + (entry - stop) * r_multiple


def table(acc: Account, mkt: Market, risk: float, stops: List[float], slip_pts: float = 0.0, fee_rate: float = 0.0,
          lev_use: float = 1.0) -> List[SizeResult]:
    return [size_for(acc, mkt, s, risk, slip_pts, fee_rate, lev_use) for s in stops]
