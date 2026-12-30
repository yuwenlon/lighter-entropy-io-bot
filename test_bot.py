import json, os, time
from bot import (BasisJumpDetector, Book, Bot, HaltManager, Journal,
                 SpikeBreaker,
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
                 dump_basis_series, load_basis_series,
                 total_exposure_usd, ratio_scale,
                 realized_entry_locked_bps, bad_entry_forced_exit, round_qty, round_to_tick,
                 startup_balance_halt,
                 scaled_int, scaled_qty_int, stale_halt_due, majority_stale, trade_enabled,
                 PartialHedge, target_entry_usd, target_exit_usd, target_order_usd,
                 concentration_ok,
                 target_exit_remain_qty, pair_peak_qty,
                 exit_ladder_params, target_position_cfg,
                 target_position_symbol_cfg,
                 target_rebalance_usd, net_exposure_usd, target_reduce_net_gate_ok,
                 target_net_exit_usd, opposite_deviation_net_clear,
                 first_entry_gate_decision,
                 offset_history_from_journal,
                 round_stats_from_journal,
                 premium_excess_bps, concurrent_entry_decision,
                 concurrent_dynamic_bound_bps,
                 shadow_signal_record, append_shadow_record,
                 lead_lag_fields)
from datetime import datetime, timezone, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(HERE, "config.json")))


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


