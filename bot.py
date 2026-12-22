#!/usr/bin/env python3
"""Lighter mainnet (Core) x Entropy io spread bot.

Structure (user-approved): io ALO post-only maker leg + Lighter mainnet IOC
taker hedge, same for closing. All checks happen BEFORE the io maker order is
placed; once io fills we always hedge on Lighter and never unwind the io leg
(the Arcus-bot abort churn lesson).

Safety defaults: config enabled=false / dry_run=true -> sampling only, no orders.
No Telegram. Journal JSONL + log file only.
"""
import argparse, asyncio, hashlib, json, logging, math, os, sys, time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN, ROUND_HALF_UP

import websockets

BASE = os.path.dirname(os.path.abspath(__file__))
HL_INFO = "https://api.hyperliquid.xyz/info"
HL_EXCHANGE = "https://api.hyperliquid.xyz/exchange"
HL_WS = "wss://api.hyperliquid.xyz/ws"
LIGHTER_API = "https://mainnet.zklighter.elliot.ai"
LIGHTER_WS = "wss://mainnet.zklighter.elliot.ai/stream"
CST = timezone(timedelta(hours=8))

log = logging.getLogger("lighter-io")


def setup_logging():
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    for h in (logging.StreamHandler(sys.stdout),
              logging.FileHandler(os.path.join(BASE, "bot.log"))):
        h.setFormatter(fmt)
        log.addHandler(h)
    log.setLevel(logging.INFO)


# ---------- formatting (never scientific notation) ----------
def fmt_decimal(value, decimals):
    """Plain decimal string, truncated to `decimals` places. No 1E-7 ever."""
    q = Decimal(1).scaleb(-decimals)
    d = Decimal(str(value)).quantize(q, rounding=ROUND_DOWN)
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s if s not in ("", "-0") else "0"


def hl_price_str(px, sz_decimals=None, rounding=None):
    """HL price: max 5 significant figures AND at most 6-szDecimals
    decimal places (HL tick rule), plain notation. Taker prices computed
    as bid*0.999 / ask*1.001 have 8 sig figs and HL rejects them
    (2026-12-18 GOOGL). The decimal-place cap matters when szDecimals=4
    (SNDK): max 2 decimals, but 5-sig-fig rounding of an ~86px price
    gives 3 (86.173) -> 'Order has invalid price' on every open
    (2026-12-22, 77 rejects, SNDK never opened). rounding='up'/'down'
    picks the tick direction (IOC buy up / sell down so rounding never
    un-crosses the limit; ALO maker the opposite so it never crosses)."""
    px = float(px)
    if px <= 0:
        return "0"
    decimals = max(0, 4 - math.floor(math.log10(px)))
    if sz_decimals is not None:
        decimals = min(decimals, max(0, 6 - int(sz_decimals)))
    if rounding in ("up", "down"):
        q = Decimal(1).scaleb(-decimals)
        d = Decimal(str(px)).quantize(
            q, rounding=ROUND_CEILING if rounding == "up" else ROUND_DOWN)
        return fmt_decimal(d, decimals)
    return fmt_decimal(round(px, decimals), decimals)


def round_to_tick(px, tick, side):
    """Round px to tick grid. side='buy' rounds down, 'sell' rounds up so a
    maker order never crosses the book by rounding."""
    px, tick = Decimal(str(px)), Decimal(str(tick))
    n = px / tick
    n = int(n.to_integral_value(rounding=ROUND_DOWN if side == "buy" else ROUND_CEILING))
    return float(Decimal(n) * tick)


def scaled_int(value, decimals):
    return int((Decimal(str(value)) * (10 ** decimals)).to_integral_value(rounding=ROUND_DOWN))


def round_qty(value, decimals):
    """Round an order quantity to the venue size grid, half-up via Decimal.

    2026-12-18 NVDA incident: remaining hedge qty computed as
    0.0009999999999998899 (float tail) truncated to 0 base units and was
    rejected forever, latching a safety HALT over ~$0.14 of dust.
    All order-quantity paths (io + Lighter, open/hedge/close) go through
    this so a float tail can never shrink a quantity below one unit."""
    q = Decimal(1).scaleb(-decimals)
    return float(Decimal(str(value)).quantize(q, rounding=ROUND_HALF_UP))


def qty_unit(decimals):
    return 10 ** -decimals


def is_dust_qty(qty, decimals):
    """True if |qty| is at most one minimum size unit (dust tolerance)."""
    return abs(qty) <= qty_unit(decimals) + 1e-12


def fmt_qty(value, decimals):
    """Order-quantity string on the size grid (rounded, never truncated)."""
    return fmt_decimal(round_qty(value, decimals), decimals)


def scaled_qty_int(value, decimals):
    """Integer base units for a quantity, rounded half-up (not truncated)."""
    return int((Decimal(str(round_qty(value, decimals)))
                * (10 ** decimals)).to_integral_value(rounding=ROUND_HALF_UP))


def symbol_qty_decimals(cfg, symbol):
    """(hl_sz_decimals, lighter_size_decimals) from expected_meta."""
    m = (cfg.get("expected_meta") or {}).get(symbol) or {}
    return m.get("hl_sz_decimals", 3), m.get("lighter_size_decimals", 3)


def dust_tolerance(cfg, symbol):
    """One minimum unit on the coarser of the two venues' size grids."""
    hl_dec, lt_dec = symbol_qty_decimals(cfg, symbol)
    return qty_unit(min(hl_dec, lt_dec))


# ---------- books & spread math ----------
@dataclass
class Book:
    bids: list = field(default_factory=list)  # [(px, sz)] desc
    asks: list = field(default_factory=list)  # [(px, sz)] asc
    ts: float = 0.0          # local receipt time
    exch_ts: float = 0.0     # exchange timestamp (io bbo "time"), 0=unknown

    @property
    def bid(self): return self.bids[0][0] if self.bids else None
    @property
    def ask(self): return self.asks[0][0] if self.asks else None
    @property
    def mid(self):
        return (self.bid + self.ask) / 2 if self.bid and self.ask else None
    def age(self, now): return now - self.ts


def vwap(levels, notional_usd):
    """Executable VWAP for notional_usd walking levels; None if depth short."""
    remain, qty, cost = notional_usd, 0.0, 0.0
    for px, sz in levels:
        take = min(remain, px * sz)
        if take <= 0: break
        qty += take / px; cost += take; remain -= take
        if remain <= 1e-9: break
    if remain > 1e-6 or qty == 0:
        return None
    return cost / qty


def locked_spreads(io: Book, lt: Book, notional):
    """Return dict with entry/exit locked bps for both directions.

    buy_io:  maker buy io at io bid, hedge sell Lighter at bid VWAP.
             exit: maker sell io at io ask, buy Lighter at ask VWAP.
    sell_io: mirror. Round-trip gross = entry + exit (basis unchanged)."""
    if not all([io.bid, io.ask, lt.bid, lt.ask]):
        return None
    lt_bid_v = vwap(lt.bids, notional)
    lt_ask_v = vwap(lt.asks, notional)
    if lt_bid_v is None or lt_ask_v is None:
        return None
    e_buy = (lt_bid_v / io.bid - 1) * 1e4
    x_buy = (io.ask / lt_ask_v - 1) * 1e4
    e_sell = (io.ask / lt_ask_v - 1) * 1e4
    x_sell = (lt_bid_v / io.bid - 1) * 1e4
    # bbo top-size gate (2026-12-22): io book is now top-of-book only,
    # so a direction may only trigger when the io side it must cross
    # holds >= notional at the touch. Thin side -> -999 (never triggers);
    # basis (mid-based) is unaffected. buy entry crosses ask, buy exit
    # crosses bid; sell mirror.
    if io.asks[0][0] * io.asks[0][1] < notional:
        e_buy = x_sell = -999.0
    if io.bids[0][0] * io.bids[0][1] < notional:
        e_sell = x_buy = -999.0
    return {
        "buy_io": {"entry": e_buy, "exit": x_buy, "roundtrip": e_buy + x_buy,
                   "io_px": io.bid, "lt_px": lt_bid_v},
        "sell_io": {"entry": e_sell, "exit": x_sell, "roundtrip": e_sell + x_sell,
                    "io_px": io.ask, "lt_px": lt_ask_v},
        "basis_bps": (lt.mid / io.mid - 1) * 1e4,
    }


def plan_crossable(io: Book, lt: Book, direction, qty, min_edge_bps,
                   slippage_bps=1.5):
    """Dual-taker depth plan (entropy-arb style, 2026-12-19).

    Walk both books level by level; a slice only counts while its
    MARGINAL executable edge covers min_edge_bps (taker fees).
    buy_io: buy io asks / sell Lighter bids, edge=(lt_bid/io_ask-1).
    sell_io: sell io bids / buy Lighter asks, edge=(io_bid/lt_ask-1).
    Returns plan dict capped at crossable qty, with IOC limit prices
    at the deepest planned level widened by slippage_bps only
    (1-2bp, never entropy-arb's 50bp), or None if nothing crosses."""
    if direction == "buy_io":
        io_levels, lt_levels = list(io.asks), list(lt.bids)
    else:
        io_levels, lt_levels = list(io.bids), list(lt.asks)
    if not io_levels or not lt_levels or qty <= 0:
        return None
    remain, planned = qty, 0.0
    io_cost = lt_cost = 0.0
    io_deep = lt_deep = None
    worst_edge = None
    i = j = 0
    io_left = io_levels[0][1]
    lt_left = lt_levels[0][1]
    while remain > 1e-12 and i < len(io_levels) and j < len(lt_levels):
        io_px, lt_px = io_levels[i][0], lt_levels[j][0]
        if direction == "buy_io":
            edge = (lt_px / io_px - 1) * 1e4
        else:
            edge = (io_px / lt_px - 1) * 1e4
        if edge < min_edge_bps:
            break
        take = min(remain, io_left, lt_left)
        if take <= 0:
            break
        planned += take
        io_cost += take * io_px
        lt_cost += take * lt_px
        io_deep, lt_deep = io_px, lt_px
        worst_edge = edge if worst_edge is None else min(worst_edge, edge)
        remain -= take
        io_left -= take
        lt_left -= take
        if io_left <= 1e-12:
            i += 1
            if i < len(io_levels):
                io_left = io_levels[i][1]
        if lt_left <= 1e-12:
            j += 1
            if j < len(lt_levels):
                lt_left = lt_levels[j][1]
    if planned <= 0:
        return None
    slip = slippage_bps / 1e4
    if direction == "buy_io":      # buy io (max px), sell LT (min px)
        io_limit = io_deep * (1 + slip)
        lt_limit = lt_deep * (1 - slip)
        avg_edge = ((lt_cost / planned) / (io_cost / planned) - 1) * 1e4
    else:                          # sell io (min px), buy LT (max px)
        io_limit = io_deep * (1 - slip)
        lt_limit = lt_deep * (1 + slip)
        avg_edge = ((io_cost / planned) / (lt_cost / planned) - 1) * 1e4
    return {"qty": planned, "io_vwap": io_cost / planned,
            "lt_vwap": lt_cost / planned, "avg_edge_bps": avg_edge,
            "worst_edge_bps": worst_edge, "io_limit_px": io_limit,
            "lt_limit_px": lt_limit}


def executable_exit_bps(io: Book, lt: Book, direction, notional):
    """Dual-taker exit edge at executable VWAPs (cross both books).
    buy_io position exits sell io bid / buy LT ask; sell_io mirror."""
    if direction == "buy_io":
        io_v = vwap(io.bids, notional)
        lt_v = vwap(lt.asks, notional)
        if io_v is None or lt_v is None:
            return None
        return (io_v / lt_v - 1) * 1e4
    io_v = vwap(io.asks, notional)
    lt_v = vwap(lt.bids, notional)
    if io_v is None or lt_v is None:
        return None
    return (lt_v / io_v - 1) * 1e4


def io_explicit_no_fill(resp):
    """True only for HL's explicit IOC zero-fill rejection
    ('could not immediately match'): the order is terminal with no
    fill, so no WS fill can race in and the 0.5s booked-wait can be
    skipped. Any other/unknown response keeps the wait."""
    try:
        st = resp["response"]["data"]["statuses"][0]
        return "could not immediately match" in str(st.get("error", ""))
    except Exception:
        return False


class Series:
    """Timestamped samples with rolling mean over a window."""
    def __init__(self, window_s):
        self.window_s = window_s
        self.data = deque()
    def add(self, ts, val):
        self.data.append((ts, val))
        while self.data and self.data[0][0] < ts - self.window_s:
            self.data.popleft()
    def mean(self, ts, window_s=None):
        w = window_s or self.window_s
        vals = [v for t, v in self.data if t >= ts - w]
        return sum(vals) / len(vals) if vals else None
    def span(self):
        return self.data[-1][0] - self.data[0][0] if len(self.data) >= 2 else 0.0
    def count(self): return len(self.data)


def entry_decision(symbol, cfg_sym, spreads, basis_series, rt_series, now, cfg):
    """v2 (2026-12-18 redesign, Arcus-style basis mean reversion).

    Open only when BOTH hold:
      1. basis (LT mid vs io mid) deviates from its rolling mean
         (cfg basis_mean_window_s, default 4h) by >= basis_deviation_min_bps
         in the direction that profits from reversion;
      2. the REAL lockable entry spread (io maker touch vs Lighter
         executable VWAP) is >= entry_locked_min_bps (positive).
    The old roundtrip estimate (entry + assumed exit at io far touch)
    is NOT a gate any more: 2026-12-18 live data showed quote entry
    +4.2bp avg on filled pairs vs realized entry -3.2bp, and assumed
    exit capture never materialised (realized exit -5.0bp). Roundtrip
    is kept in info for logging only.
    rt_series now stores the best-direction entry_locked samples for a
    1-minute mean confirmation that the lockable spread is not a
    single-tick spike.
    Returns (direction, info) or (None, reason)."""
    if spreads is None:
        return None, "no_book_or_depth"
    entry_min = cfg_sym.get("entry_locked_min_bps",
                            cfg.get("entry_locked_min_bps", 2.0))
    dev_min = cfg_sym.get("basis_deviation_min_bps",
                          cfg.get("basis_deviation_min_bps", 3.0))
    warmup = cfg.get("basis_warmup_min_span_s", 1800)
    if basis_series.span() < warmup:
        return None, "basis_warmup"
    mean = basis_series.mean(now, cfg["basis_mean_window_s"])
    if mean is None:
        return None, "basis_warmup"
    dev = spreads["basis_bps"] - mean
    # buy_io (long io / short LT) profits when basis falls back: need
    # basis above mean. sell_io mirror.
    if dev >= dev_min:
        direction = "buy_io"
    elif dev <= -dev_min:
        direction = "sell_io"
    else:
        return None, f"basis dev {dev:+.2f} < {dev_min}"
    # Volatility regime gate: if basis ranged >max in last 5min, fills
    # are adversely selected regardless of quoted spread (2026-12-18
    # 22:40 NVDA quoted net +10.65bp at close, realized -11.2bp).
    rng_max = cfg.get("basis_range_5m_max_bps")
    if rng_max:
        vals = [v for t, v in basis_series.data if t >= now - 300]
        if len(vals) >= 30 and max(vals) - min(vals) > rng_max:
            return None, f"basis_range_5m {max(vals)-min(vals):.1f} > {rng_max}"
    info = dict(spreads[direction]); info["direction"] = direction
    info["basis_bps"] = spreads["basis_bps"]
    info["basis_mean_bps"] = mean
    info["basis_deviation_bps"] = dev
    if info["entry"] < entry_min:
        return None, f"entry_locked {info['entry']:.2f} < {entry_min}"
    # 1-minute mean of entry_locked (anti single-tick spike);
    # one_min_confirm_ratio 0/null disables the gate entirely.
    ratio = cfg.get("one_min_confirm_ratio", 0.8)
    if ratio:
        e_mean = rt_series.mean(now, cfg["one_min_confirm_s"])
        if e_mean is None or rt_series.span() < cfg["one_min_confirm_s"] * 0.8:
            return None, "warmup_1min"
        if e_mean < entry_min * ratio:
            return None, f"1min_entry_mean {e_mean:.2f} < {entry_min * ratio:.2f}"
    return direction, info


def realized_entry_locked_bps(direction, io_fills, lt_fills):
    """Entry spread actually locked, from real fills (entry legs only).
    buy_io: io buys (qty>0) vs LT sells (qty<0); sell_io mirror.
    Returns None until both entry legs have fills."""
    sgn = 1 if direction == "buy_io" else -1
    io_in = [(abs(q), p) for q, p in io_fills if q * sgn > 0]
    lt_in = [(abs(q), p) for q, p in lt_fills if q * sgn < 0]
    if not io_in or not lt_in:
        return None
    io_px = sum(q * p for q, p in io_in) / sum(q for q, p in io_in)
    lt_px = sum(q * p for q, p in lt_in) / sum(q for q, p in lt_in)
    return sgn * (lt_px - io_px) / io_px * 1e4


def in_dividend_window(symbol, cfg, now_dt):
    """True from 1h before window start through window end."""
    for w in cfg.get("dividend_windows", []):
        if w["symbol"] != symbol:
            continue
        start = datetime.fromisoformat(w["start"]) - timedelta(hours=1)
        end = datetime.fromisoformat(w["end"])
        if start <= now_dt <= end:
            return True
    return False


def market_no_open_reason(now_dt, cfg):
    """US cash-market open/close no-open window (2026-12-18 v2.2).

    22:30 CST = 09:30 ET open: collective basis jumps and the worst
    fills of the night clustered in the minutes around the open.
    Block NEW opens from open-10min to open+10min, and in the last
    10min either side of the 16:00 ET close (closing-auction
    dislocation + overnight gap on a fresh pair). Existing positions exit/stop
    normally. America/New_York via zoneinfo handles DST. Weekdays
    only; US holidays are not modelled (blocking opens on a holiday
    morning is harmless/conservative). Returns reason or None."""
    from zoneinfo import ZoneInfo
    et = now_dt.astimezone(ZoneInfo("America/New_York"))
    if et.weekday() >= 5:
        return None
    mins = et.hour * 60 + et.minute + et.second / 60.0
    open_m = 9 * 60 + 30
    before = cfg.get("market_open_no_open_before_min", 10)
    after = cfg.get("market_open_no_open_after_min", 10)
    if open_m - before <= mins < open_m + after:
        return f"us_market_open_window {et:%H:%M:%S} ET"
    close_m = 16 * 60
    cbefore = cfg.get("market_close_no_open_before_min", 10)
    cafter = cfg.get("market_close_no_open_after_min", 10)
    if close_m - cbefore <= mins < close_m + cafter:
        return f"us_market_close_window {et:%H:%M:%S} ET"
    return None



def collective_jump_due(jump_events, now, window_s, min_symbols):
    """True if >=min_symbols distinct symbols jumped within window_s."""
    syms = {s for t, s in jump_events if now - t < window_s}
    return len(syms) >= min_symbols


def trade_enabled(cfg, symbol):
    """Symbols with trade_enabled=false keep books/sampling/reconcile
    and protection gates, but never open new pairs (2026-12-19:
    MU/SNDK fill rates 4.5%/0%, only NVDA trades)."""
    return bool((cfg.get("symbols", {}).get(symbol) or {})
                .get("trade_enabled", True))


def pair_slots(pair):
    """Position-cap slots a pair occupies. A pair recovered at startup
    from an aggregate venue position (two NVDA pairs merged by the
    venue into one net position) carries slots=2 so the cap still
    counts both $100 legs."""
    return int(pair.get("slots", 1) or 1)


def pairs_slots(pairs, symbol=None):
    return sum(pair_slots(q) for q in pairs.values()
               if symbol is None or q["symbol"] == symbol)


def ladder_thresholds(cfg, symbol):
    lad = cfg.get("ladder") or {}
    th = (lad.get("thresholds_bps") or {}).get(symbol)
    return list(th) if th else None


def ladder_tier_count(pairs, symbol, direction):
    return sum(pair_slots(q) for q in pairs.values()
               if q["symbol"] == symbol and q.get("direction") == direction
               and q["state"] in ("maker", "opening", "position", "closing"))


def pair_exposure_usd(pair, cfg):
    px = pair.get("io_px") or pair.get("lt_entry_px")
    if px and pair.get("qty"):
        return min(pair["qty"] * px, cfg.get("notional_usd", 100.0)
                   * pair_slots(pair))
    return cfg.get("notional_usd", 100.0) * pair_slots(pair)


def total_exposure_usd(pairs, cfg):
    return sum(pair_exposure_usd(q, cfg) for q in pairs.values())


def ratio_scale(cfg, symbol):
    return float(((cfg.get("symbols") or {}).get(symbol) or {})
                 .get("ratio_scale") or 1.0)


def can_open_symbol(cfg, pairs, symbol):
    """Cap check for a new pair. Ladder mode (2026-12-22): per-symbol
    tier cap (NVDA/SNDK 4, ANTH 2) and total exposure cap
    max_exposure_usd ($1500/leg) instead of the old 8-pair cap.
    At most one resting maker and no closing pair per symbol."""
    lad = cfg.get("ladder") or {}
    if lad.get("enabled"):
        max_tiers = (lad.get("max_tiers_per_symbol") or {}).get(
            symbol, cfg.get("max_pairs_per_symbol", 4))
        if pairs_slots(pairs, symbol) >= max_tiers:
            return False
        if total_exposure_usd(pairs, cfg) + cfg.get("notional_usd", 100.0) \
                > lad.get("max_exposure_usd", 1500.0) + 1e-9:
            return False
    else:
        if pairs_slots(pairs) >= cfg.get("max_pairs", 3):
            return False
        if pairs_slots(pairs, symbol) >= cfg.get("max_pairs_per_symbol", 1):
            return False
    for q in pairs.values():
        if q["symbol"] == symbol and q["state"] in ("maker", "opening",
                                                    "closing"):
            return False
    return True


def close_maker_price(direction, io_book):
    """Join the current io touch for a maker close; never cross it.
    buy_io position closes by selling at the ask, sell_io by buying
    at the bid."""
    return io_book.ask if direction == "buy_io" else io_book.bid


def close_maker_reprice_due(pair, now, cfg):
    """Maker close reprices every close_maker_reprice_interval_s
    (default 5s) instead of sitting at the trigger price until the
    60s timeout (2026-12-19: timeout->taker closes 0/12 wins)."""
    if pair.get("state") != "closing" or pair.get("close_taker") \
            or pair.get("close_dual"):
        return False
    if pair.get("close_repricing"):
        return False
    last = pair.get("close_last_reprice_ts") or pair.get("close_maker_ts") or 0
    return now - last >= cfg.get("close_maker_reprice_interval_s", 5)


def hedge_worst_price(io_fill_px, direction, locked_entry_bps, ladder_bps):
    """Worst acceptable Lighter hedge price. Ladder 0 = locked-1bp bound;
    each retry widens the bound by ladder_bps."""
    bound_bps = locked_entry_bps - 1.0 - ladder_bps
    if direction == "buy_io":   # sell Lighter: min price
        return io_fill_px * (1 + bound_bps / 1e4)
    else:                        # buy Lighter: max price
        return io_fill_px * (1 - bound_bps / 1e4)


def hedge_worst_price_live(io_fill_px, direction, locked_bps, ladder_bps,
                           lt_bid=None, lt_ask=None):
    """Worst hedge price repriced off the CURRENT Lighter book.

    2026-12-18 AMD incident: closing hedge worst_px was anchored to the io
    fill px / stale locked spread (496.48->496.98) while Lighter ask had
    risen past it; every retry reused the same dead price and the short
    stayed naked. Naked-leg priority beats spread protection: the bound
    must always be executable against the live touch, widening by
    ladder_bps beyond it (final ladder step reaches 20bp past touch).
    direction is the bound direction: buy_io = sell Lighter (min px,
    anchored to lt_bid), sell_io = buy Lighter (max px, anchored to
    lt_ask). Without a live book, fall back to the locked bound."""
    locked_px = hedge_worst_price(io_fill_px, direction, locked_bps,
                                  ladder_bps)
    if direction == "buy_io":   # sell Lighter: worst must be <= bid to fill
        if lt_bid:
            return min(locked_px, lt_bid * (1 - ladder_bps / 1e4))
        return locked_px
    else:                        # buy Lighter: worst must be >= ask to fill
        if lt_ask:
            return max(locked_px, lt_ask * (1 + ladder_bps / 1e4))
        return locked_px


