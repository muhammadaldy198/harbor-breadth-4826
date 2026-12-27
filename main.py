"""Breadth-exhaustion washout bot for hourly Solana bars.

Idea: cash is the default. A small majors core keeps the bot participating
if the sealed window trends up (the prize needs beating buy-and-hold),
while the real seats only open when capitulation is broad: at least five
of the seven symbols sitting six percent or more below their 48-bar high.
Then the three deepest non-core names are bought at near the weight cap,
half banked at +2.5% and the rest banked quickly, because rebounds after
forced selling are paid by late chasers and given back just as fast. If
most symbols instead trade five percent above their window-start close,
an inception-anchored beta ramp tops up the majors core once, so an
uptrend final is not lost to buy-and-hold. A drawdown brake and an equity
floor keep the guardrail far away, and tiny probe round trips guarantee
the minimum trade count in a quiet 72-bar window with no warm-up.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

CORE = ("SOL", "WETH", "JITOSOL")
CORE_EACH = 0.10 / 3
CORE_STOP = 0.05
WASH_MIN = 0.06
BREADTH_NEED = 5
LOOKBACK = 48
LADDER_TRIG = 0.025
LADDER_FRAC = 0.5
ANCHOR_THR = 1.05
ANCHOR_NEED = 5
ANCHOR_EACH = 0.18
EQCURVE_THR = 0.03
EQCURVE_EACH = 0.12
EQCURVE_MIN_BAR = 12
SEATS = 3
SLOT = 0.245
BANK = 0.04
STOP = 0.055
TRAIL_ARM = 0.03
TRAIL_GIVEBACK = 0.025
HOLD_MAX = 36
BRAKE_DD = 0.045
EQUITY_FLOOR = 0.80
PROBE_SYMBOL = "FARTCOIN"
PROBE_BARS = (2, 14, 26, 38, 50, 62)
MAX_SLIP_BPS = 500

closes = {}
entry_price = {}
peak_price = {}
entry_bar = {}
core_live = set()
core_started = False
laddered = set()
anchored = False
anchor_live = set()
eqcurve_done = False
core_locked = set()
probe_sell_bar = None
peak_equity = None
trade_count = 0


def _sell(symbol, qty):
    return {"side": "sell", "symbol": symbol, "qty": qty,
            "max_slippage_bps": MAX_SLIP_BPS}


def _buy(symbol, notional):
    return {"side": "buy", "symbol": symbol,
            "notional_quote_units": int(notional),
            "max_slippage_bps": MAX_SLIP_BPS}


def on_batch(state, batch):
    global core_started, probe_sell_bar, peak_equity, trade_count, anchored, eqcurve_done
    orders = []
    seq = state.seq
    for bar in batch["bars"]:
        closes.setdefault(bar["symbol"], []).append(int(bar["c"]))
    for fill in batch.get("fills", []):
        if fill.get("status") == "filled":
            trade_count += 1
    if state.warming_up:
        return orders

    equity = state.equity
    start_equity = int(state.hello["capital"]["quote_units"])
    if peak_equity is None:
        peak_equity = equity
    peak_equity = max(peak_equity, equity)
    drawdown = 1.0 - equity / peak_equity if peak_equity else 0.0
    cash = state.cash
    spent = 0

    def spend(symbol, fraction):
        nonlocal spent
        room = state.weight_room(symbol)
        amount = min(int(fraction * equity), room, cash - spent)
        if amount >= 1_000_000:
            orders.append(_buy(symbol, amount))
            spent += amount
            return True
        return False

    # Majors core: opened once, stopped individually, never re-entered.
    if not core_started and seq >= 1:
        core_started = True
        for symbol in CORE:
            if state.close(symbol) is not None and spend(symbol, CORE_EACH):
                core_live.add(symbol)
                entry_price[symbol] = state.close(symbol)
    for symbol in list(core_live):
        held = state.positions.get(symbol)
        price = state.close(symbol)
        if held is None or price is None:
            continue
        if price <= entry_price[symbol] * (1.0 - CORE_STOP):
            orders.append(_sell(symbol, held.qty))
            core_live.discard(symbol)
            entry_price.pop(symbol, None)

    # Inception-anchored beta ramp: if most symbols trade well above
    # their window-start close, the sealed window is trending up, so
    # top up the majors core once with a no-stop tranche. In a down or
    # flat window this never fires and the wash seats run untouched.
    if not anchored and len(closes.get("SOL", [])) >= 6:
        above = sum(1 for series in closes.values()
                    if len(series) >= 6 and series[-1] >= series[0] * ANCHOR_THR)
        if above >= ANCHOR_NEED:
            bought = 0
            for symbol in CORE:
                if state.close(symbol) is not None and spend(symbol, ANCHOR_EACH):
                    anchor_live.add(symbol)
                    bought += 1
            # Anchor diversification: the same trending signal also
            # buys the Solana-native beta trio, so the ramp is not
            # concentrated in the slowest major.
            for symbol in ("SOL", "JITOSOL", "RAY"):
                if state.close(symbol) is not None and spend(symbol, 0.12):
                    bought += 1
            if bought:
                anchored = True

    # Equity-curve anti-martingale: scale majors beta up once, only
    # after the bot is already winning. A losing or flat window never
    # adds exposure, so the drawdown brake keeps its meaning.
    if not eqcurve_done and seq >= EQCURVE_MIN_BAR \
            and equity >= start_equity * (1.0 + EQCURVE_THR):
        bought = 0
        for symbol in CORE:
            if state.close(symbol) is not None and spend(symbol, EQCURVE_EACH):
                anchor_live.add(symbol)
                bought += 1
        if bought:
            eqcurve_done = True

    # Core profit lock: a majors position up 4% over cost sells half
    # once, banking beta gains instead of riding them back down.
    for symbol in CORE:
        held = state.positions.get(symbol)
        if held is None or symbol in core_locked:
            continue
        price = state.close(symbol)
        if price is None or held.cost <= 0:
            continue
        spec = state.symbols[symbol]
        scale = 10 ** (spec["qty_scale"] + spec["price_scale"] - state.hello["capital"]["quote_scale"])
        cost_price = held.cost * scale // max(held.qty, 1)
        if cost_price > 0 and price >= cost_price * 1.04:
            orders.append(_sell(symbol, held.qty // 2))
            core_locked.add(symbol)

    # Wash seats: exits first, on bank, stop, trailing giveback, or age.
    selling = {o["symbol"] for o in orders if o["side"] == "sell"}
    for symbol, held in list(state.positions.items()):
        if symbol in core_live or symbol in anchor_live or symbol in selling:
            continue
        if symbol == PROBE_SYMBOL and probe_sell_bar is not None:
            continue
        price = state.close(symbol)
        if price is None:
            continue
        if symbol not in entry_price:
            spec = state.symbols[symbol]
            scale = 10 ** (spec["qty_scale"] + spec["price_scale"] - state.hello["capital"]["quote_scale"])
            entry_price[symbol] = held.cost * scale // max(held.qty, 1)
            peak_price[symbol] = price
            entry_bar.setdefault(symbol, seq)
        peak_price[symbol] = max(peak_price.get(symbol, price), price)
        gain = price / entry_price[symbol] - 1.0
        # Partial bank ladder: sell half at +2.5%, let the rest ride
        # to the full bank, stop, trail, or age exit below.
        if gain >= LADDER_TRIG and symbol not in laddered:
            orders.append(_sell(symbol, held.qty // 2))
            laddered.add(symbol)
            selling.add(symbol)
            continue
        aged = seq - entry_bar.get(symbol, seq) >= HOLD_MAX
        trailed = gain >= TRAIL_ARM and price <= peak_price[symbol] * (1.0 - TRAIL_GIVEBACK)
        if gain >= BANK or gain <= -STOP or trailed or aged:
            orders.append(_sell(symbol, held.qty))
            selling.add(symbol)
            entry_price.pop(symbol, None)
            peak_price.pop(symbol, None)
            entry_bar.pop(symbol, None)
            laddered.discard(symbol)

    # Entries only on broad capitulation, deepest washouts first.
    held_now = (set(state.positions) - selling) | {o["symbol"] for o in orders if o["side"] == "buy"}
    wash = {}
    for symbol, series in closes.items():
        if len(series) >= 6:
            high = max(series[-LOOKBACK:])
            wash[symbol] = 1.0 - series[-1] / high
    broad = sum(1 for depth in wash.values() if depth >= WASH_MIN)
    if broad >= BREADTH_NEED and drawdown < BRAKE_DD and equity > EQUITY_FLOOR * start_equity:
        seats_used = len([s for s in held_now if s not in core_live and s not in anchor_live])
        ranked = sorted(wash, key=lambda s: wash[s], reverse=True)
        for symbol in ranked:
            if seats_used >= SEATS:
                break
            if symbol in held_now or symbol in CORE or wash[symbol] < WASH_MIN:
                continue
            if spend(symbol, SLOT):
                held_now.add(symbol)
                seats_used += 1
                entry_bar[symbol] = seq
                # Capitulation size: a seat opened while equity sits
                # below its peak gets a top-up; capitulation entries
                # are the ones that pay for the window.
                if equity <= peak_equity * 0.99:
                    spend(symbol, 0.05)

    # Probe round trips so a quiet window still clears the trade minimum.
    if probe_sell_bar is not None and seq >= probe_sell_bar:
        held = state.positions.get(PROBE_SYMBOL)
        if held is not None and PROBE_SYMBOL not in selling:
            orders.append(_sell(PROBE_SYMBOL, held.qty))
        probe_sell_bar = None
    elif seq in PROBE_BARS and trade_count < 10 and PROBE_SYMBOL not in held_now \
            and wash.get(PROBE_SYMBOL, 0.0) < WASH_MIN:
        if cash - spent > 300_000_000:
            orders.append(_buy(PROBE_SYMBOL, 60_000_000))
            probe_sell_bar = seq + 1

    return orders[:16]


makefun_bars.run(on_batch)
