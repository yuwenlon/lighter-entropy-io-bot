#!/usr/bin/env python3
"""Lighter mainnet (Core) x Entropy io spread bot.

Structure (user-approved): io ALO post-only maker leg + Lighter mainnet IOC
taker hedge, same for closing. All checks happen BEFORE the io maker order is
placed; once io fills we always hedge on Lighter and never unwind the io leg
(the Arcus-bot abort churn lesson).

Safety defaults: config enabled=false / dry_run=true -> sampling only, no orders.
No Telegram. Journal JSONL + log file only.
"""
import argparse, asyncio, hashlib, json, logging, math, os, statistics, sys, time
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
                   slippage_bps=1.5, io_slippage_bps=None):
    """Dual-taker depth plan (entropy-arb style, 2026-12-19).

    Walk both books level by level; a slice only counts while its
    MARGINAL executable edge covers min_edge_bps (taker fees).
    buy_io: buy io asks / sell Lighter bids, edge=(lt_bid/io_ask-1).
    sell_io: sell io bids / buy Lighter asks, edge=(io_bid/lt_ask-1).
    Returns plan dict capped at crossable qty, with IOC limit prices
    at the deepest planned level widened by slippage_bps (Lighter
    leg) and io_slippage_bps (io leg; None = same as slippage_bps).
    2026-12-24 user: io leg market-equivalent wide bound (50bp,
    HL has no true market order, wide IOC fills at best touch),
    Lighter bound unchanged. Depth/marginal-edge gating still uses
    book levels, only the io limit widens. None if nothing crosses."""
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
    io_slip = (slippage_bps if io_slippage_bps is None
               else io_slippage_bps) / 1e4
    if direction == "buy_io":      # buy io (max px), sell LT (min px)
        io_limit = io_deep * (1 + io_slip)
        lt_limit = lt_deep * (1 - slip)
        avg_edge = ((lt_cost / planned) / (io_cost / planned) - 1) * 1e4
    else:                          # sell io (min px), buy LT (max px)
        io_limit = io_deep * (1 - io_slip)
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


# Basis-series persistence (2026-12-23, user: restart must resume the
# previous data instead of re-warming 30min). The 1s basis series used
# to live only in memory (the old v2_samples preload source stopped
# 2026-12-21), so every restart reset the 4h mean and blocked new
# opens for basis_warmup_min_span_s. Now the bot snapshots the series
# to basis_series.json every BASIS_PERSIST_INTERVAL_S (atomic replace,
# ~1.2MB, ~40ms) and reloads it on startup. A snapshot whose newest
# point is older than BASIS_PERSIST_MAX_AGE_S is NOT trusted (long
# downtime -> honest warmup, the mean would miss the recent segment).
BASIS_SERIES_FILE = "basis_series.json"
BASIS_PERSIST_INTERVAL_S = 60.0
BASIS_PERSIST_MAX_AGE_S = 1800.0


def dump_basis_series(path, series_by_symbol, now, window_s):
    data = {"saved_at": now, "series": {
        s: [[round(t, 3), round(v, 4)] for t, v in ser.data
            if t >= now - window_s]
        for s, ser in series_by_symbol.items()}}
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, separators=(",", ":"))
    os.replace(tmp, path)


def load_basis_series(path, series_by_symbol, now, window_s,
                      max_age_s=BASIS_PERSIST_MAX_AGE_S):
    """Load a snapshot into existing Series objects. Returns
    {symbol: points_added}. Corrupt/missing/stale -> {} or per-symbol
    skip, never raises: warmup is the fallback, not a crash."""
    try:
        with open(path) as f:
            data = json.load(f)
        raw = data.get("series") or {}
    except Exception:
        return {}
    counts = {}
    for s, ser in series_by_symbol.items():
        try:
            pts = sorted((float(t), float(v)) for t, v in raw.get(s, [])
                         if now - window_s <= float(t) <= now + 5)
        except Exception:
            continue
        if not pts or now - pts[-1][0] > max_age_s:
            continue
        last = ser.data[-1][0] if ser.data else None
        n = 0
        for t, v in pts:
            if last is not None and t <= last:
                continue
            ser.add(t, v)
            last = t
            n += 1
        if n:
            counts[s] = n
    return counts


def deviation_ema_tau_s(cfg):
    """EMA tau (seconds) for deviation smoothing, or None if off.
    v6.36 2026-12-25 user restored EMA (tau=10s) + raw gate:
    dev = EMA of raw deviation, thresholds scaled x0.4 (entry
    NVDA1.6-2.8/SNDK2.0-3.2/ANTH2.4-3.6, exit 1.6-0.8/2.0-1.2/
    2.4-1.6); opens/adds also require raw >= NVDA4/SNDK5/ANTH6."""
    tau = (cfg or {}).get("deviation_ema_tau_s")
    try:
        tau = float(tau) if tau is not None else None
    except (TypeError, ValueError):
        return None
    return tau if tau and tau > 0 else None


def ema_deviation_update(prev, dev, tau, dt_s=1.0):
    """One EMA step. alpha=1/tau per 1s sample (matches the 1s
    backtest exactly at dt=1); dt capped at 5s so a stale-book gap
    cannot snap the EMA onto a single needle print."""
    if prev is None or not tau:
        return dev
    dt = min(max(float(dt_s), 0.0), 5.0)
    alpha = 1.0 - (1.0 - 1.0 / tau) ** dt
    return prev + alpha * (dev - prev)


def seed_deviation_ema(series, mean, tau, now, lookback_s=300.0):
    """Seed EMA by replaying recent basis samples vs current 4h mean
    (mean drift over 300s is negligible), so a restart with the
    persisted series does not re-seed on a needle. None if no
    recent samples."""
    if mean is None or not tau:
        return None, None
    ema = None; last_t = None
    for t, v in series.data:
        if t < now - lookback_s:
            continue
        dt = 1.0 if last_t is None else t - last_t
        ema = ema_deviation_update(ema, v - mean, tau, dt)
        last_t = t
    return ema, last_t


def entry_decision(symbol, cfg_sym, spreads, basis_series, rt_series, now, cfg,
                   ema_dev_bps=None):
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
    dev_raw = spreads["basis_bps"] - mean
    # EMA-smoothed deviation drives direction/threshold/target when
    # enabled and the caller supplies the stateful EMA (Bot updates
    # it on the 1s series cadence). Raw dev kept for stop-add /
    # journal. ema_dev_bps=None (direct/unit callers, pre-first
    # sample) falls back to raw; live entry is basis-warmup gated
    # long before the EMA could still be unset.
    dev = ema_dev_bps if (deviation_ema_tau_s(cfg)
                          and ema_dev_bps is not None) else dev_raw
    # buy_io (long io / short LT) profits when basis falls back: need
    # basis above mean. sell_io mirror.
    if dev >= dev_min:
        direction = "buy_io"
    elif dev <= -dev_min:
        direction = "sell_io"
    else:
        return None, f"basis dev {dev:+.2f} < {dev_min}"
    # Raw-deviation gate (2026-12-25 user): EMA lag let entries in
    # after raw deviation had already regressed (NVDA raw 1.5bp vs
    # nominal 4bp threshold). Opens/adds require BOTH EMA over its
    # threshold AND raw deviation same-direction >= raw min
    # (NVDA4/SNDK5/ANTH6). Reduces/exits do not pass through here.
    raw_min = cfg_sym.get("raw_deviation_min_bps",
                          cfg.get("raw_deviation_min_bps"))
    if raw_min is not None:
        raw_signed = dev_raw if direction == "buy_io" else -dev_raw
        if raw_signed < float(raw_min):
            return None, (f"raw dev {raw_signed:+.2f} < {raw_min} "
                          f"(ema {dev:+.2f})")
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
    info["basis_deviation_raw_bps"] = dev_raw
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


def bad_entry_forced_exit(cfg, realized_entry):
    """Bad-lock forced exit gate. Disabled 2026-12-29 (v6.55,
    user-approved): a realized lock below bad_entry_exit_bps
    (-2bp) is held for reversion and exits only via the normal
    net 0.5-3bp sliding / opposite-deviation net>=0.5 clear;
    no forced close and no bad-entry cooldown. Dividend and
    rescue/naked-leg forced paths are separate and unchanged."""
    if not cfg.get("bad_entry_forced_exit_enabled", True):
        return False
    return (realized_entry is not None
            and realized_entry < cfg.get("bad_entry_exit_bps", -2.0))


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
    # Unknown/removed symbols (e.g. MU removed 2026-12-24) must never
    # trade: default False, not True.
    sym_cfg = (cfg.get("symbols", {}) or {}).get(symbol)
    return bool(sym_cfg and sym_cfg.get("trade_enabled", True))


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
        if (cfg.get("target_formula") or {}).get("enabled"):
            return pair["qty"] * px
        return min(pair["qty"] * px, cfg.get("notional_usd", 100.0)
                   * pair_slots(pair))
    return cfg.get("notional_usd", 100.0) * pair_slots(pair)


def total_exposure_usd(pairs, cfg):
    return sum(pair_exposure_usd(q, cfg) for q in pairs.values())


def target_formula(cfg):
    tf = cfg.get("target_formula") or {}
    return tf if tf.get("enabled") else None


def target_entry_usd(cfg, dev_abs, symbol=None):
    """Sliding entry target: per-symbol deviation range maps to
    usd_min..usd_max per leg, linear between, capped above range;
    below range no target (0). Falls back to global dev range."""
    tf = target_formula(cfg)
    if not tf:
        return None
    per = (tf.get("per_symbol") or {}).get(symbol) or {}
    d0 = float(per.get("dev_min_bps", tf["dev_min_bps"]))
    d1 = float(per.get("dev_max_bps", tf["dev_max_bps"]))
    u0 = float(per.get("usd_min", tf["usd_min"]))
    u1 = float(per.get("usd_max", tf["usd_max"]))
    if dev_abs < d0:
        return 0.0
    if dev_abs >= d1:
        return u1
    return u0 + (u1 - u0) * (dev_abs - d0) / (d1 - d0)


def target_exit_usd(cfg, dev_signed, symbol=None):
    """Sliding exit cap (2026-12-25 user approved, raw NVDA4-2/
    SNDK5-3/ANTH6-4, EMAx0.4): held position target falls linearly
    usd_max->0 as signed deviation drops exit_dev_full_bps ->
    exit_dev_floor_bps; at/above full no reduction, at/below floor
    clear. Reduce-only: adds still governed by target_entry_usd, so
    between the entry and exit curves the position just holds
    (e.g. NVDA raw dev 3.9 -> target $1900, 3.0 -> $1000).
    No exit range configured -> None (caller keeps old behaviour)."""
    tf = target_formula(cfg)
    if not tf:
        return None
    per = (tf.get("per_symbol") or {}).get(symbol) or {}
    floor = per.get("exit_dev_floor_bps", tf.get("exit_dev_floor_bps"))
    full = per.get("exit_dev_full_bps", tf.get("exit_dev_full_bps"))
    if floor is None or full is None:
        return None
    floor, full = float(floor), float(full)
    u1 = float(per.get("usd_max", tf["usd_max"]))
    if dev_signed <= floor:
        return 0.0
    if dev_signed >= full:
        return u1
    return u1 * (dev_signed - floor) / (full - floor)


def symbol_dev_min_bps(cfg, symbol):
    tf = target_formula(cfg) or {}
    per = (tf.get("per_symbol") or {}).get(symbol) or {}
    return float(per.get("dev_min_bps", tf.get("dev_min_bps", 3.0)))


def concentration_ok(cfg, pairs, symbol, dev_abs):
    """Single-symbol priority (2026-12-23 user): while another
    symbol holds a position, a new symbol may only open when its
    deviation exceeds its own threshold + extra bp. Adding to a
    symbol already held is unrestricted."""
    tf = target_formula(cfg)
    if not tf:
        return True
    extra = tf.get("concentration_extra_bps")
    if extra is None:
        return True
    active = ("maker", "opening", "position", "closing")
    held = {q["symbol"] for q in pairs.values()
            if q["state"] in active}
    if symbol in held or not held:
        return True
    return dev_abs > symbol_dev_min_bps(cfg, symbol) + float(extra)


def first_entry_gate_cfg(cfg):
    gate = cfg.get("first_entry_gate") or {}
    return gate if gate.get("enabled") else None


def offset_history_from_journal(rows, symbols, window=20):
    """Seed offset history from prior attempts. Sent attempts are
    dual_open_start (offset=|entry dev|-plan_avg_edge); blocked
    first entries persist as first_entry_gate_blocked with the
    offset recorded explicitly. Keep recent `window` per
    symbol/direction."""
    hist = {(s, d): [] for s in symbols
            for d in ("buy_io", "sell_io")}
    for r in rows or []:
        key = (r.get("symbol"), r.get("direction"))
        if key not in hist:
            continue
        offset = None
        if r.get("event") == "dual_open_start" and \
                r.get("entry_dev_signed_bps") is not None and \
                r.get("plan_avg_edge_bps") is not None:
            offset = abs(float(r["entry_dev_signed_bps"])) - \
                float(r["plan_avg_edge_bps"])
        elif r.get("event") == "first_entry_gate_blocked" and \
                r.get("offset_bps") is not None:
            offset = float(r["offset_bps"])
        if offset is None or not math.isfinite(offset):
            continue
        hist[key].append(offset)
        del hist[key][:-int(window)]
    return hist


def first_entry_gate_decision(cfg, pairs, symbol, plan_margin_bps,
                              offset_values):
    """First-entry quality gate (2026-12-25 user approved):
    flat symbol/new round only. Require plan margin >=3.5bp and
    eff=plan margin+offset_roll >= symbol threshold (NVDA4/SNDK5,
    +concentration extra when another symbol is held).
    offset_roll is median of recent same-symbol/direction attempt
    offsets; sample<min_samples records only (no eff gate), but
    the 3.5bp plan-margin gate still applies. Adds (any active
    same-symbol pair) are exempt and keep margin2.5 depth plan."""
    gate = first_entry_gate_cfg(cfg)
    active = ("maker", "opening", "position", "closing")
    first = not any(q["symbol"] == symbol and q["state"] in active
                    for q in pairs.values())
    other_held = any(q["symbol"] != symbol and q["state"] in active
                     for q in pairs.values())
    threshold = symbol_dev_min_bps(cfg, symbol)
    if other_held:
        threshold += float((target_formula(cfg) or {}).get(
            "concentration_extra_bps", 0.0) or 0.0)
    values = [float(v) for v in (offset_values or [])
              if v is not None and math.isfinite(float(v))]
    if gate:
        values = values[-int(gate.get("offset_window", 20)):]
    offset_roll = statistics.median(values) if values else None
    eff = (None if offset_roll is None
           else float(plan_margin_bps) + offset_roll)
    result = {
        "allowed": True, "first": first, "other_held": other_held,
        "threshold_bps": threshold, "plan_margin_bps":
        float(plan_margin_bps), "offset_roll_bps": offset_roll,
        "eff_bps": eff, "sample": len(values), "reasons": [],
    }
    if not gate or not first:
        return result
    margin_min = float(gate.get("plan_margin_min_bps", 3.5))
    result["plan_margin_min_bps"] = margin_min
    if float(plan_margin_bps) < margin_min - 1e-9:
        result["reasons"].append(
            f"plan_margin {plan_margin_bps:.2f} < {margin_min:.2f}")
    min_samples = int(gate.get("offset_min_samples", 5))
    result["offset_min_samples"] = min_samples
    if len(values) >= min_samples and eff is not None and \
            eff < threshold - 1e-9:
        result["reasons"].append(
            f"eff {eff:.2f} < {threshold:.2f}")
    result["allowed"] = not result["reasons"]
    return result


def target_order_usd(cfg, pairs, symbol, direction, dev_abs):
    """Order size = target - current same-symbol same-direction
    exposure, capped by single-order cap and remaining total cap.
    Below min order -> 0 (skip)."""
    tf = target_formula(cfg)
    if not tf:
        return None
    target = target_entry_usd(cfg, dev_abs, symbol)
    current = sum(pair_exposure_usd(q, cfg) for q in pairs.values()
                  if q["symbol"] == symbol
                  and q.get("direction") == direction
                  and q["state"] in ("maker", "opening", "position",
                                     "closing"))
    room = float(tf.get("max_exposure_usd", 1500.0)) \
        - total_exposure_usd(pairs, cfg)
    sym_room = float(tf.get("per_symbol_max_exposure_usd",
                            tf.get("max_exposure_usd", 1500.0))) \
        - sum(pair_exposure_usd(q, cfg) for q in pairs.values()
              if q["symbol"] == symbol
              and q["state"] in ("maker", "opening", "position",
                                 "closing"))
    order = min(target - current,
                float(tf.get("max_order_usd", 300.0)), room, sym_room)
    if order < float(tf.get("min_order_usd", 100.0)) - 1e-9:
        return 0.0
    return order


def target_position_cfg(cfg):
    tp = cfg.get("target_position") or {}
    return tp if tp.get("enabled") else None


def target_position_symbol_cfg(cfg, symbol=None):
    """target_position with optional per-symbol exit overrides
    (2026-12-30 user: SNDK exit net 1-3bp + opposite clear net>=1,
    NVDA keeps global 0-3 / opposite net>=0)."""
    tp = target_position_cfg(cfg)
    if not tp or not symbol:
        return tp
    per = (tp.get("per_symbol") or {}).get(symbol) or {}
    if not per:
        return tp
    merged = dict(tp)
    merged.update(per)
    return merged


def concurrent_cfg(cfg):
    cp = cfg.get("concurrent_premium") or {}
    return cp if cp.get("enabled") else None