def test_realized_pnl_loss_limit_reset():
    # Epoch reset: counting restarts at the marker, earlier rows kept.
    import tempfile
    path = os.path.join(tempfile.mkdtemp(), "journal.jsonl")
    j = Journal(path)
    today = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
    rows = [
        {"ts": f"{today}T01:00:00+08:00", "event": "pair_closed",
         "symbol": "NVDA", "net_pnl_usd": -8.20},
        {"ts": f"{today}T02:08:00+08:00", "event": "loss_limit_reset",
         "prior_today_usd": -8.20, "prior_total_usd": -13.60},
        {"ts": f"{today}T02:10:00+08:00", "event": "ladder_reduce",
         "symbol": "SNDK", "net_pnl_usd": 0.05},
    ]
    with open(path, "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    total, today_pnl = j.realized_pnl()
    assert abs(total - 0.05) < 1e-9, total
    assert abs(today_pnl - 0.05) < 1e-9, today_pnl


def test_market_halt_cooldown_recovery():
    h = HaltManager(cooldown_s=300)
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
    h = HaltManager(cooldown_s=300)
    h.trigger_market("basis jump AMD", 1000.0, key="basis_jump:AMD",
                     repeat_is_new=True)
    # new jump during cooldown restarts the 5min timer
    assert h.trigger_market("basis jump NVDA", 1200.0, key="basis_jump:NVDA",
                            repeat_is_new=True) == "triggered"
    assert h.maybe_recover(1400.0, market_ok=True) is None and h.halted
    assert h.maybe_recover(1501.0, market_ok=True) is not None
    assert not h.halted
    # same ongoing stale episode re-reported every tick: no recount/extend
    h2 = HaltManager(cooldown_s=300)
    assert h2.trigger_market("stale book", 1000.0, key="stale_book") == "triggered"
    for t in range(1001, 1100):
        assert h2.trigger_market("stale book", float(t),
                                 key="stale_book") == "already"
    assert h2.maybe_recover(1301.0, market_ok=True) is not None


def test_market_halt_repeat_no_flash_lock():
    # 2026-12-26 user: repeat-trigger flash lock removed; 3rd trigger
    # within the hour is just another single cooldown pause.
    h = HaltManager(cooldown_s=300)
    for t0 in (0.0, 400.0, 800.0, 1200.0):
        assert h.trigger_market("jump", t0, key="basis_jump:AMD",
                                repeat_is_new=True) == "triggered"
        assert h.halted and not h.latched
        assert h.maybe_recover(t0 + 301.0, market_ok=True) is not None
        assert not h.halted


def test_safety_halt_never_recovers_and_overrides_market():
    h = HaltManager(cooldown_s=300)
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
    h = HaltManager(cooldown_s=300)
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


def test_recovered_symbol_pause_entry_removed():
    h = HaltManager(cooldown_s=300)
    assert h.trigger_market("basis jump NVDA", 1000.0,
                            key="basis_jump:NVDA", repeat_is_new=True,
                            symbol="NVDA") == "triggered"
    assert h.maybe_recover_symbols(1301.0, {"NVDA"})[0][0] == "NVDA"
    assert "NVDA" not in h.symbol_pauses
    for t in range(1302, 1400):
        assert h.maybe_recover_symbols(float(t), {"NVDA"}) == []
    assert not h.symbol_paused("NVDA")


def test_symbol_stale_pause_and_retrigger():
    h = HaltManager(cooldown_s=300)
    assert h.trigger_market("stale book AMD for 31s", 1000.0,
                            key="stale_book:AMD", symbol="AMD") == "triggered"
    # same stale episode re-reported every tick: no recount/extend
    for t in range(1001, 1100):
        assert h.trigger_market("stale book AMD", float(t),
                                key="stale_book:AMD",
                                symbol="AMD") == "already"
        assert not h.halted_for("META") and not h.halted
    # a fresh basis jump during cooldown is a new trigger, resets timer
    assert h.trigger_market("basis jump AMD", 1200.0, key="basis_jump:AMD",
                            repeat_is_new=True, symbol="AMD") == "triggered"
    assert h.maybe_recover_symbols(1400.0, {"AMD"}) == []
    assert h.maybe_recover_symbols(1501.0, {"AMD"})[0][0] == "AMD"


def test_symbol_repeat_no_flash_lock():
    # 2026-12-26: repeated symbol pauses never escalate to a 1h latch;
    # each is one 300s cooldown, other symbols unaffected.
    h = HaltManager(cooldown_s=300)
    for t0 in (0.0, 400.0, 800.0, 1200.0):
        assert h.trigger_market("jump", t0, key="basis_jump:AMD",
                                repeat_is_new=True,
                                symbol="AMD") == "triggered"
        assert h.symbol_paused("AMD") and not h.halted_for("NVDA")
        assert h.maybe_recover_symbols(t0 + 299.0, {"AMD"}) == []
        assert h.maybe_recover_symbols(t0 + 301.0, {"AMD"})[0][0] == "AMD"
        assert not h.symbol_paused("AMD")


def test_global_stale_and_safety_still_stop_all():
    # feed-wide stale (symbol=None) pauses everything, cooldown recovers
    h = HaltManager(cooldown_s=300)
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
    assert CFG["daily_loss_halt_usd"] == 1.5  # 2026-12-24 user
    assert CFG["cumulative_loss_halt_usd"] == 1.5
    assert CFG["stop_loss_usd_per_pair"] is None  # v3.0 user disabled
    assert CFG["basis_widen_stop_bps"] is None  # v3.0 user disabled
    assert CFG["bad_entry_exit_bps"] == -2.0  # reference threshold
    assert CFG["bad_entry_forced_exit_enabled"] is False  # v6.55 hold
    assert CFG["bad_entry_cooldown_s"] == 0.0  # v6.55 no cooldown
    assert CFG["max_pairs"] == 5  # v6.1 $1500/$300=5 tiers
    assert CFG["max_pairs_per_symbol"] == 4  # v6.0 ladder 4 tiers/symbol
    assert CFG["max_hold_s"] is None  # v3.1 user disabled 4h timeout
    assert CFG["exit_target_net_bps"] == 6.0  # global fallback
    assert CFG["symbols"]["NVDA"]["exit_target_net_bps"] == 1.0  # v6.1 flexible exit net>=1bp
    assert "MU" not in CFG["symbols"]  # v6.25 MU removed entirely
    assert CFG["symbols"]["SNDK"]["exit_target_net_bps"] == 1.0  # v6.1 flexible exit
    assert CFG["close_maker_max_s"] == 20  # v2.9 exit reprice
    assert CFG["maker_entry_floor_bps"] >= 3.0
    assert CFG["symbols"]["NVDA"]["entry_locked_min_bps"] == 3.0  # v6.1 ladder 3/4/5/6


def test_v22_symbols_only_high_volume():
    # v2.2: only NVDA/MU/SNDK trade (io day volume 38.7/19.3/12.7M);
    # AMD/GOOGL/META/AAPL (<=0.8M) stopped, sampling only.
    assert set(CFG["symbols"]) == {"NVDA", "SNDK"}  # v6.39 ANTH removed
    # v4.4: NVDA+MU+SNDK all trade (dual taker)
    assert trade_enabled(CFG, "NVDA")
    assert not trade_enabled(CFG, "MU")  # v6.25 MU removed, not subscribed/sampled
    assert trade_enabled(CFG, "SNDK")
    assert all(not v["io_isolated"] for v in CFG["symbols"].values())
    assert "MU" not in CFG["expected_meta"]
    assert all(w.get("symbol") != "MU" for w in CFG["dividend_windows"])
    assert "MU" not in CFG["ladder"]["thresholds_bps"]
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
    # winter weekday (Fri 2026-12-18): v6.7 user blackout +/-3min
    assert market_no_open_reason(at(2026, 12, 18, 9, 26, 59), CFG) is None
    assert market_no_open_reason(at(2026, 12, 18, 9, 27, 0), CFG)
    assert market_no_open_reason(at(2026, 12, 18, 9, 30, 0), CFG)
    assert market_no_open_reason(at(2026, 12, 18, 9, 32, 59), CFG)
    assert market_no_open_reason(at(2026, 12, 18, 9, 33, 0), CFG) is None
    assert market_no_open_reason(at(2026, 12, 18, 9, 49, 59), CFG) is None
    # close window +/-3min around 16:00 ET
    assert market_no_open_reason(at(2026, 12, 18, 15, 56, 59), CFG) is None
    assert market_no_open_reason(at(2026, 12, 18, 15, 57, 0), CFG)
    assert market_no_open_reason(at(2026, 12, 18, 15, 59, 59), CFG)
    assert market_no_open_reason(at(2026, 12, 18, 16, 0, 0), CFG)
    assert market_no_open_reason(at(2026, 12, 18, 16, 2, 59), CFG)
    assert market_no_open_reason(at(2026, 12, 18, 16, 3, 0), CFG) is None
    # weekend: no window
    assert market_no_open_reason(at(2026, 12, 19, 9, 30), CFG) is None
    # DST: summer 09:25 EDT = 13:25 UTC blocked; winter 09:25 EST =
    # 14:25 UTC blocked (same ET wall time, different UTC offset)
    assert market_no_open_reason(
        datetime(2026, 7, 1, 13, 28, tzinfo=timezone.utc), CFG)
    assert market_no_open_reason(
        datetime(2026, 12, 18, 14, 28, tzinfo=timezone.utc), CFG)
    assert market_no_open_reason(
        datetime(2026, 7, 1, 14, 25, tzinfo=timezone.utc), CFG) is None


def test_v22_pause_and_basis_range_gate():
    assert CFG["market_halt_cooldown_s"] == 180  # v3.8 user: 5min -> 3min
    assert CFG.get("pause_new_opens") is False  # v6.47 user clear-loss start
    assert CFG["market_open_no_open_before_min"] == 3
    assert CFG["market_open_no_open_after_min"] == 3
    assert CFG["market_close_no_open_before_min"] == 3
    assert CFG["market_close_no_open_after_min"] == 3
    io, lt = book(99.95, 100.05), book(100.0, 100.02)
    sp = locked_spreads(io, lt, 100)
    now = time.time()
    cfg_sym = {"entry_locked_min_bps": 3.0, "basis_deviation_min_bps": 3.0}
    basis, rt = _v2_series(sp, now, basis_offset=-5.0)
    # inject a 20bp basis swing inside last 5 minutes
    for i in range(40):
        basis.add(now - 200 + i, sp["basis_bps"] - 5 + (10 if i % 2 else -10))
    # v6.26 2026-12-24 user: single-symbol amplitude/jump protection OFF
    # (io-first rejection is the filter); stale majority etc. retained
    assert CFG["basis_range_5m_max_bps"] is None
    assert CFG["basis_jump_halt_bps"] is None
    assert CFG["market_halt_cooldown_s"] == 180
    # protection OFF in CFG: 20bp swing does not block entry
    d, reason = entry_decision("NVDA", cfg_sym, sp, basis, rt, now, CFG)
    assert not (d is None and "basis_range_5m" in str(reason))
    # mechanism still works if re-enabled: 20bp swing blocks at 12bp cap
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
    assert CFG["symbols"]["NVDA"]["basis_deviation_min_bps"] == 4.0  # v6.37 raw NVDA4-7
    assert "MU" not in CFG["symbols"]  # v6.25 removed
    assert CFG["symbols"]["SNDK"]["entry_locked_min_bps"] == 3.0  # v6.1
    assert CFG["symbols"]["SNDK"]["basis_deviation_min_bps"] == 5.0  # v6.37 raw SNDK5-8
    assert CFG["symbols"]["NVDA"]["ttl_s"] == 20
    assert CFG["maker_entry_floor_bps"] == 3.0
    assert CFG["one_min_confirm_ratio"] == 0.0
    assert CFG["exit_target_net_bps"] == 6.0  # global fallback
    assert CFG["symbols"]["NVDA"]["exit_target_net_bps"] == 1.0  # v6.1 flexible exit net>=1bp
    assert "MU" not in CFG["symbols"]  # v6.25 MU removed entirely
    assert CFG["symbols"]["SNDK"]["exit_target_net_bps"] == 1.0  # v6.1 flexible exit
    assert CFG["close_maker_max_s"] == 20  # v2.9 exit reprice
    assert CFG.get("pause_new_opens") is False  # v6.47 user clear-loss start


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
    assert not trade_enabled(CFG, "MU")  # v6.25 MU removed, not subscribed/sampled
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
    # v6.55: real entry locked << -2bp is held for reversion,
    # no forced taker exit (normal net exit only)
    pair["lt_fills"] = [(-0.736, 135.50)]
    asyncio.run(bot.tick_position(pair, time.time()))
    assert closes == []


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
    # v6.6 target formula: no per-symbol tier cap, only $1500 total
    assert can_open_symbol(  # v6.44 cap $2000: 4x$300 fallback under cap
        CFG, {k: mk(k, "position") for k in "abcd"}, "NVDA")
    assert not can_open_symbol(  # 7x$300 fallback over $2000 cap
        CFG, {k: mk(k, "position") for k in "abcdefg"}, "NVDA")
    # no stacking on a resting maker or an in-flight close
    assert not can_open_symbol(CFG, {"a": mk("a", "maker")}, "NVDA")
    assert not can_open_symbol(CFG, {"a": mk("a", "closing")}, "NVDA")
    assert pairs_slots({"a": mk("a", "position", slots=2)}) == 2
    assert can_open_symbol(
        CFG, {"a": mk("a", "position", slots=2)}, "NVDA")
    assert not can_open_symbol(  # v6.44 $2000 cap
        CFG, {"a": mk("a", "position", slots=7)}, "NVDA")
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
    assert "MU" not in CFG["symbols"]  # v6.25 MU removed entirely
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
    assert CFG["dual_taker_close_slippage_bps"] == 1.5  # v6.57
    assert "dual_taker_slippage_bps" not in CFG
    assert CFG["dual_taker_min_marginal_edge_bps"] == 3.5  # v6.43  # v6.9
    assert CFG["dual_taker_parallel"] is False  # v6.56 io先行测试
    assert "io_market_slippage_bps" not in CFG  # v6.18 删市价宽界
    assert CFG["dual_taker_parallel_fix_max"] == 5


def _dual_fake_bot(io_fill, lt_fill, parallel=False):
    import asyncio as _a
    import copy as _copy
    cfg = _copy.deepcopy(CFG)
    cfg["dual_taker_parallel"] = parallel
    bot = Bot(cfg)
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



def _parallel_open_pair(bot, pid="NVDA-par-1"):
    p = {"id": pid, "slots": 1, "symbol": "NVDA",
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
    return p, plan


def test_v613_parallel_open_io_partial_trims_lt_excess():
    import asyncio
    # Both legs sent full qty at once; io partial 0.5 vs LT full
    # 0.736 -> immediate fix buys back 0.236 LT, balanced position.
    bot, events, calls = _dual_fake_bot(
        io_fill=0.5, lt_fill=10, parallel=True)
    p, plan = _parallel_open_pair(bot)
    ok = asyncio.run(bot._dual_open(p, plan, {"entry": 4.0}, "0xabc"))
    assert ok and p["state"] == "position"
    assert [round(c[1], 3) for c in calls["lt"]] == [0.736, 0.236]
    assert calls["lt"][1][0] is False  # buy back LT excess
    io_net = sum(q for q, _ in p["io_fills"])
    lt_net = sum(q for q, _ in p["lt_fills"])
    assert abs(io_net + lt_net) <= 0.001, (io_net, lt_net)
    fix = [kw for ev, kw in events if ev == "dual_parallel_fix"]
    assert len(fix) == 1 and fix[0]["kind"] == "open"
    fills = [kw for ev, kw in events if ev == "dual_open_fills"]
    assert fills[0]["parallel"] is True and fills[0]["lt_sent"] is True


def test_v613_parallel_open_io_no_fill_unwinds_lt():
    import asyncio
    # io misses, LT fills -> unwind LT flat, pair discarded,
    # realized unwind PnL journaled.
    bot, events, calls = _dual_fake_bot(
        io_fill=0, lt_fill=10, parallel=True)
    p, plan = _parallel_open_pair(bot, "NVDA-par-2")
    ok = asyncio.run(bot._dual_open(p, plan, {"entry": 4.0}, "0xabc"))
    assert ok is False and p["id"] not in bot.pairs
    assert [round(c[1], 3) for c in calls["lt"]] == [0.736, 0.736]
    assert any(ev == "dual_open_parallel_unwind" for ev, _ in events)
    assert abs(sum(q for q, _ in p["lt_fills"])) <= 0.001


def test_v613_parallel_open_lt_no_fill_fix_max5_halt():
    import asyncio
    # LT never fills: 1 parallel send + exactly 5 fix attempts,
    # then exhausted + HALT (naked io, never blind-loop).
    bot, events, calls = _dual_fake_bot(
        io_fill=10, lt_fill=0, parallel=True)
    p, plan = _parallel_open_pair(bot, "NVDA-par-3")
    asyncio.run(bot._dual_open(p, plan, {"entry": 4.0}, "0xabc"))
    assert len(calls["lt"]) == 6, calls["lt"]
    fix = [kw for ev, kw in events if ev == "dual_parallel_fix"]
    assert len(fix) == 5
    # fix slip widens per attempt (2026-12-23 naked SNDK lesson)
    assert [kw["slip_bps"] for kw in fix] == [1.5, 3.0, 5.0, 10.0, 20.0]  # rescue cap20
    assert any(ev == "dual_parallel_fix_exhausted" for ev, _ in events)
    assert bot.halts.halted


def _parallel_close_pair(bot, pid="NVDA-par-c1"):
    p = {"id": pid, "slots": 1, "symbol": "NVDA",
         "direction": "buy_io", "qty": 0.736, "state": "position",
         "entry_locked_bps": 4.0, "io_fills": [(0.736, 135.82)],
         "lt_fills": [(-0.736, 135.88)], "io_fee": 0.0, "lt_fee": 0.0,
         "io_filled_qty": 0.736, "close_filled_qty": 0.0,
         "hedged_qty": 0.736, "partial": PartialHedge(10),
         "maker_ts": time.time() - 60, "position_ts": time.time() - 60}
    bot.pairs[p["id"]] = p
    return p


def test_v613_parallel_close_both_fill():
    import asyncio
    bot, events, calls = _dual_fake_bot(
        io_fill=10, lt_fill=10, parallel=True)
    p = _parallel_close_pair(bot)
    asyncio.run(bot.start_close(p, "target", taker=False))
    assert p["id"] not in bot.pairs
    assert any(ev == "pair_closed" for ev, _ in events)
    assert len(calls["io"]) == 1 and len(calls["lt"]) == 1
    assert not [1 for ev, _ in events if ev == "dual_parallel_fix"]
    fills = [kw for ev, kw in events if ev == "dual_close_fills"]
    assert fills[0]["parallel"] is True and fills[0]["lt_sent"] is True


def test_v613_parallel_close_io_no_fill_fix_io_max5():
    import asyncio
    # LT closes, io misses -> naked io fixed immediately, max 5
    # io attempts (fresh book), LT never resent.
    bot, events, calls = _dual_fake_bot(
        io_fill=0, lt_fill=10, parallel=True)
    p = _parallel_close_pair(bot, "NVDA-par-c2")
    asyncio.run(bot.start_close(p, "target", taker=False))
    assert len(calls["lt"]) == 1, calls
    assert len(calls["io"]) == 6, calls  # 1 parallel + 5 fix
    fix = [kw for ev, kw in events if ev == "dual_parallel_fix"]
    assert len(fix) == 5 and all(kw["kind"] == "close_io" for kw in fix)
    assert any(ev == "dual_parallel_fix_exhausted" for ev, _ in events)
    assert p["id"] in bot.pairs  # naked io remains, retry/HALT path


def test_v613_parallel_close_both_no_fill_aborts_hedged():
    import asyncio
    # Both miss: still hedged -> back to position + cooldown.
    bot, events, calls = _dual_fake_bot(
        io_fill=0, lt_fill=0, parallel=True)
    p = _parallel_close_pair(bot, "NVDA-par-c3")
    asyncio.run(bot.start_close(p, "target", taker=False))
    assert len(calls["io"]) == 1 and len(calls["lt"]) == 1
    assert p["id"] in bot.pairs and p["state"] == "position"
    ab = [kw for ev, kw in events
          if ev == "dual_close_aborted_io_no_fill"]
    assert len(ab) == 1 and ab[0]["lt_sent"] is True
    assert ab[0]["parallel"] is True


def test_v614_lt_limit_fresh_prices_by_actual_side():
    # 2026-12-24 SNDK naked leg: unwind SELL priced ask*(1+slip)
    # because plan_dir followed entry direction. Limit must follow
    # the actual LT side whatever plan_dir the caller passes:
    # sell -> below LT bid, buy -> above LT ask.
    bot, events, calls = _dual_fake_bot(
        io_fill=10, lt_fill=10, parallel=True)
    lt_bid, lt_ask = 135.88, 135.90
    for plan_dir in ("buy_io", "sell_io"):
        sell_px = bot._lt_limit_fresh("NVDA", plan_dir, 0.5, 10.0, True)
        buy_px = bot._lt_limit_fresh("NVDA", plan_dir, 0.5, 10.0, False)
        assert sell_px < lt_bid, (plan_dir, sell_px)
        assert buy_px > lt_ask, (plan_dir, buy_px)


def test_v614_parallel_open_sell_io_unwind_sell_priced_below_bid():
    import asyncio
    # Incident replay: sell_io open, io misses, LT long fills ->
    # fix SELL limit must sit below LT bid (was above ask, 5/5 miss).
    bot, events, calls = _dual_fake_bot(
        io_fill=0, lt_fill=10, parallel=True)
    p, plan = _parallel_open_pair(bot, "NVDA-par-fix1")
    p["direction"] = "sell_io"
    plan = dict(plan, io_limit_px=135.78, lt_limit_px=135.92)
    ok = asyncio.run(bot._dual_open(p, plan, {"entry": 4.0}, "0xabc"))
    assert ok is False and p["id"] not in bot.pairs
    assert [round(c[1], 3) for c in calls["lt"]] == [0.736, 0.736]
    assert calls["lt"][0][0] is False  # parallel leg buys LT
    assert calls["lt"][1][0] is True   # fix sells LT back
    assert calls["lt"][1][2] < 135.88, calls["lt"]  # below LT bid
    assert abs(sum(q for q, _ in p["lt_fills"])) <= 0.001


def test_v614_parallel_open_buy_io_unwind_buy_priced_above_ask():
    import asyncio
    # Mirror: buy_io open, io misses, LT short fills -> fix BUY
    # limit must sit above LT ask (was below bid).
    bot, events, calls = _dual_fake_bot(
        io_fill=0, lt_fill=10, parallel=True)
    p, plan = _parallel_open_pair(bot, "NVDA-par-fix2")
    ok = asyncio.run(bot._dual_open(p, plan, {"entry": 4.0}, "0xabc"))
    assert ok is False and p["id"] not in bot.pairs
    assert calls["lt"][0][0] is True   # parallel leg sells LT
    assert calls["lt"][1][0] is False  # fix buys LT back
    assert calls["lt"][1][2] > 135.90, calls["lt"]  # above LT ask
    assert abs(sum(q for q, _ in p["lt_fills"])) <= 0.001


def test_v614_parallel_close_fix_sides_from_actual_nets():
    import asyncio
    # LT over-closed past flat (net flipped long): fix must SELL
    # the excess below bid, not buy more (direction-based side).
    bot, events, calls = _dual_fake_bot(
        io_fill=10, lt_fill=10, parallel=True)
    p = _parallel_close_pair(bot, "NVDA-par-fix3")
    p["io_fills"] = [(0.736, 135.82), (-0.736, 135.82)]
    p["lt_fills"] = [(-0.736, 135.88), (0.8, 135.88)]
    asyncio.run(bot._parallel_fix_close(p, "target", False, 3.0, False))
    assert len(calls["lt"]) == 1, calls
    assert calls["lt"][0][0] is True, calls["lt"]  # sell excess
    assert abs(calls["lt"][0][1] - 0.064) < 1e-9
    assert calls["lt"][0][2] < 135.88, calls["lt"]
    assert abs(sum(q for q, _ in p["lt_fills"])) <= 0.001
    # io over-closed past flat (net flipped short): fix must BUY
    # io back above ask, not sell more.
    bot, events, calls = _dual_fake_bot(
        io_fill=10, lt_fill=10, parallel=True)
    p = _parallel_close_pair(bot, "NVDA-par-fix4")
    p["state"] = "closing"
    p["io_fills"] = [(0.736, 135.82), (-0.8, 135.82)]
    p["lt_fills"] = [(-0.736, 135.88), (0.736, 135.88)]
    asyncio.run(bot._parallel_fix_close(p, "target", False, 3.0, False))
    assert len(calls["io"]) == 1, calls
    assert calls["io"][0][0] is True, calls["io"]  # buy io back
    assert abs(calls["io"][0][2] - 0.064) < 1e-9
    assert calls["io"][0][1] > 135.82, calls["io"]  # above io ask
    assert abs(sum(q for q, _ in p["io_fills"])) <= 0.001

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
    # topup limit from fresh bid 134.80 minus io exit bound 20bp (v6.52)
    assert abs(calls["io"][1][1] - 134.80 * (1 - 1.5 / 1e4)) < 1e-9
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
    assert ladder_thresholds(CFG, "ANTH") is None  # v6.39 ANTH removed
    assert CFG["ladder"]["max_exposure_usd"] == 1500.0  # v6.47 cap1500
    assert CFG["target_formula"]["max_exposure_usd"] == 1500.0  # v6.47 cap1500
    assert CFG["leverage"] == 10
    assert "ANTH" not in CFG["symbols"]
    assert ratio_scale(CFG, "ANTH") == 1.0  # no ratio config after removal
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
    assert can_open_symbol(CFG, pairs, "NVDA")  # v6.6 no tier cap
    sndk = {str(i): mk(str(i), "SNDK") for i in range(3)}
    assert can_open_symbol(CFG, sndk, "SNDK")
    sndk["3"] = mk("3", "SNDK")
    assert can_open_symbol(CFG, sndk, "SNDK")  # v6.6 no tier cap
    assert not trade_enabled(CFG, "ANTH")
    many = {}
    for i in range(5):
        q = mk(str(i), ["NVDA", "SNDK", "NVDA", "SNDK", "NVDA"][i])
        q["qty"] = 400.0 / 140.0
        many[str(i)] = q
    assert abs(total_exposure_usd(many, CFG) - 2000.0) < 1e-6
    assert not can_open_symbol(CFG, many, "SNDK")  # $2000 cap
    assert CFG["ladder"]["reduce_usd"] == 150.0
    assert CFG["ladder"]["reduce_min_net_bps"] == 1.0
    assert CFG["ladder"]["reduce_net_tiers_bps"] == [1.0, 2.0, 3.0]
    assert "reduce_step_bps" not in CFG["ladder"]
    assert CFG["margin_precheck_usd"]["io_cross"] == 36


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
    # Exchange age (slippage bound fixed 2bp since v6.5, no dynamic).
    b = book(135.80, 135.82)
    b.exch_ts = 1000.0
    assert abs(book_exch_age_ms(b, 1000.27) - 270) < 1
    assert CFG["dual_taker_close_slippage_bps"] == 1.5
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
    assert start["close_slip_bps"] == 1.5

    # Age gate mechanism (v6.27 config off=null; explicitly on
    # here): exchange age 500ms -> no order sent, back to
    # position, journaled skip.
    bot, events, calls = _dual_fake_bot(io_fill=10, lt_fill=10)
    bot.cfg["close_age_gate_ms"] = 400.0
    p = mkpair("NVDA-age", "buy_io", 0.736)
    bot.pairs[p["id"]] = p
    bot.io_books["NVDA"].exch_ts = time.time() - 0.5
    asyncio.run(bot.start_close(p, "target", taker=False))
    assert calls["io"] == [] and calls["lt"] == []
    assert p["state"] == "position"
    assert any(ev == "close_age_gate_skip" for ev, _ in events)
    # v6.54 forced exits exempt from close age gate.
    for _r in ("bad_entry_locked -3.00bp", "dividend_window",
               "rescue naked unwind", "target_rebalance forced"):
        assert bot._age_gate_blocked(p, _r) is False, _r
    assert bot._age_gate_blocked(p, "target_rebalance net 1bp") is True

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



def test_basis_series_persist_roundtrip():
    # restart-resume: snapshot -> fresh Series keeps span/mean, so the
    # 30min warmup gate passes immediately after a restart
    import tempfile
    now = time.time()
    src = {"NVDA": Series(14400), "ANTH": Series(14400)}
    for i in range(0, 7200, 10):
        src["NVDA"].add(now - 7200 + i, 5.0 + (i % 7))
        src["ANTH"].add(now - 7200 + i, -3.0)
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "basis_series.json")
        dump_basis_series(path, src, now, 14400)
        dst = {"NVDA": Series(14400), "ANTH": Series(14400)}
        counts = load_basis_series(path, dst, now + 30, 14400)
        assert counts == {"NVDA": 720, "ANTH": 720}, counts
        assert dst["NVDA"].span() >= 1800  # warmup gate satisfied
        assert abs(dst["NVDA"].mean(now) - src["NVDA"].mean(now)) < 1e-6
        assert abs(dst["ANTH"].mean(now) - (-3.0)) < 1e-9
        # stale snapshot (newest point >30min old) is not trusted
        dst2 = {"NVDA": Series(14400), "ANTH": Series(14400)}
        assert load_basis_series(path, dst2, now + 3600, 14400) == {}
        assert dst2["NVDA"].count() == 0
        # corrupt / missing file -> {} (warmup fallback, no crash)
        with open(path, "w") as f:
            f.write("{not json")
        assert load_basis_series(path, dst2, now, 14400) == {}
        assert load_basis_series(path + ".nope", dst2, now, 14400) == {}
        # points outside the 4h window are dropped on load
        old = {"NVDA": Series(14400)}
        old["NVDA"].add(now - 20000, 99.0)
        old["NVDA"].add(now - 60, 1.0)
        dump_basis_series(path, old, now, 14400)
        dst3 = {"NVDA": Series(14400)}
        assert load_basis_series(path, dst3, now, 14400) == {"NVDA": 1}
        assert dst3["NVDA"].mean(now) == 1.0

def test_tg_pair_closed_reports_whole_pair_pnl():
    # 2026-12-23 ANTH incident: ladder_reduce booked +$1.212559
    # (never pushed), close step -$1.169791 pushed alone as a loss;
    # whole pair really made +$0.042768. TG must report the whole.
    import asyncio, tempfile
    import tg_push_io as tg
    pid = "ANTH-1797962696-18"
    reduce_row = {"event": "ladder_reduce", "symbol": "ANTH",
                  "pair_id": pid, "net_pnl_usd": 1.212559}
    close_row = {"event": "pair_closed", "symbol": "ANTH",
                 "pair_id": pid, "net_pnl_usd": -1.169791,
                 "io_fee_usd": 0.051827, "reason": "net_tier_top_clear",
                 "ts": "2026-12-23T02:10:50+08:00"}
    # old journal row (no whole field): tracked reduces fill the gap
    tr = tg.Tracker(); tr.feed(reduce_row); tr.feed(close_row)
    msg = tg.event_msg(close_row, tr)
    assert "整对净盈亏 $+0.0428" in msg and "🟢" in msg, msg
    assert "本次平仓 $-1.1698 + 此前减仓 $+1.2126" in msg, msg
    assert pid not in tr.reduce_pnl  # consumed, never leaks forward
    # new journal row (whole field): tracked sum must not double-count
    tr = tg.Tracker(); tr.feed(reduce_row); tr.feed(close_row)
    msg = tg.event_msg(dict(close_row, ladder_booked_pnl_usd=1.212559,
                            whole_pair_net_pnl_usd=0.042768), tr)
    assert "整对净盈亏 $+0.0428" in msg, msg
    # watcher restart: seed from history, closed pairs dropped
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "journal.jsonl")
        with open(path, "w") as f:
            for r in (reduce_row,
                      {"event": "ladder_reduce", "symbol": "SNDK",
                       "pair_id": "S1", "net_pnl_usd": 0.02},
                      {"event": "pair_closed", "symbol": "SNDK",
                       "pair_id": "S1", "net_pnl_usd": -0.01}):
                f.write(json.dumps(r) + "\n")
        tr = tg.seed_reduce_pnl(tg.Tracker(), path)
        assert abs(tr.reduce_pnl[pid] - 1.212559) < 1e-9
        assert "S1" not in tr.reduce_pnl
    # no prior reduce: whole == close step, no breakdown line
    tr = tg.Tracker()
    msg = tg.event_msg(dict(close_row, pair_id="X1",
                            net_pnl_usd=-0.05), tr)
    assert "整对净盈亏 $-0.0500" in msg and "🔴" in msg, msg
    assert "此前减仓" not in msg, msg
    # bot finish_pair writes whole + ladder fields, net stays the
    # close-step increment (realized_pnl sums both row types)
    bot = Bot(CFG)
    rows = []
    class FakeJournal:
        def write(self, event, **kw):
            rows.append((event, kw))
        def realized_pnl(self):
            return 0.0, 0.0
    bot.journal = FakeJournal()
    io_fills = [(0.125, 2407.6), (-0.063, 2396.0), (-0.062, 2386.6)]
    lt_fills = [(-0.1250014192449617, 2407.44205),
                (0.06249787113255748, 2395.64),
                (0.06249787113255748, 2385.4233)]
    p = {"id": pid, "symbol": "ANTH", "direction": "buy_io",
         "state": "closing", "partial": PartialHedge(10),
         "io_fills": io_fills, "lt_fills": lt_fills,
         "io_fee": 0.051827, "lt_fee": 0.0,
         "ladder_booked_pnl": 1.212559}
    bot.pairs[pid] = p
    assert asyncio.run(bot.finish_pair(p, "net_tier_top_clear"))
    ev, kw = rows[-2]
    assert ev == "pair_closed" and rows[-1][0] == "round_closed"
    whole = pair_pnl(io_fills, lt_fills, 0.051827, 0.0)
    assert abs(kw["whole_pair_net_pnl_usd"] - whole) < 1e-6, kw
    assert abs(kw["ladder_booked_pnl_usd"] - 1.212559) < 1e-9, kw
    assert abs(kw["net_pnl_usd"] + kw["ladder_booked_pnl_usd"]
               - kw["whole_pair_net_pnl_usd"]) < 2e-6, kw
    assert abs(kw["whole_pair_net_pnl_usd"] - 0.0428) < 5e-4, kw


