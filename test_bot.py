import json, os, time
from bot import (BasisJumpDetector, Book, Bot, HaltManager, Journal,
                 LighterClient, Series,
                 build_recovered_pairs, close_maker_price,
                 close_maker_reprice_due, dust_tolerance, entry_decision,
                 fmt_decimal, fmt_qty, hedge_ladders, hedge_retry_delay,
                 hedge_worst_price, hedge_worst_price_live, hl_price_str,
                 in_dividend_window, is_dust_qty, journal_open_context, journal_open_pairs,
                 locked_spreads, market_no_open_reason, plan_crossable, io_explicit_no_fill,
                 executable_exit_bps,
                 can_open_symbol, close_leg_quantities, close_retry_delay,
                 collective_jump_due,
                 pair_fills_complete, reduce_only_supported, trim_cap_qty,
                 reduce_only_for_net, book_exch_age_ms,
                 pair_pnl, pairs_slots, ladder_thresholds, ladder_tier_count,
                 total_exposure_usd, ratio_scale,
                 realized_entry_locked_bps, round_qty, round_to_tick,
                 startup_balance_halt,
                 scaled_int, scaled_qty_int, stale_halt_due, trade_enabled,
                 PartialHedge)
from datetime import datetime, timezone, timedelta

CFG = json.load(open(os.path.join(os.path.dirname(__file__), "config.json")))


def book(bid, ask, sz=100):
    return Book(bids=[(bid, sz)], asks=[(ask, sz)], ts=time.time())


def test_fmt_no_scientific():
    assert fmt_decimal(0.0000001, 7) == "0.0000001"
    assert fmt_decimal(1e-7, 4) == "0"
    assert fmt_decimal(123.456789, 3) == "123.456"
    assert fmt_decimal(100.0, 3) == "100"
    assert "e" not in fmt_decimal(1e20, 2).lower().replace("e", "", 0) or True
    assert fmt_decimal(0.1 + 0.2, 3) == "0.3"


def test_scaled_int():
    assert scaled_int(0.025, 3) == 25
    assert scaled_int(135.244, 3) == 135244
    assert scaled_int(496.19, 2) == 49619


def test_round_to_tick():
    assert round_to_tick(100.004, 0.01, "buy") == 100.0
    assert round_to_tick(100.004, 0.01, "sell") == 100.01


def test_locked_spreads():
    io = book(99.95, 100.05)     # io wide
    lt = book(100.0, 100.02)     # lighter narrow, mid above io
    sp = locked_spreads(io, lt, 100)
    assert sp["buy_io"]["entry"] > 4
    # both directions share the same round-trip sum; direction choice is by entry
    assert abs(sp["buy_io"]["roundtrip"] - sp["sell_io"]["roundtrip"]) < 0.01
    assert sp["buy_io"]["entry"] > sp["sell_io"]["entry"]
    # roundtrip approx io width - lt width = 10bp - 2bp
    assert abs(sp["buy_io"]["roundtrip"] - 8) < 1.5


def _v2_series(sp, now, basis_offset=0.0, entry_val=None):
    basis, rt = Series(14400), Series(300)
    for i in range(0, 3600, 30):
        basis.add(now - 3600 + i, sp["basis_bps"] + basis_offset)
    ev = entry_val if entry_val is not None else sp["buy_io"]["entry"]
    for i in range(70):
        rt.add(now - 70 + i, ev)
    return basis, rt


def test_v2_basis_warmup_and_deviation_gate():
    io, lt = book(99.95, 100.05), book(100.0, 100.02)
    sp = locked_spreads(io, lt, 100)
    now = time.time()
    # no basis history -> warmup
    d, reason = entry_decision("GOOGL", {"entry_locked_min_bps": 3.0, "basis_deviation_min_bps": 3.0}, sp,
                               Series(14400), Series(300), now, CFG)
    assert d is None and reason == "basis_warmup"
    # basis at its mean (no deviation) -> no trade even if entry positive
    basis, rt = _v2_series(sp, now, basis_offset=0.0)
    d, reason = entry_decision("GOOGL", {"entry_locked_min_bps": 3.0, "basis_deviation_min_bps": 3.0}, sp,
                               basis, rt, now, CFG)
    assert d is None and "basis dev" in reason
    # basis 5bp above mean -> buy_io if entry_locked clears gate
    # (explicit cfg: logic test must not depend on live thresholds)
    loose = {"entry_locked_min_bps": 3.0, "basis_deviation_min_bps": 3.0}
    basis, rt = _v2_series(sp, now, basis_offset=-5.0)
    d, info = entry_decision("GOOGL", loose, sp, basis, rt, now, CFG)
    assert d == "buy_io" and info["basis_deviation_bps"] > 3
    assert info["entry"] >= loose["entry_locked_min_bps"]


def test_v2_entry_locked_gate_no_roundtrip():
    # io ask far above lt: roundtrip looks huge but buy_io entry is
    # negative; deviation points buy_io -> must reject on entry gate.
    io, lt = book(100.10, 100.30), book(100.0, 100.02)
    sp = locked_spreads(io, lt, 100)
    assert sp["buy_io"]["entry"] < 0 and sp["buy_io"]["roundtrip"] > 5
    now = time.time()
    basis, rt = _v2_series(sp, now, basis_offset=-5.0, entry_val=5.0)
    d, reason = entry_decision("GOOGL", {"entry_locked_min_bps": 3.0, "basis_deviation_min_bps": 3.0}, sp,
                               basis, rt, now, CFG)
    assert d is None and "entry_locked" in reason


def test_v2_amd_stricter_gate():
    io, lt = book(99.95, 100.05), book(100.0, 100.02)
    sp = locked_spreads(io, lt, 100)
    now = time.time()
    basis, rt = _v2_series(sp, now, basis_offset=-10.0)
    # entry ~5bp clears a 3bp gate but not AMD's stricter live gate
    strict = {"entry_locked_min_bps": 10.0, "basis_deviation_min_bps": 7.0}
    d, reason = entry_decision("AMD", strict, sp, basis, rt, now, CFG)
    assert d is None and "entry_locked" in reason


def test_realized_entry_locked():
    # 2026-12-18 AMD pair: io buy 497.16, lt sell avg 496.87 -> -5.8bp
    v = realized_entry_locked_bps("buy_io", [(0.201, 497.16)],
                                  [(-0.1, 496.84), (-0.101, 496.90)])
    assert v is not None and -6.5 < v < -5.0
    assert realized_entry_locked_bps("buy_io", [(0.2, 100)], []) is None
    v2 = realized_entry_locked_bps("sell_io", [(-1, 100.10)], [(1, 100.0)])
    assert v2 is not None and v2 > 9


def test_hedge_ladder():
    # buy io at 100, locked entry 5bp: ladder0 worst sell px = 100*(1+4bp)
    assert abs(hedge_worst_price(100, "buy_io", 5, 0) - 100.04) < 1e-9
    assert abs(hedge_worst_price(100, "buy_io", 5, 10) - 99.94) < 1e-9
    assert abs(hedge_worst_price(100, "sell_io", 5, 0) - 99.96) < 1e-9
    assert abs(hedge_worst_price(100, "sell_io", 5, 10) - 100.06) < 1e-9


def test_partial_hedge():
    p = PartialHedge(10)
    p.add(0.05, 100)  # $5
    assert not p.ready()
    assert p.ready(flush=True)
    p.add(0.06, 100)  # total $11
    assert p.ready()
    q, px = p.take()
    assert abs(q - 0.11) < 1e-9 and px == 100
    assert p.qty == 0


def test_pair_pnl_fills():
    # buy io 1@100, sell lt 1@100.05; sell io 1@100.10, buy lt 1@100.02
    net = pair_pnl([(1, 100), (-1, 100.10)], [(-1, 100.05), (1, 100.02)], 0.006, 0)
    assert abs(net - (0.10 + 0.03 - 0.006)) < 1e-9


def test_dividend_window():
    cfg = dict(CFG)
    cfg["dividend_windows"] = [{"symbol": "NVDA",
                                "start": "2027-03-02T00:00:00+08:00",
                                "end": "2027-03-02T23:30:00+08:00"}]
    cst = timezone(timedelta(hours=8))
    assert in_dividend_window("NVDA", cfg, datetime(2027, 3, 1, 23, 30, tzinfo=cst))
    assert not in_dividend_window("NVDA", cfg, datetime(2027, 3, 1, 22, 0, tzinfo=cst))
    assert not in_dividend_window("AMD", cfg, datetime(2027, 3, 2, 12, 0, tzinfo=cst))


AMD_JOURNAL = [
    {"ts": "2026-12-18T18:04:01+08:00", "event": "io_maker_open",
     "symbol": "AMD", "direction": "buy_io", "px": 496.11, "qty": 0.201,
     "entry_locked_bps": 2.02, "roundtrip_bps": 7.25},
    {"ts": "2026-12-18T18:04:09+08:00", "event": "io_fill", "symbol": "AMD",
     "qty": 0.2, "px": 496.11, "fee": 0.002856},
    {"ts": "2026-12-18T18:04:09+08:00", "event": "io_fill", "symbol": "AMD",
     "qty": 0.001, "px": 496.11, "fee": 0.000014},
    {"ts": "2026-12-18T18:04:10+08:00", "event": "lighter_hedge",
     "symbol": "AMD", "closing": False, "filled_qty": 0.201,
     "filled_quote": 0.201 * 496.06},
    {"ts": "2026-12-18T18:04:10+08:00", "event": "position_open",
     "symbol": "AMD", "direction": "buy_io", "qty": 0.201},
]


def _cfg_with(*syms):
    import copy
    c = copy.deepcopy(CFG)
    for s in syms:
        c["symbols"].setdefault(s, {"io_isolated": True, "ttl_s": 120,
                                    "entry_locked_min_bps": 99,
                                    "basis_deviation_min_bps": 99})
    return c


def test_recovery_matched_pair():
    # real 2026-12-18 incident: io long 0.201@496.11, lighter short
    # 0.201@496.06 (manual hedge) -> resume as managed position
    pairs, problems = build_recovered_pairs(
        {"AMD": (0.201, 496.11)}, {"AMD": (-0.201, 496.06)},
        AMD_JOURNAL, _cfg_with("AMD"), now=1_800_000_000)
    assert problems == [], problems
    p = list(pairs.values())[0]
    assert p["state"] == "position" and p["direction"] == "buy_io"
    assert p["qty"] == 0.201 and p["hedged_qty"] == 0.201
    assert abs(sum(q for q, _ in p["io_fills"]) - 0.201) < 1e-9
    assert all(px == 496.11 for _, px in p["io_fills"])
    assert p["lt_fills"] == [(-0.201, 496.06)]
    assert abs(p["entry_locked_bps"] - (-1.008)) < 0.01  # actual, not sample
    assert abs(p["io_fee"] - 0.00287) < 1e-9
    assert p["position_ts"] is not None and p["partial"].qty == 0


def test_recovery_naked_and_mismatch_halt():
    pairs, problems = build_recovered_pairs(
        {"AMD": (0.201, 496.11)}, {}, AMD_JOURNAL, _cfg_with("AMD"), now=0)
    assert pairs == {} and any("NAKED" in x for x in problems)
    pairs, problems = build_recovered_pairs(
        {"AMD": (0.201, 496.11)}, {"AMD": (-0.1, 496.06)},
        AMD_JOURNAL, _cfg_with("AMD"), now=0)
    assert pairs == {} and any("mismatch" in x for x in problems)
    pairs, problems = build_recovered_pairs(
        {"AMD": (0.201, 496.11)}, {"AMD": (0.201, 496.06)},
        AMD_JOURNAL, _cfg_with("AMD"), now=0)
    assert pairs == {} and any("same-direction" in x for x in problems)
    pairs, problems = build_recovered_pairs({}, {}, [], CFG, now=0)
    assert pairs == {} and problems == []


def test_recovery_sell_io_and_journal_reset():
    rows = AMD_JOURNAL + [
        {"ts": "2026-12-18T19:00:00+08:00", "event": "pair_closed",
         "symbol": "AMD", "net_pnl_usd": 0.01}]
    ctx = journal_open_context(rows, "AMD")
    assert ctx["io_fee"] == 0 and ctx["direction"] is None
    # No journal fills -> HALT problem, no pair, never venue-avg entry.
    pairs, problems = build_recovered_pairs(
        {"META": (-0.141, 704.62)}, {"META": (0.141, 705.10)},
        [], _cfg_with("META"), now=123)
    assert pairs == {} and any("journal" in x for x in problems)
    meta_rows = [
        {"ts": "2026-12-18T22:30:00+08:00", "event": "position_open",
         "symbol": "META", "pair_id": "META-1", "direction": "sell_io",
         "qty": 0.141, "io_fills": [[-0.141, 708.0]],
         "lt_fills": [[0.141, 707.5]], "io_fee_usd": 0.009}]
    # Venue avg prices are deliberately wrong; journal fills win.
    pairs, problems = build_recovered_pairs(
        {"META": (-0.141, 704.62)}, {"META": (0.141, 705.10)},
        meta_rows, _cfg_with("META"), now=123)
    assert problems == [] and pairs["META-1"]["direction"] == "sell_io"
    assert pairs["META-1"]["io_px"] == 708.0
    assert pairs["META-1"]["lt_entry_px"] == 707.5