def premium_excess_bps(cfg, symbol, direction, io, lt):
    """Executable io premium vs fixed midline (caidaobaba style).

    premium = io executable px / Lighter executable px - 1 (bp).
    sell_io crosses io bid / Lighter ask; buy_io crosses io ask /
    Lighter bid. excess is favourable distance beyond midline:
    sell premium-midline, buy midline-premium. No 4h deviation."""
    cp = concurrent_cfg(cfg)
    if not cp or not all([io.bid, io.ask, lt.bid, lt.ask]):
        return None, None
    per = (cp.get("per_symbol") or {}).get(symbol) or {}
    midline = float(per.get("midline_bps", 0.0))
    if direction == "sell_io":
        premium = (io.bid / lt.ask - 1) * 1e4
        return premium, premium - midline
    premium = (io.ask / lt.bid - 1) * 1e4
    return premium, midline - premium


def concurrent_marginal_raw_edge_bps(midline_bps, direction,
                                      min_excess_bps):
    """Raw plan_crossable edge threshold equivalent to a marginal
    EXCESS gate (2026-12-25 user: excess 2.5bp, midline deducted,
    sell/buy symmetric). Slice excess is distance beyond midline:
    sell excess=(io/lt)/(1+mid)-1 and raw edge=io/lt-1, so raw
    threshold=(1+mid)(1+thr)-1. Buy excess=(1+mid)/(io/lt)-1 and
    raw edge=lt/io-1, so raw threshold=(1+thr)/(1+mid)-1.
    NVDA midline -6/thr2.5: sell raw -3.50bp, buy raw +8.51bp;
    SNDK midline -2: sell +0.50bp, buy +4.51bp."""
    mid = float(midline_bps) / 1e4
    thr = float(min_excess_bps) / 1e4
    if direction == "sell_io":
        return ((1.0 + mid) * (1.0 + thr) - 1.0) * 1e4
    return ((1.0 + thr) / (1.0 + mid) - 1.0) * 1e4


def concurrent_dynamic_bound_bps(cfg, excess_bps, band_bps,
                                 venue="lighter"):
    """Entry fill bound by venue:
    Lighter = clamp(1.5 + excess_margin, 1.5, 10);
    io      = clamp(io_bound_base + excess_margin,
                    io_bound_base, io_bound_cap),
    excess_margin = max(0, excess - band). 2026-12-28 user: io
    entry bound fixed 20bp (base=cap=20, hard-eat IOC after SNDK
    rejects left LT naked-leg unwinds); Lighter bound unchanged.
    io cap is separate so widening io never widens Lighter."""
    cp = concurrent_cfg(cfg) or {}
    if venue == "io":
        base = float(cp.get("io_bound_base_bps", 3.0))
        cap = float(cp.get("io_bound_cap_bps",
                           cp.get("bound_cap_bps", 10.0)))
    else:
        base = float(cp.get("bound_base_bps", 1.5))
        cap = float(cp.get("bound_cap_bps", 10.0))
    excess_margin = max(0.0, float(excess_bps) - float(band_bps))
    return max(base, min(cap, base + excess_margin))


def concurrent_entry_decision(cfg, pairs, symbol, io, lt):
    """Fixed-midline executable-premium entry. Returns
    (direction, info) or (None, reason). Inventory thickening:
    required excess rises k5bp * current/cap; another symbol held
    adds concentration +1bp. Target $400 at band -> $1500 cap at
    band+3bp, single order <=$400 (target_order caps in caller)."""
    cp = concurrent_cfg(cfg)
    if not cp:
        return None, "concurrent_off"
    per = (cp.get("per_symbol") or {}).get(symbol) or {}
    band = float(per.get("band_bps", 3.0))
    cap = float(cp.get("max_exposure_usd", 1000.0))
    current = net_exposure_usd(pairs, cfg, symbol)
    frac = min(1.0, current / cap) if cap > 0 else 1.0
    required = band + float(cp.get("inventory_k_bps", 5.0)) * frac
    active = ("maker", "opening", "position", "closing")
    held = {q["symbol"] for q in pairs.values() if q["state"] in active}
    if held and symbol not in held:
        required += float(cp.get("concentration_extra_bps", 1.0))
    best = None
    for direction in ("buy_io", "sell_io"):
        premium, excess = premium_excess_bps(cfg, symbol, direction, io, lt)
        if excess is None:
            continue
        if best is None or excess > best[2]:
            best = (direction, premium, excess)
    if best is None:
        return None, "no_book"
    direction, premium, excess = best
    if excess < required - 1e-9:
        return None, f"premium excess {excess:.2f} < {required:.2f}"
    usd_min = float(cp.get("usd_min", 400.0))
    span = float(cp.get("usd_span_bps", 3.0))
    target = min(cap, usd_min + (cap - usd_min) *
                 max(0.0, excess - band) / span)
    order = min(target - current,
                float(cp.get("max_order_usd", 400.0)),
                cap - total_exposure_usd(pairs, cfg))
    if order < float(cp.get("min_order_usd", 50.0)) - 1e-9:
        return None, "order_below_min_or_cap"
    bound = concurrent_dynamic_bound_bps(cfg, excess, band, "lighter")
    io_bound = concurrent_dynamic_bound_bps(cfg, excess, band, "io")
    info = {
        "direction": direction, "entry": excess, "roundtrip": 0.0,
        "basis_bps": (lt.mid / io.mid - 1) * 1e4 if io.mid and lt.mid else 0.0,
        "basis_deviation_bps": None, "basis_deviation_raw_bps": None,
        "io_px": io.ask if direction == "buy_io" else io.bid,
        "order_usd": order, "target_usd": target,
        "concurrent_premium_bps": premium,
        "concurrent_excess_bps": excess,
        "concurrent_required_bps": required,
        "concurrent_bound_bps": bound,
        "concurrent_io_bound_bps": io_bound,
        "concurrent_min_marginal_excess_bps": float(
            cp.get("min_marginal_excess_bps", 2.5)),
        "concurrent_min_edge_bps": concurrent_marginal_raw_edge_bps(
            float(per.get("midline_bps", 0.0)), direction,
            float(cp.get("min_marginal_excess_bps", 2.5))),
    }
    return direction, info



def lead_lag_fields(history, io_mid, lt_mid, now, direction=None):
    """Pure Lead-Lag observation (2026-12-30): io/Lighter mid moves
    over the 500ms/1s before a shadow signal/attempt, and who moved
    first. history = iterable of (ts, io_mid, lt_mid) local-receipt
    samples. Signed moves are price moves; *_contrib_bps is each
    leg's contribution to widening excess in `direction`
    (sell_io: io up / lt down; buy_io: io down / lt up), so
    io_contrib + lt_contrib ~= excess change over the window.
    class mirrors the proposed gate: lt_led = lt_contrib>=2bp and
    io_contrib<1bp; io_led mirror; both = both >=1bp; else none.
    first_1bp/first_2bp = which mid first moved >=1/2bp (abs) from
    the window-start sample. Never used by live trading."""
    rows = [(float(t), float(a), float(b)) for t, a, b in (history or [])
            if a and b and float(t) <= now]
    out = {"samples": len(rows)}
    for label, window in (("w500", 0.5), ("w1000", 1.0)):
        target = now - window
        # Nearest sample to the window start, within 0.35s; tick
        # cadence is 0.2s and book pushes are faster, so a wider
        # miss means a feed gap and the window is not measurable.
        base = min(rows, key=lambda r: abs(r[0] - target), default=None)
        if (base is None or not io_mid or not lt_mid
                or abs(base[0] - target) > 0.35 or base[0] >= now):
            out[label] = None
            continue
        io_move = (io_mid / base[1] - 1) * 1e4
        lt_move = (lt_mid / base[2] - 1) * 1e4
        if direction == "buy_io":
            io_c, lt_c = -io_move, lt_move
        else:  # sell_io (and directionless default)
            io_c, lt_c = io_move, -lt_move
        if lt_c >= 2.0 and io_c < 1.0:
            cls = "lt_led"
        elif io_c >= 2.0 and lt_c < 1.0:
            cls = "io_led"
        elif io_c >= 1.0 and lt_c >= 1.0:
            cls = "both"
        else:
            cls = "none"
        first = {}
        for thr in (1.0, 2.0):
            who = "none"
            for t, a, b in rows:
                if t <= base[0]:
                    continue
                io_hit = abs((a / base[1] - 1) * 1e4) >= thr
                lt_hit = abs((b / base[2] - 1) * 1e4) >= thr
                if io_hit and lt_hit:
                    who = "both"
                    break
                if io_hit:
                    who = "io"
                    break
                if lt_hit:
                    who = "lt"
                    break
            first[f"first_{int(thr)}bp"] = who
        out[label] = {
            "dt_s": round(now - base[0], 3),
            "io_move_bps": round(io_move, 3),
            "lt_move_bps": round(lt_move, 3),
            "io_contrib_bps": round(io_c, 3),
            "lt_contrib_bps": round(lt_c, 3),
            "class": cls,
            **first,
        }
    return out


def shadow_signal_record(cfg, pairs, symbol, io, lt, io_depth, now,
                         event="shadow_signal", mid_history=None):
    """Pure shadow snapshot (2026-12-30 user: record signal quality
    under marginal gate 2 vs 3bp and quote-age 0.5 vs 0.4s without
    touching live trading). Returns None below band. Depth plans use
    the same plan_crossable + 90%-qty rule as try_open, at a
    hypothetical $400 single order (live max_order_usd)."""
    cp = concurrent_cfg(cfg)
    if not cp:
        return None
    per = (cp.get("per_symbol") or {}).get(symbol) or {}
    band = float(per.get("band_bps", 3.0))
    midline = float(per.get("midline_bps", 0.0))
    best = None
    for direction in ("buy_io", "sell_io"):
        premium, excess = premium_excess_bps(cfg, symbol, direction, io, lt)
        if excess is not None and (best is None or excess > best[2]):
            best = (direction, premium, excess)
    if best is None or best[2] < band - 1e-9:
        return None
    direction, premium, excess = best
    cap = float(cp.get("max_exposure_usd", 1500.0))
    current = net_exposure_usd(pairs, cfg, symbol)
    frac = min(1.0, current / cap) if cap > 0 else 1.0
    required = band + float(cp.get("inventory_k_bps", 5.0)) * frac
    active = ("maker", "opening", "position", "closing")
    held = {q["symbol"] for q in pairs.values() if q["state"] in active}
    if held and symbol not in held:
        required += float(cp.get("concentration_extra_bps", 1.0))
    io_px = io.ask if direction == "buy_io" else io.bid
    order_usd = float(cp.get("max_order_usd", 400.0))
    qty = order_usd / io_px if io_px else 0.0
    plans = {}
    for gate in (2.0, 3.0):
        raw = concurrent_marginal_raw_edge_bps(midline, direction, gate)
        plan = plan_crossable(io_depth, lt, direction, qty, raw) \
            if qty > 0 else None
        plans[gate] = {
            "pass": bool(plan and plan["qty"] >= qty * 0.9),
            "plan_qty_frac": round(plan["qty"] / qty, 4)
                if plan and qty else 0.0,
            "avg_edge_bps": round(plan["avg_edge_bps"], 3)
                if plan else None,
            "worst_edge_bps": round(plan["worst_edge_bps"], 3)
                if plan else None,
        }
    io_age = book_exch_age_ms(io, now) / 1000.0
    lt_age = book_exch_age_ms(lt, now) / 1000.0
    age05 = io_age <= 0.5 and lt_age <= 0.5
    age04 = io_age <= 0.4 and lt_age <= 0.4
    return {
        "ts": datetime.fromtimestamp(now, CST).isoformat(),
        "event": event, "symbol": symbol, "direction": direction,
        "premium_bps": round(premium, 3),
        "excess_bps": round(excess, 3),
        "band_bps": band, "midline_bps": midline,
        "required_bps": round(required, 3),
        "decision_pass": excess >= required - 1e-9,
        "current_usd": round(current, 2),
        "io_age_s": round(io_age, 3), "lt_age_s": round(lt_age, 3),
        "io_bid": io.bid, "io_ask": io.ask,
        "lt_bid": lt.bid, "lt_ask": lt.ask,
        "depth_levels": [len(io_depth.bids), len(io_depth.asks),
                         len(lt.bids), len(lt.asks)],
        "marginal2": plans[2.0], "marginal3": plans[3.0],
        "pass_m2_a05": plans[2.0]["pass"] and age05,
        "pass_m3_a05": plans[3.0]["pass"] and age05,
        "pass_m2_a04": plans[2.0]["pass"] and age04,
        "pass_m3_a04": plans[3.0]["pass"] and age04,
        "lead_lag": lead_lag_fields(mid_history, io.mid, lt.mid,
                                    now, direction),
    }


def append_shadow_record(cfg, rec):
    """Append one shadow row; never raise into the trading loop."""
    if not rec:
        return False
    try:
        sh = cfg.get("shadow_signal") or {}
        if not sh.get("enabled", True):
            return False
        path = sh.get("path", "shadow_signal.jsonl")
        with open(path, "a") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return True
    except Exception:
        log.exception("shadow signal write failed")
        return False

def net_exposure_usd(pairs, cfg, symbol, direction=None):
    return sum(pair_exposure_usd(q, cfg) for q in pairs.values()
               if q["symbol"] == symbol
               and (direction is None or q.get("direction") == direction)
               and q["state"] in ("maker", "opening", "position",
                                  "closing"))


def target_reduce_net_gate_ok(cfg, net_bps, signed_dev_bps,
                              forced=False, symbol=None):
    """Exit net-profit gate (2026-12-25 user approved): a normal
    target-position reduce/clear only fires when the batch's
    executable net >= exit_min_net_bps (0.5bp). net_bps is
    Bot.unrealized_bps: realized entry lock + executable exit
    (cross both books) - round-trip taker fees
    2*(io_taker 0.9 + Lighter 0) = 1.8bp, i.e. fee-inclusive.
    Below the gate the position just holds (a false signal may
    stay stuck for hours; user accepted). Opposite-sign deviation
    alone does NOT bypass: it only changes the exit target to 0
    once this same net gate is met (see
    opposite_deviation_net_clear); below the gate it holds. Only
    bad-lock forced exit and dividend forced close bypass
    (forced=True; those also fire via tick_position).
    signed_dev_bps is retained for call-site/logging compatibility."""
    tp = target_position_symbol_cfg(cfg, symbol) or {}
    min_net = tp.get("exit_min_net_bps")
    if min_net is None or forced:
        return True
    return net_bps is not None and net_bps >= float(min_net)


def target_net_exit_usd(cfg, peak_usd, net_bps, symbol=None):
    """Net-profit sliding exit target (2026-12-25 user approved
    entry $400 start, net 0.5-3bp reduce): remain fraction of the
    round peak exposure falls linearly 100% at net=start (0.5bp)
    to 0 at net=full (3.0bp); net<start remain=peak (no reduce).
    net_bps fee-inclusive (unrealized_bps, -1.8bp round-trip).
    No range configured -> None."""
    tp = target_position_symbol_cfg(cfg, symbol) or {}
    start = tp.get("exit_net_start_bps")
    full = tp.get("exit_net_full_bps")
    if start is None or full is None or net_bps is None:
        return None
    start, full = float(start), float(full)
    if net_bps < start:
        return float(peak_usd)
    if net_bps >= full:
        return 0.0
    return float(peak_usd) * (full - net_bps) / (full - start)


def opposite_deviation_net_clear(cfg, signed_dev_bps, net_bps,
                                 symbol=None):
    """Opposite-deviation profit clear (2026-12-25 user approved):
    signed_dev_bps is deviation in the round's entry direction, so
    <0 means it has flipped opposite. Then fee-inclusive net >=
    opposite_deviation_clear_net_bps (0.5bp) targets 0 for a full
    clear (still sent in <=$400 pieces on the 5s reduce cooldown);
    net below that or unknown holds. Zero deviation is not
    opposite. This never bypasses the net gate."""
    tp = target_position_symbol_cfg(cfg, symbol) or {}
    clear_net = tp.get("opposite_deviation_clear_net_bps")
    if clear_net is None:
        clear_net = tp.get("exit_min_net_bps", 0.5)
    return (signed_dev_bps is not None and signed_dev_bps < 0
            and net_bps is not None
            and net_bps >= float(clear_net))


def target_rebalance_usd(cfg, current_usd, target_usd):
    """Signed rebalance: diff>min -> trade capped at max_order;
    target 0 always clears a remaining tail <=max_order so a
    <=$50 remainder cannot get stuck."""
    tp = target_position_cfg(cfg) or {}
    min_usd = float(tp.get("rebalance_min_usd", 50.0))
    max_usd = float(tp.get("max_order_usd", 150.0))
    diff = float(target_usd) - float(current_usd)
    if diff > min_usd:
        return min(diff, max_usd)
    if diff < -min_usd:
        return max(diff, -max_usd)
    if target_usd <= 0 and 0 < current_usd <= max_usd:
        return -float(current_usd)
    return 0.0