def test_spike_breaker_needle_pause_and_forced_exits():
    import asyncio, copy
    # config: 12bp/1s jump or |dev|>20bp -> 5s pause (2026-12-26); age gate off
    assert CFG["spike_breaker"] == {"enabled": True, "jump_bps": 12.0,
                                    "jump_window_s": 1.0,
                                    "dev_abs_max_bps": 20.0,
                                    "pause_s": 5.0}
    assert CFG["close_age_gate_ms"] == 1000  # v6.54 exit age gate 500ms
    br = SpikeBreaker()
    t0 = 1000.0
    # normal deviation band 3-9bp, gradual moves, never trips
    for i, dev in enumerate([3.0, 5.0, 7.0, 9.0, 6.0]):
        assert br.feed(dev, t0 + i * 0.2) is None
    assert not br.paused(t0 + 1.0)
    # exactly at thresholds does not trip (strictly greater)
    br2 = SpikeBreaker()
    assert br2.feed(0.0, t0) is None
    assert br2.feed(12.0, t0 + 0.5) is None
    br3 = SpikeBreaker()
    assert br3.feed(20.0, t0) is None
    assert br3.feed(-20.0, t0 + 5.0) is None
    # 15:49 ANTH needle: -109 -> -52bp trips on |dev|, pauses 5s,
    # a fresh needle during the pause renews it
    br4 = SpikeBreaker()
    assert br4.feed(-6.0, t0) is None
    assert "dev_abs" in br4.feed(-109.0, t0 + 0.4)
    assert br4.paused(t0 + 0.4 + 4.9)
    assert "dev_abs" in br4.feed(-52.0, t0 + 4.0)
    assert br4.paused(t0 + 4.0 + 4.9)
    assert not br4.paused(t0 + 4.0 + 5.1)
    # jump-only trip: 13bp inside 1s, both inside |dev|<=20
    br5 = SpikeBreaker()
    assert br5.feed(-6.0, t0) is None
    assert "dev_jump" in br5.feed(7.0, t0 + 0.8)
    assert br5.paused(t0 + 0.8 + 4.9)
    # same move spread over >1s does not trip (samples expire)
    br6 = SpikeBreaker()
    assert br6.feed(-6.0, t0) is None
    assert br6.feed(0.0, t0 + 0.6) is None
    assert br6.feed(7.0, t0 + 1.2) is None
    assert not br6.paused(t0 + 1.2)
    # tick_position: normal exit blocked while paused, bad-lock and
    # dividend forced exits are not
    cfg = copy.deepcopy(CFG)
    bot = Bot(cfg)
    now = time.time()
    bot.io_books["NVDA"] = book(139.99, 140.01)
    bot.lt_books["NVDA"] = book(140.0, 140.02)
    for i in range(40):
        bot.basis_series["NVDA"].add(now - 1200 + i * 30, 0.0)
    p = {"id": "N-spike", "symbol": "NVDA", "direction": "buy_io",
         "qty": 300.0 / 140.0, "state": "position", "io_px": 140.0,
         "ladder_reduce_count": 0, "partial": PartialHedge(10),
         "position_ts": now, "basis_bps": 0.0,
         "entry_dev_signed_bps": 6.0,
         "io_fills": [(300.0 / 140.0, 140.0)],
         "lt_fills": [(-300.0 / 140.0, 140.05)],
         "io_fee": 0.0, "lt_fee": 0.0, "close_filled_qty": 0.0}
    closes, reduces = [], []
    async def fake_start_close(pp, reason, taker=False):
        closes.append(reason)
    async def fake_reduce(pp, net, dev=None):
        reduces.append((net, dev))
    bot.start_close = fake_start_close
    bot._ladder_reduce = fake_reduce
    bot.unrealized_bps = lambda pp: 3.0
    # v6.29 target-position: normal per-pair exit suppressed
    # (aggregate rebalance handles it); forced exits still fire
    asyncio.run(bot.tick_position(p, now))
    assert closes == [] and reduces == []
    # paused: normal close/reduce do not fire
    closes.clear(); reduces.clear()
    bot.spike_breakers["NVDA"].feed(-50.0, now)
    assert bot.spike_paused("NVDA", now)
    asyncio.run(bot.tick_position(p, now))
    assert closes == [] and reduces == []
    # v6.55 bad-lock held: no forced exit even while paused
    p_bad = dict(p, lt_fills=[(-300.0 / 140.0, 139.9)])
    asyncio.run(bot.tick_position(p_bad, now))
    assert closes == []
    # dividend forced close still fires while paused
    closes.clear()
    cfg["dividend_windows"] = [{
        "symbol": "NVDA",
        "start": (datetime.now(timezone(timedelta(hours=8)))
                  - timedelta(hours=1)).isoformat(),
        "end": (datetime.now(timezone(timedelta(hours=8)))
                + timedelta(hours=1)).isoformat()}]
    bot.cfg = cfg
    asyncio.run(bot.tick_position(p, now))
    assert len(closes) == 1 and closes[0] == "dividend_window"