def hedge_ladders(cfg):
    """Configured ladder plus a final 20bp-past-touch step so a hedge can
    always complete; naked exposure is worse than 20bp of slippage."""
    ladders = list(cfg.get("hedge_ladder_bps") or [0, 2, 5, 10])
    if not ladders or ladders[-1] < 20:
        ladders.append(20.0)
    return ladders


def close_leg_quantities(direction, io_fills, lt_fills, dust=0.0):
    """Qty still to close on each leg, from booked signed fills.

    A leg whose net fills already reached zero is NEVER resent on a
    close retry (2026-12-20: io leg 0-filled, Lighter leg filled;
    the retry resent both legs full-size and Lighter bought back a
    second time against other pairs' netted shorts)."""
    io_net = sum(q for q, _ in io_fills)
    lt_net = sum(q for q, _ in lt_fills)
    io_open = io_net if direction == "buy_io" else -io_net
    lt_open = -lt_net if direction == "buy_io" else lt_net
    return (io_open if io_open > dust else 0.0,
            lt_open if lt_open > dust else 0.0)


def reduce_only_supported(is_ask, venue_pos, dust=0.0):
    """A reduce-only sell needs a venue long; a reduce-only buy needs
    a venue short. Against a flat/opposite aggregate the venue drops
    the order with no terminal record (2026-12-20 trim/hedge orders
    vanished: no WS push, no inactive-order row, 10s confirm timeout
    every retry)."""
    return venue_pos > dust if is_ask else venue_pos < -dust


def reduce_only_for_net(agg_pos, order_signed_qty, dust=0.0):
    """Net-position reduce-only decision (2026-12-22 MU mixed
    direction): pairs of opposite direction net into ONE venue
    position, so closing a sell_io pair while the aggregate is net
    long needs a BUY that the venue rejects as reduce-only
    ("would increase position") and the old code misread that as
    io-leg-flat and HALTed. Reduce-only is only valid when the
    order opposes the aggregate AND fits inside it; otherwise the
    close must go without reduce-only (qty still capped at this
    pair's remainder, offset by the opposite pairs)."""
    if order_signed_qty > dust:      # buy: needs aggregate short
        return agg_pos < -dust and order_signed_qty <= -agg_pos + dust
    if order_signed_qty < -dust:     # sell: needs aggregate long
        return agg_pos > dust and -order_signed_qty <= agg_pos + dust
    return False


def book_exch_age_ms(book, now):
    """Age of an io quote by EXCHANGE timestamp (bbo "time"), ms.
    Falls back to local receipt age when the frame carried no
    exchange time. Negative (clock skew) clamps to 0."""
    ts = getattr(book, "exch_ts", 0.0) or book.ts
    return max(0.0, (now - ts) * 1000.0)


def trim_cap_qty(excess_signed, venue_pos, dust=0.0):
    """Cap a reduce-only trim at the aggregate venue position that can
    actually support it (other pairs net into the same position)."""
    if excess_signed > 0:      # excess long -> sell, needs venue long
        return max(0.0, min(excess_signed, venue_pos)) \
            if venue_pos > dust else 0.0
    if excess_signed < 0:      # excess short -> buy, needs venue short
        return max(0.0, min(-excess_signed, -venue_pos)) \
            if venue_pos < -dust else 0.0
    return 0.0


def pair_fills_complete(io_fills, lt_fills, tol=1e-9):
    """A pair may only be journaled pair_closed when BOTH legs' signed
    fills net to zero. 2026-12-18: pair_closed +$99.33 was written with
    the Lighter close fills missing (naked short still open). Caller may
    pass tol=one size unit so a dust remainder (<=1 unit) does not block
    closing forever."""
    return (abs(sum(q for q, _ in io_fills)) <= tol
            and abs(sum(q for q, _ in lt_fills)) <= tol)


class PartialHedge:
    """Accumulates io fill increments; hedges when >= min_usd or flushed."""
    def __init__(self, min_usd):
        self.min_usd = min_usd
        self.qty = 0.0
        self.cost = 0.0  # qty*px sum
    def add(self, qty, px):
        self.qty += qty; self.cost += qty * px
    @property
    def notional(self): return self.cost
    @property
    def avg_px(self): return self.cost / self.qty if self.qty else None
    def ready(self, flush=False):
        return self.qty > 0 and (flush or self.notional >= self.min_usd)
    def take(self):
        q, p = self.qty, self.avg_px
        self.qty, self.cost = 0.0, 0.0
        return q, p


# ---------- journal ----------
class Journal:
    def __init__(self, path):
        self.path = path
    def write(self, event, **kw):
        rec = {"ts": datetime.now(CST).isoformat(), "event": event, **kw}
        with open(self.path, "a") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        log.info("journal %s %s", event, {k: v for k, v in kw.items() if k != "raw"})
    def rows(self):
        out = []
        if os.path.exists(self.path):
            for line in open(self.path):
                try:
                    out.append(json.loads(line))
                except Exception:
                    continue
        return out
    def realized_pnl(self):
        total, today = 0.0, 0.0
        today_str = datetime.now(CST).strftime("%Y-%m-%d")
        if not os.path.exists(self.path):
            return total, today
        for line in open(self.path):
            try:
                r = json.loads(line)
            except Exception:
                continue
            if r.get("event") in ("pair_closed", "ladder_reduce") and r.get("net_pnl_usd") is not None:
                total += r["net_pnl_usd"]
                if r["ts"].startswith(today_str):
                    today += r["net_pnl_usd"]
            elif r.get("event") == "pair_closed_correction":
                # Append-only correction: void a wrong pair_closed net and
                # replace it with the real fills net (delta applied once).
                delta = (float(r.get("corrected_net_pnl_usd") or 0)
                         - float(r.get("void_net_pnl_usd") or 0))
                total += delta
                if r["ts"].startswith(today_str):
                    today += delta
        return total, today


def pair_pnl(io_fills, lt_fills, io_fee_usd, lt_fee_usd):
    """Net PnL from real fills. fills: [(signed_qty, px)] signed from our view
    (+ bought, - sold) per venue. Funding excluded -> caller labels unknown."""
    def leg(fills):
        return -sum(q * p for q, p in fills)  # cash flow
    return leg(io_fills) + leg(lt_fills) - io_fee_usd - lt_fee_usd


def stale_halt_due(stale_since, now, persist_s=30.0):
    """Transient stale books (event loop briefly blocked by a hedge call)
    must not latch HALT forever; only halt if stale persists."""
    return stale_since is not None and now - stale_since > persist_s


class BasisJumpDetector:
    """Confirmed basis-jump detection with single-tick glitch rejection.

    A tick further than threshold_bps from the last accepted value only
    becomes a *candidate*. It is confirmed (and reported) only if the basis
    stays near the new level for confirm_s seconds over >= confirm_samples
    ticks; if it snaps back first, it was a glitch (crossed/thin book print)
    and is dropped without halting. Threshold itself is unchanged (15bp);
    only the confirmation is new. feed() returns (old, new) on a confirmed
    jump, else None. `accepted` tells the caller whether this tick's basis
    may enter the mean series (unconfirmed outliers are kept out)."""

    def __init__(self, threshold_bps=15.0, confirm_s=2.0, confirm_samples=2):
        # threshold_bps=None disables jump protection (2026-12-21 user):
        # every tick accepted, feed() never reports a jump, so neither
        # per-symbol nor collective jump pauses can trigger.
        self.threshold = (float("inf") if threshold_bps is None
                          else float(threshold_bps))
        self.confirm_s = float(confirm_s)
        self.confirm_samples = int(confirm_samples)
        self.ref = None          # last accepted basis value
        self.pending_val = None  # candidate new level
        self.pending_since = None
        self.pending_n = 0
        self.accepted = True

    def feed(self, value, now):
        self.accepted = True
        if self.ref is None:
            self.ref = value
            return None
        if abs(value - self.ref) <= self.threshold:
            # Normal tick (incl. snap-back from a glitch): accept, clear.
            self.ref = value
            self.pending_val = None
            self.pending_since = None
            self.pending_n = 0
            return None
        # Outlier vs accepted level: candidate jump, not yet confirmed.
        self.accepted = False
        if self.pending_val is not None and \
                abs(value - self.pending_val) <= self.threshold / 2:
            self.pending_n += 1
            self.pending_val = value
        else:
            self.pending_val = value
            self.pending_since = now
            self.pending_n = 1
        if self.pending_n >= self.confirm_samples and \
                now - self.pending_since >= self.confirm_s:
            old, new = self.ref, value
            self.ref = value
            self.pending_val = None
            self.pending_since = None
            self.pending_n = 0
            self.accepted = True
            return (old, new)
        return None


class HaltManager:
    """Scoped HALT (2026-12-18 per-symbol market pause).

    Global halt (self.halted): safety events (naked leg, hedge incomplete,
    position mismatch, growth off, loss limits) latch forever and override
    everything; a market-wide stale book (majority of symbols stale >30s,
    i.e. the feed itself is down) pauses ALL new opens with 5min cooldown
    auto-recovery, >= max_per_window such triggers in window_s latches.
    Per-symbol market pause (basis jump / single-symbol stale book): only
    that symbol stops opening (its maker is pulled); other symbols keep
    trading, and an existing position in the paused symbol still exits /
    stop-losses normally. Cooldown 5min auto-recovery gated on that
    symbol's book being fresh; >= max_per_window triggers for the SAME
    symbol inside window_s latches that symbol only until manual restart
    (chosen over a longer cooldown: a symbol jumping 3x/hour is toxic,
    and the other symbols are unaffected either way).
    Repeated reports of the same ongoing episode (repeat_is_new=False,
    e.g. stale book re-reported every tick) neither recount nor extend."""

    def __init__(self, cooldown_s=300.0, window_s=3600.0, max_per_window=3,
                 latched_cooldown_s=3600.0):
        self.latched_cooldown_s = float(latched_cooldown_s)
        self.cooldown_s = float(cooldown_s)
        self.window_s = float(window_s)
        self.max_per_window = int(max_per_window)
        # global halt state
        self.halted = False
        self.kind = None        # 'market' | 'safety'
        self.reason = None
        self.key = None
        self.since = None
        self.cooldown_until = None
        self.latched = False
        self.market_trigger_times = []
        # per-symbol market pauses: sym -> dict(reason,key,since,
        # cooldown_until,latched,trigger_times)
        self.symbol_pauses = {}

    # ----- queries -----
    def symbol_paused(self, symbol):
        st = self.symbol_pauses.get(symbol)
        return st is not None and not st.get("inactive")

    def symbol_pause_reason(self, symbol):
        st = self.symbol_pauses.get(symbol)
        return st["reason"] if st and not st.get("inactive") else None

    def halted_for(self, symbol):
        """True if symbol may not open: global halt or its own pause."""
        return self.halted or self.symbol_paused(symbol)

    # ----- triggers -----
    def trigger_safety(self, reason, now):
        """Returns True if this call newly latched / escalated the halt."""
        newly = not (self.halted and self.kind == "safety")
        self.halted = True
        self.kind = "safety"
        self.latched = True
        self.reason = reason
        self.key = None
        if newly:
            self.since = now
        self.cooldown_until = None
        return newly

    def trigger_market(self, reason, now, key, repeat_is_new=False,
                       symbol=None):
        """Returns 'triggered' | 'latched' | 'already' | 'ignored_safety'.
        symbol=None -> global market halt; symbol=X -> pause only X."""
        if self.halted and self.kind == "safety":
            return "ignored_safety"
        if symbol is not None:
            return self._trigger_symbol(reason, now, key, repeat_is_new,
                                        symbol)
        if self.halted and self.kind == "market" and self.key == key \
                and not repeat_is_new:
            return "already"  # same ongoing episode, e.g. stale re-report
        self.market_trigger_times = [
            t for t in self.market_trigger_times if now - t < self.window_s]
        self.market_trigger_times.append(now)
        self.halted = True
        self.kind = "market"
        self.reason = reason
        self.key = key
        self.since = now
        self.cooldown_until = now + self.cooldown_s
        if len(self.market_trigger_times) >= self.max_per_window:
            self.latched = True
            return "latched"
        return "triggered"

    def _trigger_symbol(self, reason, now, key, repeat_is_new, symbol):
        st = self.symbol_pauses.get(symbol)
        if st is not None and not st.get("inactive") and st["latched"]:
            return "already"  # latched symbol: no recount, no journal spam
        if st is not None and not st.get("inactive") \
                and st["key"] == key and not repeat_is_new:
            return "already"  # same ongoing episode (stale re-report)
        times = [t for t in (st["trigger_times"] if st else [])
                 if now - t < self.window_s]
        times.append(now)
        latched = len(times) >= self.max_per_window
        self.symbol_pauses[symbol] = {
            "reason": reason, "key": key, "since": now,
            "cooldown_until": (now + self.latched_cooldown_s if latched
                               else now + self.cooldown_s),
            "latched": latched, "trigger_times": times}
        return "latched" if latched else "triggered"

    # ----- recovery -----
    def maybe_recover(self, now, market_ok):
        """Auto-recover a non-latched GLOBAL market halt once cooldown
        elapsed and market is fresh/stable. Returns reason or None."""
        if not self.halted or self.kind != "market" or self.latched:
            return None
        if not market_ok or now < self.cooldown_until:
            return None
        reason = self.reason
        self.halted = False
        self.kind = None
        self.reason = None
        self.key = None
        self.since = None
        self.cooldown_until = None
        return reason

    def maybe_recover_symbols(self, now, ok_symbols):
        """Auto-recover per-symbol pauses whose cooldown elapsed and whose
        book is fresh (symbol in ok_symbols). Latched symbols never
        recover. Returns [(symbol, reason), ...]."""
        recovered = []
        for symbol, st in list(self.symbol_pauses.items()):
            if st.get("inactive") or st["cooldown_until"] is None \
                    or symbol not in ok_symbols:
                continue
            if now < st["cooldown_until"]:
                continue
            recovered.append((symbol, st["reason"]))
            # keep trigger history for the 1h latch count after recovery
            st["reason"] = None
            st["key"] = None
            st["since"] = None
            st["cooldown_until"] = None
            if not [t for t in st["trigger_times"]
                    if now - t < self.window_s]:
                del self.symbol_pauses[symbol]
            else:
                # paused state cleared but history retained: mark inactive
                st["inactive"] = True
        return recovered

    def _prune_inactive(self, now):
        for symbol, st in list(self.symbol_pauses.items()):
            if st.get("inactive") and not [
                    t for t in st["trigger_times"]
                    if now - t < self.window_s]:
                del self.symbol_pauses[symbol]


def hedge_retry_delay(attempt):
    """Backoff between hedge retry rounds: 5,10,20,40,60,60,... seconds.
    Never hammer the venue with a fresh 4-step ladder every few seconds."""
    return min(60.0, 5.0 * (2 ** attempt))


def close_retry_delay(attempt):
    """Delay before retrying an incomplete dual-taker close: fixed 1s.

    One leg filled / the other 0-filled leaves a naked leg; the old
    30s-first backoff let NVDA run ~0.5 against the surviving io leg
    on 2026-12-20 (-$0.289). Retry count stays bounded by
    close_retry_max, then HALT."""
    return 1.0


def _journal_ts(row):
    try:
        return datetime.fromisoformat(row["ts"]).timestamp()
    except Exception:
        return None


def journal_open_context(rows, symbol):
    """Context of the latest unclosed cycle for symbol from journal rows:
    direction, io fees/fill avg, open timestamps. Resets on pair_closed."""
    ctx = {"direction": None, "io_fee": 0.0, "io_fill_qty": 0.0,
           "io_fill_cost": 0.0, "first_fill_ts": None, "position_ts": None,
           "entry_locked_bps": None, "roundtrip_bps": None}
    for r in rows:
        if r.get("event") == "manual_flatten" and not r.get("symbol"):
            opens, pending = [], []
            continue
        if r.get("symbol") != symbol:
            continue
        if r.get("event") == "manual_flatten_pause":
            opens, pending = [], []
            continue
        ev = r.get("event")
        if ev == "pair_closed":
            ctx = {"direction": None, "io_fee": 0.0, "io_fill_qty": 0.0,
                   "io_fill_cost": 0.0, "first_fill_ts": None,
                   "position_ts": None, "entry_locked_bps": None,
                   "roundtrip_bps": None}
        elif ev == "io_maker_open":
            ctx["direction"] = r.get("direction")
            ctx["entry_locked_bps"] = r.get("entry_locked_bps")
            ctx["roundtrip_bps"] = r.get("roundtrip_bps")
        elif ev == "io_fill":
            ctx["io_fee"] += float(r.get("fee", 0) or 0)
            ctx["io_fill_qty"] += float(r.get("qty", 0) or 0)
            ctx["io_fill_cost"] += float(r.get("qty", 0) or 0) * float(r.get("px", 0) or 0)
            if ctx["first_fill_ts"] is None:
                ctx["first_fill_ts"] = _journal_ts(r)
        elif ev in ("position_open", "position_open_partial"):
            ctx["direction"] = r.get("direction") or ctx["direction"]
            ctx["position_ts"] = _journal_ts(r)
    return ctx



def _fills_from_row(row, key):
    out = []
    for f in row.get(key) or []:
        try:
            out.append((float(f[0]), float(f[1])))
        except Exception:
            continue
    return out


def journal_open_pairs(rows, symbol, tol=0.0011):
    """Reconstruct still-open pairs for symbol from journal ORIGINAL fills.

    Returns a list of records {pair_id, direction, qty, io_fills,
    lt_fills, io_fee, position_ts, first_fill_ts, entry_locked_bps}.
    Venue aggregate entry prices are NEVER used here: on 2026-12-21 a
    restart merged 4 NVDA pairs at venue avg io 140.212 / LT 140.580
    (fake locked 26.25bp vs real ~3.51bp), mis-triggered an exit and
    booked +$0.725 instead of real -$0.212.

    Historical rows: dual-taker position_open carries
    realized_entry_locked_bps but no LT fill price; the LT entry price
    is recovered exactly from that locked spread and the io fill avg
    (lt = io*(1+locked/1e4) for buy_io, mirror for sell_io). Newer
    rows carry io_fills/lt_fills on position_open directly.
    pair_closed removes the matching open pair (by pair_id, else by
    qty, else a merged close whose qty equals the sum of open pairs).
    """
    opens, pending = [], []

    def new_pending(row):
        rec = {"pair_id": row.get("pair_id"),
               "direction": row.get("direction"),
               "qty": float(row.get("qty") or 0),
               "io_fills": [], "lt_fills": [], "io_fee": 0.0,
               "position_ts": None, "first_fill_ts": None,
               "entry_locked_bps": None, "lt_filled_qty": 0.0}
        pending.append(rec)
        return rec

    def find_pending(row):
        pid = row.get("pair_id")
        if pid:
            for rec in pending:
                if rec["pair_id"] == pid:
                    return rec
            return None
        # Historical rows have no pair_id: fills/opens belong to the
        # most recent start (opens are sequential per symbol), prefer
        # a pending whose direction/qty matches the row.
        qty = float(row.get("qty") or 0)
        for rec in reversed(pending):
            if row.get("direction") and rec["direction"] not in (
                    None, row["direction"]):
                continue
            if qty and abs(abs(sum(q for q, _ in rec["io_fills"]))
                           - qty) <= tol:
                return rec
            if qty and rec["qty"] and abs(rec["qty"] - qty) <= tol:
                return rec
        return pending[-1] if pending else None

    def find_open_or_pending(row):
        pid = row.get("pair_id")
        if pid:
            for rec in pending + opens:
                if rec["pair_id"] == pid:
                    return rec
        return pending[-1] if pending else (opens[-1] if opens else None)

    for r in rows:
        if r.get("event") == "manual_flatten" and not r.get("symbol"):
            opens, pending = [], []
            continue
        if r.get("symbol") != symbol:
            continue
        if r.get("event") == "manual_flatten_pause":
            opens, pending = [], []
            continue
        ev = r.get("event")
        if ev == "recovery_seed":
            # Migration epoch: seed lists the verified open pairs with
            # original fills; everything before it is superseded.
            opens, pending = [], []
            for seed in r.get("pairs") or []:
                opens.append({
                    "pair_id": seed.get("pair_id"),
                    "direction": seed.get("direction"),
                    "qty": float(seed.get("qty") or 0),
                    "io_fills": _fills_from_row(seed, "io_fills"),
                    "lt_fills": _fills_from_row(seed, "lt_fills"),
                    "io_fee": float(seed.get("io_fee_usd") or 0),
                    "position_ts": seed.get("position_ts"),
                    "first_fill_ts": seed.get("first_fill_ts"),
                    "entry_locked_bps": seed.get("entry_locked_bps"),
                    "lt_filled_qty": 0.0})
            continue
        if ev in ("dual_open_start", "io_maker_open"):
            new_pending(r)
        elif ev in ("dual_open_aborted_io_no_fill", "dual_open_no_fill",
                    "io_order_rejected"):
            rec = find_pending(r)
            if rec is not None and not rec["io_fills"]:
                pending.remove(rec)
        elif ev in ("io_fill", "io_late_fill", "io_fill_backfilled"):
            rec = find_pending(r) or new_pending(r)
            qty = float(r.get("qty") or 0)
            px = float(r.get("px") or 0)
            if qty and px:
                sgn = 1 if rec["direction"] != "sell_io" else -1
                rec["io_fills"].append((sgn * qty, px))
                rec["io_fee"] += float(r.get("fee") or 0)
                if rec["first_fill_ts"] is None:
                    rec["first_fill_ts"] = _journal_ts(r)
        elif ev == "lighter_hedge" and not r.get("closing"):
            fq = float(r.get("filled_qty") or 0)
            fquote = float(r.get("filled_quote") or 0)
            rec = find_open_or_pending(r)
            if rec is not None and fq > 0 and fquote > 0:
                sgn = -1 if rec["direction"] != "sell_io" else 1
                rec["lt_fills"].append((sgn * fq, fquote / fq))
        elif ev == "lt_delta_trim":
            fq = float(r.get("filled_qty") or 0)
            fquote = float(r.get("filled_quote") or 0)
            rec = find_open_or_pending(r)
            if rec is not None and fq > 0 and fquote > 0:
                signed = -fq if r.get("is_ask") else fq
                rec["lt_fills"].append((signed, fquote / fq))
        elif ev == "dual_open_fills":
            rec = find_pending(r)
            if rec is not None:
                rec["lt_filled_qty"] = float(r.get("lt_filled") or 0)
                lt_fills = _fills_from_row(r, "lt_fills")
                if lt_fills:
                    rec["lt_fills"] = lt_fills
                io_fills = _fills_from_row(r, "io_fills")
                if io_fills:
                    rec["io_fills"] = io_fills
        elif ev in ("position_open", "position_open_partial"):
            rec = find_pending(r) or new_pending(r)
            if rec in pending:
                pending.remove(rec)
            rec["direction"] = r.get("direction") or rec["direction"]
            rec["qty"] = float(r.get("qty") or rec["qty"] or 0)
            rec["position_ts"] = _journal_ts(r)
            if r.get("pair_id"):
                rec["pair_id"] = r["pair_id"]
            io_fills = _fills_from_row(r, "io_fills")
            lt_fills = _fills_from_row(r, "lt_fills")
            if io_fills:
                rec["io_fills"] = io_fills
            if lt_fills:
                rec["lt_fills"] = lt_fills
            if r.get("io_fee_usd") is not None:
                rec["io_fee"] = float(r["io_fee_usd"])
            locked = r.get("realized_entry_locked_bps")
            if locked is not None:
                rec["entry_locked_bps"] = float(locked)
                # Historical dual rows: derive LT entry px from the
                # realized locked spread + io fill avg.
                if not rec["lt_fills"] and rec["io_fills"]:
                    io_qty = sum(abs(q) for q, _ in rec["io_fills"])
                    lt_qty = float(r.get("lt_filled")
                                   or rec["lt_filled_qty"] or io_qty)
                    if io_qty > 0 and lt_qty > 0:
                        io_avg = (sum(abs(q) * px for q, px in rec["io_fills"])
                                  / io_qty)
                        if rec["direction"] == "sell_io":
                            lt_px = io_avg / (1 + float(locked) / 1e4)
                            rec["lt_fills"] = [(lt_qty, lt_px)]
                        else:
                            lt_px = io_avg * (1 + float(locked) / 1e4)
                            rec["lt_fills"] = [(-lt_qty, lt_px)]
            if rec["entry_locked_bps"] is None:
                rec["entry_locked_bps"] = realized_entry_locked_bps(
                    rec["direction"], rec["io_fills"], rec["lt_fills"])
            opens.append(rec)
        elif ev == "ladder_reduce":
            rec = find_open_or_pending(r)
            if rec is not None:
                io_fills = _fills_from_row(r, "io_fills")
                lt_fills = _fills_from_row(r, "lt_fills")
                if io_fills:
                    rec["io_fills"] = io_fills
                if lt_fills:
                    rec["lt_fills"] = lt_fills
                rec["qty"] = float(r.get("remain_qty") or rec["qty"])
                rec["ladder_booked_pnl"] = rec.get("ladder_booked_pnl", 0.0) \
                    + float(r.get("net_pnl_usd") or 0)
                rec["ladder_reduced"] = True
                rec["ladder_reduce_count"] = \
                    int(rec.get("ladder_reduce_count") or 0) + 1
        elif ev in ("pair_closed", "pair_closed_correction"):
            pid = r.get("pair_id")
            if pid and any(rec["pair_id"] == pid for rec in opens):
                opens = [rec for rec in opens if rec["pair_id"] != pid]
                continue
            io_fills = _fills_from_row(r, "io_fills")
            direction = r.get("direction")
            sgn = 1 if direction != "sell_io" else -1
            close_qty = sum(q for q, _ in io_fills if q * sgn > 0) * sgn
            if close_qty <= 0:
                close_qty = float(r.get("qty") or 0)
            if close_qty <= 0:
                continue
            cands = [rec for rec in opens
                     if direction is None or rec["direction"] in (None, direction)]
            match = [rec for rec in cands
                     if abs(abs(sum(q for q, _ in rec["io_fills"]))
                            - close_qty) <= tol]
            if cands and abs(sum(abs(sum(q for q, _ in rec["io_fills"]))
                                 for rec in cands) - close_qty) <= tol \
                    and len(cands) > 1:
                # Merged close (e.g. the 2026-12-21 recovered pair):
                # clears every open pair it aggregated.
                for rec in cands:
                    opens.remove(rec)
            elif match:
                opens.remove(match[0])
            elif cands and ev == "pair_closed":
                # Historical partial/trim closes: opening qty in the
                # close row need not equal the pair qty. Each
                # pair_closed still ends exactly one pair, FIFO.
                opens.remove(cands[0])
    return [rec for rec in opens if rec["io_fills"] or rec["lt_fills"]]