def round_stats_from_journal(rows, symbol, end_ts=None):
    """Round = flat->flat for one symbol, from rows after the last
    round_closed(symbol)/loss_limit_reset. Volume = both legs'
    fills; pnl = ladder_reduce+pair_closed net (io fees in,
    funding unknown); rejects = io no-fill aborts."""
    start = 0
    for i, r in enumerate(rows):
        if r.get("event") == "loss_limit_reset" or (
                r.get("event") == "round_closed"
                and r.get("symbol") == symbol):
            start = i + 1
    vol = pnl = peak = cur = 0.0
    rebalances = rejects = 0
    first_ts = None
    for r in rows[start:]:
        if r.get("symbol") != symbol:
            continue
        ev = r.get("event")
        if ev in ("position_open", "position_open_partial"):
            rebalances += 1
            first_ts = first_ts or r.get("ts")
            cur += abs(float(r.get("qty") or 0)) * float(
                r.get("io_px") or 0)
            peak = max(peak, cur)
        elif ev == "ladder_reduce":
            rebalances += 1
            pnl += float(r.get("net_pnl_usd") or 0)
            cur = max(0.0, cur - abs(float(r.get("qty") or 0)) * float(
                r.get("io_px") or 0))
        elif ev == "dual_open_parallel_unwind":
            # io missed / LT unwound flat: realized PnL of the round
            # even though no position_open ever happened.
            pnl += float(r.get("net_pnl_usd") or 0)
        elif ev == "pair_closed":
            rebalances += 1
            pnl += float(r.get("net_pnl_usd") or 0)
            cur = 0.0
        elif ev in ("io_fill", "io_close_fill"):
            vol += abs(float(r.get("qty") or 0)) * float(
                r.get("px") or 0)
        elif ev == "lighter_hedge":
            vol += abs(float(r.get("filled_quote") or 0))
        elif ev in ("dual_open_no_fill",
                    "dual_close_aborted_io_no_fill"):
            rejects += 1
    dur = None
    if first_ts and end_ts:
        try:
            dur = (datetime.fromisoformat(end_ts)
                   - datetime.fromisoformat(first_ts)).total_seconds()
        except Exception:
            dur = None
    return {"volume_usd": round(vol, 2), "net_pnl_usd": round(pnl, 6),
            "rebalances": rebalances, "rejects": rejects,
            "peak_exposure_usd": round(peak, 2),
            "duration_s": dur, "start_ts": first_ts}


def pair_peak_qty(pair):
    """Original entry qty from entry-side io fills (survives staged
    reductions and journal recovery); falls back to current qty."""
    entry_sign = 1 if pair.get("direction") == "buy_io" else -1
    peak = sum(abs(q) for q, _ in pair.get("io_fills") or []
               if (q > 0) == (entry_sign > 0))
    return max(peak, float(pair.get("qty") or 0.0))


def exit_dev_params(cfg, symbol):
    """Per-symbol deviation-regression exit (NVDA/ANTH only; SNDK
    keeps net sliding exit). Relative to ENTRY signed deviation
    (2026-12-24 user: absolute regression to 2/1bp is too much,
    then approved 4 batches): every 1bp drop reduces 25% of peak
    (drop1 remain75%, drop2 50%, drop3 25%, drop>=4 clear).
    Returns (drop_step_bps, drop_full_bps, min_net_bps,
    legacy_start_bps, legacy_full_bps, reduce_frac_per_step)
    or None. Legacy = pairs opened before entry deviation was
    recorded (no entry_dev_signed_bps in journal): they keep the
    previous absolute start/full exit so they cannot get stuck."""
    tf = target_formula(cfg)
    if not tf:
        return None
    per = (tf.get("per_symbol") or {}).get(symbol) or {}
    if per.get("exit_dev_drop_step_bps") is None:
        return None
    return (float(per["exit_dev_drop_step_bps"]),
            float(per.get("exit_dev_drop_full_bps", 4.0)),
            float(per.get("exit_min_net_bps", 1.0)),
            float(per.get("exit_dev_legacy_start_bps", 2.0)),
            float(per.get("exit_dev_legacy_full_bps", 1.0)),
            float(per.get("exit_dev_reduce_frac_per_step", 0.25)))


def exit_dev_full_reached(cfg, pair, dev_signed_bps):
    """True when deviation exit should clear the whole pair:
    entry-relative drop >= drop_full, or legacy absolute dev
    <= legacy_full for pairs without a recorded entry deviation."""
    ed = exit_dev_params(cfg, pair.get("symbol"))
    if ed is None or dev_signed_bps is None:
        return False
    entry_dev = pair.get("entry_dev_signed_bps")
    if entry_dev is not None:
        return float(entry_dev) - dev_signed_bps >= ed[1]
    return dev_signed_bps <= ed[4]


def exit_ladder_params(cfg, symbol):
    """Per-symbol net-tier ladder exit (SNDK only, 2026-12-24 user:
    back to yesterday's ladder): net reaching tier1 reduces one
    $150 tranche, tier2 the next, net>=top tier clears all
    remaining. Staged reductions (net<top) additionally require
    signed deviation regressed to <=dev_max_bps; top-tier clear
    bypasses the deviation condition (yesterday's behavior).
    Returns (tiers_bps list, reduce_usd, dev_max_bps) or None."""
    tf = target_formula(cfg)
    if not tf:
        return None
    per = (tf.get("per_symbol") or {}).get(symbol) or {}
    tiers = per.get("exit_ladder_net_tiers_bps")
    if not tiers:
        return None
    return ([float(t) for t in tiers],
            float(per.get("exit_ladder_reduce_usd", 150.0)),
            float(per.get("exit_ladder_dev_max_bps", 1.0)))


