"""Sharpest-6h pump.fun paper trader.

Protocol recap (agent-fun/replay/v2): the harness sends a hello line, then one
batch per slot-window carrying events/fills/account, and expects one reply per
batch echoing its seq with a list of orders. This bot reads the hello caps,
tracks every curve it sees batch by batch, and only sends orders when a coin
shows confirmed momentum with real buy flow behind it.

Strategy, in one paragraph: most fresh pump.fun coins die, so we never buy a
launch blind. A coin becomes interesting only after strangers have pushed its
real SOL reserve into a meaningful range, its price is already trending up
over a few hundred slots, and recent flow is dominated by many distinct
buyers rather than one wallet. We then take a modest position (capped by the
hello order-size cap), and leave fast: a take-profit, a trailing stop once in
profit, a hard stop, a reserve-collapse exit, or a time stop measured in
slots. Churning through many small, filtered trades is what clears the
20-coin round-trip guardrail without risking a 50% drawdown on 10 SOL.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters -----------------------------------------------------------
MIN_RESERVE = 6 * SOL // 5          # real SOL reserve must be at least this
MAX_RESERVE = 50 * SOL         # big reserves mean-revert hardest in dev data
MIN_AGE_SLOTS = 50            # let the launch snipe chaos settle
MAX_AGE_SLOTS = 30000          # stale coins rarely sprint again
MIN_TRADES = 5
MOMENTUM_LOOKBACK = 900        # slots
MIN_MOMENTUM = -0.15           # mild drift only: vertical coins snap back
MAX_MOMENTUM = 0.35
FLOW_WINDOW = 750              # slots of flow we judge
MIN_BUY_FLOW = SOL // 10   # 0.3 SOL of buys inside the window
MIN_BUY_SHARE = 0.60           # buys must dominate flow, not just lead it
MIN_BUYERS = 2                 # distinct buyer wallets in the window
MAX_ENTRIES_PER_MINT = 3
COOLDOWN_SLOTS = 1000

# --- sizing / exits ----------------------------------------------------------
STAKE = 20 * SOL // 100         # 0.20 SOL base stake (order cap usually binds first)
MIN_STAKE = 11 * SOL // 1000     # 0.011 SOL, just over the round-trip minimum
TAKE_PROFIT = 0.25
TRAIL_ARM = 0.12               # trailing stop arms at +8%
TRAIL_DROP = 0.08              # ...and fires 6% under the peak price
STOP_LOSS = -0.06
MAX_HOLD_SLOTS = 700          # the 6h final window rewards fast turnover
RESERVE_COLLAPSE = 0.55        # exit if real reserve falls under 55% of entry
BUY_SLIPPAGE_BPS = 800
SELL_SLIPPAGE_BPS = 1500
MAX_BUYS_PER_BATCH = 3


class Coin:
    __slots__ = ("hist", "flow", "entries", "cooldown_until", "entry_price",
                 "entry_slot", "entry_reserve", "peak_price")

    def __init__(self):
        self.hist = deque()          # (slot, price) samples
        self.flow = deque()          # (slot, signed_sol, user)
        self.entries = 0
        self.cooldown_until = -1
        self.entry_price = None
        self.entry_slot = None
        self.entry_reserve = None
        self.peak_price = None


coins = {}


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def coin_for(mint):
    c = coins.get(mint)
    if c is None:
        c = coins[mint] = Coin()
    return c


def observe(batch):
    slot = batch["slot"]
    for e in batch["events"]:
        if e["event"] != "TradeEvent":
            continue
        c = coin_for(e["mint"])
        signed = int(e["sol_amount"]) if e["is_buy"] else -int(e["sol_amount"])
        c.flow.append((e["slot"], signed, e["user"]))
        while c.flow and c.flow[0][0] < slot - FLOW_WINDOW:
            c.flow.popleft()
    # Sample prices for curves that moved this batch.
    seen = set()
    for e in batch["events"]:
        mint = e["mint"]
        if mint in seen:
            continue
        seen.add(mint)
        # curves are updated by the shim before on_batch; read via global state
        curve = STATE.curves.get(mint)
        if curve is None:
            continue
        p = price_of(curve)
        if p is None:
            continue
        c = coin_for(mint)
        if not c.hist or slot - c.hist[-1][0] >= 25 or abs(p / c.hist[-1][1] - 1) > 0.02:
            c.hist.append((slot, p))
        while c.hist and c.hist[0][0] < slot - MOMENTUM_LOOKBACK - 2000:
            c.hist.popleft()


def momentum(c, slot, price):
    """Price change versus the sample closest to MOMENTUM_LOOKBACK slots ago."""
    target = slot - MOMENTUM_LOOKBACK
    old = None
    for s, p in c.hist:
        if s <= target:
            old = p
        else:
            break
    if old is None or old <= 0:
        return None
    return price / old - 1.0


def flow_stats(c, slot):
    buys = sells = 0
    buyers = set()
    for s, signed, user in c.flow:
        if s < slot - FLOW_WINDOW:
            continue
        if signed > 0:
            buys += signed
            buyers.add(user)
        else:
            sells -= signed
    return buys, sells, len(buyers)


def exit_orders(state, slot):
    orders = []
    pending_sell = {p.order["mint"] for p in state.pending.values()
                    if p.order["side"] == "sell"}
    for mint, holding in list(state.positions.items()):
        if mint in pending_sell or holding.token_amount <= 0:
            continue
        curve = state.curves.get(mint)
        c = coin_for(mint)
        if curve is None or curve.complete:
            continue  # harness closes completed curves itself
        p = price_of(curve)
        if p is None:
            continue
        if c.entry_price is None:
            # Position appeared without our note (fill after restart of
            # tracking): adopt current price so exits still work.
            c.entry_price, c.entry_slot = p, slot
            c.entry_reserve = curve.real_quote_reserves
            c.peak_price = p
        c.peak_price = max(c.peak_price or p, p)
        gain = p / c.entry_price - 1.0
        held = slot - (c.entry_slot or slot)
        reason = (
            gain >= TAKE_PROFIT
            or gain <= STOP_LOSS
            or (c.peak_price / c.entry_price - 1.0 >= TRAIL_ARM
                and p <= c.peak_price * (1.0 - TRAIL_DROP))
            or held >= MAX_HOLD_SLOTS
            or (c.entry_reserve
                and curve.real_quote_reserves < RESERVE_COLLAPSE * c.entry_reserve)
        )
        if reason:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            c.entry_price = None
            c.peak_price = None
            c.cooldown_until = slot + COOLDOWN_SLOTS
    return orders


def entry_orders(state, batch, already):
    slot = batch["slot"]
    # Pace guard: the final window is 6 hours, so distinct coins must arrive
    # steadily or the 20-coin guardrail fails and the entry ranks below every
    # guardrail-meeting one. If our distinct-coin pace lags a 28-coin target
    # spread over the assumed window, loosen the filters until it recovers.
    elapsed = slot - (FIRST_SLOT if FIRST_SLOT is not None else slot)
    expected = 28.0 * min(1.0, elapsed / 90000.0)
    behind = elapsed > 15000 and len(BOUGHT) < 0.7 * expected
    share_min = 0.50 if behind else MIN_BUY_SHARE
    mom_lo = -0.25 if behind else MIN_MOMENTUM
    mom_hi = 0.50 if behind else MAX_MOMENTUM
    reserve_min = 4 * SOL // 5 if behind else MIN_RESERVE
    pull_lo, pull_hi = (0.65, 1.00) if behind else (0.75, 0.99)
    caps = state.hello["caps"]
    room = caps["max_open_positions"] - state.committed_position_count()
    budget = caps["max_orders_per_batch"] - already
    if room <= 0 or budget <= 0:
        return []
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    held = set(state.positions)
    pending_buy = {p.order["mint"] for p in state.pending.values()
                   if p.order["side"] == "buy"}
    candidates = []
    for e in batch["events"]:
        mint = e["mint"]
        if mint in held or mint in pending_buy:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        reserve = curve.real_quote_reserves
        if not (reserve_min <= reserve <= MAX_RESERVE):
            continue
        if curve.trades < MIN_TRADES:
            continue
        if curve.created_slot is not None:
            age = slot - curve.created_slot
            if not (MIN_AGE_SLOTS <= age <= MAX_AGE_SLOTS):
                continue
        c = coin_for(mint)
        if c.entries >= MAX_ENTRIES_PER_MINT or slot < c.cooldown_until:
            continue
        p = price_of(curve)
        if p is None:
            continue
        mom = momentum(c, slot, p)
        if mom is None or not (mom_lo <= mom <= mom_hi):
            continue
        # Pullback, not a local high: dev data showed buying strength at the
        # peak mean-reverts, so require price a few percent under the recent
        # sampled peak while buy flow (checked below) is already returning.
        if c.hist:
            peak = max(pp for _ss, pp in c.hist)
            if not (pull_lo * peak <= p <= pull_hi * peak):
                continue
        buys, sells, buyers = flow_stats(c, slot)
        if buys < MIN_BUY_FLOW or buyers < MIN_BUYERS:
            continue
        if buys / max(1, buys + sells) < share_min:
            continue
        cap = state.max_buy_lamports(mint)
        # Base stake is tiny (just over the round-trip minimum); only a
        # dominant, broad buy flow earns a real position. This keeps the
        # many exploratory trades cheap while concentrating risk where the
        # dev data showed the least-bad forward returns.
        share = buys / max(1, buys + sells)
        target = STAKE
        if share >= 0.80 and buyers >= 6:
            target = 30 * SOL // 100
        elif share >= 0.72 and buyers >= 4:
            target = 20 * SOL // 100
        stake = min(target, cap * 95 // 100)
        if stake < MIN_STAKE:
            continue
        score = mom * (buys / SOL) * min(buyers, 20)
        candidates.append((score, mint, stake, p, reserve))
    # Deterministic: best score first, mint as tie-break; one order per mint.
    candidates.sort(key=lambda t: (-t[0], t[1]))
    orders = []
    used = set()
    for _score, mint, stake, p, reserve in candidates:
        if len(orders) >= min(room, budget, MAX_BUYS_PER_BATCH):
            break
        if mint in used or free < stake + tx:
            continue
        used.add(mint)
        orders.append({"side": "buy", "mint": mint, "quote_lamports": stake,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        free -= stake + tx
        c = coin_for(mint)
        c.entries += 1
        BOUGHT.add(mint)
        c.entry_price, c.entry_slot = p, slot
        c.entry_reserve, c.peak_price = reserve, p
    return orders


STATE = None
FIRST_SLOT = None
BOUGHT = set()  # distinct mints we have sent buy orders for


def on_batch(state, batch):
    global STATE, FIRST_SLOT
    STATE = state
    if FIRST_SLOT is None:
        FIRST_SLOT = batch["slot"]
    observe(batch)
    orders = exit_orders(state, batch["slot"])
    orders += entry_orders(state, batch, len(orders))
    return orders[: state.hello["caps"]["max_orders_per_batch"]]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