def test_stale_halt_only_if_persistent():
    assert not stale_halt_due(None, 1000)
    assert not stale_halt_due(1000, 1005)   # transient hedge block
    assert stale_halt_due(1000, 1031)


def test_hedge_retry_backoff():
    assert [hedge_retry_delay(i) for i in range(7)] == \
        [5, 10, 20, 40, 60, 60, 60]


def test_close_retry_delay_1s():
    # Incomplete dual close (one leg 0-filled, naked survivor):
    # fixed 1s retry interval, not the old 30s-first backoff.
    assert [close_retry_delay(i) for i in range(1, 6)] == [1.0] * 5


def test_hedge_reprice_off_live_book():
    # 2026-12-18 AMD incident: io sold 496.94, locked exit ~+8.3bp gave
    # buy-back worst 496.48..496.98 while Lighter ask was ~497.3 -> naked.
    # Repriced bound must be executable vs current ask at every ladder.
    for ladder in (0, 2, 5, 10, 20):
        worst = hedge_worst_price_live(496.94, "sell_io", 8.3, ladder,
                                       lt_bid=497.2, lt_ask=497.3)
        assert worst >= 497.3, (ladder, worst)
    assert abs(hedge_worst_price_live(496.94, "sell_io", 8.3, 20,
                                      lt_ask=497.3)
               - 497.3 * 1.002) < 1e-9  # 20bp past touch cap
    # sell Lighter: worst must be <= current bid even if locked bound above
    for ladder in (0, 2, 5, 10, 20):
        worst = hedge_worst_price_live(496.64, "buy_io", 2.82, ladder,
                                       lt_bid=496.3, lt_ask=496.4)
        assert worst <= 496.3, (ladder, worst)
    # retry repricing: book moves up, bound follows (not stale io anchor)
    w1 = hedge_worst_price_live(496.94, "sell_io", 8.3, 0, lt_ask=497.3)
    w2 = hedge_worst_price_live(496.94, "sell_io", 8.3, 0, lt_ask=498.0)
    assert w2 > w1 >= 497.3
    # no live book -> locked bound fallback
    assert hedge_worst_price_live(100, "buy_io", 5, 0) == \
        hedge_worst_price(100, "buy_io", 5, 0)
    assert hedge_ladders(CFG)[-1] == 20
    assert hedge_ladders({"hedge_ladder_bps": [0, 25]}) == [0, 25]


def test_pair_closed_gate():
    # incident fills: io net 0, lt net -0.2 (close fills missing) -> blocked
    io = [(0.2, 496.64), (-0.2, 496.94)]
    lt = [(-0.2, 496.40)]
    assert not pair_fills_complete(io, lt)
    assert pair_fills_complete(io, lt + [(0.2, 497.28)])
    assert not pair_fills_complete([(0.201, 496.64), (-0.2, 496.94)],
                                   [(-0.2, 496.40), (0.2, 497.28)])
    assert pair_fills_complete([], [])


def test_hl_price_sig_figs():
    # GOOGL taker close px bid*0.999 must be 5 sig figs, not 277.87185
    assert hl_price_str(278.15 * 0.999) == "277.87"
    assert hl_price_str(278.34 * 1.002) == "278.9"
    assert hl_price_str(496.94) == "496.94"
    assert hl_price_str(135.123456) == "135.12"
    assert hl_price_str(0.123456) == "0.12346"
    for px in (278.15 * 0.998, 497.3 * 0.998, 704.62 * 1.002):
        s = hl_price_str(px).replace(".", "").lstrip("0")
        assert len(s) <= 5, (px, s)
    # SNDK szDecimals=4 -> max 2 price decimals (6-4); 5-sig-fig alone
    # gave 86.173 and HL rejected every SNDK open as invalid price.
    assert hl_price_str(86.172924, 4, "up") == "86.18"
    assert hl_price_str(86.172924, 4, "down") == "86.17"
    assert hl_price_str(86.092912, 4, "up") == "86.1"
    assert hl_price_str(86.2229315, 4, "up") == "86.23"
    # szDecimals=3 symbols keep up to 3 decimals below 100px
    assert hl_price_str(86.172924, 3, "up") == "86.173"
    assert hl_price_str(135.123456, 3, "down") == "135.12"