def build_recovered_pairs(io_positions, lt_positions, journal_rows, cfg, now):
    """Rebuild pair state at startup from journal ORIGINAL fills.

    io_positions / lt_positions: {symbol: (signed_qty, entry_px)}.
    Venue entry_px is IGNORED for entry pricing (aggregate avg over
    merged pairs is fake; 2026-12-21 incident). A symbol is recovered
    only if journal open pairs exist (mixed buy_io/sell_io allowed;
    each pair keeps its own direction, venue net must match),
    and their io/LT net fill quantities match the venue quantities
    within one minimum size unit (dust). Anything else (naked leg,
    qty mismatch, same direction, unknown symbol, journal missing /
    not matching venue) is reported in problems, NO pair is created
    for that symbol, and the caller must HALT and must NOT auto-close
    anything. Returns (pairs, problems)."""
    pairs, problems = {}, []
    symbols = set(io_positions) | set(lt_positions)
    for sym in sorted(symbols):
        io_q, _io_px = io_positions.get(sym, (0.0, None))
        lt_q, _lt_px = lt_positions.get(sym, (0.0, None))
        if sym not in cfg["symbols"]:
            problems.append(f"{sym}: position in unmanaged symbol "
                            f"io={io_q} lt={lt_q}")
            continue
        if io_q == 0 or lt_q == 0:
            problems.append(f"{sym}: NAKED leg io={io_q} lt={lt_q}")
            continue
        if io_q * lt_q > 0:
            problems.append(f"{sym}: same-direction legs io={io_q} lt={lt_q}")
            continue
        dust = dust_tolerance(cfg, sym)
        if abs(abs(io_q) - abs(lt_q)) > dust + 1e-12:
            problems.append(f"{sym}: qty mismatch io={io_q} lt={lt_q} "
                            f"(dust tol {dust})")
            continue
        direction = "buy_io" if io_q > 0 else "sell_io"
        records = journal_open_pairs(journal_rows, sym, tol=dust + 1e-9)
        journal_io = sum(sum(q for q, _ in rec["io_fills"])
                         for rec in records)
        journal_lt = sum(sum(q for q, _ in rec["lt_fills"])
                         for rec in records)
        if (not records
                or any(rec["direction"] not in ("buy_io", "sell_io")
                       for rec in records)
                or any(not rec["io_fills"] or not rec["lt_fills"]
                       for rec in records)
                or abs(journal_io - io_q) > dust + 1e-9
                or abs(journal_lt - lt_q) > dust + 1e-9):
            problems.append(
                f"{sym}: journal open pairs do not match venue "
                f"io={io_q} lt={lt_q} journal_io={journal_io} "
                f"journal_lt={journal_lt} records={len(records)}; "
                f"HALT, not auto-closing")
            continue
        for i, rec in enumerate(records):
            direction = rec["direction"]
            io_fills = [(float(q), float(px)) for q, px in rec["io_fills"]]
            lt_fills = [(float(q), float(px)) for q, px in rec["lt_fills"]]
            qty = abs(sum(q for q, _ in io_fills))
            hedged = abs(sum(q for q, _ in lt_fills))
            io_in = [(abs(q), px) for q, px in io_fills
                     if (q > 0) == (direction == "buy_io")]
            lt_in = [(abs(q), px) for q, px in lt_fills
                     if (q > 0) != (direction == "buy_io")]
            io_px = (sum(q * px for q, px in io_in)
                     / sum(q for q, _ in io_in))
            lt_px = (sum(q * px for q, px in lt_in)
                     / sum(q for q, _ in lt_in))
            entry_locked = realized_entry_locked_bps(
                direction, io_fills, lt_fills)
            if entry_locked is None:
                entry_locked = rec.get("entry_locked_bps") or 0.0
            pid = rec.get("pair_id") or f"{sym}-recovered-{i + 1}"
            if pid in pairs:
                pid = f"{pid}-recovered-{i + 1}"
            pairs[pid] = {
                "id": pid, "slots": 1,
                "symbol": sym, "direction": direction, "qty": qty,
                "state": "position", "io_px": io_px,
                "entry_locked_bps": entry_locked,
                "roundtrip_bps": None,
                "basis_bps": (lt_px / io_px - 1) * 1e4 if io_px else 0.0,
                "io_fills": io_fills, "lt_fills": lt_fills,
                "io_fee": rec.get("io_fee") or 0.0, "lt_fee": 0.0,
                "io_filled_qty": qty, "close_filled_qty": 0.0,
                "hedged_qty": hedged,
                "dust_qty": round(qty - hedged, 10),
                "partial": PartialHedge(cfg["partial_hedge_min_usd"]),
                "maker_ts": rec.get("first_fill_ts") or now,
                "first_fill_ts": rec.get("first_fill_ts"),
                "position_ts": rec.get("position_ts")
                               or rec.get("first_fill_ts") or now,
                "reprices": 0, "io_oid": None, "cloid": None,
                "last_recheck": now, "lt_mid_at_open": None,
                "lt_entry_px": lt_px, "recovered": True,
                "ladder_booked_pnl": rec.get("ladder_booked_pnl", 0.0),
                "ladder_reduced": bool(rec.get("ladder_reduced")),
                "ladder_reduce_count": int(
                    rec.get("ladder_reduce_count") or 0),
            }
    return pairs, problems

def startup_balance_halt(hl_available, lt_available, pairs):
    """Low AVAILABLE balance with recovered pairs is just margin in
    use (4 pairs x $100/leg at 5x = ~$80/side), not insufficient
    funds; latching safety HALT there blocks new opens forever after
    the pairs close. Only halt when flat and cannot fund a pair."""
    if pairs:
        return False
    return hl_available < 30 or lt_available < 30


# ---------- Hyperliquid client (io dex) ----------
class HLClient:
    def __init__(self, cfg):
        self.cfg = cfg
        self.main = cfg["account"]["hl_main_address"]
        self.dex = cfg["account"]["hl_dex"]
        self._key = None
        self.meta = {}      # symbol -> {asset_id, sz_decimals, only_isolated, growth}
        self.dex_index = None
        # Persistent HTTP sessions (2026-12-22): reuse TCP/TLS instead
        # of a fresh urllib connection per order (~40-50ms). Separate
        # info/exchange sessions+locks so a slow info poll can never
        # block an order; no auto-retry (a retried order could dup).
        import threading
        import requests
        self._sessions = {"info": requests.Session(),
                          "exchange": requests.Session()}
        self._session_locks = {"info": threading.Lock(),
                               "exchange": threading.Lock()}

    def _post_json(self, kind, url, body):
        with self._session_locks[kind]:
            r = self._sessions[kind].post(url, json=body, timeout=15)
            r.raise_for_status()
            return r.json()

    def _load_key(self):
        if self._key is None:
            self._key = open(self.cfg["account"]["hl_api_key_file"]).read().strip()
        return self._key

    async def info(self, body):
        return await asyncio.to_thread(self._post_json, "info", HL_INFO, body)

    async def resolve_meta(self, symbols):
        dexs = await self.info({"type": "perpDexs"})
        for i, d in enumerate(dexs):
            if d and d.get("name") == self.dex:
                self.dex_index = i
        if self.dex_index is None:
            raise RuntimeError(f"dex {self.dex} not found")
        meta = await self.info({"type": "meta", "dex": self.dex})
        for idx, a in enumerate(meta["universe"]):
            sym = a["name"].split(":")[-1]
            if sym in symbols:
                self.meta[sym] = {
                    "universe_index": idx,
                    "asset_id": 100000 + self.dex_index * 10000 + idx,
                    "sz_decimals": a["szDecimals"],
                    "only_isolated": bool(a.get("onlyIsolated")),
                    "growth": a.get("growthMode"),
                    "max_leverage": a.get("maxLeverage"),
                }
        return self.meta

    def sign_action(self, action, nonce):
        """HL L1 action signing (msgpack + phantom agent EIP-712). Local only."""
        import msgpack
        from eth_account import Account
        from eth_utils import keccak
        data = msgpack.packb(action)
        data += nonce.to_bytes(8, "big")
        data += b"\x00"  # no vault
        conn_id = keccak(data)
        typed = {
            "types": {
                "EIP712Domain": [
                    {"name": "name", "type": "string"},
                    {"name": "version", "type": "string"},
                    {"name": "chainId", "type": "uint256"},
                    {"name": "verifyingContract", "type": "address"}],
                "Agent": [
                    {"name": "source", "type": "string"},
                    {"name": "connectionId", "type": "bytes32"}]},
            "primaryType": "Agent",
            "domain": {"name": "Exchange", "version": "1", "chainId": 1337,
                       "verifyingContract": "0x0000000000000000000000000000000000000000"},
            "message": {"source": "a", "connectionId": conn_id},
        }
        signed = Account.sign_typed_data(self._load_key(), full_message=typed)
        return {"r": hex(signed.r), "s": hex(signed.s), "v": signed.v}

    async def exchange(self, action):
        nonce = int(time.time() * 1000)
        body = {"action": action, "nonce": nonce,
                "signature": self.sign_action(action, nonce)}
        return await asyncio.to_thread(
            self._post_json, "exchange", HL_EXCHANGE, body)

    async def place_alo(self, symbol, is_buy, px, qty, reduce_only, cloid):
        m = self.meta[symbol]
        order = {"a": m["asset_id"], "b": is_buy,
                 "p": hl_price_str(px, m["sz_decimals"],
                                   "down" if is_buy else "up"),
                 "s": fmt_qty(qty, m["sz_decimals"]), "r": reduce_only,
                 "t": {"limit": {"tif": "Alo"}}, "c": cloid}
        return await self.exchange({"type": "order", "orders": [order], "grouping": "na"})

    async def place_ioc(self, symbol, is_buy, px, qty, reduce_only, cloid):
        m = self.meta[symbol]
        order = {"a": m["asset_id"], "b": is_buy,
                 "p": hl_price_str(px, m["sz_decimals"],
                                   "up" if is_buy else "down"),
                 "s": fmt_qty(qty, m["sz_decimals"]), "r": reduce_only,
                 "t": {"limit": {"tif": "Ioc"}}, "c": cloid}
        return await self.exchange({"type": "order", "orders": [order], "grouping": "na"})

    async def cancel(self, symbol, oid):
        return await self.exchange({"type": "cancel", "cancels": [
            {"a": self.meta[symbol]["asset_id"], "o": oid}]})

    async def update_leverage(self, symbol, leverage, is_cross):
        return await self.exchange({"type": "updateLeverage",
                                    "asset": self.meta[symbol]["asset_id"],
                                    "isCross": is_cross, "leverage": leverage})

    async def update_isolated_margin(self, symbol, is_buy, amount_usd):
        return await self.exchange({"type": "updateIsolatedMargin",
                                    "asset": self.meta[symbol]["asset_id"],
                                    "isBuy": is_buy,
                                    "ntli": int(amount_usd * 1_000_000)})

    async def balances(self):
        spot = await self.info({"type": "spotClearinghouseState", "user": self.main})
        usdc = 0.0
        for b in spot.get("balances", []):
            if b["coin"] == "USDC":
                usdc = float(b["total"]) - float(b.get("hold", 0))
        state = await self.info({"type": "clearinghouseState", "user": self.main,
                                 "dex": self.dex})
        return usdc, state

    async def funding_rates(self):
        ctx = await self.info({"type": "metaAndAssetCtxs", "dex": self.dex})
        meta, ctxs = ctx[0], ctx[1]
        out = {}
        for a, c in zip(meta["universe"], ctxs):
            sym = a["name"].split(":")[-1]
            if sym in self.meta:
                out[sym] = float(c.get("funding", 0)) * 1e4  # bps per hour
        return out


# ---------- Lighter client ----------
class LighterClient:
    def __init__(self, cfg):
        self.cfg = cfg
        self.account_index = cfg["account"]["lighter_account_index"]
        self.key_index = cfg["account"]["lighter_api_key_index"]
        self.meta = {}
        self._signer = None
        # Authenticated account_orders WS settlement (entropy-arb design,
        # 2026-12-19): register the client_order_index BEFORE sending, a
        # terminal WS update wakes the waiter; REST is timeout fallback
        # only. Terminal results are cached/deduped by client_order_index
        # so a duplicate push or a late REST hit can never double-book,
        # and a client_order_index is never sent twice in one process.
        self._order_pending = {}          # client_idx -> Future
        self._order_terminal = OrderedDict()  # client_idx -> result dict
        self._order_sent = OrderedDict()      # client_idx -> symbol
        self._order_ws_ready = set()          # market_ids subscribed
        self.last_confirm = {}

    def signer(self):
        if self._signer is None:
            import lighter
            key = open(self.cfg["account"]["lighter_key_file"]).read().strip()
            if not key.startswith("0x"):
                key = "0x" + key
            self._signer = lighter.SignerClient(
                url=LIGHTER_API, account_index=self.account_index,
                api_private_keys={self.key_index: key}, chain_id=304)
        return self._signer

    async def resolve_meta(self, symbols):
        import urllib.request
        def _get():
            with urllib.request.urlopen(LIGHTER_API + "/api/v1/orderBookDetails",
                                        timeout=15) as r:
                return json.load(r)
        d = await asyncio.to_thread(_get)
        want = {}
        for s in symbols:
            ls = ((self.cfg.get("symbols") or {}).get(s) or {}).get(
                "lighter_symbol") or s
            want[ls] = s
        for m in d.get("order_book_details", []):
            if m.get("symbol") in want and m.get("market_type") == "perp":
                self.meta[want[m["symbol"]]] = {
                    "market_id": m["market_id"],
                    "size_decimals": m["supported_size_decimals"],
                    "price_decimals": m["supported_price_decimals"],
                    "min_quote": float(m["min_quote_amount"]),
                    "status": m["status"],
                }
        return self.meta

    async def auth_check(self):
        import lighter
        sc = self.signer()
        err = sc.check_client()
        if err:
            return {"ok": False, "error": str(err)}
        tok, terr = sc.create_auth_token_with_expiry(api_key_index=self.key_index)
        if terr:
            return {"ok": False, "error": str(terr)}
        api = lighter.AccountApi(lighter.ApiClient(
            lighter.Configuration(host=LIGHTER_API)))
        lim = await api.account_limits(account_index=self.account_index,
                                       authorization=tok)
        acct = await api.account(by="index", value=str(self.account_index))
        a = acct.accounts[0]
        # position is unsigned magnitude; sign carries direction (-1 short)
        positions, detail, open_orders = {}, {}, 0
        for p in a.positions:
            open_orders += int(getattr(p, "open_order_count", 0) or 0)
            qty = float(p.position) * (1 if int(p.sign) >= 0 else -1)
            if qty != 0:
                sym = p.symbol
                ratio = 1.0
                for s, sc in (self.cfg.get("symbols") or {}).items():
                    if (sc or {}).get("lighter_symbol") == p.symbol:
                        sym, ratio = s, ratio_scale(self.cfg, s)
                        break
                positions[sym] = qty / ratio
                detail[sym] = {
                    "qty": qty / ratio,
                    "entry_px": (float(p.avg_entry_price or 0) * ratio)
                    or None}
        return {"ok": True, "tier": lim.user_tier_name,
                "maker_fee_tick": lim.current_maker_fee_tick,
                "taker_fee_tick": lim.current_taker_fee_tick,
                "available_balance": float(a.available_balance),
                "collateral": float(a.collateral), "positions": positions,
                "positions_detail": detail, "open_order_count": open_orders}

    # ----- account_orders WS settlement -----
    _OPEN_ORDER_STATUSES = {"in-progress", "pending", "open"}

    def watch_order(self, client_idx):
        """Register interest in a client_order_index BEFORE sending it.
        A terminal update that races the send response still resolves."""
        fut = asyncio.get_running_loop().create_future()
        if client_idx in self._order_terminal:
            fut.set_result(self._order_terminal[client_idx])
            return fut
        existing = self._order_pending.get(client_idx)
        if existing is not None:
            return existing
        self._order_pending[client_idx] = fut
        return fut

    def unwatch_order(self, client_idx):
        fut = self._order_pending.pop(client_idx, None)
        if fut is not None and not fut.done():
            fut.cancel()

    def _resolve_order(self, client_idx, filled_qty, filled_quote, source,
                       status=None):
        """First terminal result wins; duplicates are dropped."""
        if client_idx in self._order_terminal:
            return self._order_terminal[client_idx]
        result = {"filled_qty": float(filled_qty or 0),
                  "filled_quote": float(filled_quote or 0),
                  "source": source, "status": status}
        self._order_terminal[client_idx] = result
        while len(self._order_terminal) > 512:
            self._order_terminal.popitem(last=False)
        fut = self._order_pending.pop(client_idx, None)
        if fut is not None and not fut.done():
            fut.set_result(result)
        return result

    def handle_account_orders(self, msg):
        """account_orders snapshot/update: resolve terminal orders only.
        Open/in-progress updates never count as a fill confirmation."""
        orders = msg.get("orders") or {}
        lists = orders.values() if isinstance(orders, dict) else [orders]
        for lst in lists:
            for o in lst or []:
                status = str(o.get("status", ""))
                if status in self._OPEN_ORDER_STATUSES:
                    continue
                try:
                    client_idx = int(o.get("client_order_index"))
                except (TypeError, ValueError):
                    continue
                self._resolve_order(
                    client_idx, o.get("filled_base_amount"),
                    o.get("filled_quote_amount"), "ws", status=status)

    async def account_orders_ws(self, symbols):
        """Authenticated account_orders stream for every configured
        market. Reconnects with backoff; pending waiters survive a
        reconnect and fall back to REST on timeout, never resend."""
        backoff = 1.0
        while True:
            try:
                auth, err = self.signer().create_auth_token_with_expiry(
                    api_key_index=self.key_index)
                if err:
                    raise RuntimeError(f"auth token: {err}")
                connected_at = time.time()
                async with websockets.connect(
                        LIGHTER_WS, ping_interval=15, ping_timeout=15,
                        max_size=2 ** 23) as ws:
                    async for raw in ws:
                        msg = json.loads(raw)
                        mtype = msg.get("type")
                        if mtype == "connected":
                            for s in symbols:
                                await ws.send(json.dumps({
                                    "type": "subscribe",
                                    "channel": "account_orders/"
                                               f"{self.meta[s]['market_id']}/"
                                               f"{self.account_index}",
                                    "auth": auth}))
                        elif mtype in ("subscribed/account_orders",
                                       "update/account_orders"):
                            chan = str(msg.get("channel", ""))
                            try:
                                # live channel: "account_orders:110"
                                self._order_ws_ready.add(
                                    int(chan.replace("/", ":").split(":")[-1]))
                            except (ValueError, IndexError):
                                pass
                            if mtype.startswith("subscribed"):
                                log.info("lighter account_orders ready %s",
                                         sorted(self._order_ws_ready))
                            backoff = 1.0
                            self.handle_account_orders(msg)
                        elif mtype == "ping":
                            await ws.send(json.dumps({"type": "pong"}))
                        # Refresh the auth token periodically, but never
                        # drop the stream while an order is settling.
                        if (time.time() - connected_at > 480
                                and not self._order_pending):
                            log.info("lighter account_orders auth refresh")
                            break
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("lighter account_orders ws reconnect: %s", e)
            self._order_ws_ready.clear()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)

    async def _rest_inactive_order(self, symbol, client_idx):
        """One REST lookup of exactly this client_order_index (fallback
        only). Returns terminal result dict or None if not found yet."""
        import lighter
        tok, _ = self.signer().create_auth_token_with_expiry(
            api_key_index=self.key_index)
        api = lighter.OrderApi(lighter.ApiClient(
            lighter.Configuration(host=LIGHTER_API)))
        r = await api.account_inactive_orders(
            account_index=self.account_index,
            market_id=self.meta[symbol]["market_id"],
            authorization=tok, limit=100)
        for o in (r.orders or []):
            if o.client_order_index == client_idx:
                return self._resolve_order(
                    client_idx, o.filled_base_amount,
                    o.filled_quote_amount, "rest",
                    status=str(getattr(o, "status", "") or "") or None)
        return None

    async def _confirm_order(self, symbol, client_idx, fut, started,
                             is_ask=None, reduce_only=False):
        """Wait for the WS terminal push; on timeout fall back to REST
        lookups of the SAME client_order_index (immediate first query,
        no fixed sleep). Never resends the order. Returns
        (filled_qty, filled_quote, err)."""
        ws_timeout = float(self.cfg.get("lighter_order_ws_timeout_s", 1.0))
        if self.meta[symbol]["market_id"] not in self._order_ws_ready:
            ws_timeout = min(ws_timeout, 0.1)
        total_timeout = float(
            self.cfg.get("lighter_order_confirm_timeout_s", 10.0))
        deadline = started + total_timeout
        try:
            result = await asyncio.wait_for(
                asyncio.shield(fut), timeout=ws_timeout)
        except asyncio.TimeoutError:
            result = None
            interval = 0.1
            while result is None and time.time() < deadline:
                try:
                    result = await self._rest_inactive_order(
                        symbol, client_idx)
                except Exception as e:
                    log.warning("lighter fill rest fallback err %s", e)
                if result is not None or fut.done():
                    break
                # Between REST lookups keep listening for the WS push.
                try:
                    result = await asyncio.wait_for(
                        asyncio.shield(fut),
                        timeout=min(interval,
                                    max(0.0, deadline - time.time())))
                except asyncio.TimeoutError:
                    interval = min(interval * 2, 0.5)
            if result is None and fut.done() and not fut.cancelled():
                result = fut.result()
        if result is None and reduce_only and is_ask is not None:
            # Reduce-only order against a flat/opposite aggregate is
            # dropped by the venue with NO terminal WS push and NO
            # inactive-order row (2026-12-20). It can never fill:
            # confirm it as canceled-reduce-only instead of timing
            # out (and being retried) forever. A filled order would
            # have appeared in the inactive list checked above.
            try:
                auth = await asyncio.wait_for(self.auth_check(), timeout=3.0)
                venue_pos = float(
                    (auth.get("positions") or {}).get(symbol, 0.0))
            except Exception as e:
                log.warning("lighter confirm aggregate check %s", e)
                venue_pos = None
            if venue_pos is not None and not reduce_only_supported(
                    is_ask, venue_pos):
                self.unwatch_order(client_idx)
                self.last_confirm = {
                    "client_order_index": client_idx,
                    "source": "canceled-reduce-only",
                    "confirm_ms": round((time.time() - started) * 1000, 1)}
                return 0.0, 0.0, "canceled-reduce-only"
        if result is None:
            self.unwatch_order(client_idx)
            self.last_confirm = {
                "client_order_index": client_idx, "source": "timeout",
                "confirm_ms": round((time.time() - started) * 1000, 1)}
            return 0.0, 0.0, "fill_confirm_timeout"
        self.last_confirm = {
            "client_order_index": client_idx, "source": result["source"],
            "confirm_ms": round((time.time() - started) * 1000, 1)}
        return result["filled_qty"], result["filled_quote"], None

    async def ioc_order(self, symbol, is_ask, qty, worst_px, reduce_only, client_idx):
        """IOC limit at worst_px. Returns (filled_qty, filled_quote, err).

        Settlement: client_order_index is registered on the
        account_orders WS before sending; terminal push wakes us with
        no fixed sleep. Timeout -> REST lookup of the same index.
        A client_order_index is never sent twice."""
        ratio = ratio_scale(self.cfg, symbol)
        if ratio != 1.0:
            # Pair accounting in io units / scaled prices (ANTH/ANT);
            # convert to actual Lighter qty/px at the client boundary.
            fq, fquote, err = await self._ioc_order_actual(
                symbol, is_ask, qty * ratio, worst_px / ratio,
                reduce_only, client_idx)
            return fq / ratio, fquote, err
        return await self._ioc_order_actual(
            symbol, is_ask, qty, worst_px, reduce_only, client_idx)

    async def _ioc_order_actual(self, symbol, is_ask, qty, worst_px,
                                reduce_only, client_idx):
        import lighter
        m = self.meta[symbol]
        sc = self.signer()
        base_amount = scaled_qty_int(qty, m["size_decimals"])
        if base_amount < 1:
            return 0.0, 0.0, "dust_qty_below_min_unit"
        if (client_idx in self._order_sent
                or client_idx in self._order_pending
                or client_idx in self._order_terminal):
            return 0.0, 0.0, "duplicate_client_order_index"
        price = scaled_int(worst_px, m["price_decimals"])
        fut = self.watch_order(client_idx)
        self._order_sent[client_idx] = symbol
        while len(self._order_sent) > 1024:
            self._order_sent.popitem(last=False)
        started = time.time()
        try:
            tx, resp, err = await sc.create_order(
                market_index=m["market_id"], client_order_index=client_idx,
                base_amount=base_amount, price=price, is_ask=is_ask,
                order_type=lighter.SignerClient.ORDER_TYPE_LIMIT,
                time_in_force=lighter.SignerClient.ORDER_TIME_IN_FORCE_IMMEDIATE_OR_CANCEL,
                order_expiry=lighter.SignerClient.DEFAULT_IOC_EXPIRY,
                reduce_only=reduce_only, api_key_index=self.key_index)
        except Exception as e:
            # Outcome unknown: the order may still settle. Confirm the
            # SAME client_order_index via WS/REST; never resend blind.
            log.warning("lighter create_order outcome unknown %s: %s",
                        client_idx, e)
            return await self._confirm_order(
            symbol, client_idx, fut, started, is_ask=is_ask,
            reduce_only=reduce_only)
        resp_code = getattr(resp, "code", 200) or 200
        if err or resp_code != 200:
            self.unwatch_order(client_idx)
            return 0.0, 0.0, str(err or
                                  f"tx rejected code={resp_code} "
                                  f"msg={getattr(resp, 'message', None)}")
        return await self._confirm_order(
            symbol, client_idx, fut, started, is_ask=is_ask,
            reduce_only=reduce_only)

    async def update_leverage(self, symbol, leverage):
        import lighter
        return await self.signer().update_leverage(
            market_index=self.meta[symbol]["market_id"],
            margin_mode=lighter.SignerClient.CROSS_MARGIN_MODE,
            leverage=leverage, api_key_index=self.key_index)