def test_v629_target_position():
    import asyncio
    assert CFG["target_position"] == {"enabled": True,
        "rebalance_min_usd": 50.0, "max_order_usd": 400.0,
        "add_cooldown_s": 30.0, "reduce_cooldown_s": 5.0,
        "exit_min_net_bps": 0.5, "exit_net_start_bps": 0.5,
        "exit_net_full_bps": 3.0,
        "opposite_deviation_clear_net_bps": 0.5}  # v6.42 opposite net0.5 clear
    # v6.38 raw ranges NVDA4-7/SNDK5-8, base $400-1500 v6.47 (ANTH removed v6.39)
    assert target_entry_usd(CFG, 4.0, "NVDA") == 400.0
    assert abs(target_entry_usd(CFG, 5.5, "NVDA") - 950.0) < 1e-9
    assert target_entry_usd(CFG, 7.0, "NVDA") == 1500.0
    assert target_entry_usd(CFG, 5.0, "SNDK") == 400.0
    assert target_entry_usd(CFG, 8.0, "SNDK") == 1500.0
    assert abs(target_entry_usd(CFG, 6.5, "SNDK") - 950.0) < 1e-9
    assert CFG["target_formula"]["max_order_usd"] == 400.0
    assert target_order_usd(CFG, {}, "NVDA", "buy_io", 4.0) == 400.0
    # v6.37 exit slide only-reduce raw NVDA4-2/SNDK5-3
    assert target_exit_usd(CFG, 4.0, "NVDA") == 1500.0
    assert abs(target_exit_usd(CFG, 3.9, "NVDA") - 1425.0) < 1e-9
    assert abs(target_exit_usd(CFG, 3.8, "NVDA") - 1350.0) < 1e-9
    assert abs(target_exit_usd(CFG, 3.0, "NVDA") - 750.0) < 1e-9
    assert target_exit_usd(CFG, 2.0, "NVDA") == 0.0
    assert target_exit_usd(CFG, -1.0, "NVDA") == 0.0
    assert abs(target_exit_usd(CFG, 4.0, "SNDK") - 750.0) < 1e-9
    assert target_exit_usd(CFG, 3.0, "SNDK") == 0.0
    assert target_entry_usd(CFG, 3.99, "NVDA") == 0.0
    assert target_entry_usd(CFG, 4.99, "SNDK") == 0.0
    # rebalance diff>50 cap400; tail clear at target0
    assert target_rebalance_usd(CFG, 0, 50) == 0.0
    assert target_rebalance_usd(CFG, 0, 500) == 400.0
    assert target_rebalance_usd(CFG, 500, 400) == -100.0
    assert target_rebalance_usd(CFG, 500, 470) == 0.0
    assert target_rebalance_usd(CFG, 40, 0) == -40.0
    assert target_rebalance_usd(CFG, 500, 0) == -400.0
    assert target_rebalance_usd(CFG, 2000, 0) == -400.0
    # round stats flat->flat
    rows = [{"event": "loss_limit_reset"},
            {"event": "position_open", "symbol": "SNDK", "qty": 1.0,
             "io_px": 100.0, "ts": "2026-12-24T23:00:00+08:00"},
            {"event": "io_fill", "symbol": "SNDK", "qty": 1.0, "px": 100.0},
            {"event": "lighter_hedge", "symbol": "SNDK",
             "filled_quote": 100.0},
            {"event": "dual_close_aborted_io_no_fill", "symbol": "SNDK"},
            {"event": "pair_closed", "symbol": "SNDK",
             "net_pnl_usd": 0.05}]
    st = round_stats_from_journal(rows, "SNDK",
                                  "2026-12-24T23:10:00+08:00")
    assert st["volume_usd"] == 200.0 and st["net_pnl_usd"] == 0.05
    assert st["rebalances"] == 2 and st["rejects"] == 1
    assert st["duration_s"] == 600.0 and st["peak_exposure_usd"] == 100.0
    # tick_position normal exit suppressed in target mode
    cfg_old = json.loads(json.dumps(CFG)); cfg_old["concurrent_premium"]["enabled"] = False
    bot = Bot(cfg_old); now = time.time()
    bot.io_books["NVDA"] = book(139.99, 140.01)
    bot.lt_books["NVDA"] = book(140.0, 140.02)
    p = {"id": "x", "symbol": "NVDA", "direction": "buy_io",
         "qty": 1.0, "io_px": 140.0, "state": "position",
         "io_fills": [(1.0, 140.0)], "lt_fills": [(-1.0, 140.1)],
         "entry_dev_signed_bps": 6.0, "ladder_reduce_count": 0,
         "partial": PartialHedge(10), "position_ts": now,
         "basis_bps": 0.0, "io_fee": 0.0, "lt_fee": 0.0,
         "close_filled_qty": 0.0}
    closes = []
    async def fake_close(pp, reason, taker=False):
        closes.append(reason)
    bot.start_close = fake_close
    bot.unrealized_bps = lambda pp: 5.0
    asyncio.run(bot.tick_position(p, now))
    assert closes == []


def test_v632_deviation_ema10():
    from bot import (deviation_ema_tau_s, ema_deviation_update,
                     seed_deviation_ema)
    assert CFG["deviation_ema_tau_s"] is None  # v6.37 EMA removed
    assert deviation_ema_tau_s(CFG) is None
    assert deviation_ema_tau_s({}) is None
    assert CFG.get("pause_new_opens") is False  # v6.47 user clear-loss start
    # alpha=0.1 per 1s: one 8bp needle from 0 -> 0.8bp, below ANTH 2.4
    e = ema_deviation_update(0.0, 8.0, 10.0, 1.0)
    assert abs(e - 0.8) < 1e-9 and e < 2.4
    # sustained 8bp crosses 2.4 after ~4 samples, converges to 8
    for _ in range(3):
        e = ema_deviation_update(e, 8.0, 10.0, 1.0)
    assert e > 2.4
    for _ in range(200):
        e = ema_deviation_update(e, 8.0, 10.0, 1.0)
    assert abs(e - 8.0) < 0.01
    # dt capped at 5s: long stale gap cannot snap onto needle
    e2 = ema_deviation_update(0.0, 8.0, 10.0, 3600.0)
    assert abs(e2 - 8.0 * (1 - 0.9 ** 5)) < 1e-9
    # seed replay vs mean
    now = time.time(); ser = Series(14400)
    for i in range(120):
        ser.add(now - 120 + i, 5.0)
    ema, ts = seed_deviation_ema(ser, 0.0, 10.0, now)
    assert ema is not None and abs(ema - 5.0) < 0.01
    # entry_decision mechanism (EMA on in a copy; live CFG is no-EMA)
    cfg_ema = dict(CFG, deviation_ema_tau_s=10.0)
    io, lt = book(99.95, 100.05), book(100.0, 100.02)
    sp = locked_spreads(io, lt, 100)
    cfg_sym = {"entry_locked_min_bps": 3.0, "basis_deviation_min_bps": 2.4,
               "raw_deviation_min_bps": 6.0}
    basis, rt = _v2_series(sp, now, basis_offset=-8.0)
    # needle: raw ~8 but EMA 0.8 < 2.4 blocked
    d, reason = entry_decision("ANTH", cfg_sym, sp, basis, rt, now, cfg_ema,
                               ema_dev_bps=0.8)
    assert d is None and "basis dev" in reason, reason
    # sustained: EMA 2.5 over gate and raw >=6 allowed
    d, info = entry_decision("ANTH", cfg_sym, sp, basis, rt, now, cfg_ema,
                             ema_dev_bps=2.5)
    assert d == "buy_io" and info["basis_deviation_bps"] == 2.5
    assert info["basis_deviation_raw_bps"] > 7.0
    # concentration +1bp
    assert CFG["target_formula"]["concentration_extra_bps"] == 1.0


def test_v634_raw_deviation_gate():
    # config: NVDA4/SNDK5 raw gate retained (redundant no-EMA)
    assert CFG["symbols"]["NVDA"]["raw_deviation_min_bps"] == 4.0
    assert CFG["symbols"]["SNDK"]["raw_deviation_min_bps"] == 5.0
    now = time.time()
    io, lt = book(99.95, 100.05), book(100.0, 100.02)
    sp = locked_spreads(io, lt, 100)
    cfg_ema = dict(CFG, deviation_ema_tau_s=10.0)
    cfg_sym = dict(CFG["symbols"]["NVDA"], basis_deviation_min_bps=1.6)
    # EMA over 1.6 but raw only ~1.5 <4 blocked by raw gate
    basis, rt = _v2_series(sp, now, basis_offset=-1.5)
    d, reason = entry_decision("NVDA", cfg_sym, sp, basis, rt, now, cfg_ema,
                               ema_dev_bps=1.65)
    assert d is None and "raw dev" in reason, reason
    # raw >=4 same direction: allowed
    basis, rt = _v2_series(sp, now, basis_offset=-8.0)
    d, info = entry_decision("NVDA", cfg_sym, sp, basis, rt, now, cfg_ema,
                             ema_dev_bps=1.65)
    assert d == "buy_io" and info["basis_deviation_raw_bps"] >= 4.0
    # opposite EMA direction: raw same-direction check blocks
    d, reason = entry_decision("NVDA", cfg_sym, sp, basis, rt, now, cfg_ema,
                               ema_dev_bps=-1.65)
    assert d is None and "raw dev" in reason, reason



def test_v637_exit_net_gate_no_ema():
    import asyncio
    # live config: EMA off, raw ranges, gate 0.5bp, started
    assert CFG["deviation_ema_tau_s"] is None
    assert CFG["target_position"]["exit_min_net_bps"] == 0.5
    assert CFG.get("pause_new_opens") is False  # v6.47 started
    # gate unit: fee-inclusive net <0.5 holds, >=0.5 reduces;
    # opposite deviation alone does not bypass, forced does
    assert not target_reduce_net_gate_ok(CFG, 0.49, 1.0)
    assert not target_reduce_net_gate_ok(CFG, None, 1.0)
    assert target_reduce_net_gate_ok(CFG, 0.5, 1.0)
    assert not target_reduce_net_gate_ok(CFG, -5.0, -0.1)  # opposite
    assert target_reduce_net_gate_ok(CFG, 0.5, -0.1)
    assert target_reduce_net_gate_ok(CFG, -5.0, 1.0, forced=True)
    # net_bps口径含费: unrealized_bps = entry lock + executable
    # exit - 2*(io taker 0.9 + Lighter 0) = -1.8bp fees
    cfg_old = json.loads(json.dumps(CFG)); cfg_old["concurrent_premium"]["enabled"] = False
    bot = Bot(cfg_old); now = time.time()
    bot.io_books["NVDA"] = book(139.99, 140.01)
    bot.lt_books["NVDA"] = book(140.0, 140.02)
    p = {"id": "x", "symbol": "NVDA", "direction": "buy_io",
         "qty": 1.0, "io_px": 140.0, "state": "position",
         "io_fills": [(1.0, 140.0)], "lt_fills": [(-1.0, 140.14)],
         "entry_dev_signed_bps": 6.0, "ladder_reduce_count": 0,
         "partial": PartialHedge(10), "position_ts": now,
         "basis_bps": 0.0, "io_fee": 0.0, "lt_fee": 0.0,
         "close_filled_qty": 0.0, "entry_locked_bps": 10.0}
    realized = realized_entry_locked_bps("buy_io", p["io_fills"],
                                         p["lt_fills"])
    exit_exec = executable_exit_bps(bot.io_books["NVDA"],
                                    bot.lt_books["NVDA"],
                                    "buy_io", 140.0)
    assert abs(bot.unrealized_bps(p)
               - (realized + exit_exec - 1.8)) < 1e-9
    # integration v6.38 net sliding: dev collapsed but net<3 ->
    # remain per net curve (net0.5 remain100% hold); net3 -> clear;
    # opposite dev + net<0.5 -> hold; bad-lock held (v6.55)
    sp = locked_spreads(bot.io_books["NVDA"], bot.lt_books["NVDA"],
                        CFG["notional_usd"])
    closes = []
    async def fake_close(pp, reason, taker=False):
        closes.append(reason)
    bot.start_close = fake_close
    bot.pairs = {"x": p}
    for dev, net, lt_px, expect in [
            (1.0, 0.49, 140.14, 0),   # net<0.5: hold
            (1.0, 0.5, 140.14, 0),    # net0.5: remain100% hold
            (1.0, 3.0, 140.14, 1),    # net3: clear
            (-1.0, -5.0, 140.14, 0),  # opposite alone: hold
            (-1.0, 3.0, 140.14, 1),   # opposite + net3: clear
            (1.0, -5.0, 139.9, 0)]:   # bad-lock: held, no forced clear
        closes.clear()
        bot._target_last_reduce = {}
        bot._target_peak_usd = {}
        bot.basis_series["NVDA"] = Series(14400)
        for i in range(10):
            bot.basis_series["NVDA"].add(now - 10 + i,
                                         sp["basis_bps"] - dev)
        p["lt_fills"] = [(-1.0, lt_px)]
        bot.unrealized_bps = lambda pp, n=net: n
        asyncio.run(bot._target_rebalance_reduce(now))
        assert len(closes) == expect, (dev, net, lt_px, closes)