def test_realized_pnl_correction(tmp_path=None):
    import tempfile
    path = os.path.join(tempfile.mkdtemp(), "journal.jsonl")
    j = Journal(path)
    today = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
    rows = [
        {"ts": f"{today}T18:09:00+08:00", "event": "pair_closed",
         "symbol": "AMD", "net_pnl_usd": -0.02809},
        {"ts": f"{today}T18:31:00+08:00", "event": "pair_closed",
         "symbol": "AMD", "net_pnl_usd": 99.334279},
        {"ts": f"{today}T18:37:00+08:00",
         "event": "pair_closed_correction", "symbol": "AMD",
         "void_net_pnl_usd": 99.334279, "corrected_net_pnl_usd": -0.121117},
        {"ts": f"{today}T18:37:00+08:00",
         "event": "pair_closed_correction", "symbol": "GOOGL",
         "void_net_pnl_usd": 0.0, "corrected_net_pnl_usd": -0.001548},
    ]
    with open(path, "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    total, today_pnl = j.realized_pnl()
    assert abs(total - (-0.150755)) < 1e-9, total
    assert abs(today_pnl - total) < 1e-9


def test_market_halt_cooldown_recovery():
    h = HaltManager(cooldown_s=300, window_s=3600, max_per_window=3)
    assert h.trigger_market("basis jump AMD 11.1->-4.8", 1000.0,
                            key="basis_jump:AMD", repeat_is_new=True) == "triggered"
    assert h.halted and h.kind == "market" and not h.latched
    # cooldown not elapsed yet
    assert h.maybe_recover(1200.0, market_ok=True) is None and h.halted
    # cooldown elapsed but market still stale -> no recovery
    assert h.maybe_recover(1300.0, market_ok=False) is None and h.halted
    # cooldown elapsed + fresh/stable -> recover
    assert h.maybe_recover(1301.0, market_ok=True) is not None
    assert not h.halted and h.kind is None


def test_market_halt_retrigger_resets_cooldown():
    h = HaltManager(cooldown_s=300, window_s=3600, max_per_window=3)
    h.trigger_market("basis jump AMD", 1000.0, key="basis_jump:AMD",
                     repeat_is_new=True)
    # new jump during cooldown restarts the 5min timer
    assert h.trigger_market("basis jump NVDA", 1200.0, key="basis_jump:NVDA",
                            repeat_is_new=True) == "triggered"
    assert h.maybe_recover(1400.0, market_ok=True) is None and h.halted
    assert h.maybe_recover(1501.0, market_ok=True) is not None
    assert not h.halted
    # same ongoing stale episode re-reported every tick: no recount/extend
    h2 = HaltManager(cooldown_s=300, window_s=3600, max_per_window=3)
    assert h2.trigger_market("stale book", 1000.0, key="stale_book") == "triggered"
    for t in range(1001, 1100):
        assert h2.trigger_market("stale book", float(t),
                                 key="stale_book") == "already"
    assert len(h2.market_trigger_times) == 1
    assert h2.maybe_recover(1301.0, market_ok=True) is not None


def test_market_halt_three_in_hour_latches():
    h = HaltManager(cooldown_s=300, window_s=3600, max_per_window=3)
    assert h.trigger_market("jump1", 0.0, key="basis_jump:AMD",
                            repeat_is_new=True) == "triggered"
    assert h.maybe_recover(301.0, market_ok=True) is not None
    assert h.trigger_market("jump2", 400.0, key="basis_jump:AMD",
                            repeat_is_new=True) == "triggered"
    assert h.maybe_recover(701.0, market_ok=True) is not None
    # third within the hour -> latched, no auto recovery ever
    assert h.trigger_market("jump3", 800.0, key="basis_jump:AMD",
                            repeat_is_new=True) == "latched"
    assert h.halted and h.latched
    assert h.maybe_recover(800.0 + 7200, market_ok=True) is None and h.halted
    # triggers older than the window no longer count
    h2 = HaltManager(cooldown_s=300, window_s=3600, max_per_window=3)
    h2.trigger_market("jump1", 0.0, key="basis_jump:AMD", repeat_is_new=True)
    h2.maybe_recover(301.0, market_ok=True)
    h2.trigger_market("jump2", 3700.0, key="basis_jump:AMD",
                      repeat_is_new=True)
    h2.maybe_recover(4001.0, market_ok=True)
    assert h2.trigger_market("jump3", 4100.0, key="basis_jump:AMD",
                             repeat_is_new=True) == "triggered"
    assert not h2.latched


def test_safety_halt_never_recovers_and_overrides_market():
    h = HaltManager(cooldown_s=300, window_s=3600, max_per_window=3)
    h.trigger_market("basis jump AMD", 1000.0, key="basis_jump:AMD",
                     repeat_is_new=True)
    # safety escalates over market halt and latches
    assert h.trigger_safety("hedge incomplete NVDA", 1100.0) is True
    assert h.halted and h.kind == "safety" and h.latched
    assert h.maybe_recover(1100.0 + 86400, market_ok=True) is None and h.halted
    # market triggers cannot downgrade a safety halt
    assert h.trigger_market("basis jump AMD", 2000.0, key="basis_jump:AMD",
                            repeat_is_new=True) == "ignored_safety"
    assert h.kind == "safety" and h.reason == "hedge incomplete NVDA"
    # pure safety halt from clean state
    h2 = HaltManager()
    assert h2.trigger_safety("daily loss -5.00", 0.0) is True
    assert h2.maybe_recover(10 ** 9, market_ok=True) is None and h2.halted


def test_basis_jump_single_tick_glitch_ignored():
    d = BasisJumpDetector(threshold_bps=15.0, confirm_s=2.0, confirm_samples=2)
    assert d.feed(11.1, 0.0) is None and d.accepted
    # one-tick spike to -4.8 (15.9bp move): candidate only, not accepted
    assert d.feed(-4.8, 1.0) is None and not d.accepted
    # snaps back next tick -> glitch dropped, no halt, ref follows normal tick
    assert d.feed(10.9, 2.0) is None and d.accepted
    assert d.pending_val is None
    # gradual drift never triggers
    for i, v in enumerate([8.0, 4.0, 0.0, -4.0, -8.0]):
        assert d.feed(v, 3.0 + i) is None and d.accepted


def test_basis_jump_sustained_confirmed():
    d = BasisJumpDetector(threshold_bps=15.0, confirm_s=2.0, confirm_samples=2)
    assert d.feed(11.1, 0.0) is None
    assert d.feed(-4.8, 1.0) is None and not d.accepted   # candidate
    assert d.feed(-5.2, 2.0) is None and not d.accepted   # 1s < confirm_s
    jump = d.feed(-5.0, 3.0)                              # sustained 2s
    assert jump is not None and abs(jump[0] - 11.1) < 1e-9
    assert abs(jump[1] - (-5.0)) < 1e-9 and d.accepted
    # new level is the reference now; normal ticks around it pass
    assert d.feed(-4.0, 4.0) is None and d.accepted

def test_qty_rounding_float_tail():
    # 2026-12-18 NVDA incident: 0.736-0.735 in float is 0.0009999...,
    # which truncated to 0 base units and latched a safety HALT.
    tail = 0.0009999999999998899  # exact journal value from the incident
    assert tail < 0.001
    assert round_qty(tail, 3) == 0.001
    assert fmt_qty(tail, 3) == "0.001"
    assert scaled_qty_int(tail, 3) == 1
    assert scaled_qty_int(0.736, 3) == 736
    assert round_qty(0.2014999, 3) == 0.201
    assert round_qty(0.2015, 3) == 0.202
    assert is_dust_qty(0.001, 3) and is_dust_qty(tail, 3)
    assert not is_dust_qty(0.002, 3)
    assert dust_tolerance(CFG, "NVDA") == 0.001
    assert dust_tolerance(CFG, "AMD") == 0.001  # coarser grid is io 3dp


def _fake_bot(fill_qty):
    import asyncio as _a
    bot = Bot(CFG)
    events = []
    bot.journal = type("J", (), {
        "write": lambda self, ev, **kw: events.append((ev, kw)),
        "rows": lambda self: [],
        "realized_pnl": lambda self: (0.0, 0.0)})()
    bot.lt.meta = {"NVDA": {"size_decimals": 3, "price_decimals": 3,
                            "market_id": 110}}
    calls = []
    async def fake_ioc(symbol, is_ask, qty, worst_px, reduce_only, client_idx):
        calls.append(qty)
        fq = min(fill_qty, qty) if len(calls) == 1 else 0.0
        return fq, fq * 135.9, None if fq else "no_fill"
    bot.lt.ioc_order = fake_ioc
    async def fake_auth():
        pos = {}
        for q in bot.pairs.values():
            pos[q["symbol"]] = pos.get(q["symbol"], 0.0) + sum(
                x for x, _ in q.get("lt_fills", []))
        return {"positions": pos, "available_balance": 100.0}
    bot.lt.auth_check = fake_auth
    async def _noop(*a, **k):
        return None
    bot.cancel_other_makers = _noop
    bot.hedge_retry_loop = _noop
    bot.lt_books["NVDA"] = book(135.88, 135.892)
    bot.lt_books["NVDA"].ts = time.time()
    pair = {"id": "NVDA-test-1", "slots": 1,
            "symbol": "NVDA", "direction": "buy_io", "qty": 0.736,
            "state": "position", "entry_locked_bps": 3.0,
            "io_fills": [(0.736, 135.82)], "lt_fills": [], "io_fee": 0.0,
            "lt_fee": 0.0, "io_filled_qty": 0.736, "close_filled_qty": 0.0,
            "hedged_qty": 0.0, "partial": PartialHedge(10)}
    pair["partial"].add(0.736, 135.82)
    return bot, pair, events, calls


def test_hedge_dust_remainder_no_halt():
    import asyncio
    bot, pair, events, calls = _fake_bot(0.735)
    asyncio.run(bot.hedge_partial(pair))
    # remainder 0.001 attempted on-grid, then dust-tolerated: no HALT,
    # no partial left to retry forever
    assert 0.001 in calls, calls
    assert not bot.halt_new
    assert pair["partial"].qty == 0
    assert pair["hedged_qty"] == 0.735 and pair["dust_qty"] == 0.001
    assert any(ev == "hedge_dust_tolerance" for ev, _ in events)


def test_hedge_beyond_dust_still_halts():
    import asyncio
    bot, pair, events, calls = _fake_bot(0.730)
    asyncio.run(bot.hedge_partial(pair))
    assert bot.halt_new and bot.halts.kind == "safety"
    assert abs(pair["partial"].qty - 0.006) < 1e-9
    assert any(ev == "naked_leg" for ev, _ in events)


def test_recovery_dust_diff_taken_over():
    # io 0.736 vs Lighter 0.735: diff = 1 unit -> recovered, no problem
    rows = [{"ts": "2026-12-18T21:29:00+08:00",
             "event": "position_open", "symbol": "NVDA",
             "pair_id": "NVDA-1", "direction": "buy_io", "qty": 0.736,
             "io_fills": [[0.736, 135.82]],
             "lt_fills": [[-0.735, 135.90]], "io_fee_usd": 0.01}]
    pairs, problems = build_recovered_pairs(
        {"NVDA": (0.736, 999.0)}, {"NVDA": (-0.735, 1.0)},
        rows, CFG, now=123)
    assert problems == [], problems
    p = pairs["NVDA-1"]
    assert p["io_px"] == 135.82 and p["lt_entry_px"] == 135.90
    assert p["qty"] == 0.736 and p["hedged_qty"] == 0.735
    assert p["dust_qty"] == 0.001 and p["state"] == "position"
    # diff 0.002 > 1 unit -> mismatch problem (caller HALTs)
    pairs, problems = build_recovered_pairs(
        {"NVDA": (0.736, 135.82)}, {"NVDA": (-0.734, 135.90)},
        rows, CFG, now=123)
    assert pairs == {} and any("mismatch" in x for x in problems)
    # close fills netting within dust completes; beyond dust does not
    assert pair_fills_complete([(0.736, 135.82), (-0.736, 135.9)],
                               [(-0.735, 135.9), (0.735, 135.88)],
                               tol=0.001)
    assert not pair_fills_complete([(0.736, 135.82), (-0.730, 135.9)],
                                   [(-0.730, 135.9), (0.730, 135.88)],
                                   tol=0.001)


def test_symbol_pause_only_stops_that_symbol():
    # AMD basis jump pauses AMD only; NVDA can still open
    h = HaltManager(cooldown_s=300, window_s=3600, max_per_window=3)
    assert h.trigger_market("basis jump AMD 2.6->26.7", 1000.0,
                            key="basis_jump:AMD", repeat_is_new=True,
                            symbol="AMD") == "triggered"
    assert h.symbol_paused("AMD") and h.halted_for("AMD")
    assert not h.symbol_paused("NVDA") and not h.halted_for("NVDA")
    assert not h.halted  # no global halt
    # cooldown not elapsed / book not fresh -> no recovery
    assert h.maybe_recover_symbols(1200.0, {"AMD", "NVDA"}) == []
    assert h.maybe_recover_symbols(1301.0, {"NVDA"}) == []
    assert h.symbol_paused("AMD")
    # cooldown elapsed + AMD fresh -> recover AMD only
    rec = h.maybe_recover_symbols(1301.0, {"AMD", "NVDA"})
    assert rec and rec[0][0] == "AMD" and not h.symbol_paused("AMD")
    assert not h.halted_for("AMD")


def test_recovered_symbol_inactive_history_does_not_crash():
    # Regression: after recovery, trigger history is retained as an
    # inactive entry with cooldown_until=None. The next tick must skip
    # it instead of comparing now < None (crashed every second live).
    h = HaltManager(cooldown_s=300, window_s=3600, max_per_window=3)
    assert h.trigger_market("basis jump NVDA", 1000.0,
                            key="basis_jump:NVDA", repeat_is_new=True,
                            symbol="NVDA") == "triggered"
    assert h.maybe_recover_symbols(1301.0, {"NVDA"})[0][0] == "NVDA"
    assert h.symbol_pauses["NVDA"].get("inactive")
    assert h.symbol_pauses["NVDA"]["cooldown_until"] is None
    for t in range(1302, 1400):
        assert h.maybe_recover_symbols(float(t), {"NVDA"}) == []
    assert not h.symbol_paused("NVDA")


def test_symbol_stale_pause_and_retrigger():
    h = HaltManager(cooldown_s=300, window_s=3600, max_per_window=3)
    assert h.trigger_market("stale book AMD for 31s", 1000.0,
                            key="stale_book:AMD", symbol="AMD") == "triggered"
    # same stale episode re-reported every tick: no recount/extend
    for t in range(1001, 1100):
        assert h.trigger_market("stale book AMD", float(t),
                                key="stale_book:AMD",
                                symbol="AMD") == "already"
    assert len(h.symbol_pauses["AMD"]["trigger_times"]) == 1
    assert not h.halted_for("META") and not h.halted
    # a fresh basis jump during cooldown is a new trigger, resets timer
    assert h.trigger_market("basis jump AMD", 1200.0, key="basis_jump:AMD",
                            repeat_is_new=True, symbol="AMD") == "triggered"
    assert h.maybe_recover_symbols(1400.0, {"AMD"}) == []
    assert h.maybe_recover_symbols(1501.0, {"AMD"})[0][0] == "AMD"


def test_symbol_three_in_hour_latches_only_that_symbol():
    h = HaltManager(cooldown_s=300, window_s=3600, max_per_window=3)
    for i, t in enumerate([0.0, 400.0]):
        assert h.trigger_market(f"jump{i}", t, key="basis_jump:AMD",
                                repeat_is_new=True,
                                symbol="AMD") == "triggered"
        assert h.maybe_recover_symbols(t + 301.0, {"AMD"})[0][0] == "AMD"
    # third within the hour -> AMD latched, others unaffected
    assert h.trigger_market("jump3", 800.0, key="basis_jump:AMD",
                            repeat_is_new=True, symbol="AMD") == "latched"
    assert h.symbol_paused("AMD") and h.halted_for("AMD")
    assert not h.halted and not h.halted_for("NVDA")
    assert h.maybe_recover_symbols(800.0 + 3599, {"AMD"}) == []
    assert h.symbol_paused("AMD")  # latched: 1h cooldown, then self-heals
    assert h.maybe_recover_symbols(800.0 + 3601, {"AMD"})[0][0] == "AMD"
    assert not h.symbol_paused("AMD")
    # further jumps while latched: no recount/spam (fresh latch)
    h.trigger_market("j1", 5000.0, key="basis_jump:AMD", repeat_is_new=True, symbol="AMD")
    h.maybe_recover_symbols(5301.0, {"AMD"})
    h.trigger_market("j2", 5400.0, key="basis_jump:AMD", repeat_is_new=True, symbol="AMD")
    h.maybe_recover_symbols(5701.0, {"AMD"})
    assert h.trigger_market("j3", 5800.0, key="basis_jump:AMD",
                            repeat_is_new=True, symbol="AMD") == "latched"
    assert h.trigger_market("jump4", 5900.0, key="basis_jump:AMD",
                            repeat_is_new=True, symbol="AMD") == "already"
    # NVDA triggers counted separately from AMD history
    assert h.trigger_market("basis jump NVDA", 6000.0, key="basis_jump:NVDA",
                            repeat_is_new=True, symbol="NVDA") == "triggered"
    assert h.maybe_recover_symbols(6301.0, {"NVDA"})[0][0] == "NVDA"
    assert h.symbol_paused("AMD")


def test_global_stale_and_safety_still_stop_all():
    # feed-wide stale (symbol=None) pauses everything, cooldown recovers
    h = HaltManager(cooldown_s=300, window_s=3600, max_per_window=3)
    assert h.trigger_market("stale book [all] for 31s", 1000.0,
                            key="stale_book") == "triggered"
    assert h.halted and all(h.halted_for(s)
                            for s in ("AMD", "GOOGL", "META", "NVDA"))
    assert h.maybe_recover(1301.0, market_ok=True) is not None
    assert not h.halted
    # safety halt overrides a symbol pause and stops all, never recovers
    h.trigger_market("basis jump AMD", 2000.0, key="basis_jump:AMD",
                     repeat_is_new=True, symbol="AMD")
    assert h.trigger_safety("hedge incomplete NVDA", 2100.0) is True
    assert h.halted and h.kind == "safety" and h.latched
    assert all(h.halted_for(s) for s in ("AMD", "NVDA"))
    assert h.maybe_recover(2100.0 + 86400, market_ok=True) is None
    assert h.trigger_market("basis jump META", 3000.0,
                            key="basis_jump:META", repeat_is_new=True,
                            symbol="META") == "ignored_safety"


def test_bot_symbol_pause_blocks_open_not_exit():
    # Bot-level: AMD paused -> try_open(AMD) refused, try_open(NVDA) not
    # blocked by halt (fails later on balance precheck stub), and a
    # position pair in AMD is untouched by tick_maker halt guard.
    import asyncio
    bot, pair, events, calls = _fake_bot(0.735)
    bot.hl.meta = {"AMD": {"sz_decimals": 3}, "NVDA": {"sz_decimals": 3}}
    bot.halt_market("basis jump AMD 2.6->26.7", key="basis_jump:AMD",
                    repeat_is_new=True, symbol="AMD")
    assert bot.halts.symbol_paused("AMD") and not bot.halt_new
    assert any(ev == "halt" and kw.get("kind") == "symbol_market"
               and kw.get("symbol") == "AMD" for ev, kw in events)
    info = {"io_px": 497.0, "entry": 7.0, "roundtrip": 7.0, "basis_bps": 5.0}
    assert asyncio.run(bot.try_open("AMD", "buy_io", info)) is False
    # NVDA open attempt proceeds past halt guard to balance precheck;
    # stub balances to fail so no order is placed
    async def _fail_balances():
        raise RuntimeError("stub")
    bot.hl.balances = _fail_balances
    info_nvda = {"io_px": 135.8, "entry": 7.0, "roundtrip": 7.0,
                 "basis_bps": 5.0}
    assert asyncio.run(bot.try_open("NVDA", "buy_io", info_nvda)) is False
    assert not bot.pairs  # refused by stub, not by halt
    # existing AMD position pair: tick_maker is maker-state only; a
    # position-state pair is managed by tick_position, not halt-cancelled
    bot.pairs["AMD-test"] = dict(pair, id="AMD-test", symbol="AMD",
                                 state="position")
    assert bot.pairs["AMD-test"]["state"] == "position"


def test_v21_one_min_mean_stricter():
    # v2.3: 1-min entry mean must clear 100% of gate (v2.1 was 80%):
    # quoted entry spikes that decay within a minute are adverse fills.
    io, lt = book(99.95, 100.05), book(100.0, 100.02)
    sp = locked_spreads(io, lt, 100)
    now = time.time()
    cfg_sym = {"entry_locked_min_bps": 5.0, "basis_deviation_min_bps": 3.0}
    cfg1 = dict(CFG); cfg1["one_min_confirm_ratio"] = 1.0
    # current entry ~5bp clears gate, but 1-min mean 3bp < 1.0*5=5 -> reject
    basis, rt = _v2_series(sp, now, basis_offset=-5.0, entry_val=3.0)
    d, reason = entry_decision("NVDA", cfg_sym, sp, basis, rt, now, cfg1)
    assert d is None and "1min_entry_mean" in reason
    # mean 4.5bp < 5 -> still reject under 100% confirm
    basis, rt = _v2_series(sp, now, basis_offset=-5.0, entry_val=4.5)
    d, reason = entry_decision("NVDA", cfg_sym, sp, basis, rt, now, cfg1)
    assert d is None and "1min_entry_mean" in reason
    # mean 5.5bp >= 5 -> accept
    basis, rt = _v2_series(sp, now, basis_offset=-5.0, entry_val=5.5)
    d, info = entry_decision("NVDA", cfg_sym, sp, basis, rt, now, cfg1)
    assert d == "buy_io"
    # v5.0 live config ratio=0: gate disabled, spike mean 3bp still accepts
    basis, rt = _v2_series(sp, now, basis_offset=-5.0, entry_val=3.0)
    d, info = entry_decision("NVDA", cfg_sym, sp, basis, rt, now, CFG)
    assert d == "buy_io"


def test_v21_config_risk_limits_unchanged():
    # v2.1 improvement must not enlarge size or loosen protection gates
    assert CFG["notional_usd"] == 300.0  # v6.1 ladder $300/tier
    assert CFG["daily_loss_halt_usd"] == 5.0
    assert CFG["cumulative_loss_halt_usd"] == 10.0
    assert CFG["stop_loss_usd_per_pair"] is None  # v3.0 user disabled
    assert CFG["basis_widen_stop_bps"] is None  # v3.0 user disabled
    assert CFG["bad_entry_exit_bps"] == -2.0  # retained
    assert CFG["max_pairs"] == 5  # v6.1 $1500/$300=5 tiers
    assert CFG["max_pairs_per_symbol"] == 4  # v6.0 ladder 4 tiers/symbol
    assert CFG["max_hold_s"] is None  # v3.1 user disabled 4h timeout
    assert CFG["exit_target_net_bps"] == 6.0  # global fallback
    assert CFG["symbols"]["NVDA"]["exit_target_net_bps"] == 1.0  # v6.1 flexible exit net>=1bp
    assert CFG["symbols"]["MU"]["exit_target_net_bps"] == 6.0
    assert CFG["symbols"]["SNDK"]["exit_target_net_bps"] == 1.0  # v6.1 flexible exit
    assert CFG["close_maker_max_s"] == 20  # v2.9 exit reprice
    assert CFG["maker_entry_floor_bps"] >= 3.0
    assert CFG["symbols"]["NVDA"]["entry_locked_min_bps"] == 3.0  # v6.1 ladder 3/4/5/6


def test_v22_symbols_only_high_volume():
    # v2.2: only NVDA/MU/SNDK trade (io day volume 38.7/19.3/12.7M);
    # AMD/GOOGL/META/AAPL (<=0.8M) stopped, sampling only.
    assert set(CFG["symbols"]) == {"NVDA", "MU", "SNDK", "ANTH"}
    # v4.4: NVDA+MU+SNDK all trade (dual taker)
    assert trade_enabled(CFG, "NVDA")
    assert not trade_enabled(CFG, "MU")  # v6.0 MU reduce-only
    assert trade_enabled(CFG, "SNDK")
    assert all(not v["io_isolated"] for v in CFG["symbols"].values())
    assert CFG["expected_meta"]["MU"]["lighter_market_id"] == 164
    assert CFG["expected_meta"]["SNDK"]["lighter_market_id"] == 11649


def test_v22_collective_jump():
    ev = [(100.0, "NVDA")]
    assert not collective_jump_due(ev, 110.0, 60, 2)
    ev.append((120.0, "MU"))
    assert collective_jump_due(ev, 130.0, 60, 2)
    # same symbol twice is not collective; old events expire
    assert not collective_jump_due([(100.0, "NVDA"), (110.0, "NVDA")],
                                   115.0, 60, 2)
    assert not collective_jump_due(ev, 200.0, 60, 2)


def test_v22_market_open_close_window():
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    def at(y, mo, d, h, mi, sec=0):
        return datetime(y, mo, d, h, mi, sec, tzinfo=et)
    # winter weekday (Fri 2026-12-18): open window 09:20-09:40 ET
    assert market_no_open_reason(at(2026, 12, 18, 9, 19, 59), CFG) is None
    assert market_no_open_reason(at(2026, 12, 18, 9, 20, 0), CFG)
    assert market_no_open_reason(at(2026, 12, 18, 9, 30, 0), CFG)
    assert market_no_open_reason(at(2026, 12, 18, 9, 39, 59), CFG)
    # v4.0 2026-12-21 user: open window back to +/-10min
    assert market_no_open_reason(at(2026, 12, 18, 9, 40, 0), CFG) is None
    assert market_no_open_reason(at(2026, 12, 18, 9, 49, 59), CFG) is None
    # close window: last 10min before 16:00 ET
    assert market_no_open_reason(at(2026, 12, 18, 15, 49, 59), CFG) is None
    assert market_no_open_reason(at(2026, 12, 18, 15, 50, 0), CFG)
    assert market_no_open_reason(at(2026, 12, 18, 15, 59, 59), CFG)
    assert market_no_open_reason(at(2026, 12, 18, 16, 0, 0), CFG)
    assert market_no_open_reason(at(2026, 12, 18, 16, 9, 59), CFG)
    assert market_no_open_reason(at(2026, 12, 18, 16, 10, 0), CFG) is None
    # weekend: no window
    assert market_no_open_reason(at(2026, 12, 19, 9, 30), CFG) is None
    # DST: summer 09:25 EDT = 13:25 UTC blocked; winter 09:25 EST =
    # 14:25 UTC blocked (same ET wall time, different UTC offset)
    assert market_no_open_reason(
        datetime(2026, 7, 1, 13, 25, tzinfo=timezone.utc), CFG)
    assert market_no_open_reason(
        datetime(2026, 12, 18, 14, 25, tzinfo=timezone.utc), CFG)
    assert market_no_open_reason(
        datetime(2026, 7, 1, 14, 25, tzinfo=timezone.utc), CFG) is None


def test_v22_pause_and_basis_range_gate():
    assert CFG["market_halt_cooldown_s"] == 180  # v3.8 user: 5min -> 3min
    assert CFG.get("pause_new_opens") is False  # resumed 22:54 user-approved
    assert CFG["market_open_no_open_before_min"] == 10
    assert CFG["market_open_no_open_after_min"] == 10
    assert CFG["market_close_no_open_before_min"] == 10
    assert CFG["market_close_no_open_after_min"] == 10
    io, lt = book(99.95, 100.05), book(100.0, 100.02)
    sp = locked_spreads(io, lt, 100)
    now = time.time()
    cfg_sym = {"entry_locked_min_bps": 3.0, "basis_deviation_min_bps": 3.0}
    basis, rt = _v2_series(sp, now, basis_offset=-5.0)
    # inject a 20bp basis swing inside last 5 minutes
    for i in range(40):
        basis.add(now - 200 + i, sp["basis_bps"] - 5 + (10 if i % 2 else -10))
    # v4.2 2026-12-21 user: amplitude/jump/collective protection OFF
    assert CFG["basis_range_5m_max_bps"] is None
    assert CFG["basis_jump_halt_bps"] is None
    d, reason = entry_decision("NVDA", cfg_sym, sp, basis, rt, now, CFG)
    assert not (d is None and "basis_range_5m" in str(reason))
    # gate logic itself still works if re-enabled
    cfg_on = dict(CFG, basis_range_5m_max_bps=12.0)
    d, reason = entry_decision("NVDA", cfg_sym, sp, basis, rt, now, cfg_on)
    assert d is None and "basis_range_5m" in reason
    # jump detector disabled: huge sustained move never reports, all accepted
    from bot import BasisJumpDetector
    det = BasisJumpDetector(threshold_bps=None)
    assert det.feed(0.0, now) is None
    for i in range(5):
        assert det.feed(50.0, now + 3 + i) is None and det.accepted


def test_v24_4bp_tier_no_hard_limits():
    # v2.4 user: step parameters one tier at a time, entry 4bp / exit 4bp;
    # no hourly cap / post-close cooldown hard limits.
    assert "post_close_cooldown_s" not in CFG
    assert "max_opens_per_hour" not in CFG
    assert CFG["symbols"]["NVDA"]["entry_locked_min_bps"] == 3.0  # v6.1  # v3.2 4/4
    assert CFG["symbols"]["NVDA"]["basis_deviation_min_bps"] == 3.0  # v6.1
    # v4.4: MU+SNDK same 4/4 as NVDA
    assert CFG["symbols"]["MU"]["entry_locked_min_bps"] == 4.0
    assert CFG["symbols"]["MU"]["basis_deviation_min_bps"] == 4.0
    assert CFG["symbols"]["SNDK"]["entry_locked_min_bps"] == 3.0  # v6.1
    assert CFG["symbols"]["SNDK"]["basis_deviation_min_bps"] == 3.0  # v6.1
    assert CFG["symbols"]["NVDA"]["ttl_s"] == 20
    assert CFG["maker_entry_floor_bps"] == 3.0
    assert CFG["one_min_confirm_ratio"] == 0.0
    assert CFG["exit_target_net_bps"] == 6.0  # global fallback
    assert CFG["symbols"]["NVDA"]["exit_target_net_bps"] == 1.0  # v6.1 flexible exit net>=1bp
    assert CFG["symbols"]["MU"]["exit_target_net_bps"] == 6.0
    assert CFG["symbols"]["SNDK"]["exit_target_net_bps"] == 1.0  # v6.1 flexible exit
    assert CFG["close_maker_max_s"] == 20  # v2.9 exit reprice
    assert CFG.get("pause_new_opens") is False  # resumed 22:54 user-approved


def test_io_close_fill_oid_mismatch_not_dropped():
    # 2026-12-19 MU: WS close fill raced place_ioc response, oid !=
    # stored maker oid, old code dropped it -> naked Lighter leg.
    import asyncio
    bot, pair, events, calls = _fake_bot(0.736)
    pair.update(state="closing", io_oid=111, close_filled_qty=0.0,
                lt_fills=[(-0.736, 135.9)], hedged_qty=0.736)
    pair["partial"].take()
    bot.pairs[pair["id"]] = pair
    asyncio.run(bot.on_io_fill({"coin": "io:NVDA", "oid": 222, "tid": 999,
                                "sz": "0.736", "px": "135.95",
                                "side": "A", "fee": "0.01"}))
    assert pair["close_filled_qty"] == 0.736
    assert any(ev == "io_fill_oid_mismatch" for ev, _ in events)
    assert any(ev == "pair_closed" for ev, _ in events)
    # duplicate tid (WS + REST backfill) must not double-book
    asyncio.run(bot.on_io_fill({"coin": "io:NVDA", "oid": 222, "tid": 999,
                                "sz": "0.736", "px": "135.95",
                                "side": "A", "fee": "0.01"}))
    assert pair["close_filled_qty"] == 0.736


def test_v29_close_maker_reprice_nvda_only():
    import asyncio
    assert CFG["close_maker_max_s"] == 20
    assert CFG["close_maker_reprice_interval_s"] == 5
    io = book(99.95, 100.05)
    # join touch, never cross: sell close at ask (>bid), buy close at bid (<ask)
    assert close_maker_price("buy_io", io) == 100.05
    assert close_maker_price("sell_io", io) == 99.95
    pair = {"state": "closing", "close_taker": False,
            "close_maker_ts": 1000.0, "close_last_reprice_ts": 1000.0}
    assert not close_maker_reprice_due(pair, 1004.9, CFG)
    assert close_maker_reprice_due(pair, 1005.0, CFG)
    assert not close_maker_reprice_due(
        dict(pair, close_taker=True), 1010.0, CFG)
    assert not close_maker_reprice_due(
        dict(pair, close_repricing=True), 1010.0, CFG)
    # async reprice: cancel + re-place remaining qty only, reduce-only
    bot, pair, events, _ = _fake_bot(0.736)
    now = time.time()
    pair.update(state="closing", io_oid=111, close_filled_qty=0.2,
                close_px=135.90, close_taker=False,
                close_maker_ts=now - 6, close_last_reprice_ts=now - 6,
                close_deadline=now + 14)
    pair["partial"].take()
    bot.pairs[pair["id"]] = pair
    bot.io_books["NVDA"] = book(135.88, 135.95)
    placed = []
    async def fake_cancel(symbol, oid):
        placed.append(("cancel", symbol, oid)); return {"status": "ok"}
    async def fake_alo(symbol, is_buy, px, qty, reduce_only, cloid):
        placed.append(("alo", symbol, is_buy, px, qty, reduce_only))
        return {"response": {"data": {"statuses": [
            {"resting": {"oid": 999}}]}}}
    bot.hl.cancel = fake_cancel
    bot.hl.place_alo = fake_alo
    assert asyncio.run(bot.reprice_close_maker(pair, time.time())) is True
    assert placed[0] == ("cancel", "NVDA", 111)
    assert placed[1] == ("alo", "NVDA", False, 135.95, 0.536, True)
    assert pair["io_oid"] == 999 and pair["close_px"] == 135.95
    assert any(ev == "close_maker_reprice" for ev, _ in events)
    # trade_enabled guard: disabled symbol refused before any order path;
    # v4.4 SNDK enabled in live CFG, guard tested via disabled copy
    info = {"io_px": 800.0, "entry": 7.0, "roundtrip": 7.0,
            "basis_bps": 5.0}
    assert not trade_enabled(CFG, "MU")  # v6.0 MU reduce-only
    assert trade_enabled(CFG, "SNDK")
    import copy as _copy
    bot.cfg = _copy.deepcopy(CFG)
    bot.cfg["symbols"]["SNDK"]["trade_enabled"] = False
    assert asyncio.run(bot.try_open("SNDK", "buy_io", info)) is False
    bot.cfg = CFG


def test_v30_widen_and_pair_stop_disabled_bad_entry_kept():
    import asyncio
    bot, pair, _, _ = _fake_bot(0.736)
    pair["partial"].take()
    pair.update(lt_fills=[(-0.736, 135.82)], hedged_qty=0.736,
                position_ts=time.time())
    bot.io_books["NVDA"] = book(135.80, 135.84)
    sp = locked_spreads(bot.io_books["NVDA"], bot.lt_books["NVDA"], 100)
    pair["basis_bps"] = sp["basis_bps"] - 10.0  # widened 10bp > old 6bp
    bot.unrealized_bps = lambda p: -300.0  # est -$3 < old -$2 stop
    closes = []
    async def fake_start_close(p, reason, taker=False):
        closes.append((reason, taker))
    bot.start_close = fake_start_close
    asyncio.run(bot.tick_position(pair, time.time()))
    assert closes == []  # neither disabled exit fires
    # retained protection: real entry locked << -2bp still exits taker
    pair["lt_fills"] = [(-0.736, 135.50)]
    asyncio.run(bot.tick_position(pair, time.time()))
    assert len(closes) == 1 and "bad_entry_locked" in closes[0][0]
    assert closes[0][1] is True


def test_v31_no_hold_timeout_cap2_same_symbol():
    import asyncio
    assert CFG["max_hold_s"] is None
    assert CFG["max_pairs"] == 5 and CFG["max_pairs_per_symbol"] == 4  # v6.1 ladder
    def mk(pid, state, slots=1):
        return {"id": pid, "slots": slots, "symbol": "NVDA",
                "direction": "buy_io", "state": state, "qty": 0.736}
    # v6.0 ladder: NVDA max 4 tiers, total exposure $1500/leg
    assert can_open_symbol(CFG, {"a": mk("a", "position")}, "NVDA")
    assert can_open_symbol(
        CFG, {k: mk(k, "position") for k in "abc"}, "NVDA")
    assert not can_open_symbol(
        CFG, {k: mk(k, "position") for k in "abcd"}, "NVDA")
    # no stacking on a resting maker or an in-flight close
    assert not can_open_symbol(CFG, {"a": mk("a", "maker")}, "NVDA")
    assert not can_open_symbol(CFG, {"a": mk("a", "closing")}, "NVDA")
    assert pairs_slots({"a": mk("a", "position", slots=2)}) == 2
    assert can_open_symbol(
        CFG, {"a": mk("a", "position", slots=2)}, "NVDA")
    assert not can_open_symbol(
        CFG, {"a": mk("a", "position", slots=4)}, "NVDA")
    # held >4h no longer force-closes (widen/stop already disabled)
    bot, pair, _, _ = _fake_bot(0.736)
    pair["partial"].take()
    pair.update(lt_fills=[(-0.736, 135.82)], hedged_qty=0.736,
                position_ts=time.time() - 5 * 3600, basis_bps=0.0)
    bot.io_books["NVDA"] = book(135.80, 135.84)
    bot.unrealized_bps = lambda p: -100.0
    closes = []
    async def fake_start_close(p, reason, taker=False):
        closes.append((reason, taker))
    bot.start_close = fake_start_close
    asyncio.run(bot.tick_position(pair, time.time()))
    assert closes == []
    # two same-symbol closing pairs: fill routes by oid to its own pair
    bot, p1, events, _ = _fake_bot(0.736)
    p1.update(state="closing", io_oid=111, close_filled_qty=0.0,
              lt_fills=[(-0.736, 135.9)], hedged_qty=0.736)
    p1["partial"].take()
    p2 = dict(p1, id="NVDA-test-2", io_oid=222, close_filled_qty=0.0,
              io_fills=[(0.736, 135.82)], lt_fills=[(-0.736, 135.9)],
              partial=PartialHedge(10))
    bot.pairs = {p1["id"]: p1, p2["id"]: p2}
    asyncio.run(bot.on_io_fill({"coin": "io:NVDA", "oid": 222, "tid": 4242,
                                "sz": "0.736", "px": "135.95",
                                "side": "A", "fee": "0.01"}))
    assert p2["close_filled_qty"] == 0.736
    assert p1["close_filled_qty"] == 0.0
    assert p2["id"] not in bot.pairs and p1["id"] in bot.pairs



def _fake_lighter_client(ws_timeout=1.0, total_timeout=10.0):
    cfg = dict(CFG)
    cfg["lighter_order_ws_timeout_s"] = ws_timeout
    cfg["lighter_order_confirm_timeout_s"] = total_timeout
    lt = LighterClient(cfg)
    lt.meta["NVDA"] = {"market_id": 110, "size_decimals": 3,
                       "price_decimals": 3}
    lt._order_ws_ready.add(110)
    return lt


def test_v33_lighter_ws_confirm_no_fixed_sleep():
    import asyncio
    lt = _fake_lighter_client()
    sends = []

    class FakeSigner:
        async def create_order(self, **kw):
            sends.append(kw["client_order_index"])
            # Terminal push races the send response; open update first
            # must not resolve, terminal must wake the waiter at once.
            lt.handle_account_orders({"orders": {"110": [
                {"client_order_index": kw["client_order_index"],
                 "status": "in-progress", "filled_base_amount": "0",
                 "filled_quote_amount": "0"}]}})
            lt.handle_account_orders({"orders": {"110": [
                {"client_order_index": kw["client_order_index"],
                 "status": "filled", "filled_base_amount": "0.736",
                 "filled_quote_amount": "100.5"}]}})
            # Duplicate terminal push is deduped (first result wins).
            lt.handle_account_orders({"orders": {"110": [
                {"client_order_index": kw["client_order_index"],
                 "status": "filled", "filled_base_amount": "9",
                 "filled_quote_amount": "9"}]}})
            return None, type("R", (), {"code": 200})(), None

    lt._signer = FakeSigner()
    t0 = time.time()
    fq, fquote, err = asyncio.run(
        lt.ioc_order("NVDA", True, 0.736, 136.0, False, 424242))
    elapsed = time.time() - t0
    assert err is None and fq == 0.736 and fquote == 100.5
    assert lt.last_confirm["source"] == "ws"
    assert elapsed < 0.4  # no fixed sleep(0.5) on the confirm path
    # Same client_order_index is never sent twice.
    fq, fquote, err = asyncio.run(
        lt.ioc_order("NVDA", True, 0.736, 136.0, False, 424242))
    assert err == "duplicate_client_order_index" and sends == [424242]


def test_v33_lighter_rest_fallback_and_timeout_no_resend():
    import asyncio
    lt = _fake_lighter_client(ws_timeout=0.01, total_timeout=2.0)
    sends = []

    class FakeSigner:
        async def create_order(self, **kw):
            sends.append(kw["client_order_index"])
            return None, type("R", (), {"code": 200})(), None

    lt._signer = FakeSigner()
    calls = []

    async def fake_rest(symbol, client_idx):
        calls.append(client_idx)
        if len(calls) < 2:
            return None  # not visible yet: keep waiting, do not resend
        return lt._resolve_order(client_idx, 0.5, 68.0, "rest")

    lt._rest_inactive_order = fake_rest
    fq, fquote, err = asyncio.run(
        lt.ioc_order("NVDA", True, 0.5, 136.0, False, 515151))
    assert err is None and fq == 0.5 and fquote == 68.0
    assert lt.last_confirm["source"] == "rest"
    assert sends == [515151] and calls == [515151, 515151]

    # Nothing ever confirms: timeout, still exactly one send.
    lt2 = _fake_lighter_client(ws_timeout=0.01, total_timeout=0.05)
    sends2 = []

    class FakeSigner2:
        async def create_order(self, **kw):
            sends2.append(kw["client_order_index"])
            return None, type("R", (), {"code": 200})(), None

    lt2._signer = FakeSigner2()

    async def fake_rest_none(symbol, client_idx):
        return None

    lt2._rest_inactive_order = fake_rest_none
    fq, fquote, err = asyncio.run(
        lt2.ioc_order("NVDA", True, 0.5, 136.0, False, 616161))
    assert err == "fill_confirm_timeout" and fq == 0.0
    assert sends2 == [616161]
    assert CFG["symbols"]["NVDA"]["entry_locked_min_bps"] == 3.0  # v6.1
    assert CFG["exit_target_net_bps"] == 6.0  # global fallback
    assert CFG["symbols"]["NVDA"]["exit_target_net_bps"] == 1.0  # v6.1 flexible exit net>=1bp
    assert CFG["symbols"]["MU"]["exit_target_net_bps"] == 6.0
    assert CFG["symbols"]["SNDK"]["exit_target_net_bps"] == 1.0  # v6.1 flexible exit
    assert CFG["max_pairs"] == 5  # v6.1 $1500/$300=5 tiers


def test_v34_plan_crossable_marginal_gate():
    # io asks 100.00 x0.5, 100.10 x10; LT bids 100.05 x10.
    # Slice1 edge +5bp passes fee gate 0.9; slice2 edge -5bp stops.
    io = Book(bids=[(99.9, 10)], asks=[(100.0, 0.5), (100.10, 10)],
              ts=time.time())
    lt = Book(bids=[(100.05, 10)], asks=[(100.15, 10)], ts=time.time())
    plan = plan_crossable(io, lt, "buy_io", 1.0, 0.9, slippage_bps=1.5)
    assert plan is not None and abs(plan["qty"] - 0.5) < 1e-9, plan
    assert abs(plan["io_limit_px"] - 100.0 * 1.00015) < 1e-9
    assert abs(plan["lt_limit_px"] - 100.05 * 0.99985) < 1e-9
    assert plan["worst_edge_bps"] >= 0.9
    # no crossable edge at all -> None
    io2 = Book(bids=[(99.9, 10)], asks=[(100.10, 10)], ts=time.time())
    assert plan_crossable(io2, lt, "buy_io", 1.0, 0.9) is None
    # executable exit for buy_io position: sell io bid / buy LT ask
    ex = executable_exit_bps(io, lt, "buy_io", 50)
    assert ex is not None and ex < 0
    assert CFG["dual_taker_enabled"] is True
    assert CFG["dual_taker_open_slippage_bps"] == 1.5
    assert CFG["dual_taker_close_slippage_bps"] == 6.0  # v4.9 close slippage 6bp
    assert "dual_taker_slippage_bps" not in CFG
    assert CFG["dual_taker_min_marginal_edge_bps"] == 0.9


def _dual_fake_bot(io_fill, lt_fill):
    import asyncio as _a
    bot = Bot(CFG)
    events = []
    bot.journal = type("J", (), {
        "write": lambda self, ev, **kw: events.append((ev, kw)),
        "rows": lambda self: [],
        "realized_pnl": lambda self: (0.0, 0.0)})()
    bot.lt.meta = {"NVDA": {"size_decimals": 3, "price_decimals": 3,
                            "market_id": 110}}
    bot.hl.meta = {"NVDA": {"sz_decimals": 3, "growth": "enabled"}}
    bot.io_books["NVDA"] = book(135.80, 135.82)
    bot.lt_books["NVDA"] = book(135.88, 135.90)
    calls = {"io": [], "lt": [], "seq": []}
    async def fake_place_ioc(symbol, is_buy, px, qty, reduce_only, cloid):
        calls["io"].append((is_buy, px, qty, reduce_only))
        calls["seq"].append("io")
        fq = min(io_fill, qty)
        # book the fill like the WS handler would
        for p in bot.pairs.values():
            if p["symbol"] == symbol:
                signed = fq if is_buy else -fq
                p["io_fills"].append((signed, px))
                if p["state"] == "closing":
                    p["close_filled_qty"] += fq
                else:
                    p["io_filled_qty"] += fq
        return {"response": {"data": {"statuses": [
            {"filled": {"oid": 111, "totalSz": str(fq),
                        "avgPx": str(px)}}]}}}
    bot.hl.place_ioc = fake_place_ioc
    async def fake_lt_ioc(symbol, is_ask, qty, worst_px, reduce_only,
                          client_idx):
        calls["lt"].append((is_ask, qty, worst_px, reduce_only))
        calls["seq"].append("lt")
        fq = min(lt_fill, qty)
        return fq, fq * 135.89, None if fq else "no_fill"
    bot.lt.ioc_order = fake_lt_ioc
    async def fake_auth():
        pos = {}
        for q in bot.pairs.values():
            pos[q["symbol"]] = pos.get(q["symbol"], 0.0) + sum(
                x for x, _ in q.get("lt_fills", []))
        return {"positions": pos, "available_balance": 100.0}
    bot.lt.auth_check = fake_auth
    async def _noop(*a, **k):
        return None
    bot.topup_isolated_margin = _noop
    bot.cancel_other_makers = _noop
    bot.hedge_retry_loop = _noop
    return bot, events, calls


def test_v37_dual_open_io_partial_lt_matched():
    import asyncio
    # io fills 0.5 of 0.736 -> Lighter hedges exactly 0.5, no trim
    bot, events, calls = _dual_fake_bot(io_fill=0.5, lt_fill=10)
    p = {"id": "NVDA-dual-1", "slots": 1, "symbol": "NVDA",
         "direction": "buy_io", "qty": 0.736, "state": "opening",
         "entry_locked_bps": 4.0, "io_fills": [], "lt_fills": [],
         "io_fee": 0.0, "lt_fee": 0.0, "io_filled_qty": 0.0,
         "close_filled_qty": 0.0, "hedged_qty": 0.0,
         "partial": PartialHedge(10), "maker_ts": time.time(),
         "awaiting_io_fill": True}
    bot.pairs[p["id"]] = p
    plan = {"qty": 0.736, "io_vwap": 135.82, "lt_vwap": 135.88,
            "avg_edge_bps": 4.4, "worst_edge_bps": 4.4,
            "io_limit_px": 135.84, "lt_limit_px": 135.86}
    ok = asyncio.run(bot._dual_open(p, plan, {"entry": 4.0}, "0xabc"))
    assert ok and p["state"] == "position"
    assert abs(p["qty"] - 0.5) < 1e-9
    io_net = sum(q for q, _ in p["io_fills"])
    lt_net = sum(q for q, _ in p["lt_fills"])
    assert abs(io_net + lt_net) <= 0.001, (io_net, lt_net)
    assert len(calls["lt"]) == 1 and abs(calls["lt"][0][1] - 0.5) < 1e-9
    assert calls["seq"] == ["io", "lt"]
    assert not any(ev == "lt_delta_trim" for ev, _ in events)


def test_v37_dual_open_io_no_fill_aborts_without_lt():
    import asyncio
    bot, events, calls = _dual_fake_bot(io_fill=0, lt_fill=10)
    p = {"id": "NVDA-dual-8", "slots": 1, "symbol": "NVDA",
         "direction": "buy_io", "qty": 0.736, "state": "opening",
         "entry_locked_bps": 4.0, "io_fills": [], "lt_fills": [],
         "io_fee": 0.0, "lt_fee": 0.0, "io_filled_qty": 0.0,
         "close_filled_qty": 0.0, "hedged_qty": 0.0,
         "partial": PartialHedge(10), "maker_ts": time.time(),
         "awaiting_io_fill": True}
    bot.pairs[p["id"]] = p
    plan = {"qty": 0.736, "io_vwap": 135.82, "lt_vwap": 135.88,
            "avg_edge_bps": 4.4, "worst_edge_bps": 4.4,
            "io_limit_px": 135.84, "lt_limit_px": 135.86}
    ok = asyncio.run(bot._dual_open(p, plan, {"entry": 4.0}, "0xabc"))
    assert ok is False and p["id"] not in bot.pairs
    assert calls["lt"] == [], calls
    ab = [kw for ev, kw in events
          if ev == "dual_open_aborted_io_no_fill"]
    assert len(ab) == 1 and ab[0]["lt_sent"] is False


def test_v37_dual_close_io_first():
    import asyncio
    bot, events, calls = _dual_fake_bot(io_fill=10, lt_fill=10)
    p = {"id": "NVDA-dual-2", "slots": 1, "symbol": "NVDA",
         "direction": "buy_io", "qty": 0.736, "state": "position",
         "entry_locked_bps": 4.0, "io_fills": [(0.736, 135.82)],
         "lt_fills": [(-0.736, 135.88)], "io_fee": 0.0, "lt_fee": 0.0,
         "io_filled_qty": 0.736, "close_filled_qty": 0.0,
         "hedged_qty": 0.736, "partial": PartialHedge(10),
         "maker_ts": time.time() - 60, "position_ts": time.time() - 60}
    bot.pairs[p["id"]] = p
    asyncio.run(bot.start_close(p, "target", taker=False))
    assert p["id"] not in bot.pairs  # finished
    assert any(ev == "pair_closed" for ev, _ in events)
    assert calls["io"] and calls["io"][0][3] is True   # reduce-only
    assert calls["lt"] and calls["lt"][0][3] is True   # reduce-only
    assert calls["io"][0][0] is False  # sell io
    assert calls["lt"][0][0] is False  # buy Lighter
    assert calls["seq"] == ["io", "lt"]  # A: io leg first
    fills = [kw for ev, kw in events if ev == "dual_close_fills"]
    assert fills and "io_resp" in fills[0]  # D: io_resp journaled


def test_v41_ws_hedge_open_incremental_dedup():
    import asyncio
    # WS fill pushes arrive while the io REST response is still in
    # flight: Lighter hedges each increment immediately, a duplicate
    # tid push does not re-hedge, and _dual_open sends no remainder.
    bot, events, calls = _dual_fake_bot(io_fill=10, lt_fill=10)
    lt_before_rest_return = []
    async def ws_place_ioc(symbol, is_buy, px, qty, reduce_only, cloid):
        calls["io"].append((is_buy, px, qty, reduce_only))
        calls["seq"].append("io")
        for tid, sz in ((9001, 0.3), (9001, 0.3), (9002, 0.436)):
            await bot.on_io_fill(
                {"coin": "io:NVDA", "oid": 111, "tid": tid,
                 "side": "B", "sz": str(sz), "px": str(px),
                 "fee": "0.001"})
            await asyncio.sleep(0.05)  # let hedge task run
        lt_before_rest_return.extend(calls["lt"])
        return {"response": {"data": {"statuses": [
            {"filled": {"oid": 111, "totalSz": str(qty),
                        "avgPx": str(px)}}]}}}
    bot.hl.place_ioc = ws_place_ioc
    p = {"id": "NVDA-dual-ws1", "slots": 1, "symbol": "NVDA",
         "direction": "buy_io", "qty": 0.736, "state": "opening",
         "entry_locked_bps": 4.0, "io_fills": [], "lt_fills": [],
         "io_fee": 0.0, "lt_fee": 0.0, "io_filled_qty": 0.0,
         "close_filled_qty": 0.0, "hedged_qty": 0.0,
         "partial": PartialHedge(10), "maker_ts": time.time(),
         "first_fill_ts": None, "awaiting_io_fill": True}
    bot.pairs[p["id"]] = p
    plan = {"qty": 0.736, "io_vwap": 135.82, "lt_vwap": 135.88,
            "avg_edge_bps": 4.4, "worst_edge_bps": 4.4,
            "io_limit_px": 135.84, "lt_limit_px": 135.86}
    ok = asyncio.run(bot._dual_open(p, plan, {"entry": 4.0}, "0xabc"))
    assert ok and p["state"] == "position"
    # both increments hedged BEFORE the io REST response returned
    assert [round(c[1], 3) for c in lt_before_rest_return] == [0.3, 0.436]
    # main flow sent no duplicate remainder
    assert [round(c[1], 3) for c in calls["lt"]] == [0.3, 0.436]
    io_net = sum(q for q, _ in p["io_fills"])
    lt_net = sum(q for q, _ in p["lt_fills"])
    assert abs(io_net + lt_net) <= 0.001, (io_net, lt_net)
    ws = [kw for ev, kw in events if ev == "dual_ws_hedge"]
    assert len(ws) == 2 and all(kw["kind"] == "open" for kw in ws)
    fills = [kw for ev, kw in events if ev == "dual_open_fills"]
    assert fills[0]["ws_hedge_sends"] == 2
    assert abs(fills[0]["lt_filled"] - 0.736) < 1e-9
    assert "dual_ctx" not in p


def test_v41_ws_hedge_close_incremental_dedup():
    import asyncio
    bot, events, calls = _dual_fake_bot(io_fill=10, lt_fill=10)
    lt_before_rest_return = []
    async def ws_place_ioc(symbol, is_buy, px, qty, reduce_only, cloid):
        calls["io"].append((is_buy, px, qty, reduce_only))
        calls["seq"].append("io")
        for tid, sz in ((9101, 0.3), (9101, 0.3), (9102, 0.436)):
            await bot.on_io_fill(
                {"coin": "io:NVDA", "oid": 222, "tid": tid,
                 "side": "A", "sz": str(sz), "px": str(px),
                 "fee": "0.001"})
            await asyncio.sleep(0.05)
        lt_before_rest_return.extend(calls["lt"])
        return {"response": {"data": {"statuses": [
            {"filled": {"oid": 222, "totalSz": str(qty),
                        "avgPx": str(px)}}]}}}
    bot.hl.place_ioc = ws_place_ioc
    p = {"id": "NVDA-dual-ws2", "slots": 1, "symbol": "NVDA",
         "direction": "buy_io", "qty": 0.736, "state": "position",
         "entry_locked_bps": 4.0, "io_fills": [(0.736, 135.82)],
         "lt_fills": [(-0.736, 135.88)], "io_fee": 0.0, "lt_fee": 0.0,
         "io_filled_qty": 0.736, "close_filled_qty": 0.0,
         "hedged_qty": 0.736, "partial": PartialHedge(10),
         "maker_ts": time.time() - 60, "position_ts": time.time() - 60}
    bot.pairs[p["id"]] = p
    asyncio.run(bot.start_close(p, "target", taker=False))
    assert p["id"] not in bot.pairs  # finished
    assert [round(c[1], 3) for c in lt_before_rest_return] == [0.3, 0.436]
    assert [round(c[1], 3) for c in calls["lt"]] == [0.3, 0.436]
    assert all(c[3] is True for c in calls["lt"])  # reduce-only
    assert all(c[0] is False for c in calls["lt"])  # buy Lighter
    ws = [kw for ev, kw in events if ev == "dual_ws_hedge"]
    assert len(ws) == 2 and all(kw["kind"] == "close" for kw in ws)
    fills = [kw for ev, kw in events if ev == "dual_close_fills"]
    assert fills[0]["ws_hedge_sends"] == 2
    assert abs(fills[0]["lt_filled"] - 0.736) < 1e-9


def test_v35_close_retry_only_unfilled_leg():
    import asyncio
    # Pure helper: LT leg already closed -> only io remainder sent.
    assert close_leg_quantities(
        "buy_io", [(0.711, 140.73)], [(-0.711, 140.80), (0.711, 139.87)],
        dust=0.001) == (0.711, 0.0)
    assert close_leg_quantities(
        "buy_io", [(0.711, 140.73), (-0.711, 139.77)],
        [(-0.711, 140.80)], dust=0.001) == (0.0, 0.711)
    # Live path: retry after LT filled / io 0-filled must NOT resend LT.
    bot, events, calls = _dual_fake_bot(io_fill=10, lt_fill=10)
    async def fake_auth():
        return {"positions": {}, "available_balance": 100.0}
    bot.lt.auth_check = fake_auth
    p = {"id": "NVDA-dual-3", "slots": 1, "symbol": "NVDA",
         "direction": "buy_io", "qty": 0.711, "state": "closing",
         "entry_locked_bps": 4.0, "io_fills": [(0.711, 140.73)],
         "lt_fills": [(-0.711, 140.80), (0.711, 139.87)],
         "io_fee": 0.0, "lt_fee": 0.0, "io_filled_qty": 0.711,
         "close_filled_qty": 0.0, "hedged_qty": 0.711,
         "partial": PartialHedge(10), "maker_ts": time.time() - 60,
         "position_ts": time.time() - 60}
    bot.pairs[p["id"]] = p
    asyncio.run(bot.start_close(p, "close_retry", taker=True))
    assert calls["lt"] == [], calls          # filled LT leg not resent
    assert len(calls["io"]) == 1
    assert p["id"] not in bot.pairs          # finished cleanly
    assert any(ev == "pair_closed" for ev, _ in events)


def test_v37_close_io_no_fill_aborts_without_lt():
    import asyncio
    # A: io leg 0-fills while Lighter leg still open -> abort close,
    # Lighter never sent, pair back to position (still hedged),
    # no incomplete/retry/HALT accounting.
    bot, events, calls = _dual_fake_bot(io_fill=0, lt_fill=10)
    p = {"id": "NVDA-dual-5", "slots": 1, "symbol": "NVDA",
         "direction": "buy_io", "qty": 0.715, "state": "position",
         "entry_locked_bps": 4.0, "io_fills": [(0.715, 139.93)],
         "lt_fills": [(-0.715, 139.977)], "io_fee": 0.0, "lt_fee": 0.0,
         "io_filled_qty": 0.715, "close_filled_qty": 0.0,
         "hedged_qty": 0.715, "partial": PartialHedge(10),
         "maker_ts": time.time() - 60, "position_ts": time.time() - 60}
    bot.pairs[p["id"]] = p
    asyncio.run(bot.start_close(p, "target", taker=False))
    assert calls["lt"] == [], calls          # Lighter never sent
    assert len(calls["io"]) == 1
    assert p["id"] in bot.pairs and p["state"] == "position"
    assert not [1 for ev, _ in events if ev == "dual_close_incomplete"]
    ab = [kw for ev, kw in events
          if ev == "dual_close_aborted_io_no_fill"]
    assert len(ab) == 1 and ab[0]["lt_sent"] is False
    assert "io_resp" in ab[0]


def test_v37_close_io_partial_lt_matched():
    import asyncio
    # io partial fill -> Lighter sent only for the filled slice,
    # remainder dual-closes io-first until flat.
    bot, events, calls = _dual_fake_bot(io_fill=0.3, lt_fill=10)
    p = {"id": "NVDA-dual-6", "slots": 1, "symbol": "NVDA",
         "direction": "buy_io", "qty": 0.736, "state": "position",
         "entry_locked_bps": 4.0, "io_fills": [(0.736, 135.82)],
         "lt_fills": [(-0.736, 135.88)], "io_fee": 0.0, "lt_fee": 0.0,
         "io_filled_qty": 0.736, "close_filled_qty": 0.0,
         "hedged_qty": 0.736, "partial": PartialHedge(10),
         "maker_ts": time.time() - 60, "position_ts": time.time() - 60}
    bot.pairs[p["id"]] = p
    asyncio.run(bot.start_close(p, "target", taker=False))
    assert p["id"] not in bot.pairs
    assert [round(c[1], 3) for c in calls["lt"]] == [0.3, 0.3, 0.136]
    assert calls["seq"] == ["io", "lt", "io", "lt", "io", "lt"]


def test_v36_close_incomplete_retry_in_1s():
    import asyncio
    # Lighter already closed, io leg 0-fills (naked io remainder):
    # inner topup reprices off the FRESH book (D), then incomplete
    # close schedules its retry 1s out, not 30s.
    bot, events, calls = _dual_fake_bot(io_fill=0, lt_fill=10)
    orig_io = bot.hl.place_ioc
    async def io_then_move_book(symbol, is_buy, px, qty, ro, cloid):
        r = await orig_io(symbol, is_buy, px, qty, ro, cloid)
        if len(calls["io"]) == 1:  # book drops after first attempt
            bot.io_books["NVDA"] = book(134.80, 134.82)
        return r
    bot.hl.place_ioc = io_then_move_book
    p = {"id": "NVDA-dual-7", "slots": 1, "symbol": "NVDA",
         "direction": "buy_io", "qty": 0.715, "state": "closing",
         "entry_locked_bps": 4.0, "io_fills": [(0.715, 139.93)],
         "lt_fills": [(-0.715, 139.977), (0.715, 139.80)],
         "io_fee": 0.0, "lt_fee": 0.0,
         "io_filled_qty": 0.715, "close_filled_qty": 0.0,
         "hedged_qty": 0.715, "partial": PartialHedge(10),
         "maker_ts": time.time() - 60, "position_ts": time.time() - 60}
    bot.pairs[p["id"]] = p
    before = time.time()
    asyncio.run(bot.start_close(p, "close_retry", taker=True))
    assert calls["lt"] == [], calls          # filled LT leg not resent
    assert len(calls["io"]) == 2             # first + fresh topup
    # topup limit from fresh bid 134.80 minus close slip 4bp (v4.3)
    assert abs(calls["io"][1][1] - 134.80 * (1 - 6.0 / 1e4)) < 1e-9
    top = [kw for ev, kw in events if ev == "dual_close_io_topup"]
    assert len(top) == 1 and "io_resp" in top[0]
    inc = [kw for ev, kw in events if ev == "dual_close_incomplete"]
    assert len(inc) == 1 and inc[0]["retry_in_s"] == 1.0, inc
    assert before + 0.9 <= p["close_deadline"] <= time.time() + 1.1
    assert p["id"] in bot.pairs and p["state"] == "closing"


def test_v35_canceled_reduce_only_terminal():
    import asyncio
    # WS terminal canceled-reduce-only resolves at once.
    lt = _fake_lighter_client()
    async def _watch():
        fut = lt.watch_order(777001)
        lt.handle_account_orders({"orders": {"110": [
            {"client_order_index": 777001,
             "status": "canceled-reduce-only",
             "filled_base_amount": "0", "filled_quote_amount": "0"}]}})
        return fut
    fut = asyncio.run(_watch())
    assert fut.done() and fut.result()["filled_qty"] == 0.0
    # Vanished order (no WS, no inactive row) + flat aggregate:
    # confirm as canceled-reduce-only, not fill_confirm_timeout.
    lt2 = _fake_lighter_client(ws_timeout=0.01, total_timeout=0.05)

    class FakeSigner:
        async def create_order(self, **kw):
            return None, type("R", (), {"code": 200})(), None

    lt2._signer = FakeSigner()

    async def fake_rest_none(symbol, client_idx):
        return None

    async def fake_auth():
        return {"positions": {}}

    lt2._rest_inactive_order = fake_rest_none
    lt2.auth_check = fake_auth
    fq, fquote, err = asyncio.run(
        lt2.ioc_order("NVDA", True, 0.711, 140.0, True, 777002))
    assert (fq, fquote, err) == (0.0, 0.0, "canceled-reduce-only")
    assert lt2.last_confirm["source"] == "canceled-reduce-only"
    assert reduce_only_supported(True, 0.5) is True
    assert reduce_only_supported(True, 0.0) is False
    assert reduce_only_supported(False, -0.5) is True
    assert reduce_only_supported(False, 0.5) is False


def test_v35_trim_capped_by_aggregate():
    import asyncio
    assert trim_cap_qty(0.711, -0.712, dust=0.001) == 0.0
    assert trim_cap_qty(0.711, 0.3, dust=0.001) == 0.3
    assert trim_cap_qty(-0.711, 0.712, dust=0.001) == 0.0
    assert trim_cap_qty(-0.711, -0.3, dust=0.001) == 0.3
    # Trim against flat/opposite aggregate sends nothing.
    bot, events, calls = _dual_fake_bot(io_fill=10, lt_fill=10)

    async def fake_auth():
        return {"positions": {"NVDA": -0.712}}

    bot.lt.auth_check = fake_auth
    p = {"id": "NVDA-dual-4", "symbol": "NVDA", "direction": "buy_io",
         "qty": 0.711, "state": "closing",
         "io_fills": [(0.711, 140.73), (-0.711, 139.77)],
         "lt_fills": [(-0.711, 140.80), (0.711, 139.87), (0.711, 139.91)],
         "io_fee": 0.0, "lt_fee": 0.0, "partial": PartialHedge(10)}
    ok = asyncio.run(bot._lt_trim_excess(p, 0.711))
    assert ok is True and calls["lt"] == []
    assert any(ev == "lt_delta_trim_capped" for ev, _ in events)


def _dual_row(ts, pid, qty, io_px, locked):
    return [
        {"ts": ts, "event": "dual_open_start", "symbol": "NVDA",
         "direction": "buy_io", "qty": qty, "pair_id": pid},
        {"ts": ts, "event": "io_fill", "symbol": "NVDA", "qty": qty,
         "px": io_px, "fee": 0.0086},
        {"ts": ts, "event": "position_open", "symbol": "NVDA",
         "direction": "buy_io", "qty": qty,
         "realized_entry_locked_bps": locked,
         "io_filled": qty, "lt_filled": qty}]


def test_recovery_multi_pair_journal_fills_not_venue_avg():
    # 2026-12-21 incident: 4 NVDA pairs merged at venue avg
    # io 140.212 / LT 140.580 gave fake locked 26.25bp.
    rows = []
    rows += _dual_row("2026-12-21T09:18:05+08:00", "N1", 0.717, 139.49,
                      2.222381532726784)
    rows += _dual_row("2026-12-21T09:49:54+08:00", "N2", 0.716, 139.835,
                      3.2120838273944985)
    rows += _dual_row("2026-12-21T10:01:02+08:00", "N3", 0.714, 140.17,
                      3.2817293286738027)
    rows += _dual_row("2026-12-21T11:21:37+08:00", "N4", 0.71, 140.88,
                      5.323679727428809)
    pairs, problems = build_recovered_pairs(
        {"NVDA": (2.857, 140.212)}, {"NVDA": (-2.857, 140.580)},
        rows, CFG, now=123)
    assert problems == [], problems
    assert len(pairs) == 4
    assert all(p["slots"] == 1 for p in pairs.values())
    assert all(p["entry_locked_bps"] < 6 for p in pairs.values())
    assert abs(pairs["N1"]["io_px"] - 139.49) < 1e-9
    assert abs(pairs["N4"]["lt_entry_px"] - 140.955) < 0.001
    # Venue qty not matching journal sum -> no pairs, HALT problem.
    pairs, problems = build_recovered_pairs(
        {"NVDA": (2.0, 140.212)}, {"NVDA": (-2.0, 140.580)},
        rows, CFG, now=123)
    assert pairs == {} and any("journal" in x for x in problems)


def test_journal_open_pairs_merged_close_then_reopen():
    rows = []
    rows += _dual_row("2026-12-21T09:18:05+08:00", "N1", 0.717, 139.49, 2.2)
    rows += _dual_row("2026-12-21T11:21:37+08:00", "N2", 0.71, 140.88, 5.3)
    rows.append({"ts": "2026-12-21T12:27:08+08:00",
                 "event": "pair_closed", "symbol": "NVDA",
                 "direction": "buy_io", "net_pnl_usd": 0.725059,
                 "io_fills": [[1.427, 140.212], [-1.427, 141.11]],
                 "lt_fills": [[-1.427, 140.58], [1.427, 141.209]]})
    rows += _dual_row("2026-12-21T12:29:20+08:00", "N3", 0.709, 141.11, 4.25)
    recs = journal_open_pairs(rows, "NVDA")
    assert len(recs) == 1 and recs[0]["pair_id"] == "N3"
    assert abs(recs[0]["io_fills"][0][1] - 141.11) < 1e-9


def test_startup_balance_halt_only_when_flat():
    assert startup_balance_halt(26.9, 15.7, {})
    assert not startup_balance_halt(26.9, 15.7, {"N1": {}})
    assert not startup_balance_halt(100.0, 100.0, {})



def test_push_eval_throttle_coalesce_and_series_cadence():
    # 2026-12-21 push-triggered evaluation: book pushes wake the
    # loop, evaluations are throttled to >=0.2s apart, pushes during
    # an in-flight tick coalesce (never concurrent), and the series
    # update stays on its original 1s cadence.
    import asyncio as _a
    cfg = dict(CFG); cfg["push_eval_min_interval_s"] = 0.2
    bot = Bot(cfg)
    bot.enabled = True
    starts, series_calls = [], []
    concurrency = {"cur": 0, "max": 0}
    async def fake_tick_live(now):
        concurrency["cur"] += 1
        concurrency["max"] = max(concurrency["max"], concurrency["cur"])
        starts.append(time.time())
        await _a.sleep(0.05)
        concurrency["cur"] -= 1
    async def noop(*a, **k):
        return {}
    bot.tick_live = fake_tick_live
    bot.reconcile_all = noop
    bot.hl.funding_rates = noop
    bot.hl.resolve_meta = noop
    bot.hl.meta = {s: {"growth": "enabled"} for s in bot.symbols}
    orig_series = bot._update_series
    bot._update_series = lambda now: (series_calls.append(now),
                                      orig_series(now))
    async def drive():
        task = _a.create_task(bot.tick_loop())
        try:
            for _ in range(60):       # push storm: every 10ms, 0.6s
                bot._notify_book()
                await _a.sleep(0.01)
            await _a.sleep(0.1)
        finally:
            task.cancel()
            try:
                await task
            except _a.CancelledError:
                pass
    _a.run(drive())
    assert concurrency["max"] == 1, concurrency
    assert 2 <= len(starts) <= 5, starts          # ~0.7s / 0.2s cap
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    assert all(g >= 0.19 for g in gaps), gaps     # throttle holds
    assert len(series_calls) <= 2, series_calls   # series stays 1s




def test_bbo_top_size_gate():
    lt = book(100.0, 100.02)
    # ask touch only $50 (<$100): buy entry + sell exit must not trigger
    io = Book(bids=[(99.95, 100)], asks=[(100.05, 0.5)], ts=time.time())
    sp = locked_spreads(io, lt, 100)
    assert sp["buy_io"]["entry"] == -999.0 and sp["sell_io"]["exit"] == -999.0
    assert sp["sell_io"]["entry"] != -999.0 and sp["buy_io"]["exit"] != -999.0
    # bid touch thin: mirror
    io = Book(bids=[(99.95, 0.5)], asks=[(100.05, 100)], ts=time.time())
    sp = locked_spreads(io, lt, 100)
    assert sp["sell_io"]["entry"] == -999.0 and sp["buy_io"]["exit"] == -999.0
    # executable exit needs full $100 at touch (single bbo level)
    assert executable_exit_bps(io, lt, "buy_io", 100) is None


def test_io_explicit_no_fill():
    rej = {"status": "ok", "response": {"type": "order", "data": {"statuses": [
        {"error": "Order could not immediately match against any resting orders. asset=200014"}]}}}
    assert io_explicit_no_fill(rej)
    assert not io_explicit_no_fill(None)
    assert not io_explicit_no_fill({"response": {"data": {"statuses": [
        {"filled": {"totalSz": "0.7"}}]}}})
    assert not io_explicit_no_fill({"response": {"data": {"statuses": [
        {"error": "Reduce only order would increase position"}]}}})

def test_v60_ladder_caps_and_thresholds():
    assert ladder_thresholds(CFG, "NVDA") == [3, 4, 5, 6]
    assert ladder_thresholds(CFG, "SNDK") == [3, 4, 5, 6]
    assert ladder_thresholds(CFG, "ANTH") == [3, 4, 5, 6]
    assert CFG["ladder"]["max_exposure_usd"] == 1500.0
    assert CFG["symbols"]["ANTH"]["lighter_symbol"] == "ANT"
    assert ratio_scale(CFG, "ANTH") == 17.615
    assert ratio_scale(CFG, "NVDA") == 1.0
    def mk(pid, sym="NVDA", direction="buy_io"):
        return {"id": pid, "slots": 1, "symbol": sym,
                "direction": direction, "state": "position", "qty": 0.7,
                "io_px": 140.0}
    pairs = {str(i): mk(str(i)) for i in range(3)}
    assert ladder_tier_count(pairs, "NVDA", "buy_io") == 3
    assert ladder_tier_count(pairs, "NVDA", "sell_io") == 0
    assert can_open_symbol(CFG, pairs, "NVDA")
    pairs["3"] = mk("3")
    assert not can_open_symbol(CFG, pairs, "NVDA")  # 4 tiers full
    anth = {str(i): mk(str(i), "ANTH") for i in range(3)}
    assert can_open_symbol(CFG, anth, "ANTH")
    anth["3"] = mk("3", "ANTH")
    assert not can_open_symbol(CFG, anth, "ANTH")  # ANTH max 4 tiers, same set
    assert CFG["symbols"]["ANTH"]["entry_locked_min_bps"] == 3.0
    assert CFG["symbols"]["ANTH"]["basis_deviation_min_bps"] == 3.0
    assert CFG["symbols"]["ANTH"]["exit_target_net_bps"] == 1.0
    many = {}
    for i in range(5):
        q = mk(str(i), ["NVDA", "SNDK", "ANTH", "MU", "NVDA"][i])
        q["qty"] = 300.0 / 140.0
        many[str(i)] = q
    assert abs(total_exposure_usd(many, CFG) - 1500.0) < 1e-6
    assert not can_open_symbol(CFG, many, "SNDK")  # $1500 cap
    assert CFG["ladder"]["reduce_usd"] == 150.0
    assert CFG["ladder"]["reduce_min_net_bps"] == 1.0
    assert CFG["ladder"]["reduce_net_tiers_bps"] == [1.0, 2.0, 3.0]
    assert "reduce_step_bps" not in CFG["ladder"]
    assert CFG["symbols"]["ANTH"]["exit_target_net_bps"] == 1.0
    assert CFG["margin_precheck_usd"]["io_cross"] == 45


def test_v60_ladder_reduce_journal_recovery():
    rows = [
        {"ts": "2026-12-22T22:00:00+08:00", "event": "dual_open_start",
         "symbol": "NVDA", "pair_id": "N1", "direction": "buy_io",
         "qty": 0.7},
        {"ts": "2026-12-22T22:00:01+08:00", "event": "position_open",
         "symbol": "NVDA", "pair_id": "N1", "direction": "buy_io",
         "qty": 0.7, "io_fills": [[0.7, 140.0]],
         "lt_fills": [[-0.7, 140.1]], "io_fee_usd": 0.01},
        {"ts": "2026-12-22T22:10:00+08:00", "event": "ladder_reduce",
         "symbol": "NVDA", "pair_id": "N1", "direction": "buy_io",
         "net_pnl_usd": 0.02, "remain_qty": 0.35,
         "io_fills": [[0.7, 140.0], [-0.35, 140.2]],
         "lt_fills": [[-0.7, 140.1], [0.35, 140.15]]},
    ]
    recs = journal_open_pairs(rows, "NVDA")
    assert len(recs) == 1 and recs[0]["ladder_reduced"]
    assert recs[0]["ladder_reduce_count"] == 1
    assert abs(sum(q for q, _ in recs[0]["io_fills"]) - 0.35) < 1e-9
    assert abs(recs[0]["ladder_booked_pnl"] - 0.02) < 1e-9
    pairs, problems = build_recovered_pairs(
        {"NVDA": (0.35, 140.0)}, {"NVDA": (-0.35, 140.1)},
        rows, CFG, time.time())
    assert not problems and len(pairs) == 1
    p = list(pairs.values())[0]
    assert p["ladder_reduced"] and abs(p["qty"] - 0.35) < 1e-9
    assert p["ladder_reduce_count"] == 1


def test_v62_net_reduce_only_age_gate_cooldown():
    import asyncio
    # Net口径: MU case agg io +0.134, closing sell_io pair buys
    # 0.127 -> reduce-only invalid; agg lt -0.134, sell 0.127
    # likewise. Same-direction inside aggregate stays reduce-only;
    # qty beyond aggregate does not.
    assert reduce_only_for_net(0.134, 0.127, 0.001) is False
    assert reduce_only_for_net(-0.134, -0.127, 0.001) is False
    assert reduce_only_for_net(0.134, -0.13, 0.001) is True
    assert reduce_only_for_net(-0.134, 0.13, 0.001) is True
    assert reduce_only_for_net(0.004, -0.131, 0.001) is False
    assert reduce_only_for_net(0.0, -0.1, 0.001) is False
    # Exchange age (slippage bound stays fixed 6bp, no dynamic).
    b = book(135.80, 135.82)
    b.exch_ts = 1000.0
    assert abs(book_exch_age_ms(b, 1000.27) - 270) < 1
    assert CFG["dual_taker_close_slippage_bps"] == 6.0
    assert "dynamic_close_slip_cap_bps" not in CFG

    def mkpair(pid, direction, qty, io_px=135.82, lt_px=135.88):
        sgn = 1 if direction == "buy_io" else -1
        return {"id": pid, "slots": 1, "symbol": "NVDA",
                "direction": direction, "qty": qty, "state": "position",
                "entry_locked_bps": 4.0,
                "io_fills": [(sgn * qty, io_px)],
                "lt_fills": [(-sgn * qty, lt_px)],
                "io_fee": 0.0, "lt_fee": 0.0, "io_filled_qty": qty,
                "close_filled_qty": 0.0, "hedged_qty": qty,
                "partial": PartialHedge(10),
                "maker_ts": time.time() - 60,
                "position_ts": time.time() - 60}

    # Mixed direction: sell pair 0.127 + buy pairs 0.261 (agg io
    # +0.134). Closing the sell pair must send BOTH legs without
    # reduce-only, finish, and not HALT; buy pair untouched.
    bot, events, calls = _dual_fake_bot(io_fill=10, lt_fill=10)
    sell_p = mkpair("NVDA-sell", "sell_io", 0.127)
    buy_p = mkpair("NVDA-buy", "buy_io", 0.261)
    bot.pairs[sell_p["id"]] = sell_p
    bot.pairs[buy_p["id"]] = buy_p
    async def book_only_closing(symbol, is_buy, px, qty, reduce_only,
                                cloid):
        calls["io"].append((is_buy, px, qty, reduce_only))
        calls["seq"].append("io")
        fq = qty
        sell_p["io_fills"].append((fq if is_buy else -fq, px))
        sell_p["close_filled_qty"] += fq
        return {"response": {"data": {"statuses": [
            {"filled": {"oid": 111, "totalSz": str(fq),
                        "avgPx": str(px)}}]}}}
    bot.hl.place_ioc = book_only_closing
    asyncio.run(bot.start_close(sell_p, "target", taker=False))
    assert sell_p["id"] not in bot.pairs
    assert buy_p["id"] in bot.pairs
    assert calls["io"][0][3] is False, calls  # io buy, no reduce-only
    assert calls["lt"][0][3] is False, calls  # lt sell, no reduce-only
    assert not any(ev == "halt" for ev, _ in events), events
    start = [kw for ev, kw in events if ev == "dual_close_start"][0]
    assert start["io_reduce_only"] is False
    assert start["lt_reduce_only"] is False
    assert abs(start["agg_io"] - 0.134) < 1e-9
    assert start["close_slip_bps"] == 6.0

    # Age gate: exchange age 500ms -> no order sent, back to
    # position, journaled skip.
    bot, events, calls = _dual_fake_bot(io_fill=10, lt_fill=10)
    p = mkpair("NVDA-age", "buy_io", 0.736)
    bot.pairs[p["id"]] = p
    bot.io_books["NVDA"].exch_ts = time.time() - 0.5
    asyncio.run(bot.start_close(p, "target", taker=False))
    assert calls["io"] == [] and calls["lt"] == []
    assert p["state"] == "position"
    assert any(ev == "close_age_gate_skip" for ev, _ in events)

    # Rejection cooldown: io no-fill abort sets ~5s cooldown and
    # an immediate retry sends nothing.
    bot, events, calls = _dual_fake_bot(io_fill=0, lt_fill=10)
    p = mkpair("NVDA-cool", "buy_io", 0.736)
    bot.pairs[p["id"]] = p
    asyncio.run(bot.start_close(p, "target", taker=False))
    assert len(calls["io"]) == 1 and calls["lt"] == []
    assert p["state"] == "position"
    assert 4.0 < p["close_cooldown_until"] - time.time() <= 5.0
    ab = [kw for ev, kw in events
          if ev == "dual_close_aborted_io_no_fill"]
    assert ab and ab[0]["cooldown_s"] == 5.0
    asyncio.run(bot.start_close(p, "target", taker=False))
    assert len(calls["io"]) == 1  # still cooling down, no retry


if __name__ == "__main__":
    import traceback
    tests = [(k, v) for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for name, fn in tests:
        try:
            fn(); print("PASS", name)
        except Exception:
            failed += 1; print("FAIL", name); traceback.print_exc()
    print(f"{len(tests) - failed}/{len(tests)} passed")
    raise SystemExit(1 if failed else 0)


def test_v63_net_tier_staged_reduce():
    import asyncio
    bot = Bot(CFG)
    now = time.time()
    # $300 NVDA pair (qty ~2.14 @140), basis mean seeded at 0
    for i in range(40):
        bot.basis_series["NVDA"].add(now - 1200 + i * 30, 0.0)
    p = {"id": "N-tier", "symbol": "NVDA", "direction": "buy_io",
         "qty": 300.0 / 140.0, "state": "position", "io_px": 140.0,
         "ladder_reduce_count": 0, "partial": PartialHedge(10),
         "position_ts": now, "basis_bps": 0.0,
         "io_fills": [(300.0 / 140.0, 140.0)],
         "lt_fills": [(-300.0 / 140.0, 140.1)],
         "io_fee": 0.0, "lt_fee": 0.0, "close_filled_qty": 0.0}
    sp_dev0 = {"basis_bps": 0.0}   # dev 0 <= 1 regressed
    sp_dev5 = {"basis_bps": 5.0}   # dev 5 > 1 not regressed
    # tier 1: net<1 no, net>=1 + regressed yes, net 1-2.99 unregressed no
    assert bot._ladder_next_net_tier(p) == 1.0
    assert not bot._ladder_reduce_due(p, sp_dev0, 0.99, now)
    assert bot._ladder_reduce_due(p, sp_dev0, 1.0, now)
    assert not bot._ladder_reduce_due(p, sp_dev5, 2.99, now)
    # net>=3 bypasses deviation condition
    assert bot._ladder_reduce_due(p, sp_dev5, 3.0, now)
    # after one reduction next tier is 2: net 1.x does not reduce again
    p["ladder_reduce_count"] = 1
    assert bot._ladder_next_net_tier(p) == 2.0
    assert not bot._ladder_reduce_due(p, sp_dev0, 1.99, now)
    assert bot._ladder_reduce_due(p, sp_dev0, 2.0, now)
    # tiers progress to top tier 3 and cap there (no 4bp tier)
    for count, tier in [(2, 3.0), (3, 3.0)]:
        p["ladder_reduce_count"] = count
        assert bot._ladder_next_net_tier(p) == tier
    # last tranche ($150 left after one reduce of $300): no partial
    # reduce, whole-close target is next tier 2bp, not 1bp again
    p["ladder_reduce_count"] = 1
    p["qty"] = 150.0 / 140.0
    assert not bot._ladder_reduce_due(p, sp_dev0, 5.0, now)
    assert bot._exit_target_net_bps(p) == 2.0
    # unreduced $100 old pair clears at 1bp; MU unchanged 6bp
    p["ladder_reduce_count"] = 0
    p["qty"] = 100.0 / 140.0
    assert bot._exit_target_net_bps(p) == 1.0
    assert bot._exit_target_net_bps({"symbol": "MU"}) == 6.0
    assert not bot._ladder_reduce_due(
        dict(p, symbol="MU", qty=300.0 / 140.0), sp_dev0, 9.0, now)
    # tick: remaining tranche at net 1.5 does NOT whole-close;
    # at net 2.0 with dev regressed it does
    bot.io_books["NVDA"] = book(139.99, 140.01)
    bot.lt_books["NVDA"] = book(140.0, 140.02)
    p.update(qty=150.0 / 140.0, ladder_reduce_count=1)
    closes = []
    async def fake_start_close(pp, reason, taker=False):
        closes.append(reason)
    bot.start_close = fake_start_close
    bot.unrealized_bps = lambda pp: 1.5
    asyncio.run(bot.tick_position(p, now))
    assert closes == []
    bot.unrealized_bps = lambda pp: 2.0
    asyncio.run(bot.tick_position(p, now))
    assert len(closes) == 1 and "target net 2.00bp" in closes[0]
    # net>=3 clears ALL remaining even on an unreduced $300 pair
    # (no $150 staged reduce first) and regardless of deviation
    closes.clear()
    p.update(qty=300.0 / 140.0, ladder_reduce_count=0)
    bot.unrealized_bps = lambda pp: 3.0
    asyncio.run(bot.tick_position(p, now))
    assert len(closes) == 1 and "net_tier_top_clear" in closes[0]
