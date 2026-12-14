"""Selective Pump.fun paper-trading bot for the Dec 14 6H Paper Sprint.

Selection is the bottleneck on Pump.fun: most fresh coins die.  So the
main sleeve only buys a coin in its first 40 slots when the early flow
already looks like a crowd, not a trap -- at least six distinct buyers,
no sells yet, a modest creator buy that has not been sold, no single
buyer dominating flow, real reserves already 1.5-25 SOL, and price still
within 1.3x of launch.  Stakes stay tiny (at most 0.04 SOL, and at most
95% of the harness size cap of 1% of real reserves).

Exits are mechanical and quick: -6% stop, +30% take profit, an 8%
trailing stop once the peak is +20%, an immediate exit if the creator
sells, a 40-slot stale exit, and a 250-slot time stop.  Then flat.

The 20-coin round-trip guardrail is protected by a minimum-stake filler
sleeve that only unlocks when the traded-coin count falls behind pace;
it exists to keep the entry qualifying, not to make money.

Deterministic: no network, no clock, no randomness.  Standard library
only; the wire protocol lives in vendor/makefun_bot.py (kit SDK).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- main sleeve (tier A) -------------------------------------------------
A_MAX_AGE = 40            # slots since creation
A_MIN_BUYERS = 6          # distinct buyers
A_REAL_MIN = 1.5          # SOL of real quote reserves
A_REAL_MAX = 25.0
A_PRICE_MAX = 1.30        # multiple of launch price
A_CREATOR_MAX = 1.5       # SOL bought by the creator
A_TOP_SHARE_MAX = 0.45    # largest buyer share of buy flow
A_STAKE_MAX = 40_000_000  # 0.04 SOL

# --- filler sleeves (guardrail pace only) ---------------------------------
PACE_COINS = 22           # target distinct coins (bar is 20)
PACE_SLOTS = 45_000       # slots over which that pace is spread
B_MAX_AGE, B_MIN_BUYERS, B_MAX_SELLS = 120, 5, 1
B_REAL_MIN, B_STAKE_MAX = 1.2, 12_000_000
C_MAX_AGE, C_MIN_BUYERS = 400, 3
C_REAL_MIN, C_STAKE_MAX, C_BEHIND = 1.1, 11_000_000, 6

STAKE_MIN = 11_000_000    # above the 0.01 SOL round-trip bar
CAP_FRACTION = 95         # percent of the size cap we are willing to use

# --- exits -----------------------------------------------------------------
STOP = 0.06
TAKE_PROFIT = 0.30
TRAIL_ARM = 0.20
TRAIL = 0.08
STALE_SLOTS = 40
MAX_HOLD_SLOTS = 250

BUY_SLIPPAGE_BPS = 2_000   # do not chase a pumped fill
SELL_SLIPPAGE_BPS = 10_000  # exits must fill

TRACK_UNTIL_AGE = 450     # stop bookkeeping on old, unheld coins


class Coin:
    """Early-flow bookkeeping for one mint."""

    __slots__ = ("created", "creator", "launch_price", "buyers", "per_user",
                 "buy_sol", "sells", "creator_buy", "creator_sold", "last_trade")

    def __init__(self, slot, creator, launch_price):
        self.created = slot
        self.creator = creator
        self.launch_price = launch_price
        self.buyers = set()
        self.per_user = {}
        self.buy_sol = 0.0
        self.sells = 0
        self.creator_buy = 0.0
        self.creator_sold = False
        self.last_trade = slot


coins = {}          # mint -> Coin
held = {}           # mint -> [entry_price, entry_slot, peak_price]
selling = set()     # mints with a sell order in flight
attempted = set()   # mints we have ordered a buy on (never rebuy)
round_tripped = set()
first_slot = None


def _price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def _ingest(state, batch):
    """Fold this batch's fills and events into our own bookkeeping.

    Returns the mints touched by events, in event order.
    """
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    for fill in batch["fills"]:
        mint, side, status = fill["mint"], fill["side"], fill["status"]
        if side == "buy" and status != "filled":
            attempted.discard(mint)  # a refused buy frees the coin
            held.pop(mint, None)
        elif side == "sell":
            selling.discard(mint)
            if status == "filled":
                round_tripped.add(mint)
                held.pop(mint, None)
    touched = []
    seen = set()
    for event in batch["events"]:
        mint = event["mint"]
        if mint not in seen:
            seen.add(mint)
            touched.append(mint)
        kind = event["event"]
        if kind == "CreateEvent":
            vt = int(event["virtual_token_reserves"])
            vq = int(event["virtual_quote_reserves"])
            coins[mint] = Coin(slot, event.get("creator"), vq / vt if vt else 0.0)
        elif kind == "TradeEvent":
            coin = coins.get(mint)
            if coin is None:
                continue
            user = event.get("user")
            if not event["is_buy"] and user == coin.creator:
                coin.creator_sold = True
            if slot - coin.created > TRACK_UNTIL_AGE and mint not in held:
                continue
            coin.last_trade = slot
            amount = int(event["sol_amount"]) / SOL
            if event["is_buy"]:
                coin.buyers.add(user)
                coin.per_user[user] = coin.per_user.get(user, 0.0) + amount
                coin.buy_sol += amount
                if user == coin.creator:
                    coin.creator_buy += amount
            else:
                coin.sells += 1
    return touched


def _exit_orders(state, slot, budget):
    orders = []
    for mint in list(held):
        if len(orders) >= budget:
            break
        position = state.positions.get(mint)
        coin = coins.get(mint)
        if position is None or coin is None or mint in selling:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue  # the harness closes completed curves itself
        price = _price(curve)
        entry_price, entry_slot, peak = held[mint]
        if price <= 0 or entry_price <= 0:
            continue
        peak = max(peak, price)
        held[mint][2] = peak
        gain = price / entry_price - 1.0
        age = slot - entry_slot
        leave = (
            gain <= -STOP
            or gain >= TAKE_PROFIT
            or (peak / entry_price - 1.0 >= TRAIL_ARM and price <= peak * (1.0 - TRAIL))
            or (coin.creator_sold and age > 2)
            or age >= MAX_HOLD_SLOTS
            or (age >= STALE_SLOTS and slot - coin.last_trade >= STALE_SLOTS)
        )
        if leave:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": position.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            selling.add(mint)
    return orders


def _behind_pace(state, slot):
    elapsed = slot - (first_slot if first_slot is not None else slot)
    needed = PACE_COINS * min(elapsed / PACE_SLOTS, 1.0)
    pending_buys = {p.order["mint"] for p in state.pending.values()
                    if p.order["side"] == "buy"}
    done_or_open = len(round_tripped | set(state.positions) | pending_buys)
    return needed - done_or_open


def _stake(state, mint, stake_max):
    cap = state.max_buy_lamports(mint)
    return min(cap * CAP_FRACTION // 100, stake_max)


def _entry_orders(state, slot, touched, budget, slots_free):
    orders = []
    behind = _behind_pace(state, slot)
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    for mint in touched:
        if len(orders) >= budget or slots_free <= 0:
            break
        if mint in attempted or mint in held or mint in state.positions:
            continue
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if coin is None or curve is None or curve.complete or coin.creator_sold:
            continue
        age = slot - coin.created
        real = curve.real_quote_reserves / SOL
        price = _price(curve)
        stake = None
        if (age <= A_MAX_AGE and len(coin.buyers) >= A_MIN_BUYERS and coin.sells == 0
                and A_REAL_MIN <= real <= A_REAL_MAX
                and coin.launch_price > 0 and price <= coin.launch_price * A_PRICE_MAX
                and coin.creator_buy <= A_CREATOR_MAX and coin.buy_sol > 0
                and max(coin.per_user.values()) <= coin.buy_sol * A_TOP_SHARE_MAX):
            stake = _stake(state, mint, A_STAKE_MAX)
        elif (behind > 1 and age <= B_MAX_AGE and len(coin.buyers) >= B_MIN_BUYERS
                and coin.sells <= B_MAX_SELLS and real >= B_REAL_MIN):
            stake = _stake(state, mint, B_STAKE_MAX)
        elif (behind > C_BEHIND and age <= C_MAX_AGE
                and len(coin.buyers) >= C_MIN_BUYERS and real >= C_REAL_MIN):
            stake = _stake(state, mint, C_STAKE_MAX)
        if stake is None or stake < STAKE_MIN or free < stake + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": stake,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        attempted.add(mint)
        held[mint] = [price, slot, price]
        free -= stake + tx
        slots_free -= 1
    return orders


def on_batch(state, batch):
    touched = _ingest(state, batch)
    slot = batch["slot"]
    caps = state.hello["caps"]
    orders = _exit_orders(state, slot, caps["max_orders_per_batch"])
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    # Buys ordered this batch are not pending yet; exits do not free a slot
    # until they fill, so entries only use genuinely free position slots.
    orders += _entry_orders(state, slot, touched,
                            caps["max_orders_per_batch"] - len(orders), slots_free)
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
