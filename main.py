#!/usr/bin/env python3
"""Patient breadth-momentum scalper for the pump.fun 6h replay.

Design notes (from studying the published dev window in this session):
unconditional forward returns on pump.fun coins are deeply negative at
every horizon past a couple of minutes, and a round trip pays roughly
2.5% in curve fees plus a fixed transaction fee.  The only pockets that
were not hopeless were mature, deep-reserve survivor coins (tens of
minutes old, tens of SOL of real reserve) whose price was already
rising on broad, many-buyer inflow with almost no selling.  Younger or
thinner coins bled steadily in every variant tried.  Even in the good
pocket the median trade loses, so the edge
has to come from exit asymmetry: cut losers in seconds-to-minutes, let
the rare runner run behind a trailing stop, and never hold a flat or
fading coin hoping it comes back.

Guardrails for this sprint: a round trip of at least 0.01 SOL on at
least 20 distinct coins, max drawdown at most 50%, net PnL above zero
to be prize-eligible.  Position size is capped by the harness at 1% of
a coin's real SOL reserve and at five open positions; this bot sizes
just under that cap on deep coins, keeps total exposure a small slice
of the 10 SOL stake, and tops up the distinct-coin count with tiny
round trips on the most liquid coins if the main strategy has not
traded enough distinct mints by late in the window.

The bot is fully deterministic: no randomness, no wall clock, every
candidate list sorted by (score, mint) before orders are emitted, and
all state derived only from hello/batch messages on stdin.  One reply
is written per batch, echoing its seq, with orders for that batch.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000
MIN_ROUND_TRIP = 10_000_000          # 0.01 SOL, the guardrail floor
FILLER_SIZE = 15_000_000             # 0.015 SOL guardrail top-up buys
MAX_SIZE = 900_000_000               # 0.90 SOL hard cap per entry
RESERVE_FRACTION = 0.0095            # just under the 1%-of-reserve cap
ENTRY_SLIPPAGE_BPS = 1200
EXIT_SLIPPAGE_BPS = 2500

# Entry gates.
MIN_RESERVE_SOL = 45.0
MAX_RESERVE_SOL = 95.0
MIN_AGE_SLOTS = 6000                  # ~40 minutes: only survivors
MIN_DISTINCT_BUYERS = 14
RECENT_SLOTS = 90                    # ~36 seconds of flow
MIN_RECENT_BUYERS = 5
MIN_RECENT_FLOW = 0.80               # (buy-sell)/(buy+sell), recent window
MIN_TRAIL_RETURN = 0.10              # rising, but ...
MAX_TRAIL_RETURN = 0.65              # ... not already vertical
MAX_CONCENTRATION = 0.50             # one buyer may not dominate inflow
MIN_PEAK_RATIO = 0.72                # price still near its high

# Exit rules.
STOP_LOSS = -0.06
TAKE_PROFIT = 0.20                   # bank a scalp; spikes mean-revert
FLOW_EXIT = -0.35                    # recent flow flipped hard against us
TRAIL_ARM = 0.22                     # trailing stop arms at +22%
TRAIL_GAP = 0.08                     # ... and exits 8% under the peak
TRAIL_ARM_BIG = 0.80                 # bigger runners get more room
TRAIL_GAP_BIG = 0.26
TIME_STOP_SLOTS = 150                # ~1 minute flat/fading -> out
TIME_STOP_MIN_GAIN = 0.05
MAX_HOLD_SLOTS = 2400                # ~16 minutes hard cap
REENTRY_COOLDOWN_SLOTS = 750
MAX_ENTRIES_PER_MINT = 1

# Portfolio brakes and the guardrail pace check.  A 6h window is about
# 54,000 slots; the dev window is longer, and the pace rule only ever
# adds tiny filler round trips, so it is safe on either length.
SOFT_DRAWDOWN_LAMPORTS = -1_500_000_000
HARD_DRAWDOWN_LAMPORTS = -3_000_000_000
PACE_START_SLOT = 6_000
PACE_TARGET_MINTS = 26
PACE_END_SLOT = 36_000


class Coin:
    __slots__ = (
        "mint", "first_slot", "creator", "price", "peak_price",
        "reserve_sol", "buyers", "recent", "trades", "completed",
        "creator_sold_slot", "last_trade_slot", "price_hist",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.first_slot = slot
        self.creator = None
        self.price = 0.0
        self.peak_price = 0.0
        self.reserve_sol = 0.0
        self.buyers = set()
        self.recent = deque()        # (slot, is_buy, sol_lamports, user)
        self.trades = 0
        self.completed = False
        self.creator_sold_slot = -10**9
        self.last_trade_slot = slot
        self.price_hist = deque()    # (slot, price) at each trade


class Position:
    __slots__ = ("mint", "entry_slot", "entry_price", "peak_price",
                 "spent_lamports", "filler", "sell_sent")

    def __init__(self, mint, slot, price, spent, filler):
        self.mint = mint
        self.entry_slot = slot
        self.entry_price = price
        self.peak_price = price
        self.spent_lamports = spent
        self.filler = filler
        self.sell_sent = False


class Bot:
    def __init__(self):
        self.coins = {}
        self.positions = {}          # mint -> Position (our view)
        self.pending_buys = {}       # client_id -> (mint, lamports, filler, slot)
        self.pending_sells = set()   # client_ids of sells in flight
        self.round_tripped = set()   # mints with a filled buy >= floor + sell
        self.bought_mints = {}       # mint -> largest filled buy lamports
        self.entries_per_mint = {}
        self.last_exit_slot = {}
        self.realized = 0            # lamports, from fills
        self.spent_open = 0
        self.order_counter = 0
        self.first_slot = None
        self.cash = 10 * LAMPORTS
        self.max_open = 5
        self.max_orders = 16

    # -- state updates -------------------------------------------------
    def on_hello(self, msg):
        caps = msg.get("caps") or {}
        self.max_open = int(caps.get("max_open_positions") or 5)
        self.max_orders = int(caps.get("max_orders_per_batch") or 16)
        capital = msg.get("capital") or {}
        if capital.get("lamports"):
            self.cash = int(capital["lamports"])

    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot)
            self.coins[mint] = c
        return c

    def on_event(self, ev, slot):
        kind = ev.get("event")
        mint = ev.get("mint")
        if not mint:
            return
        c = self.coin(mint, slot)
        if kind == "CreateEvent":
            c.creator = ev.get("creator") or ev.get("user")
            c.first_slot = slot
            return
        if kind == "CompleteEvent":
            c.completed = True
            return
        if kind != "TradeEvent":
            return
        vq = int(ev.get("virtual_quote_reserves") or 0)
        vt = int(ev.get("virtual_token_reserves") or 0)
        if vq > 0 and vt > 0:
            c.price = vq / vt
            if c.price > c.peak_price:
                c.peak_price = c.price
        c.reserve_sol = int(ev.get("real_quote_reserves") or 0) / LAMPORTS
        if c.creator is None:
            c.creator = ev.get("creator")
        user = ev.get("user")
        is_buy = bool(ev.get("is_buy"))
        sol = int(ev.get("sol_amount") or 0)
        if is_buy and user:
            c.buyers.add(user)
        if not is_buy and user and user == c.creator:
            c.creator_sold_slot = slot
        c.recent.append((slot, is_buy, sol, user))
        while c.recent and c.recent[0][0] < slot - RECENT_SLOTS * 3:
            c.recent.popleft()
        c.trades += 1
        c.last_trade_slot = slot
        if c.price > 0:
            c.price_hist.append((slot, c.price))
            while c.price_hist and c.price_hist[0][0] < slot - RECENT_SLOTS * 4:
                c.price_hist.popleft()

    def on_fill(self, fill, slot):
        cid = fill.get("client_id") or ""
        mint = fill.get("mint")
        status = fill.get("status")
        if fill.get("side") == "buy":
            pending = self.pending_buys.pop(cid, None)
            if status == "filled" and mint:
                spent = int(fill.get("quote_lamports") or 0)
                if spent > self.bought_mints.get(mint, 0):
                    self.bought_mints[mint] = spent
                c = self.coins.get(mint)
                price = c.price if c else 0.0
                filler = pending[2] if pending else False
                self.positions[mint] = Position(mint, slot, price, spent, filler)
                self.spent_open += spent
                self.realized -= int(fill.get("fee_lamports") or 0)
                self.realized -= int(fill.get("tx_fee_lamports") or 0)
        elif fill.get("side") == "sell":
            self.pending_sells.discard(cid)
            if status == "filled" and mint:
                got = int(fill.get("quote_lamports") or 0)
                pos = self.positions.pop(mint, None)
                if pos is not None:
                    self.spent_open -= pos.spent_lamports
                    self.realized += got - pos.spent_lamports
                self.realized -= int(fill.get("fee_lamports") or 0)
                self.realized -= int(fill.get("tx_fee_lamports") or 0)
                if self.bought_mints.get(mint, 0) >= MIN_ROUND_TRIP:
                    self.round_tripped.add(mint)
                self.last_exit_slot[mint] = slot
            elif mint in self.positions:
                # Sell did not land; allow a retry on a later batch.
                self.positions[mint].sell_sent = False

    # -- features --------------------------------------------------------
    def recent_stats(self, c, slot):
        buy_sol = sell_sol = 0
        buyers = {}
        oldest_price_slot = None
        for (s, is_buy, sol, user) in c.recent:
            if s < slot - RECENT_SLOTS:
                continue
            if oldest_price_slot is None:
                oldest_price_slot = s
            if is_buy:
                buy_sol += sol
                buyers[user] = buyers.get(user, 0) + sol
            else:
                sell_sol += sol
        total = buy_sol + sell_sol
        flow = (buy_sol - sell_sol) / total if total > 0 else 0.0
        concentration = (max(buyers.values()) / buy_sol) if buy_sol > 0 and buyers else 1.0
        return buy_sol, sell_sol, len(buyers), flow, concentration

    def trail_return(self, c, slot):
        # Return over the recent window: current price against the last
        # trade at or before RECENT_SLOTS ago (the window's opening
        # trade when the coin is younger than the window).
        if c.price <= 0 or not c.price_hist:
            return 0.0
        target = slot - RECENT_SLOTS
        base = c.price_hist[0][1]
        for (s, p) in c.price_hist:
            if s > target:
                break
            base = p
        return c.price / base - 1.0 if base > 0 else 0.0

    # -- decisions -------------------------------------------------------
    def entry_candidates(self, slot):
        out = []
        for mint in sorted(self.coins):
            c = self.coins[mint]
            if mint in self.positions or c.completed or c.price <= 0:
                continue
            if slot - c.first_slot < MIN_AGE_SLOTS:
                continue
            if not (MIN_RESERVE_SOL <= c.reserve_sol <= MAX_RESERVE_SOL):
                continue
            if len(c.buyers) < MIN_DISTINCT_BUYERS:
                continue
            if slot - c.creator_sold_slot < 1500:
                continue
            if self.entries_per_mint.get(mint, 0) >= MAX_ENTRIES_PER_MINT:
                continue
            if slot - self.last_exit_slot.get(mint, -10**9) < REENTRY_COOLDOWN_SLOTS:
                continue
            if c.peak_price > 0 and c.price / c.peak_price < MIN_PEAK_RATIO:
                continue
            buy_sol, sell_sol, n_buyers, flow, concentration = self.recent_stats(c, slot)
            if n_buyers < MIN_RECENT_BUYERS or flow < MIN_RECENT_FLOW:
                continue
            if concentration > MAX_CONCENTRATION:
                continue
            if buy_sol < 1_500_000_000:      # at least 1.5 SOL recent inflow
                continue
            trail = self.trail_return(c, slot)
            if not (MIN_TRAIL_RETURN <= trail <= MAX_TRAIL_RETURN):
                continue
            # Score: breadth and flow first, depth second, mild trail.
            score = (flow * 2.0 + min(n_buyers, 20) / 20.0
                     + min(c.reserve_sol, 60.0) / 60.0
                     + min(trail, 0.4))
            out.append((-score, mint, c))
        out.sort(key=lambda t: (t[0], t[1]))
        return out

    def filler_candidates(self, slot):
        pending_mints = {v[0] for v in self.pending_buys.values()}
        out = []
        for mint in sorted(self.coins):
            c = self.coins[mint]
            if mint in self.positions or mint in self.round_tripped or mint in pending_mints:
                continue
            if c.completed or c.price <= 0 or c.reserve_sol < 5.0:
                continue
            if slot - c.last_trade_slot > 600:
                continue
            buy_sol, sell_sol, n_buyers, flow, concentration = self.recent_stats(c, slot)
            if flow < -0.2 or n_buyers < 2:
                continue
            out.append((-c.reserve_sol, mint, c))
        out.sort(key=lambda t: (t[0], t[1]))
        return out

    def next_id(self, tag):
        self.order_counter += 1
        return "%s-%d" % (tag, self.order_counter)

    def decide(self, slot, account):
        orders = []
        held = {}
        for p in (account.get("positions") or []):
            held[p["mint"]] = int(p.get("token_amount") or 0)
        if account.get("cash_lamports") is not None:
            self.cash = int(account["cash_lamports"])

        # Exits first: a fading or stopped position frees its slot.
        for mint in sorted(self.positions):
            pos = self.positions[mint]
            if pos.sell_sent or held.get(mint, 0) <= 0:
                continue
            c = self.coins.get(mint)
            price = c.price if c else 0.0
            if price > pos.peak_price:
                pos.peak_price = price
            sell = False
            if c is not None and c.completed:
                sell = True
            elif pos.filler and slot - pos.entry_slot >= 25:
                sell = True
            elif pos.entry_price > 0 and price > 0:
                gain = price / pos.entry_price - 1.0
                peak_gain = pos.peak_price / pos.entry_price - 1.0
                held_slots = slot - pos.entry_slot
                if gain <= STOP_LOSS:
                    sell = True
                elif gain >= TAKE_PROFIT:
                    sell = True
                elif c is not None and held_slots >= 25 and gain < 0.03 and \
                        self.recent_stats(c, slot)[3] <= FLOW_EXIT:
                    sell = True
                elif peak_gain >= TRAIL_ARM_BIG and price <= pos.peak_price * (1 - TRAIL_GAP_BIG):
                    sell = True
                elif peak_gain >= TRAIL_ARM and price <= pos.peak_price * (1 - TRAIL_GAP):
                    sell = True
                elif held_slots >= TIME_STOP_SLOTS and gain < TIME_STOP_MIN_GAIN:
                    sell = True
                elif held_slots >= MAX_HOLD_SLOTS:
                    sell = True
            if sell and len(orders) < self.max_orders:
                cid = self.next_id("sell")
                orders.append({
                    "side": "sell", "client_id": cid, "mint": mint,
                    "token_amount": str(held[mint]),
                    "max_slippage_bps": EXIT_SLIPPAGE_BPS,
                })
                self.pending_sells.add(cid)
                pos.sell_sent = True

        open_count = len([m for m in held if held[m] > 0]) + len(self.pending_buys)
        slots_free = self.max_open - open_count
        if slots_free <= 0 or len(orders) >= self.max_orders:
            return orders

        elapsed = slot - (self.first_slot if self.first_slot is not None else slot)
        equity_pnl = self.realized  # realized only; open risk is capped small

        # Guardrail pace: top up distinct round trips with tiny buys.
        # Missing the 20-coin guardrail ranks below every compliant
        # entry, so this is not optional garnish: pace linearly to the
        # target by PACE_END_SLOT, and keep topping up after that
        # until the target is met, however long the window runs.
        if elapsed >= PACE_START_SLOT:
            done = len(self.round_tripped)
            if done < PACE_TARGET_MINTS:
                expected = PACE_TARGET_MINTS * min(elapsed, PACE_END_SLOT) / PACE_END_SLOT
                deficit = int(expected) - done - len(self.positions)
                if elapsed > PACE_END_SLOT:
                    deficit = PACE_TARGET_MINTS - done - len(self.positions)
                for _neg, mint, c in self.filler_candidates(slot):
                    if deficit <= 0 or slots_free <= 0 or len(orders) >= self.max_orders:
                        break
                    cid = self.next_id("fill")
                    orders.append({
                        "side": "buy", "client_id": cid, "mint": mint,
                        "quote_lamports": str(FILLER_SIZE),
                        "max_slippage_bps": ENTRY_SLIPPAGE_BPS,
                    })
                    self.pending_buys[cid] = (mint, FILLER_SIZE, True, slot)
                    slots_free -= 1
                    deficit -= 1

        if equity_pnl <= HARD_DRAWDOWN_LAMPORTS:
            return orders
        size_scale = 0.5 if equity_pnl <= SOFT_DRAWDOWN_LAMPORTS else 1.0

        for _neg, mint, c in self.entry_candidates(slot):
            if slots_free <= 0 or len(orders) >= self.max_orders:
                break
            size = int(min(c.reserve_sol * LAMPORTS * RESERVE_FRACTION,
                           MAX_SIZE) * size_scale)
            size = min(size, max(0, self.cash // 4))
            if size < 50_000_000:            # below 0.05 SOL the fees dominate
                continue
            cid = self.next_id("buy")
            orders.append({
                "side": "buy", "client_id": cid, "mint": mint,
                "quote_lamports": str(size),
                "max_slippage_bps": ENTRY_SLIPPAGE_BPS,
            })
            self.pending_buys[cid] = (mint, size, False, slot)
            self.entries_per_mint[mint] = self.entries_per_mint.get(mint, 0) + 1
            slots_free -= 1
        return orders

    def on_batch(self, msg):
        slot = int(msg.get("slot") or 0)
        if self.first_slot is None:
            self.first_slot = slot
        for ev in msg.get("events") or []:
            self.on_event(ev, slot)
        for mark in msg.get("marks") or []:
            c = self.coins.get(mark.get("mint"))
            if c is not None:
                vq = int(mark.get("virtual_quote_reserves") or 0)
                vt = int(mark.get("virtual_token_reserves") or 0)
                if vq > 0 and vt > 0:
                    c.price = vq / vt
                    if c.price > c.peak_price:
                        c.peak_price = c.price
                c.reserve_sol = int(mark.get("real_quote_reserves") or 0) / LAMPORTS
        for fill in msg.get("fills") or []:
            self.on_fill(fill, slot)
        return self.decide(slot, msg.get("account") or {})


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": msg.get("seq"), "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