# ---------- bot ----------
class Bot:
    def __init__(self, cfg):
        self.cfg = cfg
        self.symbols = list(cfg["symbols"].keys())
        self.hl = HLClient(cfg)
        self.lt = LighterClient(cfg)
        self.journal = Journal(os.path.join(BASE, "journal.jsonl"))
        self.io_books = {s: Book() for s in self.symbols}
        self.lt_books = {s: Book() for s in self.symbols}
        self.basis_series = {s: Series(cfg["basis_mean_window_s"]) for s in self.symbols}
        self.rt_series = {s: Series(300) for s in self.symbols}
        self._preload_basis_samples()
        self.pairs = {}  # pair_id -> pair dict (state: maker|position|closing);
        # up to max_pairs_per_symbol pairs may share one symbol
        self.halts = HaltManager(
            cooldown_s=cfg.get("market_halt_cooldown_s", 300),
            window_s=cfg.get("market_halt_window_s", 3600),
            max_per_window=cfg.get("market_halt_max_per_window", 3))
        self.jump_detectors = {s: BasisJumpDetector(
            threshold_bps=cfg["basis_jump_halt_bps"],
            confirm_s=cfg.get("basis_jump_confirm_s", 2.0),
            confirm_samples=cfg.get("basis_jump_confirm_samples", 2))
            for s in self.symbols}
        self.hedge_lock = asyncio.Lock()
        # Push-triggered evaluation (2026-12-21): WS book updates set
        # _book_event; tick_loop wakes immediately instead of polling
        # every 1s, throttled to push_eval_min_interval_s (0.2s).
        # _tick_lock is the in-flight guard: pushes arriving while a
        # tick (incl. order placement) is running only re-set the
        # event and coalesce into ONE follow-up tick, never a second
        # concurrent evaluation.
        self._book_event = asyncio.Event()
        self._tick_lock = asyncio.Lock()
        self._last_eval_start = 0.0
        self._last_series_ts = 0.0
        self.client_idx = int(time.time()) % 1_000_000_000
        self.funding = {}
        self.stale_since = None          # majority-stale (global) since
        self.stale_since_by_symbol = {}  # per-symbol stale since
        self.jump_events = []  # (ts, symbol) recent basis jumps
        self.last_signal_log = {}
        self.seen_io_tids = set()
        self.backfill_tid_remaining = {}  # tid -> unbooked qty (split fills)
        self.pair_seq = 0
        self.last_reconcile_ts = 0.0
        self.reconcile_mismatch_count = {}
        self.enabled = bool(cfg.get("enabled")) and not cfg.get("dry_run", True)

    def _preload_basis_samples(self):
        """Seed basis series from sampler output (v2_samples*.jsonl) so a
        restart does not restart the 30min warmup from zero. Read-only."""
        import glob
        now = time.time()
        cutoff = now - self.cfg["basis_mean_window_s"]
        n = 0
        for path in sorted(glob.glob(os.path.join(BASE, "v2_samples*.jsonl"))):
            try:
                with open(path) as f:
                    for line in f:
                        try:
                            r = json.loads(line)
                        except Exception:
                            continue
                        s = r.get("symbol")
                        if s in self.basis_series and r.get("ts", 0) >= cutoff:
                            self.basis_series[s].add(r["ts"], r["basis"])
                            n += 1
            except OSError:
                continue
        if n:
            spans = {s: round(self.basis_series[s].span()) for s in self.symbols}
            log.info("preloaded %d basis samples, spans_s=%s", n, spans)

    def next_client_idx(self):
        self.client_idx += 1
        return self.client_idx

    @property
    def halt_new(self):
        return self.halts.halted

    @property
    def halt_reason(self):
        return self.halts.reason

    def halt(self, reason):
        """Safety HALT: latches, never auto-recovers (naked/hedge failure,
        mismatch, growth off, loss limits, startup problems)."""
        if self.halts.trigger_safety(reason, time.time()):
            self.journal.write("halt", reason=reason, kind="safety")
            log.error("HALT new opens (safety, latched): %s", reason)

    def halt_market(self, reason, key, repeat_is_new=False, symbol=None):
        """Market pause: symbol=X pauses only X (basis jump / its stale
        book); symbol=None is the global market halt (feed-wide stale)."""
        now = time.time()
        result = self.halts.trigger_market(reason, now, key,
                                           repeat_is_new=repeat_is_new,
                                           symbol=symbol)
        if symbol is not None:
            if result == "triggered":
                self.journal.write("halt", reason=reason, symbol=symbol,
                                   kind="symbol_market",
                                   cooldown_s=self.halts.cooldown_s)
                log.error("PAUSE %s new opens (symbol market, cooldown "
                          "%.0fs): %s", symbol, self.halts.cooldown_s, reason)
            elif result == "latched":
                st = self.halts.symbol_pauses[symbol]
                self.journal.write("halt", reason=reason, symbol=symbol,
                                   kind="symbol_market_latched",
                                   triggers_1h=len(st["trigger_times"]))
                log.error("PAUSE %s new opens (symbol market x%d in 1h, "
                          "latched): %s", symbol,
                          len(st["trigger_times"]), reason)
            return result
        if result == "triggered":
            self.journal.write("halt", reason=reason, kind="market",
                               cooldown_s=self.halts.cooldown_s)
            log.error("HALT new opens (market, cooldown %.0fs): %s",
                      self.halts.cooldown_s, reason)
        elif result == "latched":
            self.journal.write("halt", reason=reason, kind="market_latched",
                               triggers_1h=len(self.halts.market_trigger_times))
            log.error("HALT new opens (market x%d in 1h, latched): %s",
                      len(self.halts.market_trigger_times), reason)
        return result

    def maybe_recover_market_halt(self, now, market_ok, ok_symbols=()):
        reason = self.halts.maybe_recover(now, market_ok)
        if reason is not None:
            self.journal.write("halt_recovered", reason=reason, kind="market")
            log.warning("market HALT recovered after cooldown: %s", reason)
            for p in self.pairs.values():
                p.pop("halt_cancelled", None)
        for symbol, sreason in self.halts.maybe_recover_symbols(
                now, set(ok_symbols)):
            self.journal.write("halt_recovered", reason=sreason,
                               symbol=symbol, kind="symbol_market")
            log.warning("symbol pause recovered %s after cooldown: %s",
                        symbol, sreason)
            for pair in self.pairs.values():
                if pair["symbol"] == symbol:
                    pair.pop("halt_cancelled", None)
        self.halts._prune_inactive(now)
        return reason

    async def validate_meta(self):
        await self.hl.resolve_meta(self.symbols)
        await self.lt.resolve_meta(self.symbols)
        exp = self.cfg["expected_meta"]
        for s in self.symbols:
            h, l, e = self.hl.meta.get(s), self.lt.meta.get(s), exp[s]
            if not h or not l:
                raise RuntimeError(f"meta missing {s}")
            checks = [
                (h["universe_index"], e["hl_universe_index"], "hl_universe_index"),
                (h["sz_decimals"], e["hl_sz_decimals"], "hl_sz_decimals"),
                (l["market_id"], e["lighter_market_id"], "lighter_market_id"),
                (l["size_decimals"], e["lighter_size_decimals"], "lighter_size_decimals"),
                (l["price_decimals"], e["lighter_price_decimals"], "lighter_price_decimals"),
            ]
            for got, want, name in checks:
                if got != want:
                    raise RuntimeError(f"meta drift {s} {name}: got {got} want {want}")
            if h["growth"] != "enabled":
                self.halt(f"growthMode not enabled {s}: {h['growth']}")
            log.info("meta %s hl_asset=%s szDec=%s iso=%s growth=%s lt_market=%s "
                     "sizeDec=%s priceDec=%s", s, h["asset_id"], h["sz_decimals"],
                     h["only_isolated"], h["growth"], l["market_id"],
                     l["size_decimals"], l["price_decimals"])

    def _notify_book(self):
        """Wake tick_loop for push-triggered evaluation. Cheap and
        idempotent: repeated pushes before the next tick coalesce."""
        self._book_event.set()

    # ----- WS feeds -----
    async def hl_ws(self):
        while True:
            try:
                async with websockets.connect(HL_WS, ping_interval=20) as ws:
                    for s in self.symbols:
                        await ws.send(json.dumps({"method": "subscribe", "subscription": {
                            "type": "bbo", "coin": f"io:{s}"}}))
                    await ws.send(json.dumps({"method": "subscribe", "subscription": {
                        "type": "userFills", "user": self.hl.main}}))
                    await ws.send(json.dumps({"method": "subscribe", "subscription": {
                        "type": "orderUpdates", "user": self.hl.main}}))
                    async for raw in ws:
                        msg = json.loads(raw)
                        ch, data = msg.get("channel"), msg.get("data") or {}
                        if ch == "bbo":
                            # Top-of-book only (2026-12-22, user-approved
                            # trial): ~255ms frames vs l2Book fast ~537ms.
                            # Single level per side; locked_spreads gates
                            # triggers on touch notional >= $100.
                            sym = data.get("coin", "").split(":")[-1]
                            if sym in self.io_books:
                                lv = data.get("bbo") or [None, None]
                                if lv[0] and lv[1]:
                                    self.io_books[sym] = Book(
                                        bids=[(float(lv[0]["px"]),
                                               float(lv[0]["sz"]))],
                                        asks=[(float(lv[1]["px"]),
                                               float(lv[1]["sz"]))],
                                        ts=time.time(),
                                        exch_ts=(float(data["time"]) / 1000.0
                                                 if data.get("time")
                                                 else 0.0))
                                    self._notify_book()
                        elif ch == "userFills" and not data.get("isSnapshot"):
                            for f in data.get("fills", []):
                                await self.on_io_fill(f)
            except Exception as e:
                log.warning("hl ws reconnect: %s", e)
                await asyncio.sleep(2)

    async def lt_ws(self):
        # Lighter WS sends a full snapshot then incremental diffs
        # (size "0.000" removes the level). Maintain local books.
        state = {s: {"bids": {}, "asks": {}} for s in self.symbols}
        while True:
            try:
                async with websockets.connect(LIGHTER_WS, ping_interval=20) as ws:
                    for s in self.symbols:
                        state[s] = {"bids": {}, "asks": {}}
                        await ws.send(json.dumps({"type": "subscribe", "channel":
                            f"order_book/{self.lt.meta[s]['market_id']}"}))
                    async for raw in ws:
                        msg = json.loads(raw)
                        chan = msg.get("channel", "")
                        if not chan.startswith("order_book"):
                            continue
                        mid = chan.replace("/", ":").split(":")[-1]
                        sym = next((s for s in self.symbols
                                    if str(self.lt.meta[s]["market_id"]) == mid), None)
                        if not sym:
                            continue
                        ob = msg.get("order_book") or {}
                        is_snapshot = msg.get("type") is None
                        for side in ("bids", "asks"):
                            levels = ob.get(side) or []
                            if is_snapshot:
                                state[sym][side] = {}
                            for x in levels:
                                px, sz = float(x["price"]), float(x["size"])
                                if sz <= 0:
                                    state[sym][side].pop(px, None)
                                else:
                                    state[sym][side][px] = sz
                        ratio = ratio_scale(self.cfg, sym)
                        bids = sorted(((px * ratio, sz / ratio) for px, sz
                                       in state[sym]["bids"].items()),
                                      reverse=True)[:50]
                        asks = sorted((px * ratio, sz / ratio) for px, sz
                                      in state[sym]["asks"].items())[:50]
                        if bids and asks and bids[0][0] < asks[0][0]:
                            self.lt_books[sym] = Book(bids=bids, asks=asks,
                                                      ts=time.time())
                            self._notify_book()
            except Exception as e:
                log.warning("lighter ws reconnect: %s", e)
                await asyncio.sleep(2)

    # ----- fills / hedging -----
    def _route_io_fill(self, sym, oid, is_buy):
        """Pick the pair a fill belongs to when several pairs share a
        symbol: exact oid match first; else the pair awaiting an order
        response (fill raced place_*); else the only state/direction-
        compatible pair; else oldest compatible + HALT (never drop)."""
        cands = [q for q in self.pairs.values() if q["symbol"] == sym
                 and q["state"] in ("maker", "opening", "position",
                                    "closing")]
        if not cands:
            return None
        if oid:
            for q in cands:
                if q.get("io_oid") and int(oid) == int(q["io_oid"]):
                    return q
        # closing-side fill -> closing pair; opening-side -> maker/position
        compat = [q for q in cands
                  if (q["state"] == "closing")
                  != (((q["direction"] == "buy_io") == is_buy))]
        awaiting = [q for q in compat if q.get("awaiting_io_fill")]
        if len(awaiting) == 1:
            return awaiting[0]
        if len(compat) == 1:
            return compat[0]
        if compat:
            self.journal.write("io_fill_ambiguous", symbol=sym, oid=oid,
                               candidates=[q.get("id") for q in compat])
            self.halt(f"ambiguous io fill {sym} oid={oid}")
            return compat[0]
        return cands[0] if len(cands) == 1 else None

    async def on_io_fill(self, f):
        sym = f.get("coin", "").split(":")[-1]
        oid = f.get("oid")
        p = self._route_io_fill(sym, oid, f.get("side") == "B")
        if not p:
            return
        tid = f.get("tid")
        if tid is not None:
            if tid in self.seen_io_tids:
                return
            self.seen_io_tids.add(tid)
        qty, px = float(f["sz"]), float(f["px"])
        fee = float(f.get("fee", 0))
        is_buy = f.get("side") == "B"
        signed = qty if is_buy else -qty
        opening_side = (p["direction"] == "buy_io") == is_buy
        if p["state"] == "position" and opening_side:
            # Late maker fill after partial-cancel settled the pair
            # (2026-12-18 AMD +0.001 dust silently ignored -> residual).
            # Book it, grow the pair, hedge it immediately.
            p["io_fills"].append((signed, px)); p["io_fee"] += fee
            p["io_filled_qty"] += qty
            p["qty"] = max(p["qty"], p["io_filled_qty"])
            p["partial"].add(qty, px)
            self.journal.write("io_late_fill", symbol=sym, qty=qty, px=px,
                               fee=fee, filled=p["io_filled_qty"],
                               target=p["qty"])
            await self.hedge_partial(p)
            return
        if p["state"] == "closing" and opening_side:
            # Late open fill during close: never silent. finish_pair's
            # fills gate will block pair_closed; halt new opens.
            p["io_fills"].append((signed, px)); p["io_fee"] += fee
            p["io_filled_qty"] += qty
            p["qty"] += qty
            self.journal.write("io_late_fill_closing", symbol=sym, qty=qty,
                               px=px, fee=fee)
            self.halt(f"late io fill during close {sym}")
            return
        if p["state"] == "position":
            self.journal.write("io_unexpected_fill", symbol=sym, qty=qty,
                               px=px, side=f.get("side"))
            return
        if p.get("io_oid") and oid and int(oid) != int(p["io_oid"]):
            # Fill raced the order response (WS fill arrived before
            # place_ioc returned and io_oid was updated): the old code
            # dropped it silently -> io leg closed, local state thought
            # it was still open, close retried 100+ times while the
            # Lighter leg sat naked (2026-12-19 MU). Never drop a fill
            # for this symbol/state; book it and journal the mismatch.
            self.journal.write("io_fill_oid_mismatch", symbol=sym,
                               oid=oid, expected_oid=p.get("io_oid"),
                               qty=qty, px=px, state=p["state"])
        if p["state"] in ("maker", "opening"):
            p["io_fills"].append((signed, px)); p["io_fee"] += fee
            p["io_filled_qty"] += qty
            if p["first_fill_ts"] is None:
                p["first_fill_ts"] = time.time()
            self.journal.write("io_fill", symbol=sym, pair_id=p.get("id"),
                               qty=qty, px=px, fee=fee,
                               filled=p["io_filled_qty"], target=p["qty"])
            if p["state"] == "opening":
                # Dual-taker io-first: WS fill push hedges the filled
                # increment on Lighter immediately, without waiting
                # for the io REST response (~1s). _dual_open settles
                # these tasks and only sends any unattempted remainder.
                self._maybe_ws_hedge(p)
                return
            p["partial"].add(qty, px)
            if p["partial"].ready(flush=p["io_filled_qty"] >= p["qty"] - 1e-9):
                await self.hedge_partial(p)
            if p["io_filled_qty"] >= p["qty"] - 1e-9 and p["state"] == "maker":
                p["state"] = "position"
                p["position_ts"] = time.time()
                self.journal.write("position_open", symbol=sym, pair_id=p.get("id"),
                                   direction=p["direction"], qty=p["qty"],
                                   io_fills=p["io_fills"],
                                   lt_fills=p["lt_fills"],
                                   io_fee_usd=p["io_fee"],
                                   realized_entry_locked_bps=realized_entry_locked_bps(
                                       p["direction"], p["io_fills"],
                                       p["lt_fills"]))
                await self.topup_isolated_margin(p)
        else:
            p["io_fills"].append((signed, px)); p["io_fee"] += fee
            p["close_filled_qty"] += qty
            self.journal.write("io_close_fill", symbol=sym, qty=qty, px=px, fee=fee)
            if p.get("close_dual"):
                # Dual-taker io-first close: WS fill push hedges the
                # closed increment on Lighter immediately (see open).
                self._maybe_ws_hedge(p)
                return
            p["partial"].add(qty, px)
            if p["partial"].ready(flush=p["close_filled_qty"] >= p["qty"] - 1e-9):
                await self.hedge_partial(p, closing=True)
            if p["close_filled_qty"] >= p["qty"] - 1e-9:
                await self.finish_pair(p, "maker_close")

    async def topup_isolated_margin(self, p):
        """AMD/META isolated: bring isolated margin to $30/pair (3.3x effective
        at $100 notional). Failure halts new opens; pair stays managed."""
        if not self.cfg["symbols"][p["symbol"]]["io_isolated"]:
            return
        target = self.cfg.get("isolated_margin_target_usd", 30)
        base = self.cfg["notional_usd"] / self.cfg["leverage"]
        extra = target - base
        if extra <= 0:
            return
        try:
            resp = await self.hl.update_isolated_margin(
                p["symbol"], p["direction"] == "buy_io", extra)
            ok = isinstance(resp, dict) and resp.get("status") == "ok"
            self.journal.write("isolated_margin_topup", symbol=p["symbol"],
                               extra_usd=extra, ok=ok, resp=str(resp)[:300])
            if not ok:
                self.halt(f"isolated margin topup failed {p['symbol']}")
        except Exception as e:
            self.journal.write("isolated_margin_topup", symbol=p["symbol"],
                               extra_usd=extra, ok=False, err=str(e))
            self.halt(f"isolated margin topup error {p['symbol']}: {e}")

    async def hedge_partial(self, p, closing=False):
        async with self.hedge_lock:
            if p["partial"].qty <= 0:
                return
            qty, avg_px = p["partial"].take()
            lt_dec = (self.lt.meta.get(p["symbol"]) or {}).get(
                "size_decimals",
                symbol_qty_decimals(self.cfg, p["symbol"])[1])
            qty = round_qty(qty, lt_dec)
            direction = p["direction"]
            if not closing:
                lt_is_ask = direction == "buy_io"
                locked = p["entry_locked_bps"]
                bound_dir = direction
            else:
                lt_is_ask = direction == "sell_io"
                locked = p.get("exit_locked_bps", 0.0)
                bound_dir = "sell_io" if direction == "buy_io" else "buy_io"
            lt_reduce_only = closing
            if closing:
                # Net-position口径 (2026-12-22 MU mixed direction):
                # opposite pairs net into one venue position, so a
                # close hedge may need to INCREASE the aggregate
                # (offset by the opposite pairs). Reduce-only then
                # can never fill (2026-12-20 vanishing orders) --
                # send without reduce-only instead of skipping the
                # hedge; qty is still this pair's slice only.
                try:
                    auth = await asyncio.wait_for(self.lt.auth_check(), timeout=3.0)
                    venue_pos = float(
                        (auth.get("positions") or {}).get(p["symbol"], 0.0))
                except Exception as e:
                    log.warning("hedge aggregate check %s", e)
                    venue_pos = self._agg_pair_net(p["symbol"])[1]
                signed_qty = -qty if lt_is_ask else qty
                lt_reduce_only = reduce_only_for_net(
                    venue_pos, signed_qty,
                    dust_tolerance(self.cfg, p["symbol"]))
                if not lt_reduce_only:
                    self.journal.write(
                        "hedge_net_non_reduce_only", symbol=p["symbol"],
                        closing=True, qty=qty, venue_pos=venue_pos)
            naked_since = time.time()
            filled_total, quote_total = 0.0, 0.0
            canceled_reduce_only = False
            for i, ladder in enumerate(hedge_ladders(self.cfg)):
                remain = round_qty(qty - filled_total, lt_dec)
                if remain <= 0:
                    break
                # Reprice off the CURRENT Lighter book on every attempt
                # (incl. retry-loop rounds): never reuse a stale io-anchored
                # bound the market has already moved through.
                lt_book = self.lt_books[p["symbol"]]
                fresh = lt_book.age(time.time()) < 10
                lt_bid = lt_book.bid if fresh else None
                lt_ask = lt_book.ask if fresh else None
                worst = hedge_worst_price_live(avg_px, bound_dir, locked,
                                               ladder, lt_bid, lt_ask)
                fq, fquote, err = await self.lt.ioc_order(
                    p["symbol"], lt_is_ask, remain, worst,
                    reduce_only=lt_reduce_only,
                    client_idx=self.next_client_idx())
                self.journal.write("lighter_hedge", symbol=p["symbol"],
                                   pair_id=p.get("id"), closing=closing,
                                   attempt=i, ladder_bps=ladder, worst_px=worst,
                                   lt_bid=lt_bid, lt_ask=lt_ask,
                                   req_qty=remain, filled_qty=fq,
                                   filled_quote=fquote, err=err,
                                   confirm_source=self.lt.last_confirm.get("source"),
                                   confirm_ms=self.lt.last_confirm.get("confirm_ms"),
                                   client_order_index=self.lt.last_confirm.get(
                                       "client_order_index"))
                filled_total += fq; quote_total += fquote
                if err == "canceled-reduce-only":
                    canceled_reduce_only = True
                    break
                if err == "fill_confirm_timeout":
                    # Outcome unknown: do NOT blindly fire the next
                    # ladder rung (the first order may still settle).
                    # Naked-leg HALT + delayed retry/reconcile handles it.
                    break
                if time.time() - naked_since > self.cfg["naked_warn_s"]:
                    log.error("NAKED >%ss symbol=%s filled=%s/%s",
                              self.cfg["naked_warn_s"], p["symbol"], filled_total, qty)
            if filled_total > 0:
                avg_lt = quote_total / filled_total
                signed = -filled_total if lt_is_ask else filled_total
                p["lt_fills"].append((signed, avg_lt))
                if not closing:
                    p["lt_entry_px"] = avg_lt
                    p["hedged_qty"] += filled_total
            naked_qty = round_qty(qty - filled_total, lt_dec)
            if canceled_reduce_only and closing:
                # Aggregate cannot support this reduce-only close;
                # excess is offset by other pairs. No HALT/retry loop.
                self.journal.write(
                    "hedge_skip_aggregate_flat", symbol=p["symbol"],
                    closing=True, qty=naked_qty, venue_pos=0.0)
                return
            if 0 < naked_qty and is_dust_qty(naked_qty, lt_dec):
                # Dust remainder (<=1 min unit): treat hedge as complete.
                # Journal it, do NOT latch safety HALT or retry forever
                # (2026-12-18 NVDA 0.001 float-tail incident).
                p["dust_qty"] = round(p.get("dust_qty", 0.0) + naked_qty, 10)
                log.warning("hedge dust tolerance %s closing=%s "
                            "unhedged=%.6f (<=1 unit); treating as hedged",
                            p["symbol"], closing, naked_qty)
                self.journal.write("hedge_dust_tolerance",
                                   symbol=p["symbol"], closing=closing,
                                   unhedged_qty=naked_qty, req_qty=qty,
                                   filled_qty=filled_total)
                return
            if naked_qty > 0:
                log.error("NAKED LEG %s closing=%s unhedged=%.6f of %.6f "
                          "(io avg px %.4f); HALT new opens, cancelling "
                          "other maker orders, retrying hedge with backoff",
                          p["symbol"], closing, naked_qty, qty, avg_px)
                self.journal.write("naked_leg", symbol=p["symbol"],
                                   closing=closing, unhedged_qty=naked_qty,
                                   req_qty=qty, filled_qty=filled_total)
                self.halt(f"hedge incomplete {p['symbol']} "
                          f"{filled_total}/{qty}")
                p["partial"].add(naked_qty, avg_px)
                if not p.get("hedge_retry_running"):
                    asyncio.create_task(self.cancel_other_makers(p.get("id")))
                if not p.get("hedge_retry_running"):
                    asyncio.create_task(self.hedge_retry_loop(p, closing))
                return

    async def cancel_other_makers(self, except_id):
        """On hedge failure: pull every other unfilled io maker so no new
        leg can fill while we are naked / halted."""
        for q in list(self.pairs.values()):
            if q.get("id") == except_id or q["state"] != "maker":
                continue
            await self.cancel_io_maker(q, "hedge_failure_halt")
            if q["io_filled_qty"] <= 0:
                self.pairs.pop(q.get("id"), None)
            # partially filled maker stays; tick_maker halt guard settles it

    async def hedge_retry_loop(self, p, closing):
        if p.get("hedge_retry_running"):
            return
        p["hedge_retry_running"] = True
        started = time.time()
        try:
            attempt = 0
            while p["partial"].qty > 0:
                delay = hedge_retry_delay(attempt)
                log.warning("hedge retry %s in %.0fs (attempt %d, naked "
                            "qty=%.6f, naked for %.0fs)", p["symbol"], delay,
                            attempt + 1, p["partial"].qty,
                            time.time() - started)
                await asyncio.sleep(delay)
                if p["partial"].qty <= 0:
                    return
                await self.hedge_partial(p, closing=closing)
                attempt += 1
                if closing and p["partial"].qty <= 0 \
                        and p.get("id") in self.pairs \
                        and p.get("close_filled_qty", 0) >= p["qty"] - 1e-9:
                    # Hedge finally complete: now (and only now) the pair
                    # may be journaled closed.
                    await self.finish_pair(
                        p, p.get("close_reason") or "maker_close")
                    return
                if time.time() - started > 1800:
                    log.error("NAKED LEG %s hedge retry exhausted after "
                              "30min; manual intervention required",
                              p["symbol"])
                    self.journal.write("naked_leg_retry_exhausted",
                                       symbol=p["symbol"], closing=closing,
                                       unhedged_qty=p["partial"].qty)
                    return
        finally:
            p["hedge_retry_running"] = False

    # ----- dual-taker helpers -----
    def _extract_ioc(self, resp):
        """(oid, filled_qty, avg_px) from an HL IOC order response."""
        try:
            st = resp["response"]["data"]["statuses"][0]
            if "filled" in st:
                f = st["filled"]
                return (f.get("oid"), float(f.get("totalSz") or 0),
                        float(f.get("avgPx") or 0) or None)
            if "resting" in st:
                return st["resting"].get("oid"), 0.0, None
        except Exception:
            pass
        return None, 0.0, None

    async def _wait_io_booked(self, p, target_qty, closing=False,
                              timeout_s=3.0):
        """Wait until WS fills book target_qty on this pair; REST
        userFills backfill (tid-deduped) if WS lags. Returns booked."""
        key = "close_filled_qty" if closing else "io_filled_qty"
        deadline = time.time() + timeout_s
        backfilled = False
        while time.time() < deadline:
            if p.get(key, 0.0) >= target_qty - 1e-9:
                return p[key]
            if not backfilled and time.time() > deadline - timeout_s + 1.0:
                backfilled = True
                await self._backfill_io_side(p, closing=closing)
            await asyncio.sleep(0.05)
        return p.get(key, 0.0)

    def _agg_pair_net(self, symbol):
        """Aggregate (io, lt) net qty across ALL pairs of a symbol,
        from booked fills. Opposite-direction pairs net into one
        venue position; close reduce-only flags must be decided
        against this net, not the single pair (2026-12-22 MU)."""
        io_net = lt_net = 0.0
        for q in self.pairs.values():
            if q["symbol"] != symbol:
                continue
            io_net += sum(x for x, _ in q.get("io_fills", []))
            lt_net += sum(x for x, _ in q.get("lt_fills", []))
        return io_net, lt_net

    def _close_age_ms(self, symbol):
        return book_exch_age_ms(self.io_books[symbol], time.time())

    def _age_gate_blocked(self, p, reason):
        """io bbo exchange age > gate (default 400ms): do not send
        a close/reduce order off a stale quote (phantom spread).
        Pair returns to position management; next fresh frame
        re-evaluates. Journal throttled per pair (push eval is
        0.2s-cadence, would spam). Returns True if blocked."""
        gate = self.cfg.get("close_age_gate_ms", 400.0)
        if not gate:
            return False
        age_ms = self._close_age_ms(p["symbol"])
        if age_ms <= gate:
            return False
        now = time.time()
        if now - p.get("_age_gate_log_ts", 0.0) >= 5.0:
            p["_age_gate_log_ts"] = now
            self.journal.write(
                "close_age_gate_skip", symbol=p["symbol"],
                pair_id=p.get("id"), reason=reason,
                age_ms=round(age_ms, 1), gate_ms=gate)
        p["close_dual"] = False
        p["close_deadline"] = None
        if p["state"] == "closing":
            p["state"] = "position"
        return True

    # ----- WS-fill push hedge (2026-12-21) -----
    # io IOC REST response takes ~1s, but the userFills WS push
    # arrives earlier. Register a per-pair context before sending
    # the io IOC; each booked WS fill spawns an increment hedge on
    # Lighter sized to the cumulative io filled qty minus what was
    # already attempted, so duplicate pushes (tid-deduped in
    # on_io_fill) and split fills can never double-hedge. The main
    # _dual_open/_dual_close flow settles these tasks after the
    # REST response and only sends any unattempted remainder
    # (e.g. fill booked via REST backfill, no WS push), then the
    # existing delta reconcile handles Lighter shortfall/excess.
    def _dual_ctx_new(self, p, kind, io_send_qty, lt_send_qty,
                      lt_is_ask, reduce_only, plan_dir, slip,
                      booked_before=0.0):
        ctx = {"kind": kind, "io_send_qty": io_send_qty,
               "lt_send_qty": lt_send_qty, "lt_is_ask": lt_is_ask,
               "reduce_only": reduce_only, "plan_dir": plan_dir,
               "slip": slip, "booked_before": booked_before,
               "lt_attempted": 0.0, "lt_filled": 0.0, "sends": 0,
               "lt_err": None, "lock": asyncio.Lock(), "tasks": set(),
               "started": time.time(), "first_send_ts": None}
        p["dual_ctx"] = ctx
        return ctx

    def _maybe_ws_hedge(self, p):
        ctx = p.get("dual_ctx")
        if not ctx:
            return
        task = asyncio.create_task(self._ws_hedge_increment(p, ctx))
        ctx["tasks"].add(task)
        task.add_done_callback(ctx["tasks"].discard)

    def _lt_limit_fresh(self, symbol, plan_dir, qty, slip, lt_is_ask,
                        fallback=None):
        """Lighter IOC limit off the CURRENT book: depth-plan limit
        when the plan covers the qty, else touch +/- slip bound."""
        plan = plan_crossable(
            self.io_books[symbol], self.lt_books[symbol], plan_dir,
            qty, min_edge_bps=-1e9, slippage_bps=slip)
        if plan is not None and plan["qty"] >= qty * 0.9:
            return plan["lt_limit_px"]
        book = self.lt_books[symbol]
        touch = book.bid if lt_is_ask else book.ask
        if not touch:
            return fallback
        f = slip / 1e4
        return touch * (1 - f if lt_is_ask else 1 + f)

    async def _ws_hedge_increment(self, p, ctx):
        symbol = p["symbol"]
        lt_dec = symbol_qty_decimals(self.cfg, symbol)[1]
        dust = dust_tolerance(self.cfg, symbol)
        async with ctx["lock"]:
            if ctx["kind"] == "open":
                io_cum = p.get("io_filled_qty", 0.0)
                target = io_cum
            else:
                io_cum = (p.get("close_filled_qty", 0.0)
                          - ctx["booked_before"])
                # Close the slice matching io fills, plus any LT
                # remainder beyond the io remainder (io leg was
                # already partly closed). Never ahead of io fills
                # beyond that excess: no reverse naked leg if the
                # io IOC ends partial.
                excess = max(0.0, ctx["lt_send_qty"]
                             - ctx["io_send_qty"])
                target = min(ctx["lt_send_qty"], excess + io_cum)
            target = round_qty(max(0.0, target), lt_dec)
            increment = round_qty(target - ctx["lt_attempted"], lt_dec)
            if increment <= dust:
                return
            lt_limit = self._lt_limit_fresh(
                symbol, ctx["plan_dir"], increment, ctx["slip"],
                ctx["lt_is_ask"])
            if lt_limit is None:
                # No book to price against: leave unattempted, the
                # next fill / main flow retries the cumulative qty.
                self.journal.write(
                    "dual_ws_hedge_no_book", symbol=symbol,
                    pair_id=p.get("id"), kind=ctx["kind"],
                    io_cum=io_cum, increment=increment)
                return
            # Mark attempted BEFORE sending: an unknown-outcome
            # error must not be resent by the next fill increment;
            # main-flow delta reconcile owns any shortfall.
            ctx["lt_attempted"] = round_qty(
                ctx["lt_attempted"] + increment, lt_dec)
            ctx["sends"] += 1
            if ctx["first_send_ts"] is None:
                ctx["first_send_ts"] = time.time()
            sent_ts = time.time()
            try:
                async with self.hedge_lock:
                    fq, fquote, err = await self.lt.ioc_order(
                        symbol, ctx["lt_is_ask"], increment, lt_limit,
                        reduce_only=ctx["reduce_only"],
                        client_idx=self.next_client_idx())
            except Exception as e:
                log.error("ws hedge lt leg error %s: %s", symbol, e)
                fq, fquote, err = 0.0, 0.0, str(e)
            if fq > 0:
                signed = -fq if ctx["lt_is_ask"] else fq
                p["lt_fills"].append((signed, fquote / fq))
                ctx["lt_filled"] += fq
                if ctx["kind"] == "open":
                    p["hedged_qty"] = p.get("hedged_qty", 0.0) + fq
            if err:
                ctx["lt_err"] = err
            self.journal.write(
                "dual_ws_hedge", symbol=symbol, pair_id=p.get("id"),
                kind=ctx["kind"], io_cum=io_cum,
                lt_send_qty=increment, lt_filled=fq, lt_err=err,
                lt_limit_px=lt_limit,
                send_after_io_ms=round(
                    (sent_ts - ctx["started"]) * 1000, 1),
                confirm_source=self.lt.last_confirm.get("source"),
                confirm_ms=self.lt.last_confirm.get("confirm_ms"))

    async def _settle_dual_ctx(self, p, ctx):
        """Wait out WS hedge tasks (incl. any spawned while waiting),
        then detach the context so reconcile owns the delta."""
        if ctx is None:
            return
        while ctx["tasks"]:
            await asyncio.gather(*list(ctx["tasks"]),
                                 return_exceptions=True)
        if p.get("dual_ctx") is ctx:
            p.pop("dual_ctx", None)

    async def _backfill_io_side(self, p, closing=False):
        """Book missed io fills for one side from REST, tid-deduped and
        capped at this pair's deficit (split fills across pairs)."""
        try:
            fills = await self.hl.info(
                {"type": "userFills", "user": self.hl.main})
        except Exception as e:
            log.warning("dual backfill fills %s", e)
            return 0
        n = 0
        since_ms = int(((p.get("close_start_ts") if closing else None)
                        or p.get("maker_ts") or 0) * 1000)
        for f in fills or []:
            if f.get("coin", "").split(":")[-1] != p["symbol"]:
                continue
            if int(f.get("time", 0)) < since_ms - 60000:
                continue
            is_buy = f.get("side") == "B"
            opening_side = (p["direction"] == "buy_io") == is_buy
            if opening_side == closing:
                continue
            tid = f.get("tid")
            if tid is not None and tid in self.seen_io_tids \
                    and tid not in self.backfill_tid_remaining:
                continue
            qty, px = float(f["sz"]), float(f["px"])
            fee = float(f.get("fee", 0))
            if tid is not None and tid in self.backfill_tid_remaining:
                qty = self.backfill_tid_remaining.pop(tid)
            booked = (p.get("close_filled_qty", 0.0) if closing
                      else p.get("io_filled_qty", 0.0))
            deficit = p["qty"] - booked
            if deficit <= 0:
                break
            if qty > deficit + 1e-12:
                fee = fee * deficit / qty if qty else fee
                if tid is not None:
                    self.backfill_tid_remaining[tid] = qty - deficit
                qty = deficit
            if tid is not None:
                self.seen_io_tids.add(tid)
            signed = qty if is_buy else -qty
            p["io_fills"].append((signed, px))
            p["io_fee"] += fee
            if closing:
                p["close_filled_qty"] = booked + qty
            else:
                p["io_filled_qty"] = booked + qty
            n += 1
            self.journal.write("io_fill_backfilled", symbol=p["symbol"],
                               closing=closing, qty=qty, px=px, fee=fee)
        return n

    async def _lt_trim_excess(self, p, excess_signed):
        """Reduce-only trim of excess Lighter delta (dual-taker partial
        fill: Lighter filled more than io). Tight slip ladder."""
        symbol = p["symbol"]
        qty = round_qty(abs(excess_signed),
                        symbol_qty_decimals(self.cfg, symbol)[1])
        if qty <= dust_tolerance(self.cfg, symbol):
            return True
        is_ask = excess_signed > 0  # excess long -> sell; excess short -> buy
        # Cap at the aggregate venue position: other pairs net into
        # the same position, and a reduce-only trim beyond it is
        # dropped by the venue with no terminal record (2026-12-20).
        try:
            auth = await asyncio.wait_for(self.lt.auth_check(), timeout=3.0)
            venue_pos = float((auth.get("positions") or {}).get(symbol, 0.0))
        except Exception as e:
            log.warning("trim aggregate check %s", e)
            venue_pos = None
        if venue_pos is not None:
            cap = round_qty(
                trim_cap_qty(excess_signed, venue_pos,
                             dust_tolerance(self.cfg, symbol)),
                symbol_qty_decimals(self.cfg, symbol)[1])
            if cap < qty:
                self.journal.write(
                    "lt_delta_trim_capped", symbol=symbol, is_ask=is_ask,
                    req_qty=qty, cap_qty=cap, venue_pos=venue_pos)
                qty = cap
            if qty <= dust_tolerance(self.cfg, symbol):
                return True
        filled = 0.0
        for slip in (self.cfg.get("dual_taker_open_slippage_bps",
                                  self.cfg.get("dual_taker_slippage_bps", 1.5)),
                     5.0, 10.0):
            remain = round_qty(qty - filled,
                               symbol_qty_decimals(self.cfg, symbol)[1])
            if remain <= 0:
                break
            book = self.lt_books[symbol]
            touch = book.bid if is_ask else book.ask
            if not touch:
                break
            worst = touch * (1 - slip / 1e4) if is_ask \
                else touch * (1 + slip / 1e4)
            fq, fquote, err = await self.lt.ioc_order(
                symbol, is_ask, remain, worst, reduce_only=True,
                client_idx=self.next_client_idx())
            self.journal.write("lt_delta_trim", symbol=symbol,
                               pair_id=p.get("id"), is_ask=is_ask,
                               req_qty=remain, filled_qty=fq,
                               filled_quote=fquote, err=err, slip_bps=slip,
                               confirm_source=self.lt.last_confirm.get("source"),
                               confirm_ms=self.lt.last_confirm.get("confirm_ms"))
            if fq > 0:
                signed = -fq if is_ask else fq
                p["lt_fills"].append((signed, fquote / fq))
                filled += fq
            if err in ("fill_confirm_timeout", "canceled-reduce-only"):
                break
        return qty - filled <= dust_tolerance(self.cfg, symbol)

    # ----- open / close -----
    async def try_open(self, symbol, direction, info):
        cfg = self.cfg
        if not trade_enabled(cfg, symbol):
            return False
        if self.halts.halted_for(symbol):
            return False
        if not can_open_symbol(cfg, self.pairs, symbol):
            return False
        px = info["io_px"]
        qty = cfg["notional_usd"] / px
        sz_dec = self.hl.meta[symbol]["sz_decimals"]
        qty = round_qty(qty, sz_dec)
        if qty * px < 10:
            return False
        try:
            hl_usdc, _ = await self.hl.balances()
            lt_auth = await self.lt.auth_check()
        except Exception as e:
            log.warning("balance precheck failed %s", e); return False
        mp = cfg.get("margin_precheck_usd", {})
        need_hl = mp.get("io_isolated", 30) if cfg["symbols"][symbol]["io_isolated"] \
            else mp.get("io_cross", 25)
        need_lt = mp.get("lighter", 25)
        if hl_usdc < need_hl or lt_auth.get("available_balance", 0) < need_lt:
            # margin short: skip this pair, do not HALT (other pairs may fit)
            log.info("skip open %s: balance hl=%.2f(need %s) lt=%.2f(need %s)",
                     symbol, hl_usdc, need_hl,
                     lt_auth.get("available_balance", 0), need_lt)
            return False
        is_buy = direction == "buy_io"
        dual = bool(cfg.get("dual_taker_enabled"))
        plan = None
        if dual:
            # Signal is unchanged (4/4 maker-touch entry_locked); the
            # executable dual-taker entry must additionally clear the
            # per-level marginal depth gate covering taker fees.
            min_edge = cfg.get(
                "dual_taker_min_marginal_edge_bps",
                cfg.get("io_taker_fee_bps", 0.9)
                + cfg.get("lighter_taker_fee_bps", 0.0))
            plan = plan_crossable(
                self.io_books[symbol], self.lt_books[symbol], direction,
                qty, min_edge,
                slippage_bps=cfg.get("dual_taker_open_slippage_bps",
                                     cfg.get("dual_taker_slippage_bps", 1.5)))
            if plan is None or plan["qty"] < qty * 0.9:
                log.info("skip open %s dual depth gate plan=%s qty=%s",
                         symbol, plan, qty)
                self.journal.write(
                    "dual_open_depth_skip", symbol=symbol,
                    direction=direction, req_qty=qty,
                    plan_qty=(plan or {}).get("qty"),
                    avg_edge_bps=(plan or {}).get("avg_edge_bps"),
                    worst_edge_bps=(plan or {}).get("worst_edge_bps"))
                return False
            qty = math.floor(plan["qty"] * (10 ** sz_dec)) / (10 ** sz_dec)
            if qty * px < 10:
                return False
        self.pair_seq += 1
        pid = f"{symbol}-{int(time.time())}-{self.pair_seq}"
        cloid = "0x" + hashlib.md5(f"{time.time()}{pid}".encode()).hexdigest()
        p = {"id": pid, "slots": 1,
             "symbol": symbol, "direction": direction, "qty": qty,
             "state": "opening" if dual else "maker",
             "io_px": px, "entry_locked_bps": info["entry"],
             "roundtrip_bps": info["roundtrip"], "basis_bps": info["basis_bps"],
             "io_fills": [], "lt_fills": [], "io_fee": 0.0, "lt_fee": 0.0,
             "io_filled_qty": 0.0, "close_filled_qty": 0.0, "hedged_qty": 0.0,
             "partial": PartialHedge(cfg["partial_hedge_min_usd"]),
             "maker_ts": time.time(), "first_fill_ts": None,
             "position_ts": None, "reprices": 0, "io_oid": None,
             "cloid": cloid, "last_recheck": time.time(),
             "ladder_tier": info.get("ladder_tier"),
             "ladder_threshold_bps": info.get("ladder_threshold_bps"),
             "ladder_reduce_count": 0,
             "lt_mid_at_open": self.lt_books[symbol].mid}
        # Re-check HALT right before placing: a hedge failure in another
        # pair may have halted while balance prechecks were in flight
        # (2026-12-18 META maker opened 1s after hedge-incomplete HALT).
        if self.halts.halted_for(symbol) or \
                not can_open_symbol(cfg, self.pairs, symbol):
            log.warning("open aborted pre-place %s halt=%s", symbol,
                        self.halt_reason
                        or self.halts.symbol_pause_reason(symbol))
            return False
        # Reserve the slot before placing so a fill racing the order
        # response routes to this pair (awaiting_io_fill) and the cap
        # counts it immediately.
        p["awaiting_io_fill"] = True
        self.pairs[pid] = p
        if dual:
            return await self._dual_open(p, plan, info, cloid)
        try:
            resp = await self.hl.place_alo(symbol, is_buy, px, qty, False, cloid)
        except Exception:
            if p["io_filled_qty"] <= 0:
                self.pairs.pop(pid, None)
            raise
        finally:
            p["awaiting_io_fill"] = False
        oid = self._extract_oid(resp)
        if oid is None:
            if p["io_filled_qty"] <= 0:
                self.pairs.pop(pid, None)
            self.journal.write("io_order_rejected", symbol=symbol, resp=str(resp)[:500])
            return False
        p["io_oid"] = oid
        self.journal.write("io_maker_open", symbol=symbol, direction=direction,
                           px=px, qty=qty, oid=oid, pair_id=pid,
                           entry_locked_bps=info["entry"],
                           roundtrip_bps=info["roundtrip"],
                           open_pairs=len(self.pairs))
        return True

    async def _dual_open(self, p, plan, info, cloid):
        """Sequential io-first dual-taker open (2026-12-21).
        io IOC first; zero fill aborts WITHOUT sending Lighter
        (no trim churn). WS fill pushes hedge each filled increment
        on Lighter immediately (no waiting for the io REST
        response); this flow then sends only any unattempted
        remainder, sized to the io filled qty and repriced off the
        fresh book (+1.5bp open slip bound). Partial delta is
        immediately hedged (io excess) or reduce-only trimmed
        (Lighter excess)."""
        symbol, direction, qty = p["symbol"], p["direction"], p["qty"]
        is_buy = direction == "buy_io"
        lt_is_ask = is_buy
        self.journal.write(
            "dual_open_start", symbol=symbol, direction=direction, qty=qty,
            pair_id=p["id"], io_limit_px=plan["io_limit_px"],
            lt_limit_px=plan["lt_limit_px"],
            plan_avg_edge_bps=plan["avg_edge_bps"],
            plan_worst_edge_bps=plan["worst_edge_bps"],
            entry_locked_bps=info["entry"])
        started = time.time()
        open_slip = self.cfg.get(
            "dual_taker_open_slippage_bps",
            self.cfg.get("dual_taker_slippage_bps", 1.5))
        ctx = self._dual_ctx_new(
            p, "open", qty, qty, lt_is_ask, False, direction, open_slip)
        ctx["started"] = started
        try:
            io_resp = await self.hl.place_ioc(
                symbol, is_buy, plan["io_limit_px"], qty, False, cloid)
        except Exception as e:
            log.error("dual open io leg error %s: %s", symbol, e)
            io_resp = None
        finally:
            p["awaiting_io_fill"] = False
        oid, io_resp_filled, _ = self._extract_ioc(io_resp) \
            if io_resp is not None else (None, 0.0, None)
        if oid:
            p["io_oid"] = oid
        if io_resp_filled > 0:
            await self._wait_io_booked(p, io_resp_filled, closing=False)
        elif io_explicit_no_fill(io_resp):
            pass  # terminal zero-fill: abort now, no 0.5s wait
        else:
            # Fill may still race in via WS; give it a brief window.
            await self._wait_io_booked(p, qty, closing=False, timeout_s=0.5)
        await self._settle_dual_ctx(p, ctx)
        dust0 = dust_tolerance(self.cfg, symbol)
        if p["io_filled_qty"] <= dust0:
            # io zero-filled: abort, Lighter never sent (no WS fill,
            # so no push hedge could have fired).
            self.pairs.pop(p["id"], None)
            self.journal.write(
                "dual_open_aborted_io_no_fill", symbol=symbol,
                pair_id=p["id"], qty=qty, lt_sent=ctx["sends"] > 0,
                ws_hedge_sends=ctx["sends"],
                io_resp=str(io_resp)[:300],
                elapsed_ms=round((time.time() - started) * 1000, 1))
            return False
        # Hedge exactly the io filled qty: WS push increments may
        # already have attempted some/all of it; send only the
        # unattempted remainder, repriced off the fresh book.
        lt_dec = symbol_qty_decimals(self.cfg, symbol)[1]
        lt_qty = round_qty(p["io_filled_qty"], lt_dec)
        lt_remain = round_qty(lt_qty - ctx["lt_attempted"], lt_dec)
        lt_fq, lt_err = ctx["lt_filled"], ctx["lt_err"]
        if lt_remain > dust0:
            lt_limit = self._lt_limit_fresh(
                symbol, direction, lt_remain, open_slip, lt_is_ask,
                fallback=plan["lt_limit_px"])
            try:
                fq, fquote, lt_err = await self.lt.ioc_order(
                    symbol, lt_is_ask, lt_remain, lt_limit,
                    reduce_only=False, client_idx=self.next_client_idx())
            except Exception as e:
                log.error("dual open lt leg error %s: %s", symbol, e)
                fq, fquote, lt_err = 0.0, 0.0, str(e)
            if fq > 0:
                signed = -fq if lt_is_ask else fq
                p["lt_fills"].append((signed, fquote / fq))
                lt_fq += fq
        p["hedged_qty"] = lt_fq
        self.journal.write(
            "dual_open_fills", symbol=symbol, pair_id=p["id"],
            io_filled=p["io_filled_qty"], lt_send_qty=lt_qty,
            lt_filled=lt_fq, lt_err=lt_err,
            ws_hedge_sends=ctx["sends"],
            ws_hedge_lt_filled=ctx["lt_filled"],
            ws_hedge_first_send_ms=(
                round((ctx["first_send_ts"] - started) * 1000, 1)
                if ctx["first_send_ts"] else None),
            io_fills=p["io_fills"], lt_fills=p["lt_fills"],
            io_resp=str(io_resp)[:300],
            confirm_source=self.lt.last_confirm.get("source"),
            confirm_ms=self.lt.last_confirm.get("confirm_ms"),
            elapsed_ms=round((time.time() - started) * 1000, 1))
        dust = dust_tolerance(self.cfg, symbol)
        # Delta reconcile: io excess -> hedge; Lighter excess -> trim.
        for _ in range(2):
            io_signed = sum(q for q, _ in p["io_fills"])
            lt_signed = sum(q for q, _ in p["lt_fills"])
            delta = io_signed + lt_signed  # 0 when perfectly hedged
            if abs(delta) <= dust:
                break
            if (direction == "buy_io") == (delta > 0):
                # io leg bigger: hedge the excess on Lighter
                excess = abs(delta)
                avg = (sum(abs(q) * px for q, px in p["io_fills"])
                       / max(p["io_filled_qty"], 1e-12))
                p["partial"].add(excess, avg)
                await self.hedge_partial(p, closing=False)
                if p["partial"].qty > dust:
                    break  # naked HALT + retry loop already engaged
            else:
                # Lighter leg bigger: reduce-only trim the excess
                if not await self._lt_trim_excess(p, lt_signed + io_signed):
                    break
        io_signed = sum(q for q, _ in p["io_fills"])
        lt_signed = sum(q for q, _ in p["lt_fills"])
        if abs(io_signed) <= dust and abs(lt_signed) <= dust:
            self.pairs.pop(p["id"], None)
            self.journal.write("dual_open_no_fill", symbol=symbol,
                               pair_id=p["id"])
            return False
        p["qty"] = p["io_filled_qty"]
        p["hedged_qty"] = abs(lt_signed)
        p["state"] = "position"
        p["position_ts"] = time.time()
        realized = realized_entry_locked_bps(direction, p["io_fills"],
                                             p["lt_fills"])
        self.journal.write(
            "position_open", symbol=symbol, pair_id=p["id"],
            direction=direction,
            qty=p["qty"], dual_taker=True,
            realized_entry_locked_bps=realized,
            io_fills=p["io_fills"], lt_fills=p["lt_fills"],
            io_fee_usd=p["io_fee"],
            io_filled=p["io_filled_qty"], lt_filled=abs(lt_signed))
        await self.topup_isolated_margin(p)
        return True

    def _extract_oid(self, resp):
        try:
            st = resp["response"]["data"]["statuses"][0]
            if "resting" in st:
                return st["resting"]["oid"]
            if "filled" in st:
                return st["filled"]["oid"]
        except Exception:
            pass
        return None

    async def cancel_io_maker(self, p, reason):
        if p.get("io_oid"):
            try:
                await self.hl.cancel(p["symbol"], p["io_oid"])
            except Exception as e:
                log.warning("cancel failed %s", e)
            self.journal.write("io_maker_cancel", symbol=p["symbol"], reason=reason)

    async def _dual_close(self, p, reason, qty, partial=False):
        """Sequential io-first dual-taker close (2026-12-21 A+D).
        io IOC goes first; if it fills zero while the Lighter leg is
        still open, abort the close WITHOUT sending Lighter, so both
        legs stay hedged (phantom exit spread = stale io quote).
        WS fill pushes hedge each closed increment on Lighter
        immediately; this flow then sends only any unattempted
        remainder, sized to keep the remainder balanced and
        repriced off the fresh book. Delta:
        Lighter shortfall -> hedge_partial; io shortfall (Lighter
        already closed) -> extra io IOC off the fresh book; Lighter
        excess -> reduce-only trim."""
        symbol, direction = p["symbol"], p["direction"]
        dust0 = dust_tolerance(self.cfg, symbol)
        # Only the still-open remainder of EACH leg is sent. A leg
        # already closed (net fills zero) is never resent on retry
        # (2026-12-20 duplicate Lighter buyback).
        io_send_qty, lt_send_qty = close_leg_quantities(
            direction, p["io_fills"], p["lt_fills"], dust=dust0)
        if partial:
            io_send_qty = min(io_send_qty, qty)
            lt_send_qty = min(lt_send_qty, qty)
        io_send_qty = round_qty(
            io_send_qty, symbol_qty_decimals(self.cfg, symbol)[0])
        lt_send_qty = round_qty(
            lt_send_qty, symbol_qty_decimals(self.cfg, symbol)[1])
        pnl_before = pair_pnl(p["io_fills"], p["lt_fills"],
                              p["io_fee"], p["lt_fee"])
        if io_send_qty <= dust0 and lt_send_qty <= dust0:
            await self.finish_pair(p, reason)
            return
        # Rejection cooldown (2026-12-22): same pair rejected ->
        # no close/reduce retry for 5s (连续挂单防抖). "_remain"
        # continuation of a partially-filled balanced close is
        # not a retry and is exempt.
        if not reason.endswith("_remain") and \
                time.time() < p.get("close_cooldown_until", 0.0):
            p["close_dual"] = False
            p["close_deadline"] = None
            if p["state"] == "closing":
                p["state"] = "position"
            return
        # Age gate: io bbo exchange age >400ms -> do not send
        # close/reduce off a stale (phantom) quote.
        if io_send_qty > dust0 and self._age_gate_blocked(p, reason):
            return
        qty = max(io_send_qty, lt_send_qty)
        p["close_dual"] = True
        if not reason.endswith("_remain"):
            p["dual_close_rounds"] = 0
        p["close_start_ts"] = time.time()
        p["close_deadline"] = time.time() + 3600  # inflight guard
        # Exit direction is the mirror entry direction for plan math:
        # buy_io position exits sell-io/buy-LT = "sell_io" plan.
        exit_dir = "sell_io" if direction == "buy_io" else "buy_io"
        # Slippage bound stays fixed at config (6bp; user rejected
        # widening/dynamic slip 2026-12-22). Age only gates/logs.
        age_ms = self._close_age_ms(symbol)
        close_slip = self.cfg.get(
            "dual_taker_close_slippage_bps",
            self.cfg.get("dual_taker_slippage_bps", 1.5))
        plan = plan_crossable(
            self.io_books[symbol], self.lt_books[symbol], exit_dir, qty,
            min_edge_bps=-1e9,  # closing must execute; plan only prices it
            slippage_bps=close_slip)
        io_book, lt_book = self.io_books[symbol], self.lt_books[symbol]
        is_buy = direction == "sell_io"
        if plan is not None and plan["qty"] >= qty * 0.9:
            io_limit, lt_limit = plan["io_limit_px"], plan["lt_limit_px"]
        else:
            # Thin book: touch +/- close_slip fallback, still bounded.
            io_touch = io_book.ask if is_buy else io_book.bid
            lt_touch = lt_book.bid if is_buy else lt_book.ask
            f = close_slip / 1e4
            io_limit = io_touch * (1 + f if is_buy else 1 - f)
            lt_limit = lt_touch * (1 - f if is_buy else 1 + f)
        lt_is_ask = direction == "sell_io"
        # Net-position reduce-only flags (mixed-direction pairs):
        # only reduce-only when the order opposes and fits inside
        # the aggregate venue net; otherwise send plain (qty is
        # still capped at this pair's remainder).
        agg_io, agg_lt = self._agg_pair_net(symbol)
        io_reduce_only = reduce_only_for_net(
            agg_io, io_send_qty if is_buy else -io_send_qty, dust0)
        lt_reduce_only = reduce_only_for_net(
            agg_lt, -lt_send_qty if lt_is_ask else lt_send_qty, dust0)
        cloid = "0x" + hashlib.md5(
            f"dualclose{time.time()}{symbol}".encode()).hexdigest()
        self.journal.write(
            "dual_close_start", symbol=symbol, reason=reason, qty=qty,
            io_send_qty=io_send_qty, lt_send_qty=lt_send_qty,
            io_limit_px=io_limit, lt_limit_px=lt_limit,
            plan_avg_edge_bps=(plan or {}).get("avg_edge_bps"),
            io_age_ms=round(age_ms, 1), close_slip_bps=round(close_slip, 3),
            agg_io=agg_io, agg_lt=agg_lt,
            io_reduce_only=io_reduce_only, lt_reduce_only=lt_reduce_only)
        started = time.time()
        booked_before = p.get("close_filled_qty", 0.0)
        io_resp = None
        ctx = None
        if io_send_qty > dust0:
            ctx = self._dual_ctx_new(
                p, "close", io_send_qty, lt_send_qty, lt_is_ask,
                lt_reduce_only, exit_dir, close_slip,
                booked_before=booked_before)
            ctx["started"] = started
            p["awaiting_io_fill"] = True
            try:
                io_resp = await self.hl.place_ioc(
                    symbol, is_buy, io_limit, io_send_qty,
                    io_reduce_only, cloid)
            except Exception as e:
                log.error("dual close io leg error %s: %s", symbol, e)
                io_resp = None
            finally:
                p["awaiting_io_fill"] = False
        if io_resp is not None and \
                "Reduce only order would increase position" in str(io_resp):
            if not io_reduce_only:
                # We did not send reduce-only (net口径): this error
                # cannot mean io-leg-flat. Abort with cooldown, no
                # HALT (2026-12-22 MU mixed-direction misjudgment).
                self.journal.write(
                    "close_reduce_only_unexpected", symbol=symbol,
                    agg_io=agg_io, resp=str(io_resp)[:300])
                p["close_dual"] = False
                p["close_deadline"] = None
                p["state"] = "position"
                p["close_cooldown_until"] = time.time() + self.cfg.get(
                    "close_reject_cooldown_s", 5.0)
                await self._settle_dual_ctx(p, ctx)
                return
            self.journal.write("close_reduce_only_flat", symbol=symbol,
                               resp=str(io_resp)[:300])
            self.halt(f"io leg flat but pair open {symbol}; reconciling")
            p["close_dual"] = False
            await self._settle_dual_ctx(p, ctx)
            await self.reconcile_pair(p, reason="reduce_only_flat")
            return
        oid, io_resp_filled, _ = self._extract_ioc(io_resp) \
            if io_resp is not None else (None, 0.0, None)
        if oid:
            p["io_oid"] = oid
        if io_send_qty > dust0:
            if io_resp_filled > 0:
                await self._wait_io_booked(
                    p, booked_before + io_resp_filled, closing=True)
            elif io_explicit_no_fill(io_resp):
                pass  # terminal zero-fill: abort now, no 0.5s wait
            else:
                await self._wait_io_booked(p, p["qty"], closing=True,
                                           timeout_s=0.5)
        await self._settle_dual_ctx(p, ctx)
        io_filled_now = p.get("close_filled_qty", 0.0) - booked_before
        if io_send_qty > dust0 and io_filled_now <= dust0 \
                and lt_send_qty > dust0:
            # A: io leg zero-filled and Lighter was never sent, so
            # both legs are still hedged. Abort back to position
            # management; the exit signal re-evaluates next tick.
            # Not a naked incomplete close: no retry count / HALT.
            p["close_dual"] = False
            p["close_retry_count"] = 0
            p["close_deadline"] = None
            p["state"] = "position"
            # Rejection cooldown: 5s before this pair may retry a
            # close/reduce (防连续挂单被拒).
            cooldown_s = self.cfg.get("close_reject_cooldown_s", 5.0)
            p["close_cooldown_until"] = time.time() + cooldown_s
            self.journal.write(
                "dual_close_aborted_io_no_fill", symbol=symbol,
                reason=reason, io_send_qty=io_send_qty,
                lt_send_qty=lt_send_qty,
                lt_sent=bool(ctx and ctx["sends"] > 0),
                ws_hedge_sends=ctx["sends"] if ctx else 0,
                io_resp=str(io_resp)[:300],
                io_age_ms=round(age_ms, 1),
                close_slip_bps=round(close_slip, 3),
                cooldown_s=cooldown_s,
                elapsed_ms=round((time.time() - started) * 1000, 1))
            return
        # Size Lighter to keep the remainder balanced: full LT qty
        # only when io closed its full remainder; io partial -> LT
        # closes the same slice. io already flat -> full LT remainder.
        if io_send_qty <= dust0:
            lt_close_qty = lt_send_qty
        else:
            lt_close_qty = lt_send_qty - max(
                0.0, io_send_qty - io_filled_now)
        lt_dec = symbol_qty_decimals(self.cfg, symbol)[1]
        lt_close_qty = round_qty(
            max(0.0, min(lt_send_qty, lt_close_qty)), lt_dec)
        # WS push increments may already have attempted some/all of
        # lt_close_qty; send only the unattempted remainder.
        lt_attempted = ctx["lt_attempted"] if ctx else 0.0
        lt_remain = round_qty(lt_close_qty - lt_attempted, lt_dec)
        lt_fq = ctx["lt_filled"] if ctx else 0.0
        lt_err = ctx["lt_err"] if ctx else None
        if lt_remain > dust0:
            # D: reprice Lighter off the fresh book.
            lt_limit = self._lt_limit_fresh(
                symbol, exit_dir, lt_remain, close_slip, lt_is_ask,
                fallback=lt_limit)
            lt_ro_now = reduce_only_for_net(
                self._agg_pair_net(symbol)[1],
                -lt_remain if lt_is_ask else lt_remain, dust0)
            try:
                fq, fquote, lt_err = await self.lt.ioc_order(
                    symbol, lt_is_ask, lt_remain, lt_limit,
                    reduce_only=lt_ro_now,
                    client_idx=self.next_client_idx())
            except Exception as e:
                log.error("dual close lt leg error %s: %s", symbol, e)
                fq, fquote, lt_err = 0.0, 0.0, str(e)
            if fq > 0:
                signed = -fq if lt_is_ask else fq
                p["lt_fills"].append((signed, fquote / fq))
                lt_fq += fq
        self.journal.write(
            "dual_close_fills", symbol=symbol, reason=reason,
            io_close_filled=p.get("close_filled_qty", 0.0),
            io_filled_now=io_filled_now, lt_send_qty=lt_close_qty,
            lt_filled=lt_fq, lt_err=lt_err,
            ws_hedge_sends=ctx["sends"] if ctx else 0,
            ws_hedge_lt_filled=ctx["lt_filled"] if ctx else 0.0,
            ws_hedge_first_send_ms=(
                round((ctx["first_send_ts"] - started) * 1000, 1)
                if ctx and ctx["first_send_ts"] else None),
            io_resp=str(io_resp)[:300],
            confirm_source=self.lt.last_confirm.get("source"),
            confirm_ms=self.lt.last_confirm.get("confirm_ms"),
            elapsed_ms=round((time.time() - started) * 1000, 1))
        dust = dust_tolerance(self.cfg, symbol)
        for _ in range(2):
            io_net = sum(q for q, _ in p["io_fills"])
            lt_net = sum(q for q, _ in p["lt_fills"])
            if abs(io_net) <= dust and abs(lt_net) <= dust:
                break
            if partial and abs(io_net + lt_net) <= dust and abs(io_net) > dust:
                break  # ladder reduce done; remainder stays as position
            if abs(io_net + lt_net) <= dust and abs(io_net) > dust:
                # Both legs partially closed equally: dual-close the
                # remainder now (bounded rounds, then retry backoff).
                rounds = p.get("dual_close_rounds", 0) + 1
                p["dual_close_rounds"] = rounds
                if rounds <= 2:
                    await self._dual_close(p, reason + "_remain",
                                           abs(io_net))
                    return
                break
            if abs(io_net) > dust and abs(lt_net) <= dust + abs(io_net) \
                    and (io_net + lt_net) * (1 if direction == "buy_io"
                                             else -1) > dust:
                # io still open, Lighter already closed past it:
                # extra io IOC for the remaining io qty.
                remain = round_qty(
                    abs(io_net), symbol_qty_decimals(self.cfg, symbol)[0])
                # D: fresh book, never the pre-send snapshot.
                fresh_io = self.io_books[symbol]
                touch = fresh_io.ask if is_buy else fresh_io.bid
                f = close_slip / 1e4
                px = touch * (1 + f if is_buy else 1 - f)
                cloid2 = "0x" + hashlib.md5(
                    f"dualclose2{time.time()}{symbol}".encode()).hexdigest()
                io_ro_now = reduce_only_for_net(
                    self._agg_pair_net(symbol)[0],
                    remain if is_buy else -remain, dust)
                p["awaiting_io_fill"] = True
                try:
                    resp2 = await self.hl.place_ioc(
                        symbol, is_buy, px, remain, io_ro_now, cloid2)
                finally:
                    p["awaiting_io_fill"] = False
                _, filled2, _ = self._extract_ioc(resp2)
                self.journal.write(
                    "dual_close_io_topup", symbol=symbol, qty=remain,
                    limit_px=px, filled=filled2,
                    io_resp=str(resp2)[:300])
                if filled2 > 0:
                    await self._wait_io_booked(
                        p, p.get("close_filled_qty", 0.0) + filled2,
                        closing=True)
                else:
                    break
            elif abs(lt_net + io_net) > dust and abs(io_net) <= dust:
                # io flat, Lighter excess remains: trim reduce-only
                # (capped at aggregate; no progress -> stop, bounded
                # retry/HALT below handles it, never loop).
                before = lt_net
                if not await self._lt_trim_excess(p, lt_net):
                    break
                if abs(sum(q for q, _ in p["lt_fills"]) - before) <= dust:
                    break
            else:
                # Lighter close shortfall vs io closed: hedge the rest.
                shortfall = abs(io_net + lt_net)
                avg = (sum(abs(q) * px for q, px in p["io_fills"]
                           if (q > 0) != (direction == "buy_io"))
                       / max(p.get("close_filled_qty", 0.0), 1e-12))
                p["partial"].add(shortfall, avg or io_limit)
                await self.hedge_partial(p, closing=True)
                if p["partial"].qty > dust:
                    break
        io_net = sum(q for q, _ in p["io_fills"])
        lt_net = sum(q for q, _ in p["lt_fills"])
        if abs(io_net) <= dust and abs(lt_net) <= dust:
            p["close_dual"] = False
            await self.finish_pair(p, reason)
            return
        if partial and abs(io_net + lt_net) <= dust and abs(io_net) > dust:
            # Ladder $50 reduce complete, both legs balanced on the
            # remainder: book partial pnl, pair continues as position.
            net_partial = pair_pnl(p["io_fills"], p["lt_fills"],
                                   p["io_fee"], p["lt_fee"]) - pnl_before
            p["ladder_booked_pnl"] = p.get("ladder_booked_pnl", 0.0) \
                + net_partial
            p["ladder_reduced"] = True
            p["ladder_reduce_count"] = \
                int(p.get("ladder_reduce_count") or 0) + 1
            p["qty"] = abs(io_net)
            p["close_filled_qty"] = 0.0
            p["close_dual"] = False
            p["close_retry_count"] = 0
            p["close_deadline"] = None
            p["state"] = "position"
            self.journal.write(
                "ladder_reduce", symbol=symbol, pair_id=p.get("id"),
                direction=direction, reason=reason,
                net_pnl_usd=round(net_partial, 6),
                ladder_reduce_count=p["ladder_reduce_count"],
                remain_qty=p["qty"], io_fills=p["io_fills"],
                lt_fills=p["lt_fills"], funding="unknown")
            log.info("ladder reduce %s remain qty=%s partial pnl=%.4f",
                     symbol, p["qty"], net_partial)
            return
        # Incomplete: bounded retry via tick closing deadline, 1s
        # interval + exhaustion HALT (never blind-loop). A surviving
        # naked leg must not wait out a 30s backoff.
        n = p.get("close_retry_count", 0) + 1
        p["close_retry_count"] = n
        delay = close_retry_delay(n)
        p["close_deadline"] = time.time() + delay
        self.journal.write("dual_close_incomplete", symbol=symbol,
                           io_net=io_net, lt_net=lt_net, try_count=n,
                           retry_in_s=delay)
        if n >= self.cfg.get("close_retry_max", 5):
            p["close_blocked"] = True
            p["close_deadline"] = time.time() + 86400
            self.halt(f"dual close retry exhausted {symbol} x{n}")

    async def start_close(self, p, reason, taker=False):
        symbol, direction = p["symbol"], p["direction"]
        # Rejection cooldown: no close retry within 5s of a reject.
        cooldown_until = p.get("close_cooldown_until", 0.0)
        if time.time() < cooldown_until:
            if p["state"] == "closing":
                p["close_deadline"] = cooldown_until
            return
        qty = p["qty"] - (p.get("close_filled_qty", 0.0)
                          if p["state"] == "closing" else 0.0)
        qty = round_qty(max(qty, 0.0),
                        symbol_qty_decimals(self.cfg, symbol)[0])
        is_buy = direction == "sell_io"
        spreads = locked_spreads(self.io_books[symbol], self.lt_books[symbol],
                                 self.cfg["notional_usd"])
        if spreads:
            p["exit_locked_bps"] = spreads[direction]["exit"]
        self.journal.write("close_start", symbol=symbol, reason=reason, taker=taker)
        if p["state"] != "closing" and not p.get("close_filled_qty"):
            p["close_filled_qty"] = 0.0
        p["state"] = "closing"
        p["close_reason"] = reason
        p["close_taker"] = taker
        if self.cfg.get("dual_taker_enabled"):
            await self._dual_close(p, reason, qty)
            return
        if self._age_gate_blocked(p, reason):
            return
        io_ro = reduce_only_for_net(
            self._agg_pair_net(symbol)[0],
            qty if is_buy else -qty, dust_tolerance(self.cfg, symbol))
        io_book = self.io_books[symbol]
        cloid = "0x" + hashlib.md5(f"close{time.time()}{symbol}".encode()).hexdigest()
        if taker:
            # 20bp through touch; hl_price_str rounds to HL's 5 sig figs
            # (bid*0.999 unrounded was rejected every time, GOOGL loop).
            px = (io_book.ask * 1.002) if is_buy else (io_book.bid * 0.998)
            p["awaiting_io_fill"] = True
            try:
                resp = await self.hl.place_ioc(symbol, is_buy, px, qty, io_ro, cloid)
            finally:
                p["awaiting_io_fill"] = False
            oid = self._extract_oid(resp)
            if oid:
                p["io_oid"] = oid
                p["close_retry_count"] = 0
                p["close_deadline"] = time.time() + 60
            elif io_ro and \
                    "Reduce only order would increase position" in str(resp):
                # Venue says io leg is already flat: a close fill was
                # missed locally. Reconcile from real positions/fills
                # and close the surviving Lighter leg; never retry the
                # same reduce-only order blindly. (Net口径 non-reduce
                # orders never take this branch: mixed-direction
                # aggregate is not io-leg-flat.)
                self.journal.write("close_reduce_only_flat", symbol=symbol,
                                   resp=str(resp)[:300])
                self.halt(f"io leg flat but pair open {symbol}; reconciling")
                await self.reconcile_pair(p, reason="reduce_only_flat")
            else:
                # Never loop blind: journal the venue error and back off.
                n = p.get("close_retry_count", 0) + 1
                p["close_retry_count"] = n
                delay = min(300.0, 60.0 * (2 ** (n - 1)))
                log.error("taker close rejected %s (try %d, retry in %.0fs): %s",
                          symbol, n, delay, str(resp)[:300])
                self.journal.write("close_order_error", symbol=symbol,
                                   try_count=n, retry_in_s=delay,
                                   resp=str(resp)[:500])
                p["close_deadline"] = time.time() + delay
                if n >= self.cfg.get("close_retry_max", 5):
                    p["close_blocked"] = True
                    p["close_deadline"] = time.time() + 86400
                    self.journal.write("close_retry_exhausted",
                                       symbol=symbol, try_count=n)
                    self.halt(f"close retry exhausted {symbol} x{n}")
        else:
            px = close_maker_price(direction, io_book)
            p["awaiting_io_fill"] = True
            try:
                resp = await self.hl.place_alo(symbol, is_buy, px, qty, io_ro, cloid)
            finally:
                p["awaiting_io_fill"] = False
            oid = self._extract_oid(resp)
            if oid is None:
                log.warning("close maker rejected %s, taker fallback", symbol)
                await self.start_close(p, reason + "_maker_rejected", taker=True)
                return
            p["io_oid"] = oid
            p["close_px"] = px
            p["close_maker_ts"] = time.time()
            p["close_last_reprice_ts"] = p["close_maker_ts"]
            p["close_deadline"] = time.time() + self.cfg.get("close_maker_max_s", 20)

    async def reprice_close_maker(self, p, now):
        """Follow the io touch every few seconds during a maker close.
        Cancel, let any in-flight fill land, then re-place only the
        remaining qty at the fresh touch (reduce-only, never crosses).
        Past the close deadline, or on rejection, go taker instead."""
        if not close_maker_reprice_due(p, now, self.cfg):
            return False
        symbol, direction = p["symbol"], p["direction"]
        px = close_maker_price(direction, self.io_books[symbol])
        if not px:
            p["close_last_reprice_ts"] = now
            return False
        if p.get("close_px") and abs(px - p["close_px"]) <= 1e-9:
            p["close_last_reprice_ts"] = now
            return False
        if self._close_age_ms(symbol) > self.cfg.get(
                "close_age_gate_ms", 400.0):
            # Stale quote: keep resting maker, do not cancel/replace
            # off a phantom price; next fresh frame reprices.
            p["close_last_reprice_ts"] = now
            return True
        p["close_repricing"] = True
        try:
            old_px = p.get("close_px")
            await self.cancel_io_maker(p, "close_reprice")
            await asyncio.sleep(1)  # let any in-flight close fill arrive
            if self.pairs.get(p.get("id")) is not p or p["state"] != "closing":
                return True
            remain = round_qty(
                max(p["qty"] - p.get("close_filled_qty", 0.0), 0.0),
                symbol_qty_decimals(self.cfg, symbol)[0])
            if remain <= dust_tolerance(self.cfg, symbol):
                return True
            if time.time() >= p.get("close_deadline", 0):
                await self.start_close(p, "close_retry", taker=True)
                return True
            px = close_maker_price(direction, self.io_books[symbol]) or px
            is_buy = direction == "sell_io"
            cloid = "0x" + hashlib.md5(
                f"close-reprice{time.time()}{symbol}".encode()).hexdigest()
            io_ro = reduce_only_for_net(
                self._agg_pair_net(symbol)[0],
                remain if is_buy else -remain,
                dust_tolerance(self.cfg, symbol))
            resp = await self.hl.place_alo(symbol, is_buy, px, remain,
                                           io_ro, cloid)
            oid = self._extract_oid(resp)
            if oid is None:
                log.warning("close reprice rejected %s, taker fallback",
                            symbol)
                await self.start_close(
                    p, (p.get("close_reason") or "close")
                    + "_close_reprice_rejected", taker=True)
                return True
            p["io_oid"] = oid
            p["close_px"] = px
            p["close_last_reprice_ts"] = time.time()
            self.journal.write("close_maker_reprice", symbol=symbol,
                               old_px=old_px, px=px, qty=remain, oid=oid)
            return True
        finally:
            p["close_repricing"] = False

    async def backfill_io_fills(self, p):
        """Book any io fills for this pair missed by WS (by tid)."""
        try:
            fills = await self.hl.info(
                {"type": "userFills", "user": self.hl.main})
        except Exception as e:
            log.warning("backfill fills %s", e); return 0
        n = 0
        since_ms = int((p.get("position_ts") or p.get("maker_ts") or 0) * 1000)
        for f in fills or []:
            if f.get("coin", "").split(":")[-1] != p["symbol"]:
                continue
            if int(f.get("time", 0)) < since_ms - 60000:
                continue
            tid = f.get("tid")
            if tid is not None and tid in self.seen_io_tids \
                    and tid not in self.backfill_tid_remaining:
                continue
            # Only closing-side fills are backfilled here; opening fills
            # were already booked when the pair opened.
            is_buy = f.get("side") == "B"
            if (p["direction"] == "buy_io") == is_buy:
                continue
            qty, px = float(f["sz"]), float(f["px"])
            fee = float(f.get("fee", 0))
            if tid is not None and tid in self.backfill_tid_remaining:
                qty = self.backfill_tid_remaining.pop(tid)
            # Cap at this pair's remaining close deficit so one fill
            # spanning two same-symbol pairs is split, not double-booked.
            deficit = p["qty"] - p.get("close_filled_qty", 0.0)
            if deficit <= 0:
                break
            if qty > deficit + 1e-12:
                fee = fee * deficit / qty if qty else fee
                if tid is not None:
                    self.backfill_tid_remaining[tid] = qty - deficit
                qty = deficit
            if tid is not None:
                self.seen_io_tids.add(tid)
            signed = qty if is_buy else -qty
            p["io_fills"].append((signed, px)); p["io_fee"] += fee
            p["close_filled_qty"] = p.get("close_filled_qty", 0.0) + qty
            p["partial"].add(qty, px); n += 1
            self.journal.write("io_close_fill_backfilled",
                               symbol=p["symbol"], qty=qty, px=px, fee=fee)
        return n

    async def reconcile_pair(self, p, reason="periodic"):
        """Real positions are truth. If io is flat and Lighter is not,
        that is a naked leg: HALT new opens, backfill io fills, close
        the surviving Lighter leg, finish from real fills."""
        sym = p["symbol"]
        _, state = await self.hl.balances()
        io_qty = 0.0
        for ap in state.get("assetPositions") or []:
            pos = ap.get("position") or {}
            if (pos.get("coin") or "").split(":")[-1] == sym:
                io_qty = float(pos.get("szi") or 0)
        auth = await self.lt.auth_check()
        lt_qty = float((auth.get("positions") or {}).get(sym, 0.0))
        dust = dust_tolerance(self.cfg, sym)
        # Attribute venue aggregate to this pair: subtract other
        # same-symbol pairs' booked net fills.
        for q in self.pairs.values():
            if q is p or q["symbol"] != sym:
                continue
            io_qty -= sum(x for x, _ in q["io_fills"])
            lt_qty -= sum(x for x, _ in q["lt_fills"])
        self.journal.write("reconcile_check", symbol=sym, reason=reason,
                           io_qty=io_qty, lt_qty=lt_qty,
                           state=p["state"])
        if abs(io_qty) <= dust and abs(lt_qty) > dust:
            self.journal.write("naked_leg", symbol=sym, closing=True,
                               unhedged_qty=abs(lt_qty), io_qty=io_qty,
                               lt_qty=lt_qty, reason=reason)
            self.halt(f"naked leg {sym} lt={lt_qty} io flat")
            await self.backfill_io_fills(p)
            if p["partial"].qty <= dust:
                # partial may already have been consumed; size from lt
                p["partial"].add(abs(lt_qty),
                                  abs(p["io_fills"][-1][1]) if p["io_fills"] else 0)
            p["state"] = "closing"
            await self.hedge_partial(p, closing=True)
            if p["partial"].qty <= dust:
                await self.finish_pair(p, p.get("close_reason") or "reconciled_close")
            return True
        if abs(io_qty) <= dust and abs(lt_qty) <= dust and p["state"] == "closing":
            await self.backfill_io_fills(p)
            if p["partial"].qty > dust:
                await self.hedge_partial(p, closing=True)
            await self.finish_pair(p, p.get("close_reason") or "reconciled_close")
            return True
        return False

    async def reconcile_all(self, now):
        if now - self.last_reconcile_ts < self.cfg.get("reconcile_interval_s", 60):
            return
        self.last_reconcile_ts = now
        try:
            _, state = await self.hl.balances()
            io_pos = {}
            for ap in state.get("assetPositions") or []:
                pos = ap.get("position") or {}
                q = float(pos.get("szi") or 0)
                if q:
                    io_pos[(pos.get("coin") or "").split(":")[-1]] = q
            auth = await self.lt.auth_check()
            lt_pos = auth.get("positions") or {}
        except Exception as e:
            log.warning("reconcile fetch %s", e); return
        for sym in self.symbols:
            io_q, lt_q = io_pos.get(sym, 0.0), float(lt_pos.get(sym, 0.0))
            dust = dust_tolerance(self.cfg, sym)
            sym_pairs = [q for q in self.pairs.values()
                         if q["symbol"] == sym
                         and q["state"] in ("position", "closing")]
            naked = (abs(io_q) <= dust) != (abs(lt_q) <= dust)
            if sym_pairs and naked:
                # require 2 consecutive mismatches (fill lag grace)
                c = self.reconcile_mismatch_count.get(sym, 0) + 1
                self.reconcile_mismatch_count[sym] = c
                if c >= 2:
                    for q in sorted(sym_pairs,
                                    key=lambda x: x["state"] != "closing"):
                        if q.get("id") in self.pairs:
                            await self.reconcile_pair(
                                q, reason="periodic_naked")
            elif not sym_pairs and (abs(io_q) > dust or abs(lt_q) > dust):
                c = self.reconcile_mismatch_count.get(sym, 0) + 1
                self.reconcile_mismatch_count[sym] = c
                if c >= 2:
                    self.journal.write("naked_leg", symbol=sym, closing=False,
                                       unhedged_qty=max(abs(io_q), abs(lt_q)),
                                       io_qty=io_q, lt_qty=lt_q,
                                       reason="periodic_no_pair")
                    self.halt(f"venue position without pair {sym} io={io_q} lt={lt_q}")
            else:
                self.reconcile_mismatch_count.pop(sym, None)

    async def finish_pair(self, p, reason):
        if p["partial"].qty > 0:
            await self.hedge_partial(p, closing=True)
        dust = dust_tolerance(self.cfg, p["symbol"])
        if p["partial"].qty > dust + 1e-12 or not pair_fills_complete(
                p["io_fills"], p["lt_fills"], tol=dust + 1e-12):
            # Lighter close fills incomplete: pair stays open/naked, retry
            # loop keeps repricing off the live book. pair_closed must
            # NEVER be written here (2026-12-18 fake +$99.33).
            log.error("finish blocked %s: partial=%.6f io_net=%.6f "
                      "lt_net=%.6f; pair stays open",
                      p["symbol"], p["partial"].qty,
                      sum(q for q, _ in p["io_fills"]),
                      sum(q for q, _ in p["lt_fills"]))
            self.journal.write("pair_close_blocked", symbol=p["symbol"],
                               reason=reason, partial_qty=p["partial"].qty,
                               io_net=sum(q for q, _ in p["io_fills"]),
                               lt_net=sum(q for q, _ in p["lt_fills"]))
            p["state"] = "closing"
            if p["partial"].qty > dust + 1e-12 and \
                    not p.get("hedge_retry_running"):
                asyncio.create_task(self.hedge_retry_loop(p, closing=True))
            return False
        net = pair_pnl(p["io_fills"], p["lt_fills"], p["io_fee"], p["lt_fee"]) \
            - p.get("ladder_booked_pnl", 0.0)
        self.journal.write("pair_closed", symbol=p["symbol"],
                           pair_id=p.get("id"),
                           direction=p["direction"], reason=reason,
                           net_pnl_usd=round(net, 6),
                           io_fills=p["io_fills"], lt_fills=p["lt_fills"],
                           io_fee_usd=p["io_fee"], funding="unknown")
        total, today = self.journal.realized_pnl()
        if today <= -self.cfg["daily_loss_halt_usd"]:
            self.halt(f"daily loss {today:.2f}")
        if total <= -self.cfg["cumulative_loss_halt_usd"]:
            self.halt(f"cumulative loss {total:.2f}")
        self.pairs.pop(p.get("id"), None)
        return True

    def unrealized_bps(self, p):
        if not p["io_fills"] or not p["lt_fills"]:
            return None
        realized = realized_entry_locked_bps(p["direction"], p["io_fills"],
                                             p["lt_fills"])
        if realized is None:
            realized = p["entry_locked_bps"] or 0.0
        if self.cfg.get("dual_taker_enabled"):
            # Executable exit (cross both books) minus round-trip
            # taker fees (io 0.9bp x2, Lighter 0).
            exit_exec = executable_exit_bps(
                self.io_books[p["symbol"]], self.lt_books[p["symbol"]],
                p["direction"], pair_exposure_usd(p, self.cfg))
            if exit_exec is None:
                return None
            fees = 2 * (self.cfg.get("io_taker_fee_bps", 0.9)
                        + self.cfg.get("lighter_taker_fee_bps", 0.0))
            return realized + exit_exec - fees
        spreads = locked_spreads(self.io_books[p["symbol"]],
                                 self.lt_books[p["symbol"]],
                                 self.cfg["notional_usd"])
        if not spreads:
            return None
        exit_locked = spreads[p["direction"]]["exit"]
        return realized + exit_locked - 2 * self.cfg["io_maker_fee_bps"]

    # ----- main tick -----
    def _update_series(self, now):
        """Basis/rt series + jump detection. Kept at the original 1s
        cadence (gated by caller) so push-triggered evaluation does
        not change the statistics the entry gates were tuned on."""
        for s in self.symbols:
            io_b, lt_b = self.io_books[s], self.lt_books[s]
            if io_b.mid and lt_b.mid and io_b.age(now) < 5 and lt_b.age(now) < 5:
                sp = locked_spreads(io_b, lt_b, self.cfg["notional_usd"])
                if sp:
                    det = self.jump_detectors[s]
                    jump = det.feed(sp["basis_bps"], now)
                    if jump is not None:
                        self.halt_market(
                            f"basis jump {s} {jump[0]:.1f}->{jump[1]:.1f}",
                            key=f"basis_jump:{s}",
                            repeat_is_new=True, symbol=s)
                        self.jump_events.append((now, s))
                        self.jump_events = [
                            (t, x) for t, x in self.jump_events
                            if now - t < self.cfg.get(
                                "collective_jump_window_s", 60)]
                        if collective_jump_due(
                                self.jump_events, now,
                                self.cfg.get("collective_jump_window_s", 60),
                                self.cfg.get("collective_jump_min_symbols", 2)):
                            syms = sorted({x for _, x in
                                           self.jump_events})
                            self.halt_market(
                                f"collective basis jump {syms} "
                                f"within {self.cfg.get('collective_jump_window_s', 60)}s",
                                key="collective_jump",
                                repeat_is_new=True)
                    if det.accepted:
                        self.basis_series[s].add(now, sp["basis_bps"])
                        best_entry = max(sp["buy_io"]["entry"],
                                         sp["sell_io"]["entry"])
                        self.rt_series[s].add(now, best_entry)

    async def tick_loop(self):
        """Push-triggered evaluation (2026-12-21, user approved):
        WS book updates wake the loop immediately (was fixed 1s poll,
        ~0.5s average signal delay), throttled to at most one
        evaluation per push_eval_min_interval_s (0.2s). In-flight
        guard: _tick_lock + event coalescing, so pushes during a
        tick/order placement queue exactly one follow-up tick and
        never run a concurrent evaluation. A 1s heartbeat timeout
        keeps stale-book detection / reconcile / funding refresh
        running even if both WS feeds go silent. Series/jump stats
        stay on their original 1s cadence."""
        cfg = self.cfg
        min_interval = float(cfg.get("push_eval_min_interval_s", 0.2))
        last_funding = 0
        log.info("tick_loop push-triggered eval min_interval=%.2fs "
                 "heartbeat=1s series=1s", min_interval)
        while True:
            try:
                await asyncio.wait_for(self._book_event.wait(),
                                       timeout=1.0)
            except asyncio.TimeoutError:
                pass  # heartbeat: stale/reconcile checks still run
            self._book_event.clear()
            wait = self._last_eval_start + min_interval - time.time()
            if wait > 0:
                await asyncio.sleep(wait)
                # Pushes during the throttle wait are covered by the
                # evaluation about to run on the latest books.
                self._book_event.clear()
            async with self._tick_lock:
                now = time.time()
                self._last_eval_start = now
                try:
                    if now - last_funding > 300:
                        last_funding = now
                        try:
                            self.funding = await self.hl.funding_rates()
                            await self.hl.resolve_meta(self.symbols)
                            for s in self.symbols:
                                if self.hl.meta[s]["growth"] != "enabled":
                                    self.halt(f"growthMode off {s}")
                        except Exception as e:
                            log.warning("funding/meta refresh %s", e)
                    if now - self._last_series_ts >= 1.0:
                        self._last_series_ts = now
                        self._update_series(now)
                    if not self.enabled:
                        self.log_signals_dry(now)
                        continue
                    await self.reconcile_all(now)
                    await self.tick_live(now)
                except Exception as e:
                    log.exception("tick error %s", e)

    def log_signals_dry(self, now):
        for s in self.symbols:
            if now - self.last_signal_log.get(s, 0) < 60:
                continue
            sp = locked_spreads(self.io_books[s], self.lt_books[s],
                                self.cfg["notional_usd"])
            if not sp:
                continue
            direction, info = entry_decision(
                s, self.cfg["symbols"][s], sp, self.basis_series[s],
                self.rt_series[s], now, self.cfg)
            self.last_signal_log[s] = now
            log.info("dry %s basis=%+.2f rt_buy=%.2f rt_sell=%.2f decision=%s %s",
                     s, sp["basis_bps"], sp["buy_io"]["roundtrip"],
                     sp["sell_io"]["roundtrip"], direction,
                     info if direction is None else
                     f"entry={info['entry']:.2f} rt={info['roundtrip']:.2f}")

    async def tick_live(self, now):
        cfg = self.cfg
        stale = [s for s in self.symbols
                 if self.io_books[s].age(now) > cfg["book_stale_halt_s"]
                 or self.lt_books[s].age(now) > cfg["book_stale_halt_s"]]
        for s in stale:
            for p in list(self.pairs.values()):
                if p["symbol"] == s and p["state"] == "maker":
                    await self.cancel_io_maker(p, f"stale_book {s}")
                    await self.after_maker_cancel(p)
        # Per-symbol stale: pause only that symbol after >30s stale.
        for s in self.symbols:
            if s in stale:
                since = self.stale_since_by_symbol.setdefault(s, now)
                if stale_halt_due(since, now):
                    self.halt_market(
                        f"stale book {s} for {now - since:.0f}s",
                        key=f"stale_book:{s}", symbol=s)
            else:
                self.stale_since_by_symbol.pop(s, None)
        # Feed-wide stale (majority of symbols): global market halt.
        majority_stale = len(stale) * 2 > len(self.symbols)
        if majority_stale:
            if self.stale_since is None:
                self.stale_since = now
                log.warning("stale book %s (majority); pausing new opens, "
                            "global halt if persists >30s", stale)
            if stale_halt_due(self.stale_since, now):
                self.halt_market(f"stale book {stale} for "
                                 f"{now - self.stale_since:.0f}s",
                                 key="stale_book")
        else:
            self.stale_since = None
        # Auto-recovery: cooldown elapsed + books fresh again (a fresh
        # basis jump during a symbol cooldown would have reset its timer).
        self.maybe_recover_market_halt(
            now, market_ok=not majority_stale,
            ok_symbols=[s for s in self.symbols if s not in stale])
        # US open/close window: no new opens, pull opening makers;
        # position/closing pairs exit normally below.
        no_open = market_no_open_reason(datetime.now(CST), cfg)
        if cfg.get("pause_new_opens"):
            no_open = "manual_pause_new_opens"
        # manage existing pairs
        for p in list(self.pairs.values()):
            if p.get("id") not in self.pairs:
                continue
            if p["state"] == "maker" and no_open:
                await self.cancel_io_maker(p, no_open)
                await self.after_maker_cancel(p)
            elif p["state"] == "maker":
                await self.tick_maker(p, now)
            elif p["state"] == "position":
                await self.tick_position(p, now)
            elif p["state"] == "closing":
                if p.get("close_deadline") and now > p["close_deadline"] and \
                        p["close_filled_qty"] < p["qty"]:
                    log.error("close not filled %s; taker close", p["symbol"])
                    await self.cancel_io_maker(p, "close_timeout")
                    await self.start_close(p, "close_retry", taker=True)
                elif close_maker_reprice_due(p, now, cfg):
                    await self.reprice_close_maker(p, now)
        # open new pairs up to max_pairs total / max_pairs_per_symbol
        # per symbol; a stale/paused symbol only blocks itself
        if no_open:
            return
        if self.halt_new:
            return
        lad = cfg.get("ladder") or {}
        if not lad.get("enabled") and \
                pairs_slots(self.pairs) >= cfg.get("max_pairs", 3):
            return
        if lad.get("enabled") and total_exposure_usd(self.pairs, cfg) \
                + cfg.get("notional_usd", 100.0) > \
                lad.get("max_exposure_usd", 1500.0) + 1e-9:
            return
        total, today = self.journal.realized_pnl()
        if today <= -cfg["daily_loss_halt_usd"] or \
                total <= -cfg["cumulative_loss_halt_usd"]:
            self.halt(f"loss limit today={today:.2f} total={total:.2f}")
            return
        for s in self.symbols:
            if not lad.get("enabled") and \
                    pairs_slots(self.pairs) >= cfg.get("max_pairs", 3):
                break
            if not trade_enabled(cfg, s):
                continue
            if not can_open_symbol(cfg, self.pairs, s) \
                    or self.halts.symbol_paused(s):
                continue
            if self.io_books[s].age(now) > cfg["book_stale_no_open_s"] or \
                    self.lt_books[s].age(now) > cfg["book_stale_no_open_s"]:
                continue
            if in_dividend_window(s, cfg, datetime.now(CST)):
                continue
            sp = locked_spreads(self.io_books[s], self.lt_books[s],
                                cfg["notional_usd"])
            direction, info = entry_decision(
                s, cfg["symbols"][s], sp, self.basis_series[s],
                self.rt_series[s], now, cfg)
            if not direction:
                continue
            if lad.get("enabled"):
                dev_abs = abs(info.get("basis_deviation_bps") or 0.0)
                stop_add = lad.get("stop_add_deviation_bps", 16.0)
                if dev_abs >= stop_add:
                    last = getattr(self, "_ladder_warn_ts", {})
                    if now - last.get(s, 0) > 300:
                        last[s] = now; self._ladder_warn_ts = last
                        log.warning("ladder stop-add %s dev %.2fbp >= %s",
                                    s, dev_abs, stop_add)
                        self.journal.write("ladder_stop_add", symbol=s,
                                           deviation_bps=round(dev_abs, 2))
                    continue
                ths = ladder_thresholds(cfg, s)
                if ths:
                    tier = ladder_tier_count(self.pairs, s, direction)
                    if tier >= len(ths):
                        continue
                    thr = ths[tier]
                    if dev_abs < thr or info["entry"] < thr:
                        continue
                    info["ladder_tier"] = tier + 1
                    info["ladder_threshold_bps"] = thr
            adverse = self.funding.get(s, 0)
            if direction == "buy_io" and adverse > cfg["max_adverse_funding_bps_per_hour"]:
                continue
            if direction == "sell_io" and adverse < -cfg["max_adverse_funding_bps_per_hour"]:
                continue
            await self.try_open(s, direction, info)

    async def tick_maker(self, p, now):
        cfg = self.cfg
        s = p["symbol"]
        if self.halts.halted_for(s) and not p.get("halt_cancelled"):
            # Global halt, or this symbol paused (basis jump/stale): pull
            # this maker instead of repricing it; settle any partial fill
            # via after_maker_cancel. Other symbols' makers are untouched.
            # Position/closing pairs never reach here: exits unaffected.
            p["halt_cancelled"] = True
            await self.cancel_io_maker(
                p, f"halt:{self.halt_reason or self.halts.symbol_pause_reason(s)}")
            await self.after_maker_cancel(p)
            return
        ttl = cfg["symbols"][s]["ttl_s"]
        if now - p["last_recheck"] >= cfg["recheck_interval_s"]:
            p["last_recheck"] = now
            sp = locked_spreads(self.io_books[s], self.lt_books[s],
                                cfg["notional_usd"])
            lt_mid = self.lt_books[s].mid
            adverse_mid = 0.0
            if lt_mid and p["lt_mid_at_open"]:
                move = (lt_mid / p["lt_mid_at_open"] - 1) * 1e4
                adverse_mid = -move if p["direction"] == "buy_io" else move
            entry_floor = cfg.get("maker_entry_floor_bps", 0.5)
            if sp and sp[p["direction"]]["entry"] < entry_floor:
                await self.cancel_io_maker(
                    p, f"entry_locked {sp[p['direction']]['entry']:.2f} "
                       f"< floor {entry_floor}")
                await self.after_maker_cancel(p)
                return
            if adverse_mid > cfg.get("maker_adverse_cancel_bps", 1.0):
                await self.cancel_io_maker(p, f"lt_mid_adverse {adverse_mid:.2f}bp")
                await self.after_maker_cancel(p)
                return
            io_b = self.io_books[s]
            touch = io_b.bid if p["direction"] == "buy_io" else io_b.ask
            if touch and abs(touch - p["io_px"]) > 1e-9 and \
                    p["reprices"] < cfg["max_reprices"] and p["io_filled_qty"] == 0:
                await self.cancel_io_maker(p, "reprice")
                p["reprices"] += 1
                p["io_px"] = touch
                is_buy = p["direction"] == "buy_io"
                cloid = "0x" + hashlib.md5(
                    f"reprice{time.time()}{s}".encode()).hexdigest()
                resp = await self.hl.place_alo(s, is_buy, touch, p["qty"],
                                               False, cloid)
                oid = self._extract_oid(resp)
                if oid is None:
                    self.pairs.pop(p.get("id"), None)
                    return
                p["io_oid"] = oid
                p["lt_mid_at_open"] = lt_mid
        if p.get("id") in self.pairs and now - p["maker_ts"] > ttl and \
                p["io_filled_qty"] < p["qty"]:
            await self.cancel_io_maker(p, "ttl")
            await self.after_maker_cancel(p)

    def _ladder_next_net_tier(self, p):
        """Next net-bp tier for staged reduction (v6.3): net reaching
        1bp reduces one $150 tranche, 2bp the next;
        net >= 3bp (top tier) clears all remaining (tick_position).
        Count of completed reductions picks the tier, so the same
        net level never reduces twice."""
        lad = self.cfg.get("ladder") or {}
        tiers = lad.get("reduce_net_tiers_bps") or [1.0, 2.0, 3.0]
        count = int(p.get("ladder_reduce_count")
                    or (1 if p.get("ladder_reduced") else 0))
        return float(tiers[min(count, len(tiers) - 1)])

    def _ladder_reduce_due(self, p, sp, net_bps, now):
        cfg, s = self.cfg, p["symbol"]
        lad = cfg.get("ladder") or {}
        if not lad.get("enabled") or s == "MU":
            return False
        if net_bps is None or not sp:
            return False
        if net_bps < self._ladder_next_net_tier(p):
            return False
        if pair_exposure_usd(p, cfg) <= lad.get("reduce_usd", 150.0) + 5:
            return False  # last tranche: whole-close branch clears it
        if net_bps >= 3.0:
            return True  # bypass deviation-regression condition
        mean = self.basis_series[s].mean(now, cfg["basis_mean_window_s"])
        if mean is None:
            return False
        dev = sp["basis_bps"] - mean
        if p["direction"] == "sell_io":
            dev = -dev
        return dev <= cfg.get("exit_deviation_max_bps", 1.0)

    async def _ladder_reduce(self, p, net_bps):
        cfg, s = self.cfg, p["symbol"]
        lad = cfg.get("ladder") or {}
        mid = self.io_books[s].mid or p.get("io_px")
        if not mid:
            return
        qty = round_qty(lad.get("reduce_usd", 50.0) / mid,
                        symbol_qty_decimals(cfg, s)[0])
        qty = min(qty, p["qty"] / 2)
        if qty <= dust_tolerance(cfg, s):
            return
        tier = self._ladder_next_net_tier(p)
        reason = f"ladder_reduce net {net_bps:.2f}bp tier {tier:g}bp"
        self.journal.write("close_start", symbol=s, reason=reason,
                           taker=False)
        p["state"] = "closing"
        p["close_reason"] = "ladder_reduce"
        p["close_filled_qty"] = 0.0
        await self._dual_close(p, reason, qty, partial=True)

    def _exit_target_net_bps(self, p):
        cfg, s = self.cfg, p["symbol"]
        target = cfg.get("symbols", {}).get(s, {}).get(
            "exit_target_net_bps", cfg["exit_target_net_bps"])
        lad = cfg.get("ladder") or {}
        if lad.get("enabled") and s != "MU":
            # Remaining/last tranche clears at its next net tier
            # (unreduced $100 pair: 1bp; after one $150 reduction
            # of a $300 pair: 2bp), not immediately at 1bp again.
            target = max(float(target), self._ladder_next_net_tier(p))
        return float(target)

    async def tick_position(self, p, now):
        cfg = self.cfg
        s = p["symbol"]
        if p["partial"].qty > 0:
            return  # hedge incomplete; do not start closing a naked leg
        if now < p.get("close_cooldown_until", 0.0):
            return  # rejection cooldown: no close/reduce retry for 5s
        held = now - (p["position_ts"] or now)
        net_bps = self.unrealized_bps(p)
        est_usd = (net_bps / 1e4 * pair_exposure_usd(p, cfg)) if net_bps is not None else None
        sp = locked_spreads(self.io_books[s], self.lt_books[s],
                            pair_exposure_usd(p, cfg))
        widen = 0.0
        if sp:
            dev = sp["basis_bps"] - p["basis_bps"]
            widen = dev if p["direction"] == "buy_io" else -dev
        realized_entry = realized_entry_locked_bps(
            p["direction"], p["io_fills"], p["lt_fills"])
        if realized_entry is not None and realized_entry < cfg.get(
                "bad_entry_exit_bps", -2.0):
            # Fill was adversely selected far beyond the quoted spread
            # (2026-12-18 AMD real -21bp / META -10bp both ended ~-22bp):
            # exit taker now instead of hoping for reversion.
            await self.start_close(
                p, f"bad_entry_locked {realized_entry:.2f}bp", taker=True)
        elif in_dividend_window(s, cfg, datetime.now(CST)):
            await self.start_close(p, "dividend_window", taker=False)
        elif cfg.get("stop_loss_usd_per_pair") is not None and \
                est_usd is not None and \
                est_usd <= -cfg["stop_loss_usd_per_pair"]:
            await self.start_close(p, f"stop_loss est {est_usd:.2f}", taker=True)
        elif cfg.get("basis_widen_stop_bps") is not None and \
                widen >= cfg["basis_widen_stop_bps"]:
            await self.start_close(p, f"basis_widen {widen:.2f}bp", taker=True)
        elif cfg.get("max_hold_s") is not None and held > cfg["max_hold_s"]:
            await self.start_close(p, "timeout_4h", taker=True)
        elif (cfg.get("ladder") or {}).get("enabled") and s != "MU" \
                and net_bps is not None and net_bps >= float(
                    ((cfg.get("ladder") or {}).get(
                        "reduce_net_tiers_bps") or [1.0, 2.0, 3.0])[-1]):
            # Top net tier: clear all remaining, no staged reduce.
            await self.start_close(
                p, f"net_tier_top_clear net {net_bps:.2f}bp", taker=False)
        elif self._ladder_reduce_due(p, sp, net_bps, now):
            await self._ladder_reduce(p, net_bps)
        elif net_bps is not None and net_bps >= self._exit_target_net_bps(p):
            # v2: prefer exit on basis reversion; if deviation is still
            # wide but locked net already exceeds target by 2bp, take it.
            dev_now = None
            mean = self.basis_series[s].mean(now, cfg["basis_mean_window_s"])
            if sp and mean is not None:
                dev_now = sp["basis_bps"] - mean
                if p["direction"] == "sell_io":
                    dev_now = -dev_now
            regressed = dev_now is None or dev_now <= cfg.get(
                "exit_deviation_max_bps", 1.0)
            exit_target = self._exit_target_net_bps(p)
            if regressed or net_bps >= exit_target + 2:
                await self.start_close(
                    p, f"target net {net_bps:.2f}bp dev {dev_now}", taker=False)

    async def after_maker_cancel(self, p):
        await asyncio.sleep(1)  # let any in-flight fill arrive
        if p["io_filled_qty"] > 0:
            p["qty"] = p["io_filled_qty"]
            if p["partial"].qty > 0:
                await self.hedge_partial(p)
            p["state"] = "position"
            p["position_ts"] = time.time()
            self.journal.write("position_open_partial", symbol=p["symbol"],
                               pair_id=p.get("id"),
                               direction=p["direction"], qty=p["qty"],
                               io_fills=p["io_fills"],
                               lt_fills=p["lt_fills"],
                               io_fee_usd=p["io_fee"],
                               realized_entry_locked_bps=realized_entry_locked_bps(
                                   p["direction"], p["io_fills"],
                                   p["lt_fills"]))
            await self.topup_isolated_margin(p)
        else:
            self.pairs.pop(p.get("id"), None)

    async def recover_state(self):
        """Startup recovery from real venue positions + journal. Matched
        hedged pairs resume position management; any inconsistency HALTs
        new opens with an explicit log/journal record and nothing is
        auto-closed."""
        if not self.enabled:
            return
        _, state = await self.hl.balances()
        io_positions = {}
        for ap in state.get("assetPositions") or []:
            pos = ap.get("position") or {}
            sym = (pos.get("coin") or "").split(":")[-1]
            qty = float(pos.get("szi") or 0)
            if sym and qty != 0:
                io_positions[sym] = (qty, float(pos.get("entryPx") or 0) or None)
        auth = await self.lt.auth_check()
        lt_positions = {s: (d["qty"], d["entry_px"]) for s, d in
                        (auth.get("positions_detail") or {}).items()}
        pairs, problems = build_recovered_pairs(
            io_positions, lt_positions, self.journal.rows(), self.cfg,
            time.time())
        orders = await self.hl.info({"type": "openOrders",
                                     "user": self.hl.main, "dex": self.hl.dex})
        if orders:
            # Resting io orders from the previous process (e.g. an
            # unfilled maker close) are not tracked by this process;
            # cancel them so recovered pairs are managed by exactly one
            # close path. Only orders that survive the cancel (or whose
            # symbol is unknown) count as a recovery problem.
            cancelled = []
            for o in orders:
                sym = (o.get("coin") or "").split(":")[-1]
                if sym in self.hl.meta and o.get("oid"):
                    try:
                        await self.hl.cancel(sym, o["oid"])
                        cancelled.append((o.get("coin"), o["oid"]))
                    except Exception as e:
                        log.error("startup cancel %s %s failed: %s",
                                  o.get("coin"), o.get("oid"), e)
            if cancelled:
                self.journal.write("startup_cancelled_orders",
                                   orders=cancelled)
                log.info("startup cancelled resting io orders: %s", cancelled)
                await asyncio.sleep(1)
                orders = await self.hl.info(
                    {"type": "openOrders", "user": self.hl.main,
                     "dex": self.hl.dex})
                # positions may have changed if an order filled in the
                # cancel window; re-read io positions and rebuild pairs
                _, state = await self.hl.balances()
                io_positions = {}
                for ap in state.get("assetPositions") or []:
                    pos = ap.get("position") or {}
                    sym = (pos.get("coin") or "").split(":")[-1]
                    qty = float(pos.get("szi") or 0)
                    if sym and qty != 0:
                        io_positions[sym] = (
                            qty, float(pos.get("entryPx") or 0) or None)
                pairs, problems = build_recovered_pairs(
                    io_positions, lt_positions, self.journal.rows(),
                    self.cfg, time.time())
        if orders:
            problems.append(f"io open orders at startup: "
                            f"{[(o.get('coin'), o.get('oid')) for o in orders]}")
        if auth.get("open_order_count"):
            problems.append(f"lighter open orders at startup: "
                            f"{auth['open_order_count']}")
        self.pairs.update(pairs)
        for pid, p in pairs.items():
            sym = p["symbol"]
            self.journal.write(
                "state_recovered", symbol=sym, pair_id=pid,
                slots=pair_slots(p), direction=p["direction"],
                qty=p["qty"], io_entry_px=p["io_px"],
                lt_entry_px=p["lt_entry_px"],
                io_fills=p["io_fills"], lt_fills=p["lt_fills"],
                entry_locked_bps=round(p["entry_locked_bps"], 4),
                position_ts=p["position_ts"])
            log.info("RECOVERED pair %s %s qty=%s io_px=%s lt_px=%s "
                     "entry_locked=%.2fbp position_ts=%s", sym,
                     p["direction"], p["qty"], p["io_px"],
                     p["lt_entry_px"], p["entry_locked_bps"],
                     p["position_ts"])
        if problems:
            for prob in problems:
                log.error("RECOVERY MISMATCH: %s", prob)
            self.journal.write("recovery_mismatch", problems=problems,
                               io_positions={k: v[0] for k, v in
                                             io_positions.items()},
                               lt_positions={k: v[0] for k, v in
                                             lt_positions.items()})
            self.halt("startup recovery mismatch: " + "; ".join(problems))
        elif not pairs:
            log.info("recovery: both venues flat, no pairs to resume")

    async def run(self):
        await self.validate_meta()
        auth = await self.lt.auth_check()
        log.info("lighter auth %s", auth)
        hl_usdc, _ = await self.hl.balances()
        log.info("hl unified USDC available=%s enabled=%s", hl_usdc, self.enabled)
        await self.recover_state()
        if self.enabled and startup_balance_halt(
                hl_usdc, auth.get("available_balance", 0), self.pairs):
            self.halt("insufficient balance at startup")
        await asyncio.gather(self.hl_ws(), self.lt_ws(),
                             self.lt.account_orders_ws(self.symbols),
                             self.tick_loop())