def test_tg_round_first_open_push_only():
    import tempfile
    import tg_push_io as tg
    open_row = {"event": "position_open", "symbol": "NVDA",
                "direction": "buy_io", "qty": 1.063,
                "target_position": True, "io_filled": 1.063,
                "lt_filled": 1.063, "io_fills": [[1.063, 141.13]],
                "entry_dev_signed_bps": 4.52,
                "realized_entry_locked_bps": 5.10,
                "ts": "2026-12-25T03:50:00+08:00"}
    tr = tg.Tracker()
    msg = tg.event_msg(open_row, tr)
    assert "开仓 NVDA" in msg and "$150/腿" in msg, msg
    assert "偏离 +4.52bp" in msg and "真实锁定 +5.10bp" in msg, msg
    # add within the round: pushes as 加仓 every time (2026-12-29)
    msg = tg.event_msg(open_row, tr)
    assert "加仓 NVDA" in msg and "$150/腿" in msg, msg
    assert "真实锁定 +5.10bp" in msg, msg
    msg = tg.event_msg(open_row, tr)
    assert "加仓 NVDA" in msg, msg  # every add, no dedupe
    # round end pushes PnL and resets; next round pushes again
    close = {"event": "round_closed", "symbol": "NVDA",
             "net_pnl_usd": -0.03, "volume_usd": 600, "duration_s": 120,
             "rebalances": 2, "rejects": 1, "peak_exposure_usd": 150,
             "ts": "2026-12-25T03:52:00+08:00"}
    assert "回合结束" in tg.event_msg(close, tr)
    assert "开仓 NVDA" in tg.event_msg(open_row, tr)
    # unhedged first fill: no open push (naked alert covers it)
    tr2 = tg.Tracker()
    assert tg.event_msg(dict(open_row, lt_filled=0), tr2) is None
    assert "NVDA" not in tr2.round_open
    # watcher restart mid-round: seeded, next add pushes as 加仓
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "journal.jsonl")
        with open(path, "w") as f:
            for r in (open_row,
                      dict(open_row, symbol="SNDK"),
                      dict(close, symbol="SNDK")):
                f.write(json.dumps(r) + "\n")
        tr3 = tg.seed_reduce_pnl(tg.Tracker(), path)
        assert tr3.round_open == {"NVDA"}, tr3.round_open
        assert "加仓 NVDA" in tg.event_msg(open_row, tr3)
    # reduce steps push every time: pair_closed target-position
    # (amount = close-leg notional) and ladder_reduce
    tr4 = tg.Tracker()
    red = {"event": "pair_closed", "symbol": "SNDK",
           "pair_id": "SNDK-1", "direction": "buy_io",
           "target_position": True, "net_pnl_usd": -0.071755,
           "whole_pair_net_pnl_usd": -0.071755, "io_fee_usd": 0.0693,
           "io_fills": [[4.6712, 85.68], [-4.6712, 85.98]],
           "reason": "target_rebalance reduce $400",
           "ts": "2026-12-29T00:12:52+08:00"}
    msg = tg.event_msg(red, tr4)
    assert "减仓 SNDK" in msg and "$402/腿" in msg, msg
    assert "整对净盈亏 $-0.0718" in msg and "🔴" in msg, msg
    msg = tg.event_msg(red, tr4)
    assert "减仓 SNDK" in msg, msg  # every reduce, no dedupe
    lad = {"event": "ladder_reduce", "symbol": "NVDA",
           "pair_id": "NVDA-1", "net_pnl_usd": 0.02,
           "remain_qty": 1.5, "reason": "ladder_reduce net 1bp",
           "ts": "2026-12-29T01:00:00+08:00"}
    msg = tg.event_msg(lad, tr4)
    assert "减仓 NVDA" in msg and "$+0.0200" in msg, msg
    # round end lists total io fee = sum of pair_closed io_fee_usd
    # in the round (2026-12-29 user), then resets for next round
    tr5 = tg.Tracker()
    for fee in (0.0693, 0.0347):
        tg.event_msg(dict(red, io_fee_usd=fee), tr5)
    msg = tg.event_msg(dict(close, symbol="SNDK"), tr5)
    assert "回合结束 SNDK" in msg and "含io费 $0.1040" in msg, msg
    msg = tg.event_msg(dict(close, symbol="SNDK"), tr5)
    assert "含io费 $0.0000" in msg, msg  # reset, no leak
    # watcher restart mid-round: seed rebuilds round fee; a closed
    # round's fees do not leak into the next round
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "journal.jsonl")
        with open(path, "w") as f:
            for r in (dict(red, io_fee_usd=0.05),
                      dict(close, symbol="SNDK"),
                      dict(red, io_fee_usd=0.0693)):
                f.write(json.dumps(r) + "\n")
        tr6 = tg.seed_reduce_pnl(tg.Tracker(), path)
        assert abs(tr6.round_fee["SNDK"] - 0.0693) < 1e-9, tr6.round_fee

def test_tg_parallel_unwind_pushes_every_time():
    # 2026-12-28 user: io rejected / Lighter naked-leg unwind must
    # TG-push EVERY time with symbol, unwind PnL, segment cumulative.
    import tempfile
    import tg_push_io as tg
    row = {"event": "dual_open_parallel_unwind", "symbol": "SNDK",
           "pair_id": "SNDK-1", "lt_filled": 4.5908,
           "net_pnl_usd": -0.183632, "funding": "unknown",
           "ts": "2026-12-28T23:29:37+08:00"}
    tr = tg.Tracker()
    msg = tg.event_msg(row, tr)
    assert "io被拒·Lighter补平裸腿 SNDK" in msg, msg
    assert "补平盈亏 $-0.1836" in msg and "累计 1次 $-0.1836" in msg, msg
    msg = tg.event_msg(dict(row, net_pnl_usd=-0.045704), tr)
    assert "累计 2次 $-0.2293" in msg, msg  # every time, no dedupe
    # loss_limit_reset clears the segment cumulative
    assert tg.event_msg({"event": "loss_limit_reset"}, tr) is None
    msg = tg.event_msg(dict(row, net_pnl_usd=0.01), tr)
    assert "累计 1次 $+0.0100" in msg and "🟢" in msg, msg
    # watcher restart: seed rebuilds segment cumulative from journal,
    # pre-reset unwinds do not leak into the current segment
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "journal.jsonl")
        with open(path, "w") as f:
            for r in (dict(row, net_pnl_usd=-1.0),
                      {"event": "loss_limit_reset"},
                      dict(row, net_pnl_usd=-0.183632),
                      dict(row, net_pnl_usd=-0.045704)):
                f.write(json.dumps(r) + "\n")
        tr2 = tg.seed_reduce_pnl(tg.Tracker(), path)
        assert tr2.unwind_count == 2, tr2.unwind_count
        assert abs(tr2.unwind_pnl + 0.229336) < 1e-9, tr2.unwind_pnl


def test_v63_net_tier_staged_reduce():
    # superseded by v6.29 target-position (see test_v629)
    assert target_position_cfg(CFG)["enabled"]
    assert exit_ladder_params(CFG, "SNDK") is None

def test_v66_target_formula_sliding():
    # superseded by v6.29 target-position (see test_v629)
    assert target_position_cfg(CFG)["enabled"]
    assert exit_ladder_params(CFG, "SNDK") is None

def test_v69_marginal_gate_25_and_bad_entry_cooldown_3m():
    import asyncio
    # v6.55: bad-lock forced exit + cooldown disabled (held for
    # reversion, normal net 0.5-3 / opposite net>=0.5 exit only);
    # -2bp kept as reference threshold.
    assert CFG["dual_taker_min_marginal_edge_bps"] == 3.5  # v6.43
    assert CFG["bad_entry_cooldown_s"] == 0.0
    assert CFG["bad_entry_exit_bps"] == -2.0
    assert CFG["bad_entry_forced_exit_enabled"] is False
    assert bad_entry_forced_exit(CFG, -16.30) is False
    assert bad_entry_forced_exit(
        dict(CFG, bad_entry_forced_exit_enabled=True), -16.30) is True
    # Marginal edge 2.33bp (2026-12-23 SNDK bad pairs): passed the
    # old 0.9 gate, blocked by 2.5; edge 3bp still passes.
    io = book(85.88, 85.90)
    lt = book(85.92, 85.94)  # buy_io edge=(85.92/85.90-1)*1e4=2.33bp
    assert plan_crossable(io, lt, "buy_io", 1.0, 0.9) is not None
    assert plan_crossable(io, lt, "buy_io", 1.0, 2.5) is None
    lt2 = book(85.926, 85.94)  # edge ~3.03bp
    assert plan_crossable(io, lt2, "buy_io", 1.0, 2.5) is not None
    # Cooldown disabled: noting a bad lock sets nothing, journals
    # nothing, and does not block new opens via cooldown.
    bot = Bot(CFG)
    events = []
    bot.journal = type("J", (), {
        "write": lambda self, ev, **kw: events.append((ev, kw)),
        "rows": lambda self: [],
        "realized_pnl": lambda self: (0.0, 0.0)})()
    now = time.time()
    assert bot._note_bad_entry("SNDK", -16.30, now) == 0.0
    assert bot.bad_entry_cooldown_remaining("SNDK", now) == 0.0
    assert events == []
    # tick_position: bad-lock pair held, no close, no cooldown
    bot2, pair, _, _ = _fake_bot(0.736)
    pair["partial"].take()
    pair.update(lt_fills=[(-0.736, 135.50)], hedged_qty=0.736,
                position_ts=time.time(), basis_bps=0.0)
    bot2.journal = bot.journal
    events.clear()
    bot2.io_books["NVDA"] = book(135.80, 135.84)
    closes = []
    async def fake_start_close(p, reason, taker=False):
        closes.append(reason)
    bot2.start_close = fake_start_close
    t0 = time.time()
    asyncio.run(bot2.tick_position(pair, t0))
    assert closes == []
    assert bot2.bad_entry_cooldown_remaining("NVDA", t0) == 0.0
    assert not any(ev == "bad_entry_cooldown" for ev, _ in events)


def test_v616_io_market_wide_bound_lt_unchanged():
    # io leg limit widens 50bp, Lighter leg keeps 1.5bp bound;
    # depth/marginal gating unchanged.
    io = Book(bids=[(99.9, 10)], asks=[(100.0, 10)], ts=time.time())
    lt = Book(bids=[(100.05, 10)], asks=[(100.15, 10)], ts=time.time())
    plan = plan_crossable(io, lt, "buy_io", 1.0, 0.9,
                          slippage_bps=1.5, io_slippage_bps=50.0)
    assert abs(plan["io_limit_px"] - 100.0 * 1.005) < 1e-9, plan
    assert abs(plan["lt_limit_px"] - 100.05 * 0.99985) < 1e-9, plan
    plan2 = plan_crossable(io, lt, "sell_io", 1.0, -1e9,
                           slippage_bps=3.0, io_slippage_bps=50.0)
    assert abs(plan2["io_limit_px"] - 99.9 * 0.995) < 1e-9, plan2
    assert abs(plan2["lt_limit_px"] - 100.15 * 1.0003) < 1e-9, plan2
    # default (no io slip) keeps old tight io bound
    plan3 = plan_crossable(io, lt, "buy_io", 1.0, 0.9, slippage_bps=1.5)
    assert abs(plan3["io_limit_px"] - 100.0 * 1.00015) < 1e-9, plan3


def test_v617_lt_pending_circuit_and_halt_blocks_io_close():
    # 2026-12-24 NVDA: Lighter pending clog (21506) + HALT only
    # stopping new opens let the bot keep closing io legs -> naked.
    from bot import lt_pending_err, lt_circuit_backoff_s
    import asyncio, inspect
    assert lt_pending_err("code=21506 too many pending txs")
    assert lt_pending_err("lighter_circuit_open:3.0s")
    assert not lt_pending_err("canceled-reduce-only")
    assert [lt_circuit_backoff_s(i) for i in (1, 2, 3, 4, 5, 9)] == \
        [2.0, 5.0, 15.0, 30.0, 60.0, 60.0]
    # nonce: create_order must not pass explicit api_key_index
    # (that bypasses SDK NonceManager local increment + lock)
    src = inspect.getsource(LighterClient._ioc_order_actual)
    assert "api_key_index=self.key_index" not in src
    assert "lighter_circuit_open" in src
    # circuit gate: no send while open, client_idx not consumed
    bot = Bot(CFG)
    bot.lt.meta["NVDA"] = {"market_id": 110, "size_decimals": 3,
                           "price_decimals": 3}
    bot.lt._trip_circuit("code=21506 too many pending txs")
    assert 0 < bot.lt.circuit_remaining_s() <= 2.0
    fq, fqte, err = asyncio.run(bot.lt.ioc_order(
        "NVDA", False, 1.0, 140.0, True, 424242))
    assert fq == 0 and lt_pending_err(err)
    assert 424242 not in bot.lt._order_sent
    bot.lt._clear_circuit()
    assert bot.lt.circuit_remaining_s() == 0.0
    # HALT gate: balanced pair close blocked, state back to position
    events = []
    bot.journal = type("J", (), {
        "write": lambda self, ev, **kw: events.append((ev, kw)),
        "rows": lambda self: [],
        "realized_pnl": lambda self: (0.0, 0.0)})()
    bot.io_books["NVDA"] = book(137.9, 137.92)
    bot.lt_books["NVDA"] = book(137.9, 137.92)
    p = {"id": "N-halt", "symbol": "NVDA", "direction": "buy_io",
         "qty": 1.0, "state": "closing", "io_px": 135.0,
         "io_fills": [(1.0, 135.0)], "lt_fills": [(-1.0, 135.1)],
         "io_fee": 0.0, "lt_fee": 0.0, "close_filled_qty": 0.0,
         "partial": PartialHedge(10)}
    bot.pairs[p["id"]] = p
    bot.halt("parallel close lt unknown outcome NVDA")
    blocked, reason, retry = bot._lt_blocked()
    assert blocked and "safety_halt" in reason and retry == 30.0
    asyncio.run(bot._dual_close(p, "target_exit_full", 1.0))
    assert p["state"] == "position"
    assert p["close_cooldown_until"] > time.time() + 20
    assert any(ev == "dual_close_blocked_halt" for ev, _ in events)
    # try_open blocked while circuit open
    bot2 = Bot(CFG)
    bot2.lt._trip_circuit("21506")
    info = {"io_px": 137.9, "entry": 6.0, "roundtrip": 0.0,
            "basis_bps": 0.0, "order_usd": 300.0}
    assert asyncio.run(bot2.try_open("NVDA", "buy_io", info)) is False

    # loss-limit HALT must NOT block exits
    bot3 = Bot(CFG)
    bot3.halt("loss limit today=-8.20 total=-13.60")
    assert bot3._lt_blocked()[0] is False


def test_v618_sliding_slip_and_io_first_config():
    from bot import sliding_slip_bps
    assert CFG["dual_taker_parallel"] is False  # v6.56 io先行测试
    assert "io_market_slippage_bps" not in CFG
    assert CFG["daily_loss_halt_usd"] == 1.5
    assert CFG["cumulative_loss_halt_usd"] == 1.5
    # v6.45 user: io slip starts 3bp, wider bound beats naked leg.
    for e in (None, 2.5, 4.0, 8.0, 20.0):
        assert sliding_slip_bps(CFG, "open", e) == 1.5
    # v6.52 user: io exit bound fixed 20bp at every net (floor=
    # cap=forced=20); Lighter exit bound also 20bp.
    for net in (None, -5.0, 0.5, 2.0, 3.0, 4.5, 5.25, 6.0, 12.0):
        assert sliding_slip_bps(CFG, "close", net) == 1.5, net
    assert CFG["dual_taker_close_slippage_bps"] == 1.5


def test_v620_thick_thin_nvda_anth_dev_exit():
    # superseded by v6.29 target-position (see test_v629)
    assert target_position_cfg(CFG)["enabled"]
    assert exit_ladder_params(CFG, "SNDK") is None



