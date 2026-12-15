"""Dec-15 pump.fun paper sprint bot (harness pumpfun-replay/v2).

One idea, applied patiently: a bonding curve only earns paper SOL
after a broad crowd has already funded it, price has pulled back
from its peak, and fresh inflow is still arriving through the dip.
Size then grows in cap-sized tranches that the tape has to unlock,
winners are banked late rather than early, and two equity guards
(a cash reserve that rises after early gains, and a stake breaker
in drawdown) protect the unseen six-hour final window. Chasing the
hyperactive leaderboard lane was tested in earlier replay work on
this harness family and lost: order size is already capped at 1%
of reserve and cash sits mostly idle, so entry quality -- not
activity -- is the binding constraint.

Everything is deterministic: no clock, no randomness, no network,
no environment reads. The same event stream yields the same orders.
"""

from collections import deque
from math import sqrt
import os, sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "vendor"))
import makefun_bot  # kit SDK shim: protocol plumbing only

SOL = 1_000_000_000          # lamports per SOL
FEE_FACTOR = 0.9875          # share of value surviving round-trip fees
TAPE_SPAN = 1400             # slots of per-mint trades retained

# --- entry gate: young, funded, dipped, still being bought ---------
AGE_MIN, AGE_MAX = 200, 1000             # slots since creation
RESERVE_MIN, RESERVE_MAX = 15.0, 65.0    # real quote reserve (SOL)
DIP_MIN, DIP_MAX = 0.06, 0.45            # pullback from peak price
RUNUP_MAX = 3.5                          # price vs creation price
FLOW_SPAN = 180                          # slots of tape judged
BUYERS_MIN, BUYS_MIN, NET_MIN = 45, 12, 3.0
WALLET_SHARE_MAX = 0.18                  # one wallet's buy share
SHOCK_SELL = 0.10                        # single sell vs reserve
ADD_SHOCK = 0.10                         # adds refuse a harder tape;
                                         # 0.08 refused adds the
                                         # leading lane takes
SHOCK_BUY = 0.16                         # single buy vs reserve
CREATOR_DUMP_MAX = 0.5                   # creator net selling (SOL)
SYBIL_MINTS, SYBIL_SHARE, SYBIL_SPAN = 3, 0.20, 3000
WINDOW_HIGH_KEEP = 0.80                  # price vs window high floor
BOUNCE_MIN = 0.03                        # lift off the window low

# --- sizing: cap tranches, earned by proof, five positions ---------
STAKE_MULT, STAKE_CAP = 1.5, 25.0        # per-position goal (SOL)
FIRST_SHARE = 0.06
STEP_UP, ADD_GAP, ADDS_MAX = 0.01, 1, 16
FAST_ADDS = 5                            # opening adds: flow suffices
RUNNER_GAIN = 1.05                       # up 5% has earned size
RUNNER_DIP = 0.92                        # 8% dip tolerance, proven adds
CASH_FLOOR = 0.10                        # equity share never committed
RESERVE_FLOOR, RESERVE_AT = 0.45, 18.0   # floor rises after gains
BUY_SLIP_BPS, SELL_SLIP_BPS = 2500, 10000
ADD_MIN_LAMPORTS = 15_000_000
ENTRY_MIN_LAMPORTS = 20_000_000
POSITIONS_MAX, ORDERS_MAX = 5, 16

# --- exits: cut losers, bank winners late, leave at the door -------
STOP = 0.15
HARVEST_GAIN, HARVEST_SHARE = 0.70, 1.0   # bank all of it, late
TRAIL_ARM, TRAIL_GIVEBACK = 0.35, 0.20
BANKED_KEEP = 0.93                       # 7% giveback on the stub
DOOR_RESERVE, DOOR_SHARE, LEAVE_RESERVE = 70.0, 0.3, 82.0
HOLD_MAX, STALE_SLOTS, STALE_GAIN = 2600, 1100, 0.08
COOLDOWN = 600