async def preflight(cfg):
    bot = Bot(cfg)
    await bot.validate_meta()
    auth = await bot.lt.auth_check()
    print("lighter_auth:", json.dumps(auth, default=str))
    hl_usdc, state = await bot.hl.balances()
    print(f"hl_unified_usdc_available: {hl_usdc}")
    print("hl_io_positions:", state.get("assetPositions"))
    print("hl_funding_bps_per_hour:", await bot.hl.funding_rates())
    # HL signing construct verification: sign dummy action locally, recover signer
    from eth_account import Account
    from eth_account.messages import encode_typed_data
    import msgpack
    from eth_utils import keccak
    action = {"type": "order", "orders": [], "grouping": "na"}
    nonce = int(time.time() * 1000)
    sig = bot.hl.sign_action(action, nonce)
    data = msgpack.packb(action) + nonce.to_bytes(8, "big") + b"\x00"
    typed = {
        "types": {"EIP712Domain": [
            {"name": "name", "type": "string"}, {"name": "version", "type": "string"},
            {"name": "chainId", "type": "uint256"},
            {"name": "verifyingContract", "type": "address"}],
            "Agent": [{"name": "source", "type": "string"},
                      {"name": "connectionId", "type": "bytes32"}]},
        "primaryType": "Agent",
        "domain": {"name": "Exchange", "version": "1", "chainId": 1337,
                   "verifyingContract": "0x0000000000000000000000000000000000000000"},
        "message": {"source": "a", "connectionId": keccak(data)}}
    recovered = Account.recover_message(
        encode_typed_data(full_message=typed),
        vrs=(sig["v"], int(sig["r"], 16), int(sig["s"], 16)))
    api_addr = Account.from_key(bot.hl._load_key()).address
    print(f"hl_sign_recover_match: {recovered.lower() == api_addr.lower()} "
          f"api_wallet={api_addr}")
    print(f"enabled={bot.enabled} (config enabled={cfg.get('enabled')} "
          f"dry_run={cfg.get('dry_run')})")