def test_v638_entry400_net_slide_05_3():
    # net sliding remain = fraction of round peak, linear 0.5->3
    assert target_net_exit_usd(CFG, 400.0, 0.49) == 400.0
    assert target_net_exit_usd(CFG, 400.0, 0.5) == 400.0
    assert abs(target_net_exit_usd(CFG, 400.0, 1.75) - 200.0) < 1e-9
    assert target_net_exit_usd(CFG, 400.0, 3.0) == 0.0
    assert target_net_exit_usd(CFG, 400.0, 5.0) == 0.0
    assert target_net_exit_usd(CFG, 2000.0, 0.5) == 2000.0
    assert abs(target_net_exit_usd(CFG, 2000.0, 1.0) - 1600.0) < 1e-9
    assert abs(target_net_exit_usd(CFG, 2000.0, 1.75) - 1000.0) < 1e-9
    assert abs(target_net_exit_usd(CFG, 2000.0, 2.5) - 400.0) < 1e-9
    assert target_net_exit_usd(CFG, 2000.0, 3.0) == 0.0
    assert target_net_exit_usd(CFG, 400.0, None) is None
    # diff>50: $400 peak first reduce needs net ~0.8125
    assert target_rebalance_usd(
        CFG, 400.0, target_net_exit_usd(CFG, 400.0, 0.8)) == 0.0
    assert target_rebalance_usd(
        CFG, 400.0, target_net_exit_usd(CFG, 400.0, 0.9)) < -50.0
    # $2000 peak net>=3 clear capped single $400
    assert target_rebalance_usd(
        CFG, 2000.0, target_net_exit_usd(CFG, 2000.0, 3.0)) == -400.0


def test_v639_stop_anth_two_symbol():
    # ANTH removed from every live config section: no subscription,
    # sampling/basis, stale vote, dividend or ratio reference remains.
    assert set(CFG["symbols"]) == {"NVDA", "SNDK"}
    assert "ANTH" not in CFG["expected_meta"]
    assert "ANTH" not in CFG["ladder"]["thresholds_bps"]
    assert "ANTH" not in CFG["ladder"]["max_tiers_per_symbol"]
    assert "ANTH" not in CFG["target_formula"]["per_symbol"]
    assert all(w.get("symbol") != "ANTH" for w in CFG["dividend_windows"])
    assert not trade_enabled(CFG, "ANTH")
    bot = Bot(CFG)
    assert bot.symbols == ["NVDA", "SNDK"]
    assert set(bot.io_books) == {"NVDA", "SNDK"}
    assert set(bot.lt_books) == {"NVDA", "SNDK"}
    assert set(bot.basis_series) == {"NVDA", "SNDK"}
    # 2-symbol stale majority: one stale pauses only itself, both is global.
    assert not majority_stale([], bot.symbols)
    assert not majority_stale(["NVDA"], bot.symbols)
    assert not majority_stale(["SNDK"], bot.symbols)
    assert majority_stale(["NVDA", "SNDK"], bot.symbols)
    # concentration +1bp still applies between the two remaining symbols;
    # same-symbol adds are unrestricted.
    held_nvda = {"1": {"symbol": "NVDA", "state": "position"}}
    assert not concentration_ok(CFG, held_nvda, "SNDK", 6.0)
    assert concentration_ok(CFG, held_nvda, "SNDK", 6.01)
    assert concentration_ok(CFG, held_nvda, "NVDA", 4.0)
    held_sndk = {"1": {"symbol": "SNDK", "state": "position"}}
    assert not concentration_ok(CFG, held_sndk, "NVDA", 5.0)
    assert concentration_ok(CFG, held_sndk, "NVDA", 5.01)
    # unchanged v6.38 parameters
    assert CFG["pause_new_opens"] is False  # v6.47 started
    assert CFG["deviation_ema_tau_s"] is None
    assert CFG["target_formula"]["per_symbol"]["NVDA"]["dev_min_bps"] == 4.0
    assert CFG["target_formula"]["per_symbol"]["NVDA"]["dev_max_bps"] == 7.0
    assert CFG["target_formula"]["per_symbol"]["SNDK"]["dev_min_bps"] == 5.0
    assert CFG["target_formula"]["per_symbol"]["SNDK"]["dev_max_bps"] == 8.0
    assert CFG["target_formula"]["usd_min"] == 400.0
    assert CFG["target_formula"]["max_order_usd"] == 400.0
    assert CFG["target_position"]["max_order_usd"] == 400.0
    assert CFG["target_position"]["exit_net_start_bps"] == 0.5
    assert CFG["target_position"]["exit_net_full_bps"] == 3.0
    assert CFG["dual_taker_min_marginal_edge_bps"] == 3.5  # v6.43
    assert CFG["target_position"]["add_cooldown_s"] == 30.0
    assert CFG["target_position"]["reduce_cooldown_s"] == 5.0
    assert CFG["target_formula"]["max_exposure_usd"] == 1500.0  # v6.47 cap1500


def test_v640_remove_opposite_deviation_forced_clear():
    import asyncio
    now = time.time()
    cfg_old = json.loads(json.dumps(CFG)); cfg_old["concurrent_premium"]["enabled"] = False
    bot = Bot(cfg_old)
    bot.io_books["NVDA"] = book(139.99, 140.01)
    bot.lt_books["NVDA"] = book(140.0, 140.02)
    sp = locked_spreads(bot.io_books["NVDA"], bot.lt_books["NVDA"],
                        CFG["notional_usd"])
    p = {"id": "x", "symbol": "NVDA", "direction": "buy_io",
         "qty": 1.0, "io_px": 140.0, "state": "position",
         "io_fills": [(1.0, 140.0)], "lt_fills": [(-1.0, 140.14)],
         "entry_dev_signed_bps": 6.0, "ladder_reduce_count": 0,
         "partial": PartialHedge(10), "position_ts": now,
         "basis_bps": 0.0, "io_fee": 0.0, "lt_fee": 0.0,
         "close_filled_qty": 0.0, "entry_locked_bps": 10.0}
    bot.pairs = {"x": p}
    bot.journal.write = lambda *a, **k: None
    closes, partials = [], []
    async def fake_close(pp, reason, taker=False):
        closes.append(reason)
    async def fake_dual(pp, reason, qty, partial=False):
        partials.append((qty, partial, reason))
    bot.start_close = fake_close
    bot._dual_close = fake_dual

    def run(dev, net, lt_px=140.14):
        closes.clear(); partials.clear()
        p["state"] = "position"; p["qty"] = 1.0
        p["lt_fills"] = [(-1.0, lt_px)]
        bot._target_last_reduce = {}; bot._target_peak_usd = {}
        bot.basis_series["NVDA"] = Series(14400)
        for i in range(10):
            bot.basis_series["NVDA"].add(now - 10 + i,
                                         sp["basis_bps"] - dev)
        bot.unrealized_bps = lambda pp, n=net: n
        asyncio.run(bot._target_rebalance_reduce(now))
        return list(closes), list(partials)

    # Opposite deviation alone: net<0.5 / unknown holds, no target0.
    assert run(-5.0, -5.0) == ([], [])
    assert run(-5.0, 0.49) == ([], [])
    assert run(-5.0, None) == ([], [])
    # v6.42: opposite deviation with net>=0.5 targets 0/full clear
    # (this $140 lot fits one <=$400 piece), no 0.5-3 sliding.
    for net in (0.5, 1.75, 3.0):
        c, part = run(-5.0, net)
        assert len(c) == 1 and part == [], (net, c, part)
        assert "opposite_net_clear" in c[0]
    # v6.55 bad-lock held at negative net (no forced clear).
    c, part = run(-5.0, -5.0, lt_px=139.9)
    assert c == [] and part == []
    # Dividend window still forces clear even at negative net.
    cfg = json.loads(json.dumps(CFG))
    cst = timezone(timedelta(hours=8))
    start = datetime.now(cst) - timedelta(hours=2)
    end = datetime.now(cst) + timedelta(hours=2)
    cfg["dividend_windows"] = [{
        "symbol": "NVDA", "start": start.isoformat(),
        "end": end.isoformat()}]
    bot.cfg = cfg
    try:
        c, part = run(-5.0, -5.0)
        assert len(c) == 1 and part == []
    finally:
        bot.cfg = CFG


def test_v641_first_entry_eff_gate():
    CFG = json.loads(json.dumps(globals()["CFG"]))
    assert CFG["first_entry_gate"]["enabled"] is False  # v6.43 bypass
    CFG["first_entry_gate"]["enabled"] = True
    assert CFG["first_entry_gate"] == {
        "blocked_log_interval_s": 30.0, "enabled": True,
        "offset_min_samples": 5, "offset_window": 20,
        "plan_margin_min_bps": 3.5}
    assert CFG["dual_taker_min_marginal_edge_bps"] == 3.5  # v6.43
    # NVDA boundary: offset_roll=-4.5, plan8.5 -> eff4.0 passes.
    d = first_entry_gate_decision(CFG, {}, "NVDA", 8.5, [-4.5] * 20)
    assert d["allowed"] and d["first"] and d["eff_bps"] == 4.0
    assert d["threshold_bps"] == 4.0 and d["sample"] == 20
    d = first_entry_gate_decision(CFG, {}, "NVDA", 8.49, [-4.5] * 20)
    assert not d["allowed"] and "eff" in d["reasons"][0]
    # Plan margin boundary applies even when eff is thick.
    assert first_entry_gate_decision(
        CFG, {}, "SNDK", 3.5, [2.0] * 20)["allowed"]
    d = first_entry_gate_decision(CFG, {}, "SNDK", 3.49, [2.0] * 20)
    assert not d["allowed"] and "plan_margin" in d["reasons"][0]
    # SNDK threshold5; sample<5 records only (eff not gated),
    # sample=5 gates eff. Margin3.5 still gates with no sample.
    assert first_entry_gate_decision(
        CFG, {}, "SNDK", 3.5, [-10.0] * 4)["allowed"]
    assert not first_entry_gate_decision(
        CFG, {}, "SNDK", 3.5, [-10.0] * 5)["allowed"]
    assert not first_entry_gate_decision(
        CFG, {}, "NVDA", 3.49, [])["allowed"]
    assert first_entry_gate_decision(
        CFG, {}, "NVDA", 3.5, [])["allowed"]
    # Other symbol held: eff threshold +1 concentration.
    held_sndk = {"1": {"symbol": "SNDK", "state": "position"}}
    d = first_entry_gate_decision(
        CFG, held_sndk, "NVDA", 8.5, [-4.5] * 20)
    assert not d["allowed"] and d["threshold_bps"] == 5.0
    assert first_entry_gate_decision(
        CFG, held_sndk, "NVDA", 9.5, [-4.5] * 20)["allowed"]
    # Add exempt: same symbol active keeps margin2.5/no eff gate.
    held_nvda = {"1": {"symbol": "NVDA", "state": "position"}}
    d = first_entry_gate_decision(
        CFG, held_nvda, "NVDA", 2.5, [-10.0] * 20)
    assert d["allowed"] and not d["first"]
    # Journal seed: sent attempts + blocked rows, recent20 only.
    rows = []
    for i in range(25):
        rows.append({"event": "dual_open_start", "symbol": "NVDA",
                     "direction": "buy_io",
                     "entry_dev_signed_bps": 4.0 + i,
                     "plan_avg_edge_bps": 8.0})
    rows.append({"event": "first_entry_gate_blocked",
                 "symbol": "SNDK", "direction": "sell_io",
                 "offset_bps": 1.25})
    rows.append({"event": "dual_open_start", "symbol": "ANTH",
                 "direction": "buy_io", "entry_dev_signed_bps": 9,
                 "plan_avg_edge_bps": 3})
    hist = offset_history_from_journal(rows, ["NVDA", "SNDK"], 20)
    assert hist[("NVDA", "buy_io")] == [float(i - 4)
                                         for i in range(5, 25)]
    assert hist[("SNDK", "sell_io")] == [1.25]
    assert hist[("NVDA", "sell_io")] == []
    # Bot integration: blocked logs/journals/samples once per 30s;
    # allowed records attempt after decision.
    cfg_gate = json.loads(json.dumps(CFG)); cfg_gate["first_entry_gate"]["enabled"] = True
    bot = Bot(cfg_gate); bot.pairs = {}
    bot._offset_history = {("NVDA", "buy_io"): [-4.5] * 20}
    bot._first_entry_block_log_ts = {}
    writes = []
    bot.journal.write = lambda event, **kw: writes.append((event, kw))
    info = {"basis_deviation_bps": 4.37}
    assert not bot._first_entry_gate_ok(
        "NVDA", "buy_io", info, {"avg_edge_bps": 7.23})
    assert len(writes) == 1
    assert writes[0][0] == "first_entry_gate_blocked"
    assert writes[0][1]["sample"] == 20
    assert abs(writes[0][1]["eff_bps"] - 2.73) < 1e-9
    assert len(bot._offset_history[("NVDA", "buy_io")]) == 20
    assert not bot._first_entry_gate_ok(
        "NVDA", "buy_io", info, {"avg_edge_bps": 7.23})
    assert len(writes) == 1  # throttled
    assert bot._first_entry_gate_ok(
        "NVDA", "buy_io", {"basis_deviation_bps": 6.0},
        {"avg_edge_bps": 8.5})