def target_exit_remain_qty(cfg, pair, net_bps, dev_signed_bps=None):
    """Sliding exit: default net<=2bp remain=peak, net3 remain=50%,
    net>=4 remain=0. NVDA/ANTH (exit_dev_* configured): deviation
    regression relative to entry signed deviation instead, in
    4 batches: drop <1bp remain=peak, drop1 remain=75%, drop2
    50%, drop3 25%, drop>=4 remain=0 (stepwise, not linear);
    legacy pairs
    without recorded entry deviation keep absolute dev>=2 peak /
    1.5 half / <=1 zero linear. Caller must additionally gate on
    net>=exit_min_net_bps before sending."""
    tf = target_formula(cfg)
    if not tf or net_bps is None:
        return None
    peak = pair_peak_qty(pair)
    ed = exit_dev_params(cfg, pair.get("symbol"))
    if ed is not None:
        if dev_signed_bps is None:
            return None
        drop_step, drop_full, _, legacy_start, legacy_full, frac = ed
        entry_dev = pair.get("entry_dev_signed_bps")
        if entry_dev is not None:
            drop = float(entry_dev) - dev_signed_bps
            if drop < drop_step:
                return peak
            if drop >= drop_full:
                return 0.0
            steps = int(drop // drop_step)
            return peak * max(0.0, 1.0 - frac * steps)
        if dev_signed_bps >= legacy_start:
            return peak
        if dev_signed_bps <= legacy_full:
            return 0.0
        return peak * (dev_signed_bps - legacy_full) / \
            (legacy_start - legacy_full)
    n0, n1 = float(tf["exit_net_start_bps"]), float(tf["exit_net_full_bps"])
    if net_bps <= n0:
        return peak
    if net_bps >= n1:
        return 0.0
    return peak * (n1 - net_bps) / (n1 - n0)


def sliding_slip_bps(cfg, kind, edge_bps):
    """io slippage bound. OPEN fixed 3bp is the legacy non-concurrent
    fallback (concurrent entry uses io_bound_base/cap, fixed 20bp
    since 2026-12-28 user). CLOSE: net-sliding shape floored at
    close_floor_bps; 2026-12-28 user set floor=cap=forced=20bp, so
    io exit bound is fixed 20bp at every net (Lighter exit bound
    dual_taker_close_slippage_bps also 20bp). Wide exit bound can
    eat a thin net0.5 exit; user accepted vs naked-leg risk."""
    ss = cfg.get("sliding_slippage") or {}
    if kind == "open":
        return float(ss.get("open_fixed_bps", 3.0))
    floor = float(ss.get("close_floor_bps", 1.5))
    cap = float(ss.get("close_cap_bps", 3.0))
    if edge_bps is None:
        return min(cap, max(floor, float(ss.get("close_forced_bps", 1.5))))
    # 2026-12-29 user: exit bound = clamp(trigger net, 1.5, 3.0)bp
    return min(cap, max(floor, float(edge_bps)))


def ratio_scale(cfg, symbol):
    return float(((cfg.get("symbols") or {}).get(symbol) or {})
                 .get("ratio_scale") or 1.0)


def can_open_symbol(cfg, pairs, symbol):
    """Cap check for a new pair. Ladder mode (2026-12-22): per-symbol
    tier cap (NVDA/SNDK 4, ANTH 2) and total exposure cap
    max_exposure_usd ($1500/leg) instead of the old 8-pair cap.
    At most one resting maker and no closing pair per symbol."""
    lad = cfg.get("ladder") or {}
    tf = target_formula(cfg)
    if tf:
        if total_exposure_usd(pairs, cfg) \
                + float(tf.get("min_order_usd", 100.0)) \
                > float(tf.get("max_exposure_usd", 1500.0)) + 1e-9:
            return False
    elif lad.get("enabled"):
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
            if r.get("event") == "loss_limit_reset":
                # User-approved epoch reset (2026-12-24): loss-limit
                # counting restarts here; earlier rows stay in the
                # journal untouched for audit.
                total, today = 0.0, 0.0
            elif r.get("event") in ("pair_closed", "ladder_reduce",
                                    "dual_open_parallel_unwind") \
                    and r.get("net_pnl_usd") is not None:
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


def majority_stale(stale_symbols, symbols):
    """Feed-wide stale means a strict majority of configured symbols.
    With NVDA/SNDK only (ANTH removed 2026-12-25), one stale symbol
    pauses only itself; both stale is the global majority."""
    return len(stale_symbols) * 2 > len(symbols)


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


class SpikeBreaker:
    """Per-symbol deviation spike circuit breaker (2026-12-24 user).

    Deviation = basis_bps - 4h mean, the same number entry/exit use.
    Trigger when |dev| > dev_abs_max_bps OR dev moved > jump_bps
    within the last jump_window_s (vs any sample in that window):
    normal opens/closes/reduces for the symbol pause pause_s, and a
    fresh spike during the pause renews it. Forced paths (naked-leg
    rescue hedging, bad-lock exit, dividend close) are NOT gated by
    the caller. Born from 2026-12-24 15:49 ANTH: dev printed
    -109 -> -52bp inside a second, the close filled into the spike
    and the Lighter hedge leg repriced ~40bp away (-$1.071).
    Thresholds deliberately loose (12/20bp, 15s) so normal 3-9bp
    deviation signals are untouched; only needle prints trip it.
    feed() returns a reason string on trigger, else None."""

    def __init__(self, jump_bps=12.0, jump_window_s=1.0,
                 dev_abs_max_bps=20.0, pause_s=5.0):
        self.jump_bps = float(jump_bps)
        self.jump_window_s = float(jump_window_s)
        self.dev_abs_max_bps = float(dev_abs_max_bps)
        self.pause_s = float(pause_s)
        self.samples = deque()  # (ts, dev) inside jump window
        self.paused_until = 0.0
        self.last_dev = None

    def feed(self, dev, now):
        self.last_dev = dev
        while self.samples and self.samples[0][0] < now - self.jump_window_s:
            self.samples.popleft()
        jump = max((abs(dev - v) for _, v in self.samples), default=0.0)
        self.samples.append((now, dev))
        reason = None
        if abs(dev) > self.dev_abs_max_bps:
            reason = f"dev_abs {dev:+.1f}bp > {self.dev_abs_max_bps:g}bp"
        elif jump > self.jump_bps:
            reason = (f"dev_jump {jump:.1f}bp/{self.jump_window_s:g}s "
                      f"> {self.jump_bps:g}bp dev {dev:+.1f}bp")
        if reason is not None:
            self.paused_until = max(self.paused_until, now + self.pause_s)
        return reason

    def paused(self, now):
        return now < self.paused_until

    def remaining_s(self, now):
        return max(0.0, self.paused_until - now)


class HaltManager:
    """Scoped HALT (2026-12-18 per-symbol market pause).

    Global halt (self.halted): safety events (naked leg, hedge incomplete,
    position mismatch, growth off, loss limits) latch forever and override
    everything; a market-wide stale book (majority of symbols stale >30s,
    i.e. the feed itself is down) pauses ALL new opens with cooldown
    auto-recovery. Per-symbol market pause (basis jump / single-symbol
    stale book): only that symbol stops opening; other symbols keep
    trading, existing positions still exit normally. Cooldown
    auto-recovery gated on that symbol's book being fresh.
    2026-12-26 user: repeat-trigger flash lock removed (was >=3 triggers
    in 1h -> 1h latch); every trigger is just one cooldown pause.
    Repeated reports of the same ongoing episode (repeat_is_new=False,
    e.g. stale book re-reported every tick) do not extend."""

    def __init__(self, cooldown_s=300.0):
        self.cooldown_s = float(cooldown_s)
        # global halt state
        self.halted = False
        self.kind = None        # 'market' | 'safety'
        self.reason = None
        self.key = None
        self.since = None
        self.cooldown_until = None
        self.latched = False
        # per-symbol market pauses: sym -> dict(reason,key,since,
        # cooldown_until,latched)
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
        if newly:
            # Preserve the FIRST safety reason: a later loss-limit
            # halt must not overwrite an unknown-outcome/naked reason
            # and thereby unblock balanced io closes (_lt_blocked).
            self.reason = reason
        self.key = None
        if newly:
            self.since = now
        self.cooldown_until = None
        return newly

    def trigger_market(self, reason, now, key, repeat_is_new=False,
                       symbol=None):
        """Returns 'triggered' | 'already' | 'ignored_safety'.
        symbol=None -> global market halt; symbol=X -> pause only X."""
        if self.halted and self.kind == "safety":
            return "ignored_safety"
        if symbol is not None:
            return self._trigger_symbol(reason, now, key, repeat_is_new,
                                        symbol)
        if self.halted and self.kind == "market" and self.key == key \
                and not repeat_is_new:
            return "already"  # same ongoing episode, e.g. stale re-report
        self.halted = True
        self.kind = "market"
        self.reason = reason
        self.key = key
        self.since = now
        self.cooldown_until = now + self.cooldown_s
        self.latched = False
        return "triggered"

    def _trigger_symbol(self, reason, now, key, repeat_is_new, symbol):
        st = self.symbol_pauses.get(symbol)
        if st is not None and not st.get("inactive") \
                and st["key"] == key and not repeat_is_new:
            return "already"  # same ongoing episode (stale re-report)
        self.symbol_pauses[symbol] = {
            "reason": reason, "key": key, "since": now,
            "cooldown_until": now + self.cooldown_s,
            "latched": False}
        return "triggered"

    # ----- recovery -----
    def maybe_recover(self, now, market_ok):
        """Auto-recover a GLOBAL market halt once cooldown
        elapsed and market is fresh/stable. Returns reason or None."""
        if not self.halted or self.kind != "market":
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
        book is fresh (symbol in ok_symbols).
        Returns [(symbol, reason), ...]."""
        recovered = []
        for symbol, st in list(self.symbol_pauses.items()):
            if st.get("inactive") or st["cooldown_until"] is None \
                    or symbol not in ok_symbols:
                continue
            if now < st["cooldown_until"]:
                continue
            recovered.append((symbol, st["reason"]))
            del self.symbol_pauses[symbol]
        return recovered


def hedge_retry_delay(attempt):
    """Backoff between hedge retry rounds: 5,10,20,40,60,60,... seconds.
    Never hammer the venue with a fresh 4-step ladder every few seconds."""
    return min(60.0, 5.0 * (2 ** attempt))


def lt_pending_err(err):
    """Lighter pending-tx congestion (21506) / circuit-open marker.
    2026-12-24: two unknown-outcome txs clogged the pending queue,
    then 35 no-sleep fix retries hammered it. Treat as circuit-break."""
    e = str(err or "")
    return ("21506" in e or "too many pending" in e.lower()
            or e.startswith("lighter_circuit_open"))


def lt_circuit_backoff_s(streak):
    """Circuit-break backoff ladder: 2,5,15,30,60,60... seconds."""
    return [2.0, 5.0, 15.0, 30.0, 60.0][min(max(streak, 1) - 1, 4)]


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
               "entry_locked_bps": None, "lt_filled_qty": 0.0,
               "entry_dev_signed_bps": row.get("entry_dev_signed_bps")}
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
                    "entry_dev_signed_bps":
                        seed.get("entry_dev_signed_bps"),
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
            if r.get("entry_dev_signed_bps") is not None:
                rec["entry_dev_signed_bps"] = \
                    float(r["entry_dev_signed_bps"])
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
                "entry_dev_signed_bps": rec.get("entry_dev_signed_bps"),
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
        # Pending-tx circuit breaker (2026-12-24): after a 21506 or
        # unknown-outcome tx, stop sending Lighter orders for a
        # backoff window instead of retry-storming the clogged queue.
        self._circuit_until = 0.0
        self._circuit_streak = 0
        self._circuit_reason = None

    def circuit_remaining_s(self, now=None):
        return max(0.0, self._circuit_until - (now or time.time()))

    def _trip_circuit(self, err):
        self._circuit_streak += 1
        backoff = lt_circuit_backoff_s(self._circuit_streak)
        self._circuit_until = time.time() + backoff
        self._circuit_reason = str(err)[:200]
        log.warning("lighter circuit open %.0fs (streak %d): %s",
                    backoff, self._circuit_streak, self._circuit_reason)
        return backoff

    def _clear_circuit(self):
        self._circuit_streak = 0
        self._circuit_until = 0.0
        self._circuit_reason = None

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
            # REST fallback降频 (2026-12-24): 0.5s doubling to 2s;
            # WS push is primary, polling must not burn the shared
            # 60/min Standard quota while the channel is clogged.
            interval = 0.5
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
                    interval = min(interval * 2, 2.0)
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
        remaining = self.circuit_remaining_s()
        if remaining > 0:
            # Circuit open: do NOT send (and do not register the
            # client_idx, so the caller may retry it later).
            return 0.0, 0.0, f"lighter_circuit_open:{remaining:.1f}s"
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
                # No api_key_index: default 255 routes through the
                # SDK NonceManager (local increment + per-key serial
                # lock). Passing the explicit key bypassed it and
                # every send HTTP-queried nextNonce (2026-12-24).
                reduce_only=reduce_only)
        except Exception as e:
            # Outcome unknown: the order may still settle. Confirm the
            # SAME client_order_index via WS/REST; never resend blind.
            log.warning("lighter create_order outcome unknown %s: %s",
                        client_idx, e)
            if lt_pending_err(e):
                self._trip_circuit(e)
            fq, fquote, cerr = await self._confirm_order(
                symbol, client_idx, fut, started, is_ask=is_ask,
                reduce_only=reduce_only)
            if cerr == "fill_confirm_timeout":
                self._trip_circuit(cerr)
            return fq, fquote, cerr
        resp_code = getattr(resp, "code", 200) or 200
        if err or resp_code != 200:
            self.unwatch_order(client_idx)
            err_s = str(err or
                        f"tx rejected code={resp_code} "
                        f"msg={getattr(resp, 'message', None)}")
            if lt_pending_err(err_s):
                self._trip_circuit(err_s)
            return 0.0, 0.0, err_s
        fq, fquote, cerr = await self._confirm_order(
            symbol, client_idx, fut, started, is_ask=is_ask,
            reduce_only=reduce_only)
        if cerr == "fill_confirm_timeout":
            # Unknown outcome may still be pending on-chain; clog
            # risk -> circuit-break before any further Lighter send.
            self._trip_circuit(cerr)
        elif cerr is None:
            self._clear_circuit()
        return fq, fquote, cerr

    async def update_leverage(self, symbol, leverage):
        import lighter
        return await self.signer().update_leverage(
            market_index=self.meta[symbol]["market_id"],
            margin_mode=lighter.SignerClient.CROSS_MARGIN_MODE,
            leverage=leverage)  # SDK NonceManager, see create_order


# ---------- bot ----------
class Bot:
    def __init__(self, cfg):
        self.cfg = cfg
        self.symbols = list(cfg["symbols"].keys())
        self.hl = HLClient(cfg)
        self.lt = LighterClient(cfg)
        self.journal = Journal(os.path.join(BASE, "journal.jsonl"))
        _gate = first_entry_gate_cfg(cfg) or {}
        self._offset_history = offset_history_from_journal(
            self.journal.rows(), self.symbols,
            window=int(_gate.get("offset_window", 20)))
        self._first_entry_block_log_ts = {}
        if _gate:
            log.info("first-entry gate offset seed %s", {
                f"{s}/{d}": {
                    "sample": len(v),
                    "offset_roll": (None if not v else round(
                        statistics.median(v), 3))}
                for (s, d), v in self._offset_history.items()})
        self.io_books = {s: Book() for s in self.symbols}
        # l2Book multi-level depth (2026-12-28 v6.54): feeds the
        # per-level marginal depth plan; bbo stays the touch/age
        # source and the fallback when l2 is stale/absent.
        self.io_l2_books = {s: Book() for s in self.symbols}
        self.lt_books = {s: Book() for s in self.symbols}
        # Lead-Lag shadow history (2026-12-30): (ts, io_mid, lt_mid)
        # local-receipt samples, last ~3s, pure observation.
        self._mid_history = {s: deque() for s in self.symbols}
        self.basis_series = {s: Series(cfg["basis_mean_window_s"]) for s in self.symbols}
        self.rt_series = {s: Series(300) for s in self.symbols}
        self._last_series_persist = 0.0
        loaded = load_basis_series(
            os.path.join(BASE, BASIS_SERIES_FILE), self.basis_series,
            time.time(), cfg["basis_mean_window_s"])
        if loaded:
            spans = {s: round(self.basis_series[s].span())
                     for s in self.symbols}
            log.info("loaded persisted basis series %s spans_s=%s",
                     loaded, spans)
        self._preload_basis_samples()
        # Deviation EMA state (2026-12-25): seeded from persisted
        # series replay, then updated on the 1s series cadence in
        # _update_series. Entry/reduce/target read this, not the
        # raw 0.2s needle deviation.
        _tau = deviation_ema_tau_s(cfg)
        self.dev_ema = {}
        self.dev_ema_ts = {}
        if _tau:
            _now = time.time()
            for _s in self.symbols:
                _mean = self.basis_series[_s].mean(
                    _now, cfg["basis_mean_window_s"])
                _ema, _ts = seed_deviation_ema(
                    self.basis_series[_s], _mean, _tau, _now)
                self.dev_ema[_s] = _ema
                self.dev_ema_ts[_s] = _ts
            log.info("deviation EMA tau=%.0fs seeded %s", _tau,
                     {k: (None if v is None else round(v, 3))
                      for k, v in self.dev_ema.items()})
        self.pairs = {}  # pair_id -> pair dict (state: maker|position|closing);
        # up to max_pairs_per_symbol pairs may share one symbol
        self.halts = HaltManager(
            cooldown_s=cfg.get("market_halt_cooldown_s", 300))
        self.jump_detectors = {s: BasisJumpDetector(
            threshold_bps=cfg["basis_jump_halt_bps"],
            confirm_s=cfg.get("basis_jump_confirm_s", 2.0),
            confirm_samples=cfg.get("basis_jump_confirm_samples", 2))
            for s in self.symbols}
        # Spike circuit breaker (2026-12-24): per-symbol deviation
        # needle -> pause normal open/close/reduce 5s (renewable, 2026-12-26 user 15->5).
        # spike_breaker.enabled=false removes it entirely.
        _sb = cfg.get("spike_breaker") or {}
        self.spike_breakers = (
            {s: SpikeBreaker(
                jump_bps=_sb.get("jump_bps", 12.0),
                jump_window_s=_sb.get("jump_window_s", 1.0),
                dev_abs_max_bps=_sb.get("dev_abs_max_bps", 20.0),
                pause_s=_sb.get("pause_s", 5.0))
             for s in self.symbols}
            if _sb.get("enabled", True) else {})
        self._spike_log_ts = {}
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
        self.bad_entry_cooldown_until = {}  # symbol -> ts; no new opens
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
                            # never insert at/before the newest existing
                            # point (persisted snapshot may already cover
                            # this range; Series assumes sorted order)
                            ser = self.basis_series[s]
                            if ser.data and r["ts"] <= ser.data[-1][0]:
                                continue
                            ser.add(r["ts"], r["basis"])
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

    def bad_entry_cooldown_remaining(self, symbol, now=None):
        until = getattr(self, "bad_entry_cooldown_until", {}).get(symbol, 0.0)
        return max(0.0, until - (time.time() if now is None else now))

    def spike_paused(self, symbol, now):
        br = getattr(self, "spike_breakers", {}).get(symbol)
        return br is not None and br.paused(now)

    def _log_state_heartbeat(self, now, no_open=None):
        """60s/symbol observability heartbeat (2026-12-28 user
        approved): the concurrent bot sat at zero attempts for days
        and every pre-decision gate skipped silently, so a latched
        halt/pause was indistinguishable from 'no signal'. Print
        the full gate state + best executable excess vs required +
        decision outcome. Pure read, never blocks trading."""
        last = getattr(self, "_state_hb_ts", {})
        for s in self.symbols:
            if now - last.get(s, 0) < 60:
                continue
            last[s] = now
            self._state_hb_ts = last
            try:
                cfg = self.cfg
                io_b, lt_b = self.io_books[s], self.lt_books[s]
                best_dir, best_excess = None, None
                for d in ("buy_io", "sell_io"):
                    _prem, excess = premium_excess_bps(
                        cfg, s, d, io_b, lt_b)
                    if excess is not None and (best_excess is None
                                               or excess > best_excess):
                        best_dir, best_excess = d, excess
                required = None
                cp = concurrent_cfg(cfg)
                if cp:
                    per = (cp.get("per_symbol") or {}).get(s) or {}
                    band = float(per.get("band_bps", 3.0))
                    cap = float(cp.get("max_exposure_usd", 1000.0))
                    current = net_exposure_usd(self.pairs, cfg, s)
                    frac = min(1.0, current / cap) if cap > 0 else 1.0
                    required = band + float(
                        cp.get("inventory_k_bps", 5.0)) * frac
                    active = ("maker", "opening", "position", "closing")
                    held = {q["symbol"] for q in self.pairs.values()
                            if q["state"] in active}
                    if held and s not in held:
                        required += float(
                            cp.get("concentration_extra_bps", 1.0))
                direction, info = concurrent_entry_decision(
                    cfg, self.pairs, s, io_b, lt_b)
                if direction:
                    reason = (f"pass {direction} "
                              f"order={info.get('order_usd', 0):.0f} "
                              f"target={info.get('target_usd', 0):.0f}")
                else:
                    reason = str(info)
                log.info(
                    "state hb %s halt_new=%s halt_reason=%r "
                    "symbol_paused=%s pause_reason=%r spike_paused=%s "
                    "can_open=%s bad_cool=%.0fs no_open=%r pairs=%d "
                    "io_age=%.2fs lt_age=%.2fs excess=%s dir=%s "
                    "required=%s decision=%s",
                    s, self.halt_new, self.halt_reason,
                    self.halts.symbol_paused(s),
                    self.halts.symbol_pause_reason(s),
                    self.spike_paused(s, now),
                    can_open_symbol(cfg, self.pairs, s),
                    self.bad_entry_cooldown_remaining(s, now),
                    no_open, len(self.pairs),
                    # exch-timestamp age, same basis as entry gate
                    book_exch_age_ms(io_b, now) / 1000.0,
                    book_exch_age_ms(lt_b, now) / 1000.0,
                    f"{best_excess:.2f}" if best_excess is not None
                    else "None",
                    best_dir,
                    f"{required:.2f}" if required is not None else "None",
                    reason)
            except Exception:
                log.exception("state hb %s failed", s)

    def _update_spike_breakers(self, now):
        """Feed current deviation (basis - 4h mean) to each symbol's
        spike breaker. Runs every tick_live evaluation (0.2s push
        throttle) so a 1s needle is seen before the same tick can
        open/close/reduce into it. Stale books (>5s, same cutoff as
        series sampling) are not fed: stale protections own that."""
        for s, br in getattr(self, "spike_breakers", {}).items():
            io_b, lt_b = self.io_books[s], self.lt_books[s]
            if not (io_b.mid and lt_b.mid) or io_b.age(now) >= 5 \
                    or lt_b.age(now) >= 5:
                continue
            sp = locked_spreads(io_b, lt_b, self.cfg["notional_usd"])
            if not sp:
                continue
            mean = self.basis_series[s].mean(
                now, self.cfg["basis_mean_window_s"])
            if mean is None:
                continue
            dev = sp["basis_bps"] - mean
            was_paused = br.paused(now)
            reason = br.feed(dev, now)
            if reason is None:
                continue
            # Journal/log the trip; renewals throttled to 1/5s/symbol
            # so a needle storm cannot flood the journal.
            if not was_paused or now - self._spike_log_ts.get(s, 0) >= 5:
                self._spike_log_ts[s] = now
                log.warning("spike breaker %s %s; normal open/close/"
                            "reduce paused %.0fs", s, reason, br.pause_s)
                self.journal.write(
                    "spike_breaker", symbol=s, reason=reason,
                    deviation_bps=round(dev, 2),
                    pause_s=br.pause_s, renewed=was_paused)

    def _note_bad_entry(self, symbol, realized_entry_bps, now=None):
        """Bad-lock cooldown (2026-12-23): realized entry locked below
        bad_entry_exit_bps (-2bp) -> no NEW opens in this symbol for
        bad_entry_cooldown_s (180s). Exits/reductions of existing
        pairs are unaffected. In-memory only, like the 60s target
        open cooldown; first detection starts the clock (repeated
        ticks while the bad pair is still closing do not extend it
        or spam the journal)."""
        now = time.time() if now is None else now
        if not self.cfg.get("bad_entry_forced_exit_enabled", True):
            return 0.0  # v6.55 bad-lock held: no cooldown either
        cooldown_s = float(self.cfg.get("bad_entry_cooldown_s", 0.0) or 0.0)
        if cooldown_s <= 0:
            return 0.0
        until = now + cooldown_s
        existing = self.bad_entry_cooldown_until.get(symbol, 0.0)
        if existing > now:
            return existing
        self.bad_entry_cooldown_until[symbol] = until
        self.journal.write(
            "bad_entry_cooldown", symbol=symbol,
            realized_entry_locked_bps=round(float(realized_entry_bps), 4),
            cooldown_s=cooldown_s, until_ts=until)
        log.warning("bad-entry cooldown %s %.0fs (realized locked %.2fbp): "
                    "no new opens", symbol, cooldown_s, realized_entry_bps)
        return until

    def _lt_blocked(self):
        """(blocked, reason, retry_after_s): Lighter channel clogged
        (circuit open) or safety HALT latched. While blocked, a
        balanced pair must NOT close its io leg (2026-12-24: HALT
        only stopped new opens, bot kept closing io legs of other
        NVDA pairs while Lighter was clogged -> naked short).
        Closing a lone naked leg itself stays allowed."""
        remaining = self.lt.circuit_remaining_s()
        if remaining > 0:
            return True, "lighter_circuit_open", remaining
        if self.halts.halted and self.halts.kind == "safety":
            # Only channel/naked-leg safety halts block io closes.
            # Loss-limit halts must still allow exits (they reduce
            # risk; blocking them would trap the position).
            reason = str(self.halts.reason or "")
            if any(k in reason for k in (
                    "unknown outcome", "naked", "hedge incomplete",
                    "parallel", "recovery mismatch", "ambiguous io fill",
                    "late io fill", "io leg flat", "venue position",
                    "dual close retry exhausted",
                    "close retry exhausted")):
                return True, f"safety_halt:{reason}", 30.0
        return False, None, 0.0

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
            return result
        if result == "triggered":
            self.journal.write("halt", reason=reason, kind="market",
                               cooldown_s=self.halts.cooldown_s)
            log.error("HALT new opens (market, cooldown %.0fs): %s",
                      self.halts.cooldown_s, reason)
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

    def _record_mid_history(self, symbol):
        """Append (ts, io_mid, lt_mid) for Lead-Lag shadow fields.
        Pure observation; called on every io bbo / Lighter book
        update, pruned to ~3s. Never raises into the WS loop."""
        try:
            io_mid = self.io_books[symbol].mid
            lt_mid = self.lt_books[symbol].mid
            if not io_mid or not lt_mid:
                return
            now = time.time()
            hist = self._mid_history[symbol]
            hist.append((now, io_mid, lt_mid))
            while hist and hist[0][0] < now - 3.0:
                hist.popleft()
            while len(hist) > 2000:
                hist.popleft()
        except Exception:
            pass

    # ----- WS feeds -----
    async def hl_ws(self):
        while True:
            try:
                async with websockets.connect(HL_WS, ping_interval=20) as ws:
                    for s in self.symbols:
                        await ws.send(json.dumps({"method": "subscribe", "subscription": {
                            "type": "bbo", "coin": f"io:{s}"}}))
                        await ws.send(json.dumps({"method": "subscribe", "subscription": {
                            # fast:true (2026-12-29 v6.58): plain l2Book
                            # pushed ~every 18s, so the multi-level
                            # depth book was almost always >3s stale
                            # and fell back to bbo top. fast pushes
                            # ~540ms median, same class as bbo.
                            "type": "l2Book", "coin": f"io:{s}",
                            "fast": True}}))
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
                                    self._record_mid_history(sym)
                                    self._notify_book()
                        elif ch == "l2Book":
                            # Multi-level depth for plan_crossable
                            # per-level marginal verification; bbo
                            # remains touch/age source + fallback.
                            sym = data.get("coin", "").split(":")[-1]
                            if sym in self.io_l2_books:
                                lv = data.get("levels") or [[], []]
                                bids = [(float(x["px"]), float(x["sz"]))
                                        for x in (lv[0] or [])
                                        if float(x.get("sz") or 0) > 0]
                                asks = [(float(x["px"]), float(x["sz"]))
                                        for x in (lv[1] or [])
                                        if float(x.get("sz") or 0) > 0]
                                if bids and asks:
                                    self.io_l2_books[sym] = Book(
                                        bids=bids, asks=asks,
                                        ts=time.time(),
                                        exch_ts=(float(data["time"]) / 1000.0
                                                 if data.get("time")
                                                 else 0.0))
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
                            self._record_mid_history(sym)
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
                                   io_fee_usd=p["io_fee"], io_px=p.get("io_px"),
                                   target_position=bool(
                                       target_position_cfg(self.cfg)),
                                   entry_dev_signed_bps=p.get(
                                       "entry_dev_signed_bps"),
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
                if err == "fill_confirm_timeout" or lt_pending_err(err):
                    # Outcome unknown / pending clog: do NOT blindly
                    # fire the next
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
                delay = max(hedge_retry_delay(attempt),
                            self.lt.circuit_remaining_s() + 1.0)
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

    def _io_depth_book(self, symbol):
        """Multi-level io book for depth planning: l2Book when
        fresh (<=3s local age) with levels on both sides, else
        the bbo top-of-book fallback (2026-12-28 v6.54)."""
        l2 = getattr(self, "io_l2_books", {}).get(symbol)
        if l2 is not None and l2.bids and l2.asks and \
                l2.age(time.time()) <= 3.0:
            return l2
        return self.io_books[symbol]

    def _age_gate_blocked(self, p, reason):
        """io bbo exchange age > gate (default 400ms): do not send
        a close/reduce order off a stale quote (phantom spread).
        Pair returns to position management; next fresh frame
        re-evaluates. Journal throttled per pair (push eval is
        0.2s-cadence, would spam). Returns True if blocked."""
        gate = self.cfg.get("close_age_gate_ms", 400.0)
        if not gate:
            return False
        # Forced exits exempt (2026-12-28 v6.54): rescue/naked-leg,
        # bad-lock and dividend closes must never wait for a fresh
        # quote -- naked exposure / forced-clear windows beat the
        # phantom-spread protection.
        _r = str(reason or "")
        if any(k in _r for k in ("bad_entry_locked", "dividend",
                                  "rescue", "naked", "unwind",
                                  "forced")):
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
        when the plan covers the qty, else touch +/- slip bound.

        The plan direction MUST follow the actual Lighter side, not
        the pair's entry direction: plan_crossable("buy_io") prices
        a Lighter SELL (bid*(1-slip)), "sell_io" a Lighter BUY
        (ask*(1+slip)). 2026-12-24 00:20 SNDK: sell_io open, io
        missed, LT long filled; the unwind SELL was priced with
        plan_dir="sell_io" -> ask*(1+slip), and widening slip only
        raised the sell limit, so all 5 fix attempts missed and
        left a naked LT long. Derive plan_dir from lt_is_ask so a
        mismatched caller can never invert the bound again."""
        plan_dir = "buy_io" if lt_is_ask else "sell_io"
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

    # ----- parallel dual-taker (2026-12-23 user: 双并发试试) -----
    # Both legs IOC at once; a missed leg leaves a naked delta that
    # is fixed IMMEDIATELY on response (no 1s wait), repriced off
    # the fresh book each attempt, at most dual_taker_parallel_fix_max
    # (5) attempts. WS increment hedge is disabled in parallel mode
    # (no dual_ctx) so the Lighter leg can never double-send.
    def _parallel_enabled(self):
        return bool(self.cfg.get("dual_taker_parallel"))

    def _parallel_fix_max(self):
        return int(self.cfg.get("dual_taker_parallel_fix_max", 5))

    @staticmethod
    def _parallel_fix_slip(base_slip, attempt):
        """Fix slip widens per attempt: base, 2x, 5, 10, 20bp.
        2026-12-23 first parallel SNDK: io missed, LT filled,
        5 buy-back attempts at fixed 1.5bp all rejected -> naked
        LT leg. A naked leg must flatten; widening the bound on
        retries (fresh book each time) is the existing hedge
        ladder's approach. IOC still fills at best touch."""
        ladder = [base_slip, max(base_slip * 2, 3.0), 5.0, 10.0, 20.0]
        # Monotonic: base=3 (close) would otherwise give 3/6/5/10/20.
        for i in range(1, len(ladder)):
            ladder[i] = max(ladder[i], ladder[i - 1])
        # Concurrent test cap is enforced by caller passing base<=5 and
        # config flag below; see _parallel_fix_slip_capped.
        return ladder[min(attempt - 1, len(ladder) - 1)]

    def _parallel_fix_slip_capped(self, base_slip, attempt):
        slip = self._parallel_fix_slip(base_slip, attempt)
        cap = self.cfg.get("dual_taker_parallel_fix_slip_cap_bps")
        return min(slip, float(cap)) if cap is not None else slip

    def _parallel_fix_io_slip_capped(self, attempt):
        """io rescue ladder starts at 3bp (2026-12-25 user):
        3/5/10/20/20bp, cap20. Lighter rescue keeps its original
        ladder via _parallel_fix_slip_capped."""
        ladder = [3.0, 5.0, 10.0, 20.0, 20.0]
        slip = ladder[min(attempt - 1, len(ladder) - 1)]
        cap = self.cfg.get("dual_taker_parallel_fix_slip_cap_bps")
        return min(slip, float(cap)) if cap is not None else slip

    async def _lt_ioc_book(self, p, is_ask, qty, limit_px, reduce_only):
        """Send one Lighter IOC and book any fill on the pair.
        Returns (fq, fquote, err). Unknown outcome (timeout /
        exception) returns fq=0 with err set; caller must not
        blindly resend."""
        try:
            fq, fquote, err = await self.lt.ioc_order(
                p["symbol"], is_ask, qty, limit_px,
                reduce_only=reduce_only,
                client_idx=self.next_client_idx())
        except Exception as e:
            log.error("parallel lt leg error %s: %s", p["symbol"], e)
            return 0.0, 0.0, str(e)
        if fq > 0:
            signed = -fq if is_ask else fq
            p["lt_fills"].append((signed, fquote / fq))
        return fq, fquote, err

    def _io_market_slip(self):
        """io market-equivalent IOC bound (bp) or None if unset."""
        v = self.cfg.get("io_market_slippage_bps")
        return float(v) if v else None

    def _io_limit_fresh(self, symbol, is_buy, slip):
        """io IOC limit off the CURRENT book touch +/- slip bound.
        Market mode widens to io_market_slippage_bps (50bp)."""
        mkt = self._io_market_slip()
        if mkt:
            slip = max(slip, mkt)
        book = self.io_books[symbol]
        touch = book.ask if is_buy else book.bid
        if not touch:
            return None
        f = slip / 1e4
        return touch * (1 + f if is_buy else 1 - f)

    async def _parallel_fix_open(self, p, slip):
        """Open delta fix: LT order signed=-delta balances the pair
        (io excess -> hedge; LT excess -> trim/unwind excess).
        Fresh book + same open slip bound every attempt, no sleep,
        max 5 attempts. Returns True when balanced."""
        symbol, direction = p["symbol"], p["direction"]
        dust = dust_tolerance(self.cfg, symbol)
        lt_dec = symbol_qty_decimals(self.cfg, symbol)[1]
        for attempt in range(1, self._parallel_fix_max() + 1):
            io_signed = sum(q for q, _ in p["io_fills"])
            lt_signed = sum(q for q, _ in p["lt_fills"])
            delta = io_signed + lt_signed
            if abs(delta) <= dust:
                return True
            qty = round_qty(abs(delta), lt_dec)
            if qty <= dust:
                return True
            is_ask = delta > 0  # order signed = -delta
            fix_slip = self._parallel_fix_slip_capped(slip, attempt)
            # Price by the FIX side, not entry direction: hedging an
            # io excess keeps the entry side, unwinding an LT excess
            # flips it (sell LT -> bid*(1-slip), buy -> ask*(1+slip)).
            limit = self._lt_limit_fresh(
                symbol, "buy_io" if is_ask else "sell_io",
                qty, fix_slip, is_ask)
            if limit is None:
                self.journal.write(
                    "dual_parallel_fix_no_book", symbol=symbol,
                    pair_id=p.get("id"), kind="open", attempt=attempt,
                    delta=delta)
                continue
            agg_lt = self._agg_pair_net(symbol)[1]
            ro = reduce_only_for_net(
                agg_lt, -qty if is_ask else qty, dust)
            sent = time.time()
            fq, fquote, err = await self._lt_ioc_book(
                p, is_ask, qty, limit, ro)
            self.journal.write(
                "dual_parallel_fix", symbol=symbol, pair_id=p.get("id"),
                kind="open", attempt=attempt, delta=delta,
                req_qty=qty, filled_qty=fq, limit_px=limit,
                slip_bps=fix_slip,
                reduce_only=ro, err=err,
                elapsed_ms=round((time.time() - sent) * 1000, 1))
            if err == "fill_confirm_timeout" or lt_pending_err(err):
                # Unknown/clogged: stop fix retries immediately
                # (no 0.09s x5 storm); HALT blocks other io closes.
                self.halt(f"parallel open fix unknown outcome {symbol}")
                return False
        io_signed = sum(q for q, _ in p["io_fills"])
        lt_signed = sum(q for q, _ in p["lt_fills"])
        if abs(io_signed + lt_signed) <= dust:
            return True
        self.journal.write(
            "dual_parallel_fix_exhausted", symbol=symbol,
            pair_id=p.get("id"), kind="open",
            delta=io_signed + lt_signed)
        self.halt(f"parallel open naked delta {symbol} "
                  f"{io_signed + lt_signed:.6f}")
        return False

    async def _parallel_fix_close(self, p, reason, partial, slip,
                                  io_is_buy):
        """Close delta fix, max 5 immediate attempts, fresh book:
        naked io excess -> io IOC; naked LT excess -> LT IOC;
        balanced remainder (full close) -> both legs IOC in
        parallel again. Partial reduce stops once balanced.
        Returns (io_filled_now_delta, lt_filled_delta) booked by
        fix attempts."""
        symbol, direction = p["symbol"], p["direction"]
        dust = dust_tolerance(self.cfg, symbol)
        io_dec, lt_dec = symbol_qty_decimals(self.cfg, symbol)
        # Fix sides are derived from the ACTUAL nets/delta each
        # attempt, never from entry direction alone (2026-12-24
        # SNDK unwind priced off the wrong side; an over-closed
        # leg flips sign and direction-based sides would add to
        # the naked leg instead of flattening it). io_is_buy arg
        # is kept for signature compatibility only.
        io_fix_filled = 0.0
        lt_fix_filled = 0.0
        for attempt in range(1, self._parallel_fix_max() + 1):
            io_net = sum(q for q, _ in p["io_fills"])
            lt_net = sum(q for q, _ in p["lt_fills"])
            if abs(io_net) <= dust and abs(lt_net) <= dust:
                break
            delta = io_net + lt_net
            if abs(delta) <= dust:
                if partial:
                    break  # reduce slice done, remainder balanced
                # Balanced remainder: parallel-close both legs again.
                # Sides from net signs: sell a long, buy back a short.
                io_qty = round_qty(abs(io_net), io_dec)
                lt_qty = round_qty(abs(lt_net), lt_dec)
                io_is_buy = io_net < 0
                lt_is_ask = lt_net > 0
                fix_slip = self._parallel_fix_slip_capped(slip, attempt)
                io_fix_slip = self._parallel_fix_io_slip_capped(attempt)
                io_limit = self._io_limit_fresh(
                    symbol, io_is_buy, io_fix_slip)
                lt_limit = self._lt_limit_fresh(
                    symbol, "buy_io" if lt_is_ask else "sell_io",
                    lt_qty, fix_slip, lt_is_ask)
                if io_limit is None or lt_limit is None:
                    self.journal.write(
                        "dual_parallel_fix_no_book", symbol=symbol,
                        pair_id=p.get("id"), kind="close",
                        attempt=attempt, delta=delta)
                    continue
                blocked, breason, _ = self._lt_blocked()
                if blocked:
                    # Balanced remainder: never close io leg while
                    # Lighter channel/HALT blocked.
                    self.journal.write(
                        "dual_parallel_fix_blocked", symbol=symbol,
                        pair_id=p.get("id"), kind="close_both",
                        reason=breason)
                    break
                agg_io, agg_lt = self._agg_pair_net(symbol)
                io_ro = reduce_only_for_net(
                    agg_io, io_qty if io_is_buy else -io_qty, dust)
                lt_ro = reduce_only_for_net(
                    agg_lt, -lt_qty if lt_is_ask else lt_qty, dust)
                cloid = "0x" + hashlib.md5(
                    f"parfix{time.time()}{symbol}{attempt}".encode()
                ).hexdigest()
                p["awaiting_io_fill"] = True
                booked_before = p.get("close_filled_qty", 0.0)
                io_task = asyncio.create_task(self.hl.place_ioc(
                    symbol, io_is_buy, io_limit, io_qty, io_ro, cloid))
                lt_task = asyncio.create_task(self._lt_ioc_book(
                    p, lt_is_ask, lt_qty, lt_limit, lt_ro))
                io_resp, lt_res = await asyncio.gather(
                    io_task, lt_task, return_exceptions=True)
                p["awaiting_io_fill"] = False
                if isinstance(io_resp, Exception):
                    log.error("parallel fix io error %s: %s",
                              symbol, io_resp)
                    io_resp = None
                fq, fquote, lt_err = (0.0, 0.0, str(lt_res)) \
                    if isinstance(lt_res, Exception) else lt_res
                lt_fix_filled += fq
                _, io_filled2, _ = self._extract_ioc(io_resp) \
                    if io_resp is not None else (None, 0.0, None)
                if io_filled2 > 0:
                    await self._wait_io_booked(
                        p, booked_before + io_filled2, closing=True)
                elif io_resp is None:
                    await self._backfill_io_unknown(p, closing=True)
                io_fix_filled += max(
                    0.0, p.get("close_filled_qty", 0.0) - booked_before)
                self.journal.write(
                    "dual_parallel_fix", symbol=symbol,
                    pair_id=p.get("id"), kind="close_both",
                    attempt=attempt, io_req_qty=io_qty,
                    io_filled=io_filled2, lt_req_qty=lt_qty,
                    lt_filled=fq, lt_err=lt_err, slip_bps=fix_slip,
                    io_limit_px=io_limit, lt_limit_px=lt_limit)
                if lt_err == "fill_confirm_timeout" or \
                        lt_pending_err(lt_err):
                    self.halt(
                        f"parallel close fix unknown outcome {symbol}")
                    break
                continue
            # Naked imbalance: close the excess leg only.
            io_excess = abs(io_net) > abs(lt_net)
            if io_excess:
                # Order signed = -delta on io: buy iff delta < 0.
                io_is_buy = delta < 0
                qty = round_qty(abs(delta), io_dec)
                fix_slip = self._parallel_fix_io_slip_capped(attempt)
                limit = self._io_limit_fresh(symbol, io_is_buy, fix_slip)
                if limit is None or qty <= dust:
                    continue
                agg_io = self._agg_pair_net(symbol)[0]
                io_ro = reduce_only_for_net(
                    agg_io, qty if io_is_buy else -qty, dust)
                cloid = "0x" + hashlib.md5(
                    f"parfixio{time.time()}{symbol}{attempt}".encode()
                ).hexdigest()
                booked_before = p.get("close_filled_qty", 0.0)
                p["awaiting_io_fill"] = True
                sent = time.time()
                try:
                    resp = await self.hl.place_ioc(
                        symbol, io_is_buy, limit, qty, io_ro, cloid)
                except Exception as e:
                    log.error("parallel fix io error %s: %s", symbol, e)
                    resp = None
                finally:
                    p["awaiting_io_fill"] = False
                _, filled2, _ = self._extract_ioc(resp) \
                    if resp is not None else (None, 0.0, None)
                if filled2 > 0:
                    await self._wait_io_booked(
                        p, booked_before + filled2, closing=True)
                elif resp is None:
                    await self._backfill_io_unknown(p, closing=True)
                got = max(0.0, p.get("close_filled_qty", 0.0)
                          - booked_before)
                io_fix_filled += got
                self.journal.write(
                    "dual_parallel_fix", symbol=symbol,
                    pair_id=p.get("id"), kind="close_io",
                    attempt=attempt, delta=delta, req_qty=qty,
                    filled_qty=got, limit_px=limit, slip_bps=fix_slip,
                    reduce_only=io_ro,
                    io_resp=str(resp)[:300],
                    elapsed_ms=round((time.time() - sent) * 1000, 1))
            else:
                # Order signed = -delta on LT: sell iff delta > 0,
                # priced bid*(1-slip); buy priced ask*(1+slip).
                lt_is_ask = delta > 0
                qty = round_qty(abs(delta), lt_dec)
                fix_slip = self._parallel_fix_slip_capped(slip, attempt)
                limit = self._lt_limit_fresh(
                    symbol, "buy_io" if lt_is_ask else "sell_io",
                    qty, fix_slip, lt_is_ask)
                if limit is None or qty <= dust:
                    continue
                agg_lt = self._agg_pair_net(symbol)[1]
                lt_ro = reduce_only_for_net(
                    agg_lt, -qty if lt_is_ask else qty, dust)
                sent = time.time()
                fq, fquote, err = await self._lt_ioc_book(
                    p, lt_is_ask, qty, limit, lt_ro)
                lt_fix_filled += fq
                self.journal.write(
                    "dual_parallel_fix", symbol=symbol,
                    pair_id=p.get("id"), kind="close_lt",
                    attempt=attempt, delta=delta, req_qty=qty,
                    filled_qty=fq, limit_px=limit, slip_bps=fix_slip,
                    reduce_only=lt_ro, err=err,
                    elapsed_ms=round((time.time() - sent) * 1000, 1))
                if err == "fill_confirm_timeout" or lt_pending_err(err):
                    self.halt(
                        f"parallel close fix unknown outcome {symbol}")
                    break
        io_net = sum(q for q, _ in p["io_fills"])
        lt_net = sum(q for q, _ in p["lt_fills"])
        if abs(io_net + lt_net) > dust:
            self.journal.write(
                "dual_parallel_fix_exhausted", symbol=symbol,
                pair_id=p.get("id"), kind="close",
                delta=io_net + lt_net, io_net=io_net, lt_net=lt_net)
        return io_fix_filled, lt_fix_filled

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

    async def _backfill_io_unknown(self, p, closing=False):
        """io IOC response unknown (exception): the order may have
        filled at the venue. Wait briefly for the WS fill, then
        REST-backfill, BEFORE any delta fix sizes off booked fills
        -- fixing on a false zero trims/hedges the wrong delta and
        a late io fill then lands naked."""
        await asyncio.sleep(0.5)
        return await self._backfill_io_side(p, closing=closing)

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
            if err in ("fill_confirm_timeout", "canceled-reduce-only") \
                    or lt_pending_err(err):
                break
        return qty - filled <= dust_tolerance(self.cfg, symbol)

    # ----- open / close -----
    def _record_offset_attempt(self, symbol, direction, offset_bps):
        gate = first_entry_gate_cfg(self.cfg) or {}
        window = int(gate.get("offset_window", 20))
        hist = getattr(self, "_offset_history", None)
        if hist is None:
            hist = {}; self._offset_history = hist
        values = hist.setdefault((symbol, direction), [])
        values.append(float(offset_bps))
        del values[:-window]

    def _first_entry_gate_ok(self, symbol, direction, info, plan):
        """Apply first-entry eff/margin gate to a valid depth plan.
        Records the attempt offset (adds included) after deciding,
        so current attempt never enters its own offset_roll.
        Blocked first entries journal/log/sample at most once per
        blocked_log_interval_s per symbol/direction."""
        gate = first_entry_gate_cfg(self.cfg)
        if not gate:
            return True
        dev_abs = abs(float(info.get("basis_deviation_bps") or 0.0))
        plan_margin = float(plan["avg_edge_bps"])
        offset = dev_abs - plan_margin
        values = getattr(self, "_offset_history", {}).get(
            (symbol, direction), [])
        decision = first_entry_gate_decision(
            self.cfg, self.pairs, symbol, plan_margin, values)
        info["first_entry_gate"] = decision
        if decision["allowed"]:
            self._record_offset_attempt(symbol, direction, offset)
            return True
        now = time.time()
        key = (symbol, direction)
        last = getattr(self, "_first_entry_block_log_ts", {})
        interval = float(gate.get("blocked_log_interval_s", 30.0))
        if now - last.get(key, 0.0) >= interval:
            last[key] = now; self._first_entry_block_log_ts = last
            self._record_offset_attempt(symbol, direction, offset)
            reason = "; ".join(decision["reasons"])
            log.info(
                "skip first entry %s %s %s dev=%.2fbp "
                "plan_margin=%.2fbp eff=%s offset_roll=%s "
                "sample=%d threshold=%.2fbp",
                symbol, direction, reason, dev_abs, plan_margin,
                (None if decision["eff_bps"] is None else
                 round(decision["eff_bps"], 3)),
                (None if decision["offset_roll_bps"] is None else
                 round(decision["offset_roll_bps"], 3)),
                decision["sample"], decision["threshold_bps"])
            self.journal.write(
                "first_entry_gate_blocked", symbol=symbol,
                direction=direction, reason=reason,
                deviation_bps=round(dev_abs, 3),
                plan_margin_bps=round(plan_margin, 3),
                eff_bps=(None if decision["eff_bps"] is None else
                         round(decision["eff_bps"], 3)),
                offset_roll_bps=(
                    None if decision["offset_roll_bps"] is None else
                    round(decision["offset_roll_bps"], 3)),
                offset_bps=round(offset, 3),
                sample=decision["sample"],
                threshold_bps=decision["threshold_bps"],
                other_held=decision["other_held"])
        return False

    async def try_open(self, symbol, direction, info):
        cfg = self.cfg
        if not trade_enabled(cfg, symbol):
            return False
        if self.halts.halted_for(symbol):
            return False
        if self.lt.circuit_remaining_s() > 0:
            return False  # Lighter clogged: io leg would go naked
        if self.bad_entry_cooldown_remaining(symbol) > 0:
            return False
        if not can_open_symbol(cfg, self.pairs, symbol):
            return False
        px = info["io_px"]
        order_usd = float(info.get("order_usd") or cfg["notional_usd"])
        qty = order_usd / px
        sz_dec = self.hl.meta[symbol]["sz_decimals"]
        qty = round_qty(qty, sz_dec)
        if qty * px < 10:
            return False
        is_buy = direction == "buy_io"
        dual = bool(cfg.get("dual_taker_enabled"))
        plan = None
        if dual:
            # Signal is unchanged (4/4 maker-touch entry_locked); the
            # executable dual-taker entry must additionally clear the
            # per-level marginal depth gate covering taker fees.
            min_edge = info.get("concurrent_min_edge_bps", cfg.get(
                "dual_taker_min_marginal_edge_bps",
                cfg.get("io_taker_fee_bps", 0.9)
                + cfg.get("lighter_taker_fee_bps", 0.0)))
            open_lt_slip = info.get("concurrent_bound_bps", cfg.get(
                "dual_taker_open_slippage_bps",
                cfg.get("dual_taker_slippage_bps", 1.5)))
            plan = plan_crossable(
                self._io_depth_book(symbol), self.lt_books[symbol], direction,
                qty, min_edge, slippage_bps=open_lt_slip,
                io_slippage_bps=(info.get("concurrent_io_bound_bps",
                                          open_lt_slip)
                                 if concurrent_cfg(cfg)
                                 else sliding_slip_bps(cfg, "open", None)))
            # Shadow attempt snapshot (exact attempt moment, joins
            # journal dual_open_start/position_open by ts+symbol).
            try:
                append_shadow_record(cfg, shadow_signal_record(
                    cfg, self.pairs, symbol, self.io_books[symbol],
                    self.lt_books[symbol],
                    self._io_depth_book(symbol), time.time(),
                    event="shadow_attempt",
                    mid_history=list(
                        self._mid_history.get(symbol) or ())))
            except Exception:
                log.exception("shadow attempt %s failed", symbol)
            if plan is None or plan["qty"] < qty * 0.9:
                # Throttle: a persistent signal failing the depth
                # gate re-evaluates every 0.2s tick; journaling each
                # one floods journal/log (and the attempt cooldown
                # in tick_live bounds retries to 5s).
                _now = time.time()
                _last = getattr(self, "_depth_skip_log_ts", {})
                if _now - _last.get(symbol, 0.0) >= 30.0:
                    _last[symbol] = _now
                    self._depth_skip_log_ts = _last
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
            # First-entry quality gate before balance API calls:
            # blocked signals must not hammer balances every tick.
            if not concurrent_cfg(cfg) and not self._first_entry_gate_ok(
                    symbol, direction, info, plan):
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
        if target_formula(cfg):
            # Margin precheck scales with order size: $300->$45,
            # $100->$15 (8x margin $12.5 + buffer).
            scale = order_usd / float(cfg.get("notional_usd", 300.0))
            need_hl = need_hl * scale
            need_lt = need_lt * scale
        if hl_usdc < need_hl or lt_auth.get("available_balance", 0) < need_lt:
            # margin short: skip this pair, do not HALT (other pairs may fit)
            log.info("skip open %s: balance hl=%.2f(need %s) lt=%.2f(need %s)",
                     symbol, hl_usdc, need_hl,
                     lt_auth.get("available_balance", 0), need_lt)
            return False
        self.pair_seq += 1
        pid = f"{symbol}-{int(time.time())}-{self.pair_seq}"
        cloid = "0x" + hashlib.md5(f"{time.time()}{pid}".encode()).hexdigest()
        p = {"id": pid, "slots": 1,
             "symbol": symbol, "direction": direction, "qty": qty,
             "state": "opening" if dual else "maker",
             "io_px": px, "entry_locked_bps": info["entry"],
             "roundtrip_bps": info["roundtrip"], "basis_bps": info["basis_bps"],
             "entry_dev_signed_bps": (
                 None if info.get("basis_deviation_bps") is None else
                 float(info["basis_deviation_bps"])
                 if direction == "buy_io"
                 else -float(info["basis_deviation_bps"])),
             "io_fills": [], "lt_fills": [], "io_fee": 0.0, "lt_fee": 0.0,
             "io_filled_qty": 0.0, "close_filled_qty": 0.0, "hedged_qty": 0.0,
             "partial": PartialHedge(cfg["partial_hedge_min_usd"]),
             "maker_ts": time.time(), "first_fill_ts": None,
             "position_ts": None, "reprices": 0, "io_oid": None,
             "cloid": cloid, "last_recheck": time.time(),
             "ladder_tier": info.get("ladder_tier"),
             "ladder_threshold_bps": info.get("ladder_threshold_bps"),
             "order_usd": order_usd,
             "target_usd": info.get("target_usd"),
             "ladder_reduce_count": 0,
             "lt_mid_at_open": self.lt_books[symbol].mid}
        # Re-check HALT right before placing: a hedge failure in another
        # pair may have halted while balance prechecks were in flight
        # (2026-12-18 META maker opened 1s after hedge-incomplete HALT).
        if self.halts.halted_for(symbol) or \
                self.lt.circuit_remaining_s() > 0 or \
                self.bad_entry_cooldown_remaining(symbol) > 0 or \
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
                           entry_dev_signed_bps=p.get(
                               "entry_dev_signed_bps"),
                           roundtrip_bps=info["roundtrip"],
                           open_pairs=len(self.pairs))
        return True

    async def _dual_open(self, p, plan, info, cloid):
        """Dual-taker open. Parallel mode (dual_taker_parallel,
        2026-12-23): both legs IOC at once, missed leg fixed
        immediately (fresh book, max 5). Sequential io-first
        otherwise (2026-12-21):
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
            entry_locked_bps=info["entry"],
            entry_dev_signed_bps=p.get("entry_dev_signed_bps"),
            first_entry_gate=info.get("first_entry_gate"),
            concurrent_premium_bps=info.get("concurrent_premium_bps"),
            concurrent_excess_bps=info.get("concurrent_excess_bps"),
            concurrent_bound_bps=info.get("concurrent_bound_bps"),
            concurrent_io_bound_bps=info.get("concurrent_io_bound_bps"),
            parallel=self._parallel_enabled())
        started = time.time()
        open_slip = self.cfg.get(
            "dual_taker_open_slippage_bps",
            self.cfg.get("dual_taker_slippage_bps", 1.5))
        if self._parallel_enabled():
            # Parallel (2026-12-23): both IOCs dispatched before
            # either is awaited; no dual_ctx, so WS fills only book
            # and never spawn an increment hedge (no double-send).
            lt_dec = symbol_qty_decimals(self.cfg, symbol)[1]
            lt_qty_full = round_qty(qty, lt_dec)
            io_task = asyncio.create_task(self.hl.place_ioc(
                symbol, is_buy, plan["io_limit_px"], qty, False, cloid))
            lt_task = asyncio.create_task(self._lt_ioc_book(
                p, lt_is_ask, lt_qty_full, plan["lt_limit_px"], False))
            io_resp, lt_res = await asyncio.gather(
                io_task, lt_task, return_exceptions=True)
            p["awaiting_io_fill"] = False
            if isinstance(io_resp, Exception):
                log.error("dual open io leg error %s: %s",
                          symbol, io_resp)
                io_resp = None
            lt_fq, _lt_quote, lt_err = (0.0, 0.0, str(lt_res)) \
                if isinstance(lt_res, Exception) else lt_res
            oid, io_resp_filled, _ = self._extract_ioc(io_resp) \
                if io_resp is not None else (None, 0.0, None)
            if oid:
                p["io_oid"] = oid
            if io_resp_filled > 0:
                await self._wait_io_booked(
                    p, io_resp_filled, closing=False)
            elif io_explicit_no_fill(io_resp):
                pass
            elif io_resp is None:
                await self._backfill_io_unknown(p, closing=False)
            else:
                await self._wait_io_booked(
                    p, qty, closing=False, timeout_s=0.5)
            if lt_err == "fill_confirm_timeout" or lt_pending_err(lt_err):
                # LT outcome unknown/clogged: never blind-fix on it.
                self.journal.write(
                    "dual_open_parallel_unknown_lt", symbol=symbol,
                    pair_id=p["id"], io_filled=p["io_filled_qty"],
                    io_resp=str(io_resp)[:300])
                self.halt(f"parallel open lt unknown outcome {symbol}")
                return False
            # Missed/partial leg: fix the naked delta immediately,
            # fresh book, max 5 attempts, no sleep.
            await self._parallel_fix_open(p, open_slip)
            lt_signed_now = sum(q for q, _ in p["lt_fills"])
            p["hedged_qty"] = abs(lt_signed_now)
            self.journal.write(
                "dual_open_fills", symbol=symbol, pair_id=p["id"],
                parallel=True, lt_sent=True,
                io_filled=p["io_filled_qty"], lt_send_qty=lt_qty_full,
                lt_filled=lt_fq, lt_err=lt_err,
                ws_hedge_sends=0, ws_hedge_lt_filled=0.0,
                ws_hedge_first_send_ms=None,
                io_fills=p["io_fills"], lt_fills=p["lt_fills"],
                io_resp=str(io_resp)[:300],
                confirm_source=self.lt.last_confirm.get("source"),
                confirm_ms=self.lt.last_confirm.get("confirm_ms"),
                elapsed_ms=round((time.time() - started) * 1000, 1))
            dust0 = dust_tolerance(self.cfg, symbol)
            if p["io_filled_qty"] <= dust0 and lt_fq > dust0 and \
                    abs(lt_signed_now) <= dust0:
                # io missed, LT filled and was unwound flat: the
                # round-trip PnL is realized here, journal it (the
                # pair itself is discarded by the tail below).
                self.journal.write(
                    "dual_open_parallel_unwind", symbol=symbol,
                    pair_id=p["id"], lt_filled=lt_fq,
                    net_pnl_usd=round(pair_pnl(
                        p["io_fills"], p["lt_fills"],
                        p["io_fee"], p["lt_fee"]), 6),
                    io_fills=p["io_fills"], lt_fills=p["lt_fills"],
                    funding="unknown")
            dust = dust0
        else:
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
        if abs(io_signed) <= dust:
            # Naked LT leg only (fix exhausted, HALT latched):
            # never journal a qty-0 position_open; pair stays
            # "opening" for manual flatten + correction.
            self.journal.write(
                "dual_open_parallel_naked", symbol=symbol,
                pair_id=p["id"], lt_net=lt_signed,
                lt_fills=p["lt_fills"])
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
            entry_dev_signed_bps=p.get("entry_dev_signed_bps"),
            io_fills=p["io_fills"], lt_fills=p["lt_fills"],
            io_fee_usd=p["io_fee"], io_px=p.get("io_px"),
            target_position=bool(target_position_cfg(self.cfg)),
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
        """Dual-taker close. Parallel mode (dual_taker_parallel,
        2026-12-23): both legs IOC at once, missed leg fixed
        immediately (fresh book, max 5). Sequential io-first
        otherwise (2026-12-21 A+D):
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
        # HALT/circuit gate (2026-12-24): balanced pair (both legs
        # still open) must not close its io leg while Lighter is
        # clogged or safety HALT latched -- that is how a 1-pair
        # unknown outcome became a $554 naked short. A lone naked
        # leg (only io or only LT remains) may still close itself;
        # LT-only waits out the circuit instead of storming it.
        blocked, breason, retry_after = self._lt_blocked()
        if blocked and io_send_qty > dust0 and lt_send_qty > dust0:
            self.journal.write(
                "dual_close_blocked_halt", symbol=symbol,
                pair_id=p.get("id"), reason=reason, blocked=breason,
                io_send_qty=io_send_qty, lt_send_qty=lt_send_qty,
                retry_after_s=round(retry_after, 1))
            p["close_dual"] = False
            p["close_deadline"] = None
            p["state"] = "position"
            p["close_cooldown_until"] = time.time() + max(
                retry_after, 5.0)
            return
        if blocked and lt_send_qty > dust0 and io_send_qty <= dust0 \
                and self.lt.circuit_remaining_s() > 0:
            p["close_deadline"] = time.time() + retry_after + 1.0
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
        # Sliding io bound by current net (2026-12-24 corrected):
        # net2->1, net3->2, net>=6->4 cap, always <=net-1.
        # Lighter stays 3bp.
        age_ms = self._close_age_ms(symbol)
        net_bps_now = self.unrealized_bps(p)
        io_slip = sliding_slip_bps(self.cfg, "close", net_bps_now)
        close_slip = io_slip
        plan = plan_crossable(
            self._io_depth_book(symbol), self.lt_books[symbol], exit_dir, qty,
            min_edge_bps=-1e9,  # closing must execute; plan only prices it
            slippage_bps=close_slip, io_slippage_bps=io_slip)
        io_book, lt_book = self.io_books[symbol], self.lt_books[symbol]
        is_buy = direction == "sell_io"
        if plan is not None and plan["qty"] >= qty * 0.9:
            io_limit, lt_limit = plan["io_limit_px"], plan["lt_limit_px"]
        else:
            # Thin book: touch +/- slip fallback (io sliding,
            # Lighter close_slip), still bounded.
            io_touch = io_book.ask if is_buy else io_book.bid
            lt_touch = lt_book.bid if is_buy else lt_book.ask
            f = close_slip / 1e4
            io_f = io_slip / 1e4
            io_limit = io_touch * (1 + io_f if is_buy else 1 - io_f)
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
            io_slip_bps=round(io_slip, 3), net_bps=net_bps_now,
            agg_io=agg_io, agg_lt=agg_lt,
            io_reduce_only=io_reduce_only, lt_reduce_only=lt_reduce_only,
            parallel=self._parallel_enabled())
        started = time.time()
        booked_before = p.get("close_filled_qty", 0.0)
        if self._parallel_enabled():
            # Parallel (2026-12-23): both close IOCs dispatched
            # before either is awaited; no dual_ctx (WS fills only
            # book). Missed leg -> naked delta fixed immediately,
            # fresh book, max 5 attempts, no sleep/cooldown.
            io_resp = None
            lt_fq, lt_err = 0.0, None
            tasks = []
            io_task = lt_task = None
            if io_send_qty > dust0:
                p["awaiting_io_fill"] = True
                io_task = asyncio.create_task(self.hl.place_ioc(
                    symbol, is_buy, io_limit, io_send_qty,
                    io_reduce_only, cloid))
                tasks.append(io_task)
            if lt_send_qty > dust0:
                lt_task = asyncio.create_task(self._lt_ioc_book(
                    p, lt_is_ask, lt_send_qty, lt_limit,
                    lt_reduce_only))
                tasks.append(lt_task)
            results = await asyncio.gather(
                *tasks, return_exceptions=True)
            p["awaiting_io_fill"] = False
            ri = 0
            if io_task is not None:
                io_resp = results[ri]; ri += 1
                if isinstance(io_resp, Exception):
                    log.error("dual close io leg error %s: %s",
                              symbol, io_resp)
                    io_resp = None
            if lt_task is not None:
                lt_res = results[ri]; ri += 1
                lt_fq, _lt_quote, lt_err = (0.0, 0.0, str(lt_res)) \
                    if isinstance(lt_res, Exception) else lt_res
            oid, io_resp_filled, _ = self._extract_ioc(io_resp) \
                if io_resp is not None else (None, 0.0, None)
            if oid:
                p["io_oid"] = oid
            if io_send_qty > dust0:
                if io_resp_filled > 0:
                    await self._wait_io_booked(
                        p, booked_before + io_resp_filled,
                        closing=True)
                elif io_explicit_no_fill(io_resp):
                    pass
                elif io_resp is None:
                    await self._backfill_io_unknown(p, closing=True)
                else:
                    await self._wait_io_booked(
                        p, p["qty"], closing=True, timeout_s=0.5)
            if io_resp is not None and \
                    "Reduce only order would increase position" \
                    in str(io_resp):
                # Venue says io flat: a close fill was missed
                # locally. Backfill before any fix attempt; LT leg
                # already sent in parallel, cannot abort.
                self.journal.write(
                    "close_reduce_only_flat_parallel", symbol=symbol,
                    io_reduce_only=io_reduce_only,
                    resp=str(io_resp)[:300])
                await self._backfill_io_unknown(p, closing=True)
            io_filled_now = (p.get("close_filled_qty", 0.0)
                             - booked_before)
            if io_send_qty > dust0 and lt_send_qty > dust0 and \
                    io_filled_now <= dust0 and lt_fq <= dust0:
                # Both legs missed: still hedged, abort to position
                # with rejection cooldown (no naked leg).
                p["close_dual"] = False
                p["close_retry_count"] = 0
                p["close_deadline"] = None
                p["state"] = "position"
                cooldown_s = self.cfg.get(
                    "close_reject_cooldown_s", 5.0)
                p["close_cooldown_until"] = time.time() + cooldown_s
                self.journal.write(
                    "dual_close_aborted_io_no_fill", symbol=symbol,
                    reason=reason, parallel=True, lt_sent=True,
                    io_send_qty=io_send_qty,
                    lt_send_qty=lt_send_qty, ws_hedge_sends=0,
                    io_resp=str(io_resp)[:300], lt_err=lt_err,
                    io_age_ms=round(age_ms, 1),
                    close_slip_bps=round(close_slip, 3),
                    cooldown_s=cooldown_s,
                    elapsed_ms=round((time.time() - started) * 1000, 1))
                return
            if lt_err == "fill_confirm_timeout" or \
                    lt_pending_err(lt_err):
                self.journal.write(
                    "dual_close_parallel_unknown_lt", symbol=symbol,
                    reason=reason, io_filled_now=io_filled_now,
                    lt_err=lt_err, io_resp=str(io_resp)[:300])
                # Unknown LT outcome may still settle later even if
                # nothing is booked yet: HALT (which also blocks
                # other pairs' balanced io closes) and never retry
                # the close blind -- a late LT fill + retry would
                # double-close / flip the leg.
                self.halt(
                    f"parallel close lt unknown outcome {symbol}")
                p["close_cooldown_until"] = time.time() + max(
                    self.lt.circuit_remaining_s(), 5.0)
            else:
                io_fix, lt_fix = await self._parallel_fix_close(
                    p, reason, partial, close_slip, is_buy)
                io_filled_now += io_fix
                lt_fq += lt_fix
            self.journal.write(
                "dual_close_fills", symbol=symbol, reason=reason,
                parallel=True, lt_sent=lt_send_qty > dust0,
                io_close_filled=p.get("close_filled_qty", 0.0),
                io_filled_now=io_filled_now,
                lt_send_qty=lt_send_qty, lt_filled=lt_fq,
                lt_err=lt_err, ws_hedge_sends=0,
                ws_hedge_lt_filled=0.0, ws_hedge_first_send_ms=None,
                io_resp=str(io_resp)[:300],
                confirm_source=self.lt.last_confirm.get("source"),
                confirm_ms=self.lt.last_confirm.get("confirm_ms"),
                elapsed_ms=round((time.time() - started) * 1000, 1))
            dust = dust0
        else:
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
                    f = io_slip / 1e4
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
        delay = max(close_retry_delay(n),
                    self.lt.circuit_remaining_s() + 1.0)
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
        _age_gate = self.cfg.get("close_age_gate_ms", 400.0)
        _forced_close = any(k in str(p.get("close_reason") or "")
                            for k in ("bad_entry_locked", "dividend",
                                      "rescue", "naked", "unwind",
                                      "forced"))
        if _age_gate and not _forced_close and \
                self._close_age_ms(symbol) > _age_gate:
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
            # Booked-vs-venue quantity mismatch with BOTH legs
            # nonzero (e.g. a late unknown-outcome LT fill booked
            # nowhere) is also a naked delta; the one-leg-flat
            # check alone never catches it.
            booked_io = sum(sum(x for x, _ in q["io_fills"])
                            for q in self.pairs.values()
                            if q["symbol"] == sym)
            booked_lt = sum(sum(x for x, _ in q["lt_fills"])
                            for q in self.pairs.values()
                            if q["symbol"] == sym)
            mismatch = (abs(io_q - booked_io) > dust
                        or abs(lt_q - booked_lt) > dust)
            if mismatch and not naked:
                c = self.reconcile_mismatch_count.get(sym, 0) + 1
                self.reconcile_mismatch_count[sym] = c
                if c >= 2:
                    self.journal.write(
                        "venue_booked_mismatch", symbol=sym,
                        io_qty=io_q, lt_qty=lt_q,
                        booked_io=booked_io, booked_lt=booked_lt)
                    self.halt(
                        f"venue/booked mismatch {sym} io={io_q} "
                        f"booked_io={booked_io} lt={lt_q} "
                        f"booked_lt={booked_lt}")
            elif sym_pairs and naked:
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
        # net_pnl_usd stays the close-step increment only (realized_pnl
        # sums pair_closed + ladder_reduce, so it must not double-count
        # booked reductions). whole_pair_net_pnl_usd is the true pair
        # total for TG push: close step + prior ladder_reduce booked.
        # 2026-12-23 ANTH: close step -$1.1698 after +$1.2126 booked
        # reduce pushed as a $1.17 loss; whole pair was +$0.0428.
        ladder_booked = p.get("ladder_booked_pnl", 0.0)
        whole_net = pair_pnl(p["io_fills"], p["lt_fills"],
                             p["io_fee"], p["lt_fee"])
        net = whole_net - ladder_booked
        self.journal.write("pair_closed", symbol=p["symbol"],
                           pair_id=p.get("id"),
                           direction=p["direction"], reason=reason,
                           net_pnl_usd=round(net, 6),
                           ladder_booked_pnl_usd=round(ladder_booked, 6),
                           whole_pair_net_pnl_usd=round(whole_net, 6),
                           io_fills=p["io_fills"], lt_fills=p["lt_fills"],
                           io_fee_usd=p["io_fee"], funding="unknown",
                           target_position=bool(
                               target_position_cfg(self.cfg)))
        total, today = self.journal.realized_pnl()
        if today <= -self.cfg["daily_loss_halt_usd"]:
            self.halt(f"daily loss {today:.2f}")
        if total <= -self.cfg["cumulative_loss_halt_usd"]:
            self.halt(f"cumulative loss {total:.2f}")
        self.pairs.pop(p.get("id"), None)
        if target_position_cfg(self.cfg) and not any(
                q["symbol"] == p["symbol"] and q["state"] in
                ("maker", "opening", "position", "closing")
                for q in self.pairs.values()):
            stats = round_stats_from_journal(
                self.journal.rows() if hasattr(self.journal, "rows")
                else [], p["symbol"],
                datetime.now(CST).isoformat())
            self.journal.write("round_closed", symbol=p["symbol"],
                               direction=p["direction"],
                               funding="unknown", **stats)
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
                        _tau = deviation_ema_tau_s(self.cfg)
                        if _tau:
                            _mean = self.basis_series[s].mean(
                                now, self.cfg["basis_mean_window_s"])
                            if _mean is not None:
                                _prev_ts = getattr(
                                    self, "dev_ema_ts", {}).get(s)
                                _dt = 1.0 if not _prev_ts else \
                                    now - _prev_ts
                                self.dev_ema[s] = ema_deviation_update(
                                    self.dev_ema.get(s),
                                    sp["basis_bps"] - _mean, _tau, _dt)
                                self.dev_ema_ts[s] = now
                        self.basis_series[s].add(now, sp["basis_bps"])
                        best_entry = max(sp["buy_io"]["entry"],
                                         sp["sell_io"]["entry"])
                        self.rt_series[s].add(now, best_entry)
        # Snapshot for restart-resume (see BASIS_SERIES_FILE). Failure
        # only costs the next restart its warmup; never break trading.
        if now - self._last_series_persist >= BASIS_PERSIST_INTERVAL_S:
            self._last_series_persist = now
            try:
                dump_basis_series(
                    os.path.join(BASE, BASIS_SERIES_FILE),
                    self.basis_series, now,
                    self.cfg["basis_mean_window_s"])
            except Exception as e:
                log.warning("basis series persist failed: %s", e)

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
                self.rt_series[s], now, self.cfg,
                ema_dev_bps=getattr(self, "dev_ema", {}).get(s))
            self.last_signal_log[s] = now
            log.info("dry %s basis=%+.2f rt_buy=%.2f rt_sell=%.2f decision=%s %s",
                     s, sp["basis_bps"], sp["buy_io"]["roundtrip"],
                     sp["sell_io"]["roundtrip"], direction,
                     info if direction is None else
                     f"entry={info['entry']:.2f} rt={info['roundtrip']:.2f}")

    async def tick_live(self, now):
        cfg = self.cfg
        # Spike breaker first: a needle seen this tick must block
        # this same tick's normal opens/closes/reduces.
        self._update_spike_breakers(now)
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
        feed_majority_stale = majority_stale(stale, self.symbols)
        if feed_majority_stale:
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
            now, market_ok=not feed_majority_stale,
            ok_symbols=[s for s in self.symbols if s not in stale])
        # US open/close window: no new opens, pull opening makers;
        # position/closing pairs exit normally below.
        no_open = market_no_open_reason(datetime.now(CST), cfg)
        if cfg.get("pause_new_opens"):
            no_open = "manual_pause_new_opens"
        # Observability heartbeat before any early return below, so
        # halt/no_open states are visible in the log every minute.
        self._log_state_heartbeat(now, no_open=no_open)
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
        await self._target_rebalance_reduce(now)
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
        tf = target_formula(cfg)
        if tf:
            if total_exposure_usd(self.pairs, cfg) \
                    + float(tf.get("min_order_usd", 100.0)) > \
                    float(tf.get("max_exposure_usd", 1500.0)) + 1e-9:
                return
        elif lad.get("enabled") and total_exposure_usd(self.pairs, cfg) \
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
            # Shadow signal-quality recording (2026-12-30): pure
            # observation, 5s/symbol throttle, never blocks trading.
            try:
                _sh_ts = getattr(self, "_shadow_signal_ts", {})
                if now - _sh_ts.get(s, 0) >= 5.0:
                    _sh_ts[s] = now
                    self._shadow_signal_ts = _sh_ts
                    append_shadow_record(cfg, shadow_signal_record(
                        cfg, self.pairs, s, self.io_books[s],
                        self.lt_books[s], self._io_depth_book(s), now,
                        mid_history=list(
                            self._mid_history.get(s) or ())))
            except Exception:
                log.exception("shadow signal %s failed", s)
            if not trade_enabled(cfg, s):
                continue
            if not can_open_symbol(cfg, self.pairs, s) \
                    or self.halts.symbol_paused(s) \
                    or self.spike_paused(s, now) \
                    or self.bad_entry_cooldown_remaining(s, now) > 0:
                continue
            # Entry age gate on EXCHANGE timestamp (2026-12-29
            # v6.58): io bbo arrives already ~0.3s old (HL ~250ms
            # batching), so local-receipt age understated true
            # quote age by that much -- a 0.5s local gate really
            # admitted ~0.8s-old quotes. Same basis as the close
            # age gate. Lighter book has no exch_ts, falls back
            # to local receipt age inside book_exch_age_ms.
            io_age = book_exch_age_ms(self.io_books[s], now) / 1000.0
            lt_age = book_exch_age_ms(self.lt_books[s], now) / 1000.0
            if io_age > cfg["book_stale_no_open_s"] or \
                    lt_age > cfg["book_stale_no_open_s"]:
                # Throttled counter log: this gate used to skip
                # silently, making blocked signals uncountable.
                cnt = getattr(self, "_age_gate_block_count", {})
                cnt[s] = cnt.get(s, 0) + 1
                self._age_gate_block_count = cnt
                last = getattr(self, "_age_gate_log_ts", {})
                if now - last.get(s, 0) > 60:
                    last[s] = now
                    self._age_gate_log_ts = last
                    log.info("age gate blocked %s count=%d io_age=%.2fs "
                             "lt_age=%.2fs limit=%ss", s, cnt[s], io_age,
                             lt_age, cfg["book_stale_no_open_s"])
                    cnt[s] = 0
                continue
            if in_dividend_window(s, cfg, datetime.now(CST)):
                continue
            sp = locked_spreads(self.io_books[s], self.lt_books[s],
                                cfg["notional_usd"])
            if concurrent_cfg(cfg):
                direction, info = concurrent_entry_decision(
                    cfg, self.pairs, s, self.io_books[s],
                    self.lt_books[s])
                if not direction:
                    continue
                # Decision passed: always journal it (5s/symbol
                # throttle = attempt-cooldown cadence, so a pass
                # blocked later by cooldown/opposite/net gates is
                # still on record; 2026-12-28 observability).
                _dp = getattr(self, "_decision_pass_ts", {})
                if now - _dp.get(s, 0) >= 5.0:
                    _dp[s] = now
                    self._decision_pass_ts = _dp
                    self.journal.write(
                        "decision_pass", symbol=s, direction=direction,
                        excess_bps=round(info.get(
                            "concurrent_excess_bps") or 0.0, 3),
                        required_bps=round(info.get(
                            "concurrent_required_bps") or 0.0, 3),
                        premium_bps=round(info.get(
                            "concurrent_premium_bps") or 0.0, 3),
                        order_usd=round(info.get("order_usd") or 0.0, 2),
                        target_usd=round(info.get("target_usd") or 0.0, 2))
                last_open = getattr(self, "_target_last_open", {})
                _tp = target_position_cfg(cfg) or {}
                if now - last_open.get(s, 0) < float(
                        _tp.get("add_cooldown_s", 30.0)):
                    continue
                # Attempt cooldown: a failed try_open (depth gate /
                # margin / both legs no-fill) must not retry orders
                # + balance APIs every 0.2s tick. 5s mirrors the
                # close-reject cooldown; successful adds still wait
                # the full 30s add cooldown above.
                last_attempt = getattr(self, "_target_last_attempt", {})
                if now - last_attempt.get(s, 0) < 5.0:
                    continue
                if any(q["symbol"] == s
                       and q.get("direction") != direction
                       and q["state"] in ("maker", "opening",
                                          "position", "closing")
                       for q in self.pairs.values()):
                    continue
                if any(q["symbol"] == s and q["state"] == "position"
                       and (self.unrealized_bps(q) or -999.0) >= float(
                           (target_position_symbol_cfg(cfg, s)
                            or {}).get(
                               "exit_net_start_bps", 0.0))
                       for q in self.pairs.values()):
                    continue
            else:
                direction, info = entry_decision(
                    s, cfg["symbols"][s], sp, self.basis_series[s],
                    self.rt_series[s], now, cfg,
                    ema_dev_bps=getattr(self, "dev_ema", {}).get(s))
                if not direction:
                    continue
            if tf and not concurrent_cfg(cfg):
                dev_abs = abs(info.get("basis_deviation_bps") or 0.0)
                # stop-add stays on RAW deviation: EMA dev never
                # reaches 16bp, a raw needle that wide must not add.
                dev_raw_abs = abs(info.get(
                    "basis_deviation_raw_bps",
                    info.get("basis_deviation_bps")) or 0.0)
                stop_add = lad.get("stop_add_deviation_bps", 16.0)
                if dev_raw_abs >= stop_add:
                    last = getattr(self, "_ladder_warn_ts", {})
                    if now - last.get(s, 0) > 300:
                        last[s] = now; self._ladder_warn_ts = last
                        log.warning("target stop-add %s dev %.2fbp >= %s",
                                    s, dev_raw_abs, stop_add)
                        self.journal.write("ladder_stop_add", symbol=s,
                                           deviation_bps=round(dev_raw_abs, 2))
                    continue
                last_open = getattr(self, "_target_last_open", {})
                _tp = target_position_cfg(cfg)
                if now - last_open.get(s, 0) < float(
                        (_tp or {}).get("add_cooldown_s",
                        (_tp or tf).get("cooldown_s",
                                        tf.get("open_cooldown_s", 30.0)))):
                    continue
                # Opposite-direction position in same symbol: do not
                # open against it (netting would corrupt pair books).
                if any(q["symbol"] == s
                       and q.get("direction") != direction
                       and q["state"] in ("maker", "opening",
                                          "position", "closing")
                       for q in self.pairs.values()):
                    continue
                # Net-profit exit in progress: while a held lot's
                # fee-inclusive net >= exit start, reductions own
                # the symbol; adding would churn against them.
                _tp_net = target_position_symbol_cfg(cfg, s) or {}
                _net_start = _tp_net.get("exit_net_start_bps")
                if _net_start is not None and any(
                        q["symbol"] == s and q["state"] == "position"
                        and (self.unrealized_bps(q) or -999.0)
                        >= float(_net_start)
                        for q in self.pairs.values()):
                    continue
                if not concentration_ok(cfg, self.pairs, s, dev_abs):
                    continue
                order_usd = target_order_usd(
                    cfg, self.pairs, s, direction, dev_abs)
                if not order_usd:
                    continue
                info["order_usd"] = order_usd
                info["target_usd"] = target_entry_usd(cfg, dev_abs, s)
            elif lad.get("enabled") and not concurrent_cfg(cfg):
                # Concurrent mode must not fall into the legacy ladder
                # branch: its info has no basis_deviation_bps (None),
                # so dev_abs=0 < tier threshold silently blocked
                # every decision_pass (found 2026-12-28 via state hb
                # + decision_pass journal: 20 passes, 0 attempts).
                dev_abs = abs(info.get("basis_deviation_bps") or 0.0)
                # stop-add stays on RAW deviation: EMA dev never
                # reaches 16bp, a raw needle that wide must not add.
                dev_raw_abs = abs(info.get(
                    "basis_deviation_raw_bps",
                    info.get("basis_deviation_bps")) or 0.0)
                stop_add = lad.get("stop_add_deviation_bps", 16.0)
                if dev_raw_abs >= stop_add:
                    last = getattr(self, "_ladder_warn_ts", {})
                    if now - last.get(s, 0) > 300:
                        last[s] = now; self._ladder_warn_ts = last
                        log.warning("ladder stop-add %s dev %.2fbp >= %s",
                                    s, dev_raw_abs, stop_add)
                        self.journal.write("ladder_stop_add", symbol=s,
                                           deviation_bps=round(dev_raw_abs, 2))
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
            if target_position_cfg(cfg):
                self.journal.write(
                    "target_rebalance", symbol=s, direction=direction,
                    action="add",
                    deviation_bps=round(abs(info.get(
                        "basis_deviation_bps") or 0.0), 3),
                    deviation_raw_bps=round(abs(info.get(
                        "basis_deviation_raw_bps") or 0.0), 3),
                    target_usd=round(info.get("target_usd") or 0.0, 2),
                    current_usd=round(net_exposure_usd(
                        self.pairs, cfg, s, direction), 2),
                    order_usd=round(info.get("order_usd") or 0.0, 2))
            if concurrent_cfg(cfg):
                _la = getattr(self, "_target_last_attempt", {})
                _la[s] = now; self._target_last_attempt = _la
            opened = await self.try_open(s, direction, info)
            if opened and (tf or concurrent_cfg(cfg)):
                last_open = getattr(self, "_target_last_open", {})
                last_open[s] = now
                self._target_last_open = last_open

    async def _target_rebalance_reduce(self, now):
        """Aggregate target-position reduce: per symbol, target from
        fee-inclusive net sliding 0.5-3bp of round peak (bad-lock/
        dividend forced -> target 0; opposite deviation + net>=0.5
        -> target 0 full clear, opposite + net<0.5/unknown holds);
        current net exposure above
        target by >$50 reduces oldest lot first, <=$400, separate
        5s/symbol reduce cooldown (not blocked by
        the 30s add cooldown). Runs during blackout/halt/
        loss-limit (exits continue); spike breaker blocks."""
        cfg = self.cfg
        tp = target_position_cfg(cfg)
        if not tp:
            return
        for s in self.symbols:
            if not trade_enabled(cfg, s) or self.spike_paused(s, now):
                continue
            lots = [q for q in self.pairs.values()
                    if q["symbol"] == s and q["state"] == "position"
                    and q["partial"].qty <= 0
                    and now >= q.get("close_cooldown_until", 0.0)]
            if not lots:
                getattr(self, "_target_peak_usd", {}).pop(s, None)
                continue
            if any(q["symbol"] == s and q["state"] in
                   ("maker", "opening", "closing")
                   for q in self.pairs.values()):
                continue
            last = getattr(self, "_target_last_reduce", {})
            if now - last.get(s, 0) < float(
                    tp.get("reduce_cooldown_s",
                           tp.get("cooldown_s", 5.0))):
                continue
            sp = locked_spreads(self.io_books[s], self.lt_books[s],
                                cfg["notional_usd"])
            if not sp:
                continue
            mean = self.basis_series[s].mean(
                now, cfg["basis_mean_window_s"])
            if mean is None and not concurrent_cfg(cfg):
                continue
            dev_raw = sp["basis_bps"] - (mean or sp["basis_bps"])
            _ema = getattr(self, "dev_ema", {}).get(s)
            dev = _ema if (deviation_ema_tau_s(cfg)
                           and _ema is not None) else dev_raw
            direction = lots[0]["direction"]
            signed = dev if direction == "buy_io" else -dev
            current = net_exposure_usd(self.pairs, cfg, s, direction)
            # Round peak exposure: net sliding remain is a fraction
            # of peak (not current, which would shrink geometrically
            # every tick). Restart recovers peak=current.
            peaks = getattr(self, "_target_peak_usd", None)
            if peaks is None:
                peaks = {}; self._target_peak_usd = peaks
            peak = max(float(peaks.get(s) or 0.0), current)
            peaks[s] = peak
            lots.sort(key=lambda q: q.get("position_ts") or 0)
            p = lots[0]
            realized_entry = realized_entry_locked_bps(
                p["direction"], p["io_fills"], p["lt_fills"])
            forced = (bad_entry_forced_exit(cfg, realized_entry)
                      or in_dividend_window(s, cfg,
                                            datetime.now(CST)))
            # Aggregate net: exposure-weighted over ALL position
            # lots of this direction, not just the oldest lot --
            # sliding remain is a fraction of the round peak, so
            # the trigger net must be the round's net.
            _all_lots = [q for q in self.pairs.values()
                         if q["symbol"] == s
                         and q["state"] == "position"
                         and q.get("direction") == direction]
            _wsum = _wtot = 0.0
            net_bps = None
            for _q in _all_lots:
                _n = self.unrealized_bps(_q)
                if _n is None:
                    _wtot = 0.0
                    break
                _w = pair_exposure_usd(_q, cfg)
                _wsum += _n * _w; _wtot += _w
            if _wtot > 0:
                net_bps = _wsum / _wtot
            # Exit = net-profit sliding 0.5-3bp of round peak
            # (2026-12-25). Deviation flipped opposite the round
            # direction + fee-inclusive net>=0.5 targets 0 (full
            # clear in <=$400 pieces); opposite with net<0.5 or
            # unknown holds. Dividend forced clear remains; bad-lock
            # held for reversion since v6.55 (no forced clear).
            if concurrent_cfg(cfg):
                _prem, _excess = premium_excess_bps(
                    cfg, s, direction, self.io_books[s],
                    self.lt_books[s])
                _clear_net = float(
                    (target_position_symbol_cfg(cfg, s) or {}).get(
                        "opposite_deviation_clear_net_bps", 0.0))
                opposite_clear = (_excess is not None and _excess < 0
                                  and net_bps is not None
                                  and net_bps >= _clear_net)
            else:
                opposite_clear = opposite_deviation_net_clear(
                    cfg, signed, net_bps, symbol=s)
            if forced or opposite_clear:
                target = 0.0
            else:
                target = target_net_exit_usd(cfg, peak, net_bps,
                                             symbol=s)
                if target is None:
                    target = peak
            reb = target_rebalance_usd(cfg, current, target or 0.0)
            if reb >= 0:
                continue
            if not forced and (
                    self.io_books[s].age(now)
                    > cfg.get("book_stale_halt_s", 3.0)
                    or self.lt_books[s].age(now)
                    > cfg.get("book_stale_halt_s", 3.0)):
                # Normal profit reduce off a stale (phantom) book:
                # net/opposite-clear math is fiction. Forced
                # dividend exits run via tick_position.
                continue
            reduce_usd = -reb
            if not target_reduce_net_gate_ok(cfg, net_bps, signed,
                                             forced=forced, symbol=s):
                continue
            mid = self.io_books[s].mid or p.get("io_px")
            if not mid:
                continue
            reason = (f"target_rebalance dev {signed:+.2f}bp "
                      f"net {net_bps if net_bps is None else round(net_bps, 2)}bp "
                      f"target ${target:.0f} current ${current:.0f} "
                      f"reduce ${reduce_usd:.0f}"
                      + (" opposite_net_clear" if opposite_clear
                         and not forced else "")
                      + (" forced" if forced else ""))
            last[s] = now; self._target_last_reduce = last
            self.journal.write("target_rebalance", symbol=s,
                               direction=direction, action="reduce",
                               deviation_bps=round(signed, 3),
                               deviation_raw_bps=round(
                                   dev_raw if direction == "buy_io"
                                   else -dev_raw, 3),
                               target_usd=round(target or 0.0, 2),
                               current_usd=round(current, 2),
                               peak_usd=round(peak, 2),
                               net_bps=(None if net_bps is None
                                        else round(net_bps, 3)),
                               opposite_net_clear=bool(
                                   opposite_clear and not forced),
                               order_usd=round(reduce_usd, 2))
            if reduce_usd >= pair_exposure_usd(p, cfg) - 5:
                await self.start_close(p, reason, taker=False)
            else:
                qty = round_qty(reduce_usd / mid,
                                symbol_qty_decimals(cfg, s)[0])
                qty = min(qty, p["qty"])
                if qty <= dust_tolerance(cfg, s):
                    continue
                self.journal.write("close_start", symbol=s,
                                   reason=reason, taker=False)
                p["state"] = "closing"
                p["close_reason"] = "target_reduce"
                p["close_filled_qty"] = 0.0
                await self._dual_close(p, reason, qty, partial=True)

    async def tick_maker(self, p, now):
        cfg = self.cfg
        s = p["symbol"]
        if self.spike_paused(s, now) and not p.get("halt_cancelled"):
            # Opening maker must not sit through a deviation needle
            # and fill into it; pull it like a symbol pause does.
            p["halt_cancelled"] = True
            await self.cancel_io_maker(p, f"spike_breaker {s}")
            await self.after_maker_cancel(p)
            return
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
        el = exit_ladder_params(self.cfg, p["symbol"])
        tiers = el[0] if el else (
            lad.get("reduce_net_tiers_bps") or [1.0, 2.0, 3.0])
        count = int(p.get("ladder_reduce_count")
                    or (1 if p.get("ladder_reduced") else 0))
        return float(tiers[min(count, len(tiers) - 1)])

    def _signed_deviation_bps(self, p, sp, now):
        """Current signed deviation in entry direction (positive =
        still widened vs 4h mean); None if mean/book unavailable."""
        if not sp:
            return None
        mean = self.basis_series[p["symbol"]].mean(
            now, self.cfg["basis_mean_window_s"])
        if mean is None:
            return None
        dev = sp["basis_bps"] - mean
        _ema = getattr(self, "dev_ema", {}).get(p["symbol"])
        if deviation_ema_tau_s(self.cfg) and _ema is not None:
            dev = _ema
        return dev if p["direction"] == "buy_io" else -dev

    def _target_reduce_qty(self, p, net_bps, dev_signed_bps=None):
        """Qty to reduce so remain hits sliding-exit target; 0 if
        below min order (full clear handled separately). NVDA/ANTH
        deviation exit additionally requires net>=1bp to send."""
        tf = target_formula(self.cfg)
        if not tf or net_bps is None:
            return 0.0
        el = exit_ladder_params(self.cfg, p["symbol"])
        if el is not None:
            # SNDK net-tier ladder: one fixed $150 tranche per tier.
            mid = self.io_books[p["symbol"]].mid or p.get("io_px")
            if not mid:
                return 0.0
            return min(el[1] / mid, float(p.get("qty") or 0.0))
        ed = exit_dev_params(self.cfg, p["symbol"])
        if ed is not None and net_bps < ed[2]:
            return 0.0
        remain_target = target_exit_remain_qty(
            self.cfg, p, net_bps, dev_signed_bps)
        if remain_target is None:
            return 0.0
        reduce_qty = float(p.get("qty") or 0.0) - remain_target
        mid = self.io_books[p["symbol"]].mid or p.get("io_px")
        if not mid or reduce_qty <= 0:
            return 0.0
        min_usd = float(tf.get("min_order_usd", 100.0))
        if ed is not None:
            # 25% batch of a <=$300 pair is <=$75, below the $100
            # generic min; NVDA/ANTH batch floor is $50 so the
            # 4 batches can actually execute.
            per = (tf.get("per_symbol") or {}).get(p["symbol"]) or {}
            min_usd = float(per.get("exit_dev_min_reduce_usd", min_usd))
        if reduce_qty * mid < min_usd - 1e-9:
            return 0.0
        return reduce_qty

    def _ladder_reduce_due(self, p, sp, net_bps, now):
        cfg, s = self.cfg, p["symbol"]
        if target_formula(cfg):
            if s == "MU" or net_bps is None:
                return False
            ed = exit_dev_params(cfg, s)
            if ed is not None:
                dev = self._signed_deviation_bps(p, sp, now)
                if dev is None or net_bps < ed[2] or \
                        exit_dev_full_reached(cfg, p, dev):
                    return False  # full-clear branch / net gate
                return self._target_reduce_qty(p, net_bps, dev) > 0
            el = exit_ladder_params(cfg, s)
            if el is not None:
                tiers, reduce_usd, dev_max = el
                if net_bps >= tiers[-1]:
                    return False  # top tier: full-clear branch
                if net_bps < self._ladder_next_net_tier(p):
                    return False  # next net tier not reached yet
                if pair_exposure_usd(p, cfg) <= reduce_usd + 5:
                    return False  # last tranche: full-clear branch
                dev = self._signed_deviation_bps(p, sp, now)
                if dev is None or dev > dev_max:
                    return False  # staged reduce needs dev regressed
                return self._target_reduce_qty(p, net_bps, dev) > 0
            if net_bps >= float(target_formula(cfg)["exit_net_full_bps"]):
                return False  # whole-close branch clears all
            return self._target_reduce_qty(p, net_bps) > 0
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

    async def _ladder_reduce(self, p, net_bps, dev_signed_bps=None):
        cfg, s = self.cfg, p["symbol"]
        lad = cfg.get("ladder") or {}
        mid = self.io_books[s].mid or p.get("io_px")
        if not mid:
            return
        if target_formula(cfg):
            qty = round_qty(
                self._target_reduce_qty(p, net_bps, dev_signed_bps),
                            symbol_qty_decimals(cfg, s)[0])
            qty = min(qty, p["qty"])
        else:
            qty = round_qty(lad.get("reduce_usd", 50.0) / mid,
                            symbol_qty_decimals(cfg, s)[0])
            qty = min(qty, p["qty"] / 2)
        if qty <= dust_tolerance(cfg, s):
            return
        if target_formula(cfg) and exit_ladder_params(cfg, s):
            tier = self._ladder_next_net_tier(p)
            reason = (f"ladder_reduce net {net_bps:.2f}bp "
                      f"tier {tier:g}bp dev {dev_signed_bps}")
        elif target_formula(cfg):
            reason = (f"target_reduce net {net_bps:.2f}bp "
                      f"dev {dev_signed_bps} "
                      f"remain_target_qty="
                      f"{target_exit_remain_qty(cfg, p, net_bps, dev_signed_bps):.6g}")
        else:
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

    def _exit_ladder_full_due(self, p, sp, net_bps, now):
        """SNDK net-tier ladder whole-close: net>=top tier (3bp)
        clears all remaining regardless of deviation; a last
        tranche (exposure <= one $150 reduce + $5) clears at its
        next net tier once deviation has regressed to <=1bp."""
        el = exit_ladder_params(self.cfg, p["symbol"])
        if el is None or net_bps is None:
            return False
        tiers, reduce_usd, dev_max = el
        if net_bps >= tiers[-1]:
            return True
        if pair_exposure_usd(p, self.cfg) > reduce_usd + 5:
            return False
        if net_bps < self._ladder_next_net_tier(p):
            return False
        dev = self._signed_deviation_bps(p, sp, now)
        return dev is not None and dev <= dev_max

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
        if target_position_cfg(cfg) and not (
                bad_entry_forced_exit(cfg, realized_entry)
                or in_dividend_window(s, cfg, datetime.now(CST))):
            return  # normal exit = aggregate target rebalance
        if bad_entry_forced_exit(cfg, realized_entry):
            # Fill was adversely selected far beyond the quoted spread
            # (2026-12-18 AMD real -21bp / META -10bp both ended ~-22bp):
            # exit taker now instead of hoping for reversion.
            self._note_bad_entry(s, realized_entry, now)
            await self.start_close(
                p, f"bad_entry_locked {realized_entry:.2f}bp", taker=True)
        elif in_dividend_window(s, cfg, datetime.now(CST)):
            await self.start_close(p, "dividend_window", taker=False)
        elif self.spike_paused(s, now):
            # Spike breaker: normal close/reduce paused. Bad-lock and
            # dividend forced exits above are NOT blocked; naked-leg
            # rescue hedging never passes through tick_position.
            return
        elif cfg.get("stop_loss_usd_per_pair") is not None and \
                est_usd is not None and \
                est_usd <= -cfg["stop_loss_usd_per_pair"]:
            await self.start_close(p, f"stop_loss est {est_usd:.2f}", taker=True)
        elif cfg.get("basis_widen_stop_bps") is not None and \
                widen >= cfg["basis_widen_stop_bps"]:
            await self.start_close(p, f"basis_widen {widen:.2f}bp", taker=True)
        elif cfg.get("max_hold_s") is not None and held > cfg["max_hold_s"]:
            await self.start_close(p, "timeout_4h", taker=True)
        elif target_formula(cfg) and s != "MU" \
                and net_bps is not None and (
                    (exit_dev_params(cfg, s) is not None
                     and net_bps >= exit_dev_params(cfg, s)[2]
                     and exit_dev_full_reached(
                         cfg, p, self._signed_deviation_bps(p, sp, now)))
                    or (exit_dev_params(cfg, s) is None
                        and exit_ladder_params(cfg, s) is None
                        and net_bps >= float(
                            target_formula(cfg)["exit_net_full_bps"]))
                    or self._exit_ladder_full_due(p, sp, net_bps, now)):
            await self.start_close(
                p, f"target_exit_full net {net_bps:.2f}bp "
                   f"dev {self._signed_deviation_bps(p, sp, now)}",
                taker=False)
        elif not target_formula(cfg) \
                and (cfg.get("ladder") or {}).get("enabled") and s != "MU" \
                and net_bps is not None and net_bps >= float(
                    ((cfg.get("ladder") or {}).get(
                        "reduce_net_tiers_bps") or [1.0, 2.0, 3.0])[-1]):
            # Top net tier: clear all remaining, no staged reduce.
            await self.start_close(
                p, f"net_tier_top_clear net {net_bps:.2f}bp", taker=False)
        elif self._ladder_reduce_due(p, sp, net_bps, now):
            await self._ladder_reduce(
                p, net_bps, self._signed_deviation_bps(p, sp, now))
        elif (not target_formula(cfg) or s == "MU") \
                and net_bps is not None \
                and net_bps >= self._exit_target_net_bps(p):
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
                               entry_dev_signed_bps=p.get(
                                   "entry_dev_signed_bps"),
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
                entry_dev_signed_bps=p.get("entry_dev_signed_bps"),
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