async def setup_leverage(cfg):
    bot = Bot(cfg)
    await bot.validate_meta()
    lev = cfg["leverage"]
    for s in bot.symbols:
        is_cross = not cfg["symbols"][s]["io_isolated"]
        r = await bot.hl.update_leverage(s, lev, is_cross)
        print(s, "hl leverage", lev, "cross" if is_cross else "isolated", r)
        r2 = await bot.lt.update_leverage(s, lev)
        print(s, "lighter leverage", lev, "cross", r2[1] if r2 else r2, r2[2] if r2 else "")


async def emergency_close(cfg):
    """Cancel io open orders; report positions both venues. Closing positions
    themselves is done by the running bot's taker path or manually in UI --
    this command never guesses direction from stale state."""
    bot = Bot(cfg)
    await bot.validate_meta()
    orders = await bot.hl.info({"type": "openOrders", "user": bot.hl.main,
                                "dex": bot.hl.dex})
    print("io open orders:", json.dumps(orders, default=str)[:2000])
    for o in orders or []:
        sym = o["coin"].split(":")[-1]
        if sym in bot.symbols:
            print("cancel", sym, o["oid"], await bot.hl.cancel(sym, o["oid"]))
    auth = await bot.lt.auth_check()
    print("lighter positions:", auth.get("positions"),
          "available:", auth.get("available_balance"))
    _, state = await bot.hl.balances()
    print("io positions:", state.get("assetPositions"))


def main():
    setup_logging()
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "preflight", "setup-leverage",
                                    "emergency-close"])
    ap.add_argument("--config", default=os.path.join(BASE, "config.json"))
    ap.add_argument("--i-confirm", action="store_true",
                    help="required for setup-leverage / emergency-close")
    args = ap.parse_args()
    cfg = json.load(open(args.config))
    if args.cmd == "preflight":
        asyncio.run(preflight(cfg))
    elif args.cmd == "setup-leverage":
        if not args.i_confirm:
            print("refusing: pass --i-confirm"); sys.exit(2)
        asyncio.run(setup_leverage(cfg))
    elif args.cmd == "emergency-close":
        if not args.i_confirm:
            print("refusing: pass --i-confirm"); sys.exit(2)
        asyncio.run(emergency_close(cfg))
    else:
        asyncio.run(Bot(cfg).run())


if __name__ == "__main__":
    main()