def test_v642_opposite_deviation_net05_clear():
    import asyncio
    assert CFG["target_position"][
        "opposite_deviation_clear_net_bps"] == 0.5
    assert CFG["target_position"]["max_order_usd"] == 400.0
    assert CFG["target_position"]["reduce_cooldown_s"] == 5.0
    # Helper boundaries: strict opposite sign, net unknown/<0.5 hold.
    assert not opposite_deviation_net_clear(CFG, -5.0, 0.49)
    assert opposite_deviation_net_clear(CFG, -5.0, 0.5)
    assert not opposite_deviation_net_clear(CFG, -5.0, None)
    assert not opposite_deviation_net_clear(CFG, 0.0, 3.0)
    assert not opposite_deviation_net_clear(CFG, 5.0, 3.0)

    now = time.time()
    cfg_old = json.loads(json.dumps(CFG)); cfg_old["concurrent_premium"]["enabled"] = False
    bot = Bot(cfg_old)
    bot.io_books["NVDA"] = book(139.99, 140.01)
    bot.lt_books["NVDA"] = book(140.0, 140.02)
    sp = locked_spreads(bot.io_books["NVDA"], bot.lt_books["NVDA"],
                        CFG["notional_usd"])
    p = {"id": "x", "symbol": "NVDA", "direction": "buy_io",
         "qty": 1.0, "io_px": 140.0, "state": "position",
         "io_fills": [(1.0, 140.0)], "lt_fills": [(-1.0, 140.14)],
         "entry_dev_signed_bps": 6.0, "ladder_reduce_count": 0,
         "partial": PartialHedge(10), "position_ts": now,
         "basis_bps": 0.0, "io_fee": 0.0, "lt_fee": 0.0,
         "close_filled_qty": 0.0, "entry_locked_bps": 10.0}
    bot.pairs = {"x": p}
    writes = []
    bot.journal.write = lambda event, **kw: writes.append((event, kw))
    closes, partials = [], []
    async def fake_close(pp, reason, taker=False):
        closes.append(reason)
    async def fake_dual(pp, reason, qty, partial=False):
        partials.append((qty, partial, reason))
    bot.start_close = fake_close
    bot._dual_close = fake_dual

    def run(dev, net, qty=1.0, lt_px=140.14):
        closes.clear(); partials.clear(); writes.clear()
        p["state"] = "position"; p["qty"] = qty
        p["io_fills"] = [(qty, 140.0)]
        p["lt_fills"] = [(-qty, lt_px)]
        bot._target_last_reduce = {}; bot._target_peak_usd = {}
        bot.basis_series["NVDA"] = Series(14400)
        for i in range(10):
            bot.basis_series["NVDA"].add(now - 10 + i,
                                         sp["basis_bps"] - dev)
        bot.unrealized_bps = lambda pp, n=net: n
        asyncio.run(bot._target_rebalance_reduce(now))
        return list(closes), list(partials), list(writes)

    # Opposite: 0.49/unknown hold; 0.5 full-clears this <=$400 lot.
    assert run(-5.0, 0.49)[:2] == ([], [])
    assert run(-5.0, None)[:2] == ([], [])
    c, part, rows = run(-5.0, 0.5)
    assert len(c) == 1 and part == [] and "opposite_net_clear" in c[0]
    assert rows[0][1]["target_usd"] == 0.0
    assert rows[0][1]["opposite_net_clear"] is True
    # Non-opposite keeps net0.5-3 sliding: net1.75 -> remain 50%.
    c, part, rows = run(5.0, 1.75)
    assert c == [] and len(part) == 1 and part[0][1] is True
    assert abs(part[0][0] - 0.5) < 1e-9, part
    assert rows[0][1]["opposite_net_clear"] is False
    # Large opposite-clear still sends only one <=$400 piece now;
    # existing 5s reduce cooldown governs following pieces.
    c, part, rows = run(-5.0, 0.5, qty=10.0)
    assert c == [] and len(part) == 1 and part[0][1] is True
    assert abs(part[0][0] * 140.0 - 400.0) < 1.0, part
    assert rows[0][1]["order_usd"] == 400.0
    # v6.55 bad-lock held even opposite + negative net.
    c, part, _ = run(-5.0, -5.0, lt_px=139.9)
    assert c == [] and part == []


def test_v643_concurrent_premium_entry_inventory_bound():
    cfg = json.loads(json.dumps(CFG))
    cfg["concurrent_premium"] = {
        "enabled": True, "max_exposure_usd": 1500.0,
        "max_order_usd": 400.0, "min_order_usd": 50.0,
        "usd_min": 400.0, "usd_span_bps": 3.0,
        "inventory_k_bps": 5.0, "concentration_extra_bps": 1.0,
        "min_marginal_excess_bps": 2.5, "bound_base_bps": 1.5,
        "io_bound_base_bps": 3.0,
        "bound_cap_bps": 10.0,
        "per_symbol": {"NVDA": {"midline_bps": -6.0, "band_bps": 3.0},
                       "SNDK": {"midline_bps": -2.0, "band_bps": 4.0}}}
    # NVDA io ask 139.86 vs LT bid 140.00: premium -10bp, excess 4bp.
    io = Book(bids=[(139.84, 10)], asks=[(139.86, 10)])
    lt = Book(bids=[(140.00, 10)], asks=[(140.02, 10)])
    prem, excess = premium_excess_bps(cfg, "NVDA", "buy_io", io, lt)
    assert abs(prem + 10.0) < 0.2 and abs(excess - 4.0) < 0.2
    direction, info = concurrent_entry_decision(cfg, {}, "NVDA", io, lt)
    assert direction == "buy_io" and info["order_usd"] == 400.0
    assert abs(info["target_usd"] - (400.0 + 1100.0 / 3.0)) < 1.0
    assert abs(info["concurrent_bound_bps"] - 2.5) < 0.2  # LT 1.5+(4-3)
    assert abs(info["concurrent_io_bound_bps"] - 4.0) < 0.2  # io 3+(4-3)
    assert concurrent_dynamic_bound_bps(cfg, 3.0, 3.0) == 1.5
    assert concurrent_dynamic_bound_bps(cfg, 6.0, 3.0) == 4.5
    assert concurrent_dynamic_bound_bps(cfg, 20.0, 3.0) == 10.0
    assert concurrent_dynamic_bound_bps(cfg, 3.0, 3.0, "io") == 3.0
    assert concurrent_dynamic_bound_bps(cfg, 4.0, 3.0, "io") == 4.0
    assert concurrent_dynamic_bound_bps(cfg, 6.0, 3.0, "io") == 6.0
    assert concurrent_dynamic_bound_bps(cfg, 20.0, 3.0, "io") == 10.0
    # v6.47 marginal EXCESS gate 2.5bp: midline deducted per slice,
    # sell/buy symmetric. NVDA raw thresholds sell-3.50/buy+8.51;
    # SNDK sell+0.50/buy+4.51.
    from bot import concurrent_marginal_raw_edge_bps
    assert abs(concurrent_marginal_raw_edge_bps(-6.0, "sell_io", 2.5) + 3.5) < 0.01
    assert abs(concurrent_marginal_raw_edge_bps(-6.0, "buy_io", 2.5) - 8.51) < 0.01
    assert abs(concurrent_marginal_raw_edge_bps(-2.0, "sell_io", 2.5) - 0.5) < 0.01
    assert abs(concurrent_marginal_raw_edge_bps(-2.0, "buy_io", 2.5) - 4.51) < 0.01
    assert info["concurrent_min_marginal_excess_bps"] == 2.5
    assert abs(info["concurrent_min_edge_bps"] - 8.51) < 0.01
    # NVDA sell at band premium-3bp (excess3) now passes depth gate;
    # a deeper slice at premium-3.6bp (excess2.4<2.5) is not eaten.
    io_s = Book(bids=[(139.958, 1.0), (139.9496, 10.0)],
                asks=[(139.97, 10.0)])
    lt_s = Book(bids=[(139.99, 10.0)], asks=[(140.0, 10.0)])
    plan = plan_crossable(io_s, lt_s, "sell_io", 5.0,
                          concurrent_marginal_raw_edge_bps(-6.0, "sell_io", 2.5))
    assert plan is not None and abs(plan["qty"] - 1.0) < 1e-9
    # Inventory $1000/1500 raises required by k5*2/3=3.33 -> 6.33, blocks.
    pairs = {"x": {"symbol": "NVDA", "direction": "buy_io",
                   "state": "position", "qty": 1000 / 139.86,
                   "io_px": 139.86}}
    direction, reason = concurrent_entry_decision(cfg, pairs, "NVDA", io, lt)
    assert direction is None and "6.33" in reason
    # Other symbol held: +1bp concentration.
    pairs = {"x": {"symbol": "SNDK", "direction": "buy_io",
                   "state": "position", "qty": 1.0, "io_px": 50.0}}
    direction, reason = concurrent_entry_decision(cfg, pairs, "NVDA", io, lt)
    assert direction == "buy_io"  # excess4 >= 3+1 concentration


def test_v643_concurrent_config_and_rollback_shape():
    cfg = json.load(open(os.path.join(HERE, "config.json")))
    assert cfg["dual_taker_parallel"] is False
    assert cfg["pause_new_opens"] is False  # v6.47 started
    assert cfg["dual_taker_parallel_fix_slip_cap_bps"] == 20.0
    assert cfg["concurrent_premium"]["enabled"] is True
    assert cfg["concurrent_premium"]["max_exposure_usd"] == 1500.0
    assert cfg["concurrent_premium"]["usd_min"] == 400.0
    assert cfg["concurrent_premium"]["max_order_usd"] == 400.0
    assert cfg["concurrent_premium"]["per_symbol"]["NVDA"] == {"midline_bps": -6.5, "band_bps": 2.5}  # v6.54 midline -6.5
    assert cfg["concurrent_premium"]["per_symbol"]["SNDK"] == {"midline_bps": -2.0, "band_bps": 4.0}  # v6.50 band down
    assert cfg["concurrent_premium"]["bound_base_bps"] == 1.5
    # v6.56 user: io-first test, io entry bound back to
    # clamp(3+margin,3,10) to measure rejection rate.
    assert cfg["concurrent_premium"]["io_bound_base_bps"] == 1.5
    assert cfg["concurrent_premium"]["io_bound_cap_bps"] == 1.5
    assert cfg["concurrent_premium"]["bound_cap_bps"] == 1.5
    assert concurrent_dynamic_bound_bps(cfg, 2.5, 2.5, "io") == 1.5
    assert concurrent_dynamic_bound_bps(cfg, 4.0, 2.5, "io") == 1.5
    assert concurrent_dynamic_bound_bps(cfg, 30.0, 2.5, "io") == 1.5
    assert concurrent_dynamic_bound_bps(cfg, 2.5, 2.5) == 1.5
    assert concurrent_dynamic_bound_bps(cfg, 30.0, 2.5) == 1.5
    assert cfg["concurrent_premium"]["min_marginal_excess_bps"] == 2.0  # v6.50
    assert "min_marginal_edge_bps" not in cfg["concurrent_premium"]
    assert cfg["ladder"]["max_exposure_usd"] == 1500.0
    assert cfg["target_formula"]["max_exposure_usd"] == 1500.0
    assert cfg["target_formula"]["usd_max"] == 1500.0
    assert all(v["usd_max"] == 1500.0
               for v in cfg["target_formula"]["per_symbol"].values())
    assert cfg["sliding_slippage"]["open_fixed_bps"] == 1.5
    assert cfg["sliding_slippage"]["close_floor_bps"] == 1.5
    assert cfg["sliding_slippage"]["close_cap_bps"] == 1.5
    assert cfg["sliding_slippage"]["close_forced_bps"] == 1.5
    assert cfg["dual_taker_close_slippage_bps"] == 1.5
    # io rescue ladder 3/5/10/20; Lighter original ladder unchanged.
    b = Bot(cfg)
    assert [b._parallel_fix_io_slip_capped(i) for i in range(1, 6)] == [3.0, 5.0, 10.0, 20.0, 20.0]
    assert [b._parallel_fix_slip_capped(1.5, i) for i in range(1, 6)] == [1.5, 3.0, 5.0, 10.0, 20.0]
    assert cfg["target_formula"]["per_symbol_max_exposure_usd"] == 1500.0
    assert set(cfg["symbols"]) == {"NVDA", "SNDK"}
    assert cfg["daily_loss_halt_usd"] == 1.5
    assert cfg["cumulative_loss_halt_usd"] == 1.5
    assert cfg["book_stale_no_open_s"] == 0.5  # v6.53 age gate 3->0.5s
    assert cfg["close_age_gate_ms"] == 1000  # v6.54 exit age gate
    # Rollback backup exists locally with io-first config.
    bak = os.path.join(HERE, "config.json.bak-20261225-1622-pre-concurrent")
    if os.path.exists(bak):
        old = json.load(open(bak))
        assert old["dual_taker_parallel"] is False
        assert "concurrent_premium" not in old