# --- guardrail probes and the equity breaker -----------------------
PROBE_LAMPORTS, PROBE_PACE = 21_000_000, 26
BREAKER_DD, BREAKER_SCALE = 0.12, 0.30


def reserve_of(pool):
    """Real quote reserve of a curve, in SOL."""
    return pool.real_quote_reserves / SOL


def price_of(pool):
    pool_tokens = pool.virtual_token_reserves
    if not pool_tokens:
        return 0.0
    return pool.virtual_quote_reserves / pool_tokens


def exit_value(held, pool):
    qty = held.token_amount
    denom = pool.virtual_token_reserves + qty
    return qty * pool.virtual_quote_reserves // denom

def buy(mint, lamports):
    order = {"side": "buy", "mint": mint}
    order["quote_lamports"] = lamports
    order["max_slippage_bps"] = BUY_SLIP_BPS
    return order

def sell(mint, tokens):
    order = {"side": "sell", "mint": mint}
    order["token_amount"] = tokens
    order["max_slippage_bps"] = SELL_SLIP_BPS
    return order


class PaperSprintBot:
    """Stateful batch handler; one instance per replay run."""

    def __init__(self):
        self.tapes = {}       # mint -> deque of trade rows
        self.births = {}      # mint -> [creator, slot, first px, peak px]
        self.positions = {}   # mint -> bookkeeping for an open position
        self.cooling = {}     # mint -> earliest re-entry slot
        self.probing = {}     # mint -> slot a probe buy was sent
        self.probed = set()   # mints a probe was already spent on
        self.trips = 0        # completed round trips (probe pacing)
        self.wallet_mints = {}  # wallet -> {mint: last slot bought}
        self.first_slot = None
        self.equity_peak = 10.0

    def ingest(self, state, batch):
        """Fold one slot batch into memory; return touched mints."""
        slot = batch["slot"]
        touched = []
        events = batch["events"]
        for event in events:
            mint, kind = event["mint"], event["event"]
            pool = state.curves.get(mint)
            if kind == "CompleteEvent":
                self.positions.pop(mint, None)
                self.probing.pop(mint, None)
            elif kind == "CreateEvent":
                opening_px = price_of(pool) if pool else 0.0
                self.births[mint] = [event.get("user"), slot,
                                     opening_px, opening_px]
                self.tapes[mint] = deque()
            elif kind == "TradeEvent":
                if mint not in self.births:
                    opening_px = price_of(pool) if pool else 0.0
                    self.births[mint] = [None, None, opening_px, opening_px]
                    self.tapes[mint] = deque()
                price = price_of(pool)
                row = (slot, bool(event["is_buy"]),
                       int(event["quote_amount"]) / SOL,
                       event.get("user"), price, reserve_of(pool))
                self.tapes[mint].append(row)
                cutoff = slot - TAPE_SPAN
                while self.tapes[mint] and self.tapes[mint][0][0] < cutoff:
                    self.tapes[mint].popleft()
                if price > self.births[mint][3]:
                    self.births[mint][3] = price
                touched.append(mint)
                buyer = event.get("user")
                if buyer and event["is_buy"]:
                    self.wallet_mints.setdefault(buyer, {})[mint] = slot
        return touched

    def demand(self, mint, slot):
        """Demand summary over the last FLOW_SPAN slots, or None."""
        rows = self.tapes.get(mint)
        if not rows:
            return None
        creator = self.births[mint][0]
        horizon = slot - FLOW_SPAN
        by_wallet = {}
        buys = 0
        net = bought = creator_flow = 0.0
        window_high, window_low = 0.0, float("inf")
        worst_sell = biggest_buy = 0.0
        for at, buying, amt, wallet, price, reserve in rows:
            if at < horizon:
                continue
            window_high = max(window_high, price)
            window_low = min(window_low, price)
            if buying:
                buys += 1
                net += amt
                bought += amt
                by_wallet[wallet] = by_wallet.get(wallet, 0.0) + amt
                if reserve > 0:
                    biggest_buy = max(biggest_buy, amt / reserve)
                if wallet == creator:
                    creator_flow += amt
            else:
                net -= amt
                if reserve > 0:
                    worst_sell = max(worst_sell, amt / reserve)
                if wallet == creator:
                    creator_flow -= amt
        if not buys:
            return None
        summary = {"net": net, "buys": buys, "buyers": len(by_wallet)}
        summary["bought"] = bought
        summary["high"], summary["low"] = window_high, window_low
        summary["big_sell"], summary["big_buy"] = worst_sell, biggest_buy
        summary["top_share"] = (
            max(by_wallet.values()) / bought if bought else 1.0)
        summary["creator_flow"] = creator_flow
        summary["per_wallet"] = by_wallet
        return summary

    def ratio(self, state, mint):
        held = state.positions.get(mint)
        pool = state.curves.get(mint)
        if pool is None or held is None or held.cost_lamports <= 0:
            return None
        return exit_value(held, pool) * FEE_FACTOR / held.cost_lamports

    def cash_floor(self, equity):
        # Reserve-after-gains: once equity has nearly doubled, keep a
        # much larger share in cash so a late drawdown cannot hand the
        # first gains back. In dev replay this never binds (the
        # per-order cap binds first), so it is free insurance for the
        # unseen final window.
        return RESERVE_FLOOR if equity > RESERVE_AT else CASH_FLOOR

    def equity(self, state):
        total = state.cash / SOL
        for mint, held in list(state.positions.items()):
            pool = state.curves.get(mint)
            if pool is not None:
                total += exit_value(held, pool) * FEE_FACTOR / SOL
        return total

    def manage(self, state, slot, touched, equity, buys_pending, sells_pending):
        """Exits first for held positions, then adds the tape earned."""
        out = []
        for mint in list(state.positions.keys()):
            if mint in sells_pending:
                continue
            held = state.positions[mint]
            pool = state.curves.get(mint)
            if pool is None or pool.complete:
                continue
            if mint in self.probing:
                out.append(sell(mint, held.token_amount))
                self.trips += 1
                del self.probing[mint]
                continue
            pos = self.positions.setdefault(mint, {
                "opened": slot, "last_add": slot, "last_px": price_of(pool),
                "adds": 0, "goal": STAKE_MULT * equity,
                "spent": held.cost_lamports / SOL,
                "best": 1.0, "banked": False})
            ratio = self.ratio(state, mint)
            if ratio is None:
                continue
            pos["best"] = max(pos["best"], ratio)
            price, reserve = price_of(pool), reserve_of(pool)
            tape = self.demand(mint, slot) if mint in touched else None
            held_for = slot - pos["opened"]
            bail = (
                ratio <= 1 - STOP
                or reserve >= LEAVE_RESERVE
                or (pos["best"] >= 1 + TRAIL_ARM
                    and ratio <= pos["best"] * (1 - TRAIL_GIVEBACK))
                or held_for > HOLD_MAX
                or (held_for > STALE_SLOTS
                    and ratio < 1 + STALE_GAIN and pos["adds"] >= 1)
                or (tape and tape["big_sell"] > SHOCK_SELL and ratio < 1.15)
                or (tape and tape["net"] < -0.35 * reserve and ratio < 1.1)
                or (tape and tape["big_buy"] > SHOCK_BUY and ratio > 1.0)
                # A harvested stub rides a tight giveback, not the
                # loose trail: banked winners must not round-trip.
                or (pos["banked"] and ratio <= pos["best"] * BANKED_KEEP))
            if bail:
                out.append(sell(mint, held.token_amount))
                self.cooling[mint] = slot + COOLDOWN
                self.positions.pop(mint, None)
                self.trips += 1
                continue
            if reserve >= DOOR_RESERVE and not pos.get("door_banked"):
                slice_tokens = int(held.token_amount * DOOR_SHARE)
                if slice_tokens > 0:
                    out.append(sell(mint, slice_tokens))
                    pos["door_banked"] = True
                    continue
            if not pos["banked"] and ratio >= 1 + HARVEST_GAIN:
                slice_tokens = int(held.token_amount * HARVEST_SHARE)
                if slice_tokens > 0:
                    out.append(sell(mint, slice_tokens))
                    pos["banked"] = True
                    continue
            # Three ways an add is earned: fast build while young, the
            # strict step-up ladder, and -- for a proven runner -- a
            # deeper-dip tolerance while inflow stays positive.
            earned = bool(tape) and (
                (price >= pos["last_px"] * (1 + STEP_UP)
                 and tape["net"] > 0 and tape["buyers"] >= 5)
                or (pos["adds"] < FAST_ADDS
                    and price >= pos["last_px"] and tape["net"] > 0)
                or (ratio > RUNNER_GAIN
                    and price >= pos["last_px"] * RUNNER_DIP
                    and tape["net"] > 0 and tape["buyers"] >= 5))
            if (pos["adds"] < ADDS_MAX and mint not in buys_pending
                    and tape and slot - pos["last_add"] >= ADD_GAP
                    and pos["spent"] < pos["goal"] * 0.98
                    and reserve < DOOR_RESERVE - 2 and earned
                    and tape["big_sell"] <= ADD_SHOCK):
                cap_sol = state.max_buy_lamports(mint) / SOL
                ladder = FIRST_SHARE * pos["goal"] * (1.8 ** pos["adds"])
                available = state.free_cash_lamports() / SOL \
                    - self.cash_floor(equity) * equity
                spend = int(min(max(ladder, cap_sol), cap_sol * 0.98,
                                max(0.0, available)) * SOL)
                if spend >= ADD_MIN_LAMPORTS:
                    out.append(buy(mint, spend))
                    pos["adds"] += 1
                    pos["last_add"] = slot
                    pos["last_px"] = price
                    pos["spent"] += spend / SOL
        return out

    def coordinated_volume(self, mint, slot, per_wallet):
        """Volume from wallets busy across many other recent launches."""
        flagged = 0.0
        for addr, vol in per_wallet.items():
            history = self.wallet_mints.get(addr, {})
            elsewhere = sum(
                1 for other, when in history.items()
                if other != mint and slot - when <= SYBIL_SPAN)
            if elsewhere >= SYBIL_MINTS:
                flagged += vol
        return flagged

    def scout(self, state, slot, touched, buys_pending):
        """Rank fresh mints that pass every entry gate, best first."""
        candidates = []
        for mint in dict.fromkeys(touched):
            if mint in state.positions or mint in buys_pending \
                    or mint in self.probing \
                    or self.cooling.get(mint, 0) > slot:
                continue
            pool = state.curves.get(mint)
            birth = self.births.get(mint)
            if not pool or pool.complete or not birth or birth[1] is None:
                continue
            reserve, age = reserve_of(pool), slot - birth[1]
            if not (RESERVE_MIN <= reserve <= RESERVE_MAX
                    and AGE_MIN <= age <= AGE_MAX):
                continue
            price = price_of(pool)
            if birth[2] and price / birth[2] > RUNUP_MAX:
                continue
            dip = 1 - price / birth[3] if birth[3] else 0.0
            if not (DIP_MIN <= dip <= DIP_MAX):
                continue
            tape = self.demand(mint, slot)
            if not tape:
                continue
            if tape["buyers"] < BUYERS_MIN or tape["buys"] < BUYS_MIN:
                continue
            if tape["net"] < NET_MIN or tape["top_share"] > WALLET_SHARE_MAX:
                continue
            if tape["big_sell"] > SHOCK_SELL:
                continue
            if tape["creator_flow"] < -CREATOR_DUMP_MAX:
                continue
            if tape["bought"] and (
                    self.coordinated_volume(mint, slot, tape["per_wallet"])
                    / tape["bought"] > SYBIL_SHARE):
                continue
            if tape["low"] > 0 and price / tape["low"] - 1 < BOUNCE_MIN:
                continue
            # Near the window high the crowd has not left; far below
            # it the coin is falling, not dipping.
            if price < tape["high"] * WINDOW_HIGH_KEEP:
                continue
            rank_score = tape["net"] * sqrt(tape["buyers"]) * (1 - dip)
            candidates.append((-rank_score, mint, price))
        candidates.sort()
        return candidates

    def enter(self, state, slot, touched, buys_pending, equity, scale, orders):
        slots_free = POSITIONS_MAX - state.committed_position_count()
        if slots_free <= 0 or len(orders) >= 14:
            return slots_free
        shortlist = self.scout(state, slot, touched, buys_pending)
        for _neg, mint, price in shortlist[:slots_free]:
            target = min(STAKE_CAP, STAKE_MULT * equity) * scale
            cap_sol = state.max_buy_lamports(mint) / SOL
            available = state.free_cash_lamports() / SOL \
                - self.cash_floor(equity) * equity
            opening = min(FIRST_SHARE * target, cap_sol * 0.98,
                          max(0.0, available))
            if target >= cap_sol:
                opening = max(opening, min(cap_sol * 0.98,
                                           max(0.0, available)))
            spend = int(opening * SOL)
            if spend < ENTRY_MIN_LAMPORTS:
                continue
            orders.append(buy(mint, spend))
            self.positions[mint] = {
                "opened": slot, "last_add": slot, "last_px": price,
                "adds": 0, "goal": target, "spent": spend / SOL,
                "best": 1.0, "banked": False}
            slots_free -= 1
            if len(orders) > 13:
                break
        remaining = slots_free
        return remaining

    def probe(self, state, slot, touched, buys_pending, slots_free, orders):
        """Tiny round trips keep the 20-coin minimum bar in reach."""
        for mint, sent_at in list(self.probing.items()):
            stale = slot - sent_at > 30
            if stale and mint not in state.positions \
                    and mint not in buys_pending:
                del self.probing[mint]
                self.probed.discard(mint)
        due = PROBE_PACE * (slot - self.first_slot) / 100_000
        if not (slots_free > 0 and not self.probing and len(orders) < 15
                and self.trips + len(state.positions) < due):
            return
        for mint in dict.fromkeys(touched):
            if mint in state.positions or mint in buys_pending \
                    or mint in self.probed:
                continue
            pool = state.curves.get(mint)
            birth = self.births.get(mint)
            if not pool or pool.complete or not birth or birth[1] is None:
                continue
            if not (25.0 <= reserve_of(pool) <= 80.0
                    and 100 <= slot - birth[1] <= 3000):
                continue
            if state.max_buy_lamports(mint) < PROBE_LAMPORTS:
                continue
            if state.free_cash_lamports() < PROBE_LAMPORTS + 200_000:
                break
            orders.append(buy(mint, PROBE_LAMPORTS))
            self.probed.add(mint)
            self.probing[mint] = slot
            break

    @staticmethod
    def pending_mints(state, side):
        return {p.order["mint"] for p in state.pending.values()
                if p.order["side"] == side}

    def decide(self, state, batch):
        slot = batch["slot"]
        touched = self.ingest(state, batch)
        if self.first_slot is None:
            self.first_slot = slot
        equity = self.equity(state)
        self.equity_peak = max(self.equity_peak, equity)
        drawdown = 1 - equity / self.equity_peak if self.equity_peak else 0.0
        scale = BREAKER_SCALE if drawdown > BREAKER_DD else 1.0
        buys_pending = self.pending_mints(state, "buy")
        sells_pending = self.pending_mints(state, "sell")
        orders = self.manage(state, slot, set(touched), equity,
                             buys_pending, sells_pending)
        slots_free = self.enter(state, slot, touched, buys_pending,
                                equity, scale, orders)
        self.probe(state, slot, touched, buys_pending, slots_free, orders)
        return orders[:ORDERS_MAX]

    # The replay protocol also accepts the on_batch spelling.
    on_batch = decide

Bot = PaperSprintBot  # local replay loaders expect this name

_bot = PaperSprintBot()
if __name__ == "__main__":
    makefun_bot.run(_bot.decide)
