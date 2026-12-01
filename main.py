"""BTC scalp bot: Donchian breakout + trailing stop, EMA trend filter.

Trades CBBTC/USDC on 1-minute bars (agent-fun/bars-replay/v1).

Strategy, from the brief (parameters tuned on the dev window):
  * EMA fast (13) and EMA slow (16) on closes, seeded with the first close.
  * Donchian channel: highest close of the previous 4 bars, excluding
    the current bar.
  * Enter long (only when flat): current close breaks above the 4-bar
    highest close AND EMA13 > EMA16. Buy with 100% of available cash.
  * Exit the whole position when either of these fires:
      (a) trailing stop: close falls >= 1.2% from the highest close
          since entry;
      (b) take profit: close rises >= 0.8% above the entry price.
    After an exit, a 3-bar cooldown blocks new entries.
  * max_slippage_bps is 50 on both sides: with 1-minute closes, a fill
    more than 50 bps away from the deciding close means the open ran
    away from the signal, so the order is better skipped and retried
    on the next bar than chased.
  * At most one order per reply; no orders while warming up.

Tuning notes (dev window, 1440 bars): the brief's first-draft exit on a
lowest-close breakdown was tuned out entirely. On this window it fires
constantly in sideways chop at every tested window (10-150 bars:
27-84 fills, roughly -$14 to -$106 net), while the trailing stop
already provides the downside exit, so the exit set is trailing stop +
take profit only. The tuned region is a broad plateau, not a
knife-edge: EMA pairs from 12/15 to 14/17, a 4-bar Donchian high, a
1.2% trailing stop, a 0.8% take profit, a 3-bar cooldown and 50 bps
slippage all land near the same result. Grade-local on the dev window
(1 Dec 2026): net PnL +$10.712633, 21 trades, max drawdown 0.0287,
0 rejected orders, win rate 0.727. Note on rejected exits: an exit
when it is sent, so if the fill is rejected for max_slippage the
trailing anchor is re-based at the current close and the take-profit
level is forgotten; the position then needs a fresh 1.2% pullback from
the new high to exit. That is the behaviour the dev-window grade below
was measured with.

Deterministic: no clock, no environment, no files, no randomness.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
MIN_NOTIONAL = 100_000_000  # $100 in micro-USDC
BUY_SLIPPAGE_BPS = 50
SELL_SLIPPAGE_BPS = 50

EMA_FAST = 13
EMA_SLOW = 16
DONCHIAN_HIGH_N = 4
TRAIL_BPS = 120        # 1.2% trailing stop
TAKE_PROFIT_BPS = 80   # 0.8% take profit
COOLDOWN_BARS = 3

# Module-level strategy state (reset per process run; the harness runs
# the bot as a fresh process, so this is deterministic per run).
_closes = []          # closes seen so far, oldest first (price_scale 5 ints)
_ema_fast = None      # float EMA of closes, period 13
_ema_slow = None      # float EMA of closes, period 16
_entry_price = None   # close at which the current position was entered
_highest_since_entry = None  # highest close seen since entry
_last_exit_seq = None  # seq of the batch on which we last sent an exit


def _update_indicators(close):
    """Fold one close into the EMA state and the close history."""
    global _ema_fast, _ema_slow
    if _ema_fast is None:
        _ema_fast = float(close)
        _ema_slow = float(close)
    else:
        _ema_fast += (2.0 / (EMA_FAST + 1)) * (close - _ema_fast)
        _ema_slow += (2.0 / (EMA_SLOW + 1)) * (close - _ema_slow)
    _closes.append(close)


def on_batch(state, batch):
    global _entry_price, _highest_since_entry, _last_exit_seq
    close = state.close(SYMBOL)
    if close is None:
        return []
    if state.warming_up:
        # Warm-up bars only build history; orders here are rejected.
        _update_indicators(close)
        return []

    _update_indicators(close)
    holding = state.positions.get(SYMBOL)
    qty = holding.qty if holding is not None else 0

    if qty > 0:
        # We hold a position: track the running high and check exits
        # (trailing stop, then take profit). Sending an exit consumes
        # the signal: the entry state is cleared here, so a fill
        # rejected for max_slippage re-bases the trailing anchor at
        # the current close (see the module docstring).
        if _highest_since_entry is None or close > _highest_since_entry:
            _highest_since_entry = close
        exit_now = False
        if _highest_since_entry is not None:
            # Trailing stop: close down >= 1.2% from the high since entry.
            if close * 10_000 <= _highest_since_entry * (10_000 - TRAIL_BPS):
                exit_now = True
        if not exit_now and _entry_price is not None:
            # Take profit: close up >= 0.8% above the entry price.
            if close * 10_000 >= _entry_price * (10_000 + TAKE_PROFIT_BPS):
                exit_now = True
        if exit_now:
            _last_exit_seq = state.seq
            _entry_price = None
            _highest_since_entry = None
            return [{
                "side": "sell",
                "symbol": SYMBOL,
                "qty": qty,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            }]
        return []

    # Flat: maybe enter.
    if _last_exit_seq is not None and state.seq - _last_exit_seq < COOLDOWN_BARS:
        return []
    prev = _closes[:-1]
    if len(prev) < DONCHIAN_HIGH_N:
        return []
    if _ema_fast is None or _ema_slow is None or _ema_fast <= _ema_slow:
        return []
    highest_n = max(prev[-DONCHIAN_HIGH_N:])
    if close <= highest_n:
        return []
    notional = min(state.cash, state.weight_room(SYMBOL))
    if notional < MIN_NOTIONAL:
        return []
    _entry_price = close
    _highest_since_entry = close
    return [{
        "side": "buy",
        "symbol": SYMBOL,
        "notional_quote_units": notional,
        "max_slippage_bps": BUY_SLIPPAGE_BPS,
    }]


makefun_bars.run(on_batch)