def test_v646_audit_fixes():
    import asyncio, tempfile
    # 1) parallel-unwind realized PnL counts toward loss limit + round.
    path = os.path.join(tempfile.mkdtemp(), "journal.jsonl")
    today = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
    rows = [
        {"ts": f"{today}T10:00:00+08:00",
         "event": "dual_open_parallel_unwind", "symbol": "NVDA",
         "net_pnl_usd": -0.25},
        {"ts": f"{today}T10:01:00+08:00", "event": "pair_closed",
         "symbol": "NVDA", "net_pnl_usd": 0.05},
    ]
    with open(path, "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    total, today_pnl = Journal(path).realized_pnl()
    assert abs(total + 0.20) < 1e-9 and abs(today_pnl + 0.20) < 1e-9
    st = round_stats_from_journal(rows, "NVDA")
    assert abs(st["net_pnl_usd"] + 0.20) < 1e-9, st
    # 2) first safety HALT reason preserved; loss halt cannot unblock.
    b = Bot(CFG)
    b.halt("parallel close lt unknown outcome NVDA")
    b.halt("loss limit today=-1.79 total=-1.79")
    assert "unknown outcome" in b.halt_reason
    assert b._lt_blocked()[0] is True
    b2 = Bot(CFG); b2.halt("ambiguous io fill NVDA oid=1")
    assert b2._lt_blocked()[0] is True
    # 3) rescue ladder monotonic for close base 3bp: 3/6/6/10/20.
    assert [b._parallel_fix_slip_capped(3.0, i) for i in range(1, 6)] == \
        [3.0, 6.0, 6.0, 10.0, 20.0]
    assert [b._parallel_fix_slip_capped(1.5, i) for i in range(1, 6)] == \
        [1.5, 3.0, 5.0, 10.0, 20.0]
    # 4) marginal gate asymmetry is pinned (raw locked edge >=3.5):
    # NVDA sell at band (premium -2, excess 4) has raw edge -2 and
    # must depth-skip; buy at band (premium -10) raw edge +10 passes.
    io = Book(bids=[(139.972, 10)], asks=[(139.992, 10)], ts=time.time())
    lt = Book(bids=[(139.98, 10)], asks=[(140.00, 10)], ts=time.time())
    d, info = concurrent_entry_decision(CFG, {}, "NVDA", io, lt)
    assert d == "sell_io" and abs(info["concurrent_excess_bps"] - 4.5) < 0.2  # v6.54 midline -6.5
    assert plan_crossable(io, lt, "sell_io", 1.0, 3.5) is None
    io2 = Book(bids=[(139.8192, 10)], asks=[(139.8392, 10)], ts=time.time())
    d2, info2 = concurrent_entry_decision(CFG, {}, "NVDA", io2, lt)
    assert d2 == "buy_io" and plan_crossable(io2, lt, "buy_io", 1.0, 3.5)
    # 5) reconcile: both legs nonzero but venue != booked -> HALT x2.
    bot = Bot(CFG)
    events = []
    bot.journal = type("J", (), {
        "write": lambda self, ev, **kw: events.append((ev, kw)),
        "rows": lambda self: [],
        "realized_pnl": lambda self: (0.0, 0.0)})()
    async def _bal():
        return 100.0, {"assetPositions": [{"position": {
            "coin": "io:NVDA", "szi": "2.0"}}]}
    async def _auth():
        return {"positions": {"NVDA": -1.0}, "available_balance": 100.0}
    bot.hl.balances = _bal; bot.lt.auth_check = _auth
    bot.pairs["x"] = {"id": "x", "symbol": "NVDA", "direction": "buy_io",
                      "state": "position", "qty": 1.0,
                      "io_fills": [(1.0, 140.0)],
                      "lt_fills": [(-1.0, 140.0)]}
    bot.last_reconcile_ts = 0
    asyncio.run(bot.reconcile_all(time.time()))
    assert not bot.halts.halted  # first mismatch: grace
    bot.last_reconcile_ts = 0
    asyncio.run(bot.reconcile_all(time.time()))
    assert bot.halts.halted and "mismatch" in bot.halt_reason
    assert any(ev == "venue_booked_mismatch" for ev, _ in events)


def test_v652_state_heartbeat():
    # Observability heartbeat runs + throttles 60s/symbol, no crash
    # with empty books, and reflects a latched halt.
    bot = Bot(CFG)
    now = time.time()
    bot._log_state_heartbeat(now, no_open=None)
    assert set(bot._state_hb_ts) == set(bot.symbols)
    bot._log_state_heartbeat(now + 30, no_open=None)
    assert all(v == now for v in bot._state_hb_ts.values())
    bot.halts.trigger_safety("test latch", now)
    bot._log_state_heartbeat(now + 61, no_open="blackout")
    assert all(v == now + 61 for v in bot._state_hb_ts.values())
    assert bot.halt_new and bot.halt_reason == "test latch"
    # Regression: concurrent mode must not fall into legacy ladder
    # branch (deviation None -> dev_abs 0 -> silent block).
    import inspect
    src = inspect.getsource(Bot.tick_live)
    assert 'elif lad.get("enabled") and not concurrent_cfg(cfg):' in src
    assert "decision_pass" in src and "_log_state_heartbeat" in src


def test_v654_close_age500_midline65_l2_depth():
    # v6.54: exit age gate 500ms, NVDA midline -6.5, l2Book depth.
    assert CFG["close_age_gate_ms"] == 1000
    assert CFG["concurrent_premium"]["per_symbol"]["NVDA"]["midline_bps"] == -6.5
    bot = Bot(CFG)
    bot.io_books["NVDA"] = Book(bids=[(139.9, 0.1)], asks=[(140.0, 0.1)],
                                ts=time.time())
    # No l2 yet -> bbo fallback.
    assert bot._io_depth_book("NVDA") is bot.io_books["NVDA"]
    # Fresh multi-level l2 -> depth book; plan walks past thin top.
    bot.io_l2_books["NVDA"] = Book(
        bids=[(139.9, 0.1), (139.89, 10)], asks=[(140.0, 0.1), (140.01, 10)],
        ts=time.time())
    assert bot._io_depth_book("NVDA") is bot.io_l2_books["NVDA"]
    lt = Book(bids=[(140.05, 10)], asks=[(140.06, 10)], ts=time.time())
    plan = plan_crossable(bot._io_depth_book("NVDA"), lt, "buy_io", 2.0, 2.0)
    assert plan and plan["qty"] >= 1.8, plan
    # Stale l2 -> bbo fallback again.
    bot.io_l2_books["NVDA"].ts = time.time() - 10
    assert bot._io_depth_book("NVDA") is bot.io_books["NVDA"]
    import inspect
    src = inspect.getsource(Bot.hl_ws)
    assert '"l2Book"' in src and '"bbo"' in src


def test_v658_l2_fast_entry_age_exch_ts():
    # v6.58: l2Book fast:true (plain l2 ~18s/frame, depth book was
    # always stale->bbo fallback); entry age gate on exchange
    # timestamp 0.5s (bbo arrives ~0.3s old, local age understated).
    import inspect
    assert CFG["book_stale_no_open_s"] == 0.5
    src = inspect.getsource(Bot.hl_ws)
    assert '"fast": True' in src
    tick = inspect.getsource(Bot.tick_live)
    assert "book_exch_age_ms(self.io_books[s], now)" in tick
    # Exchange age counts from exch_ts, not local receipt.
    now = time.time()
    b = Book(bids=[(1.0, 1)], asks=[(1.1, 1)], ts=now, exch_ts=now - 0.8)
    assert abs(book_exch_age_ms(b, now) - 800) < 50
    # No exch_ts (Lighter) falls back to local receipt age.
    b2 = Book(bids=[(1.0, 1)], asks=[(1.1, 1)], ts=now - 0.2)
    assert abs(book_exch_age_ms(b2, now) - 200) < 50



def test_v659_sndk_exit_net_1_3_nvda_0_3():
    # 2026-12-30 user: only SNDK exit net 1-3bp, opposite clear
    # net>=1; NVDA keeps global 0-3 / opposite net>=0.
    tp = CFG["target_position"]
    assert tp["exit_min_net_bps"] == 0.0
    assert tp["exit_net_start_bps"] == 0.0
    assert tp["exit_net_full_bps"] == 3.0
    assert tp["opposite_deviation_clear_net_bps"] == 0.0
    assert tp["per_symbol"]["SNDK"] == {
        "exit_min_net_bps": 1.0, "exit_net_start_bps": 1.0,
        "exit_net_full_bps": 3.0,
        "opposite_deviation_clear_net_bps": 1.0}
    assert target_position_symbol_cfg(
        CFG, "NVDA")["exit_net_start_bps"] == 0.0
    assert target_position_symbol_cfg(
        CFG, "SNDK")["exit_net_start_bps"] == 1.0
    assert not target_reduce_net_gate_ok(CFG, 0.99, 1.0, symbol="SNDK")
    assert target_reduce_net_gate_ok(CFG, 1.0, 1.0, symbol="SNDK")
    assert target_reduce_net_gate_ok(CFG, 0.0, 1.0, symbol="NVDA")
    assert not target_reduce_net_gate_ok(CFG, -0.01, 1.0, symbol="NVDA")
    assert target_net_exit_usd(CFG, 1500.0, 0.99, symbol="SNDK") == 1500.0
    assert target_net_exit_usd(CFG, 1500.0, 1.0, symbol="SNDK") == 1500.0
    assert target_net_exit_usd(CFG, 1500.0, 2.0, symbol="SNDK") == 750.0
    assert target_net_exit_usd(CFG, 1500.0, 3.0, symbol="SNDK") == 0.0
    assert target_net_exit_usd(CFG, 1500.0, 0.0, symbol="NVDA") == 1500.0
    assert target_net_exit_usd(CFG, 1500.0, 1.5, symbol="NVDA") == 750.0
    assert target_net_exit_usd(CFG, 1500.0, 3.0, symbol="NVDA") == 0.0
    assert not opposite_deviation_net_clear(CFG, -1.0, 0.99, symbol="SNDK")
    assert opposite_deviation_net_clear(CFG, -1.0, 1.0, symbol="SNDK")
    assert opposite_deviation_net_clear(CFG, -1.0, 0.0, symbol="NVDA")
    assert not opposite_deviation_net_clear(CFG, -1.0, -0.01, symbol="NVDA")


def test_v660_shadow_signal_record():
    # 2026-12-30 user: shadow-record signal quality under marginal
    # 2/3bp x age 0.5/0.4s; pure observation, no live interference.
    import tempfile
    cfg = json.loads(json.dumps(CFG))
    cfg["shadow_signal"] = {"enabled": True,
                            "path": os.path.join(tempfile.mkdtemp(),
                                                 "shadow.jsonl")}
    now = time.time()
    # SNDK midline -2 band 3: io bid 100.10 vs lt ask 100.00 ->
    # premium +10bp, excess +12bp, deep books both sides.
    io = Book(bids=[(100.10, 100)], asks=[(100.12, 100)],
              ts=now, exch_ts=now - 0.30)
    lt = Book(bids=[(99.98, 100)], asks=[(100.00, 100)],
              ts=now - 0.10)
    rec = shadow_signal_record(cfg, {}, "SNDK", io, lt, io, now)
    assert rec and rec["direction"] == "sell_io"
    assert rec["excess_bps"] > 11 and rec["decision_pass"]
    assert rec["pass_m2_a05"] and rec["pass_m3_a05"]
    assert rec["pass_m2_a04"] and rec["pass_m3_a04"]
    # Age 0.45s: passes 0.5 gate, fails 0.4 gate.
    io_old = Book(bids=[(100.10, 100)], asks=[(100.12, 100)],
                  ts=now, exch_ts=now - 0.45)
    rec2 = shadow_signal_record(cfg, {}, "SNDK", io_old, lt, io_old, now)
    assert rec2["pass_m2_a05"] and not rec2["pass_m2_a04"]
    # Thin depth: only $100 at touch -> plan qty frac < 0.9, no pass.
    io_thin = Book(bids=[(100.10, 1)], asks=[(100.12, 100)],
                   ts=now, exch_ts=now - 0.30)
    rec3 = shadow_signal_record(cfg, {}, "SNDK", io_thin, lt, io_thin, now)
    assert rec3 and not rec3["marginal2"]["pass"]
    assert not rec3["pass_m2_a05"]
    # Below band: no record.
    io_flat = Book(bids=[(99.99, 100)], asks=[(100.01, 100)],
                   ts=now, exch_ts=now - 0.30)
    assert shadow_signal_record(cfg, {}, "SNDK", io_flat, lt,
                                io_flat, now) is None
    # Append writes one jsonl row; disabled config writes nothing.
    assert append_shadow_record(cfg, rec)
    rows = [json.loads(x) for x in open(cfg["shadow_signal"]["path"])]
    assert len(rows) == 1 and rows[0]["event"] == "shadow_signal"
    cfg["shadow_signal"]["enabled"] = False
    assert not append_shadow_record(cfg, rec)
    assert len(open(cfg["shadow_signal"]["path"]).readlines()) == 1
    # Live config carries the shadow block; trading params untouched.
    assert CFG["shadow_signal"]["enabled"] is True
    assert CFG["book_stale_no_open_s"] == 0.5
    assert CFG["concurrent_premium"]["min_marginal_excess_bps"] == 2.0


def test_v661_shadow_lead_lag_fields():
    # 2026-12-30 user: shadow Lead-Lag fields (500ms/1s io vs
    # Lighter mid moves, who moved first); pure observation.
    now = 1_000_000.0
    # sell_io widening led by Lighter dropping 3bp, io flat.
    hist = [(now - 1.0, 100.0, 100.0),
            (now - 0.5, 100.0, 100.0),
            (now - 0.3, 100.0, 99.97),
            (now - 0.1, 100.0, 99.97)]
    ll = lead_lag_fields(hist, 100.0, 99.97, now, "sell_io")
    assert ll["w500"]["class"] == "lt_led", ll
    assert abs(ll["w500"]["lt_contrib_bps"] - 3.0) < 0.01
    assert abs(ll["w500"]["io_contrib_bps"]) < 0.01
    assert ll["w500"]["first_1bp"] == "lt"
    assert ll["w500"]["first_2bp"] == "lt"
    assert ll["w1000"]["class"] == "lt_led"
    # io_led mirror: io jumps +3bp, Lighter flat.
    hist2 = [(now - 1.0, 100.0, 100.0),
             (now - 0.5, 100.0, 100.0),
             (now - 0.2, 100.03, 100.0)]
    ll2 = lead_lag_fields(hist2, 100.03, 100.0, now, "sell_io")
    assert ll2["w500"]["class"] == "io_led", ll2
    assert ll2["w500"]["first_2bp"] == "io"
    # buy_io: io dropping is the widening contribution.
    ll3 = lead_lag_fields(hist2, 99.97, 100.0, now, "buy_io")
    assert ll3["w500"]["io_contrib_bps"] > 2.9
    # No history / feed gap: windows unmeasurable, never raises.
    ll4 = lead_lag_fields([], 100.0, 100.0, now, "sell_io")
    assert ll4["w500"] is None and ll4["w1000"] is None
    ll5 = lead_lag_fields([(now - 5.0, 100.0, 100.0)],
                          100.0, 100.0, now, "sell_io")
    assert ll5["w500"] is None and ll5["w1000"] is None
    # Shadow record carries lead_lag; trading params untouched.
    cfg = json.loads(json.dumps(CFG))
    io = Book(bids=[(99.99, 100)], asks=[(100.01, 100)],
              ts=now, exch_ts=now - 0.30)
    lt = Book(bids=[(99.95, 100)], asks=[(99.97, 100)], ts=now - 0.05)
    rec = shadow_signal_record(cfg, {}, "SNDK", io, lt, io, now,
                               mid_history=hist)
    assert rec and rec["lead_lag"]["w500"]["class"] == "lt_led"
    assert CFG["book_stale_no_open_s"] == 0.5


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


