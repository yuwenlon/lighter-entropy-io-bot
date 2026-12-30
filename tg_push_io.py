#!/usr/bin/env python3
"""Telegram push watcher for Lighter-io v2 bot (read-only).
Tails /root/lighter-io/journal.jsonl only. Pushes every hedged
position_open (first of round = 开仓, later = 加仓, with notional
and real locked bps) and every reduce (pair_closed target-position
and ladder_reduce = 减仓, with amount and PnL; 2026-12-29 user),
pair_closed (WHOLE-pair fills net incl io
fees = close step + prior ladder_reduce booked, funding unknown;
2026-12-23 ANTH close-step-only push showed -$1.1698 for a pair
that really made +$0.0428), halt/naked_leg/hedge-error alerts, and
every dual_open_parallel_unwind (2026-12-28 user: io IOC rejected,
Lighter leg filled then unwound naked -- push each one with symbol,
unwind PnL and segment cumulative; cumulative resets on
loss_limit_reset and is seeded from journal history at startup).
Dedupe: persisted offset + queue; first run seeds at journal end
and sends one status message. 429 ladder mirrors spread-bot watcher.
"""
from __future__ import annotations
import json, os, sys, time
import urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

CST = timezone(timedelta(hours=8))
DIR = Path("/root/lighter-io")
JOURNAL = DIR / "journal.jsonl"
STATE = DIR / "tg_push_io_state.json"
ENV_FILE = Path("/root/spread-bot/tg_push.env")
POLL_SEC = 10
PACING = 3.5
LADDER = (300.0, 900.0, 1800.0, 3600.0)
PREFIX = "【Lighter-io v2】"
_blocked = 0.0
_s429 = 0
_sfail = 0
_last_ok = 0.0

def now_cst():
    return datetime.now(CST).strftime("%m-%d %H:%M:%S")

def log(m):
    print(f"[{now_cst()}] {m}", flush=True)

def load_env():
    env = {}
    try:
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return env

class RateLimited(Exception):
    def __init__(self, ra):
        self.ra = ra

def send_once(env, text):
    global _s429, _sfail, _last_ok
    wait = max(_blocked - time.time(), _last_ok + PACING - time.time(), 0)
    if wait > 0:
        time.sleep(min(wait, 3700))
    url = f"https://api.telegram.org/bot{env['TG_BOT_TOKEN']}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": env["TG_CHAT_ID"], "text": text}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=20) as r:
            body = json.loads(r.read().decode())
        if not body.get("ok"):
            raise RuntimeError(str(body.get("description")))
    except urllib.error.HTTPError as e:
        if e.code == 429:
            ra = 60.0
            try:
                ra = float(json.loads(e.read().decode())["parameters"]["retry_after"])
            except Exception:
                pass
            raise RateLimited(ra)
        raise
    _s429 = 0; _sfail = 0; _last_ok = time.time()

def try_send(env, text):
    global _blocked, _s429, _sfail
    try:
        send_once(env, text)
        return True
    except RateLimited as e:
        w = max(e.ra, LADDER[min(_s429, len(LADDER) - 1)])
        _s429 += 1; _blocked = time.time() + w
        log(f"429 flood, backoff {w:.0f}s")
        return False
    except Exception as e:
        _sfail += 1
        w = min(30 * (2 ** (_sfail - 1)), 1800)
        _blocked = time.time() + w
        log(f"send failed ({type(e).__name__}: {e}), backoff {w}s")
        return False

def fmt_ts(ts):
    try:
        return datetime.fromisoformat(ts).astimezone(CST).strftime("%m-%d %H:%M:%S")
    except Exception:
        return now_cst()

class Tracker:
    def __init__(self):
        self.io = {}; self.lt = {}
        # pair_id -> sum of ladder_reduce net_pnl_usd booked so far.
        # Fallback for pair_closed rows written before bot.py carried
        # whole_pair_net_pnl_usd; seeded from journal history at
        # startup so a watcher restart does not lose prior reduces.
        self.reduce_pnl = {}
        # Symbols with a target-position round already open; cleared
        # on round_closed. Distinguishes first open (开仓) from
        # later adds (加仓); both push (2026-12-29 user).
        self.round_open = set()
        # symbol -> io fees of pairs closed in the current round.
        # round_closed rows carry no fee field; each pair_closed
        # io_fee_usd is that pair's whole entry+exit fee, so the
        # round total is their sum (2026-12-29 user: 回合结束
        # 单列 io 手续费). Seeded from journal at startup.
        self.round_fee = {}
        # dual_open_parallel_unwind cumulative PnL/count in the
        # current loss-limit segment (reset on loss_limit_reset).
        self.unwind_pnl = 0.0
        self.unwind_count = 0
    def feed(self, e):
        t, sym = e.get("event"), e.get("symbol")
        if t == "ladder_reduce" and e.get("pair_id"):
            pid = e["pair_id"]
            self.reduce_pnl[pid] = (self.reduce_pnl.get(pid, 0.0)
                                    + float(e.get("net_pnl_usd") or 0))
        if not sym:
            return
        if t in ("io_fill", "io_late_fill"):
            a = self.io.setdefault(sym, [0.0, 0.0])
            a[0] += e.get("qty", 0)
            a[1] += abs(e.get("qty", 0)) * e.get("px", 0)
        elif t == "lighter_hedge" and not e.get("closing"):
            fq = e.get("filled_qty", 0) or 0
            if fq:
                a = self.lt.setdefault(sym, [0.0, 0.0])
                a[0] += fq; a[1] += e.get("filled_quote", 0) or 0
        elif t == "pair_closed":
            self.io.pop(sym, None); self.lt.pop(sym, None)
    def open_msg(self, e):
        sym, d, qty = e["symbol"], e.get("direction"), e.get("qty")
        dc = "多 io / 空 Lighter" if d == "buy_io" else "空 io / 多 Lighter"
        lines = [f"{PREFIX} 🔵 开仓 {sym} {dc} qty={qty}", f"时间 {fmt_ts(e.get('ts',''))}"]
        io, lt = self.io.get(sym), self.lt.get(sym)
        if io and lt and io[0] and lt[0]:
            io_px = io[1] / abs(io[0]); lt_px = lt[1] / lt[0]
            locked = ((lt_px - io_px) if d == "buy_io" else (io_px - lt_px)) / io_px * 1e4
            lines.append(f"io价 {io_px:.4g} / Lighter对冲价 {lt_px:.4g}")
            lines.append(f"真实 entry_locked {locked:+.2f}bp")
        return "\n".join(lines)
    def round_open_msg(self, e, action="开仓"):
        sym, d = e["symbol"], e.get("direction")
        dc = "多 io / 空 Lighter" if d == "buy_io" else "空 io / 多 Lighter"
        notional = sum(abs(q) * px for q, px in e.get("io_fills") or [])
        lines = [f"{PREFIX} 🔵 {action} {sym} {dc} ${notional:.0f}/腿"]
        dev = e.get("entry_dev_signed_bps")
        locked = e.get("realized_entry_locked_bps")
        bits = []
        if dev is not None:
            bits.append(f"偏离 {dev:+.2f}bp")
        if locked is not None:
            bits.append(f"真实锁定 {locked:+.2f}bp")
        if bits:
            lines.append(" · ".join(bits))
        lines.append(f"时间 {fmt_ts(e.get('ts',''))}")
        return "\n".join(lines)

def event_msg(e, tr):
    t = e.get("event")
    if t == "loss_limit_reset":
        tr.unwind_pnl = 0.0
        tr.unwind_count = 0
        tr.round_fee = {}
        return None
    if t == "pair_closed" and e.get("symbol"):
        sym = e["symbol"]
        tr.round_fee[sym] = (tr.round_fee.get(sym, 0.0)
                             + float(e.get("io_fee_usd") or 0))
    if t == "dual_open_parallel_unwind":
        # io IOC rejected (0 filled), Lighter leg filled and was
        # unwound flat: realized naked-leg round-trip. Push EVERY
        # one (2026-12-28 user), no dedupe/throttle.
        pnl = float(e.get("net_pnl_usd") or 0)
        tr.unwind_pnl += pnl
        tr.unwind_count += 1
        icon = "🟢" if pnl >= 0 else "🔴"
        return (f"{PREFIX} {icon} io被拒·Lighter补平裸腿 {e.get('symbol')} "
                f"补平盈亏 ${pnl:+.4f}（fills含费，资金费未知）\n"
                f"本分段累计 {tr.unwind_count}次 ${tr.unwind_pnl:+.4f}\n"
                f"时间 {fmt_ts(e.get('ts',''))}")
    if t == "round_closed":
        tr.round_open.discard(e.get("symbol"))
        whole = float(e.get("net_pnl_usd") or 0)
        icon = "🟢" if whole >= 0 else "🔴"
        dur = e.get("duration_s")
        dur_txt = f"{dur/60:.0f}分钟" if dur else "?"
        fee = e.get("io_fee_usd")
        fee = tr.round_fee.pop(e.get("symbol"), 0.0) \
            if fee is None else float(fee)
        return (f"{PREFIX} {icon} 回合结束 {e.get('symbol')} "
                f"净盈亏 ${whole:+.4f}（含io费 ${fee:.4f}，资金费未知）\n"
                f"量 ${e.get('volume_usd',0):.0f} · 时长 {dur_txt} · "
                f"调仓 {e.get('rebalances')}次 · 被拒 {e.get('rejects')}次 · "
                f"峰值 ${e.get('peak_exposure_usd',0):.0f}/腿\n"
                f"时间 {fmt_ts(e.get('ts',''))}")
    if t == "position_open":
        if not e.get("target_position"):
            return tr.open_msg(e)
        sym = e.get("symbol")
        if not (e.get("io_filled") and e.get("lt_filled")):
            return None  # not hedged yet; naked_leg alert covers it
        action = "加仓" if sym in tr.round_open else "开仓"
        tr.round_open.add(sym)
        return tr.round_open_msg(e, action)
    if t == "ladder_reduce":
        pnl = float(e.get("net_pnl_usd") or 0)
        icon = "🟢" if pnl >= 0 else "🔴"
        fills = e.get("io_fills") or []
        remain = e.get("remain_qty")
        remain_txt = (f" · 剩余 qty={remain:.4g}" if remain else "")
        return (f"{PREFIX} {icon} 减仓 {e.get('symbol')} "
                f"本次净盈亏 ${pnl:+.4f}（含io费，资金费未知）"
                f"{remain_txt}\n"
                f"原因 {e.get('reason')} · {fmt_ts(e.get('ts',''))}")
    if t == "pair_closed":
        if e.get("target_position"):
            # Reduce step within a round (or final lot): push every
            # one with close-leg amount and whole-pair PnL.
            whole = e.get("whole_pair_net_pnl_usd")
            whole = float(e.get("net_pnl_usd") or 0) if whole is None \
                else float(whole)
            close_net = float(e.get("net_pnl_usd") or 0)
            d = e.get("direction")
            amount = sum(abs(q) * px for q, px in e.get("io_fills") or []
                         if (q < 0) == (d == "buy_io"))
            icon = "🟢" if whole >= 0 else "🔴"
            msg = (f"{PREFIX} {icon} 减仓 {e.get('symbol')} "
                   f"${amount:.0f}/腿 整对净盈亏 ${whole:+.4f}"
                   f"（含io费 ${e.get('io_fee_usd',0):.4f}，资金费未知）")
            if abs(whole - close_net) > 0.00005:
                msg += f"\n本次平仓 ${close_net:+.4f}"
            return msg + f"\n原因 {e.get('reason')} · {fmt_ts(e.get('ts',''))}"
        # Report the WHOLE pair, not just the close step: a pair that
        # ladder-reduced earlier booked part of its PnL in
        # ladder_reduce rows (never pushed). Prefer the bot's
        # whole_pair_net_pnl_usd; fall back to tracked reduces.
        close_net = float(e.get("net_pnl_usd") or 0)
        tracked = tr.reduce_pnl.pop(e.get("pair_id"), 0.0)
        ladder = e.get("ladder_booked_pnl_usd")
        ladder = tracked if ladder is None else float(ladder)
        whole = e.get("whole_pair_net_pnl_usd")
        whole = close_net + ladder if whole is None else float(whole)
        icon = "🟢" if whole >= 0 else "🔴"
        msg = (f"{PREFIX} {icon} 平仓 {e.get('symbol')} 整对净盈亏 ${whole:+.4f}"
               f"（fills含io费 ${e.get('io_fee_usd',0):.4f}，资金费未知）")
        if abs(ladder) > 0.00005:
            msg += (f"\n本次平仓 ${close_net:+.4f} + 此前减仓 ${ladder:+.4f}")
        return msg + f"\n原因 {e.get('reason')} · {fmt_ts(e.get('ts',''))}"
    if t == "halt":
        kind = e.get("kind")
        if kind == "symbol_market":
            return (f"{PREFIX} ⚠️ {e.get('symbol')} 暂停开仓（单标的行情，"
                    f"冷却5分钟自动恢复，其他标的照常）：{e.get('reason')}\n"
                    f"时间 {fmt_ts(e.get('ts',''))}")
        if kind == "symbol_market_latched":
            return (f"{PREFIX} ⚠️ {e.get('symbol')} 暂停开仓（单标的1小时内"
                    f"多次跳变，闩锁1小时后自动恢复，其他标的照常）：{e.get('reason')}\n"
                    f"时间 {fmt_ts(e.get('ts',''))}")
        note = {"market": "（全机器人行情类，冷却5分钟后自动恢复）",
                "market_latched": "（全机器人行情类1小时内多次触发，已闩锁等人工）",
                "safety": "（安全类，闩锁不自动恢复）"}.get(kind, "")
        return f"{PREFIX} ⚠️ HALT 全机器人停开新仓{note}：{e.get('reason')}\n时间 {fmt_ts(e.get('ts',''))}"
    if t == "halt_recovered":
        if e.get("kind") == "symbol_market":
            return (f"{PREFIX} ✅ {e.get('symbol')} 已自动恢复开仓"
                    f"（原触发：{e.get('reason')}）\n时间 {fmt_ts(e.get('ts',''))}")
        return (f"{PREFIX} ✅ 全机器人行情HALT已自动恢复，恢复开仓（原触发：{e.get('reason')}）\n"
                f"时间 {fmt_ts(e.get('ts',''))}")
    if t == "naked_leg":
        leg = "平仓腿" if e.get("closing") else "开仓腿"
        return (f"{PREFIX} 🚨 裸仓/对冲未齐 {e.get('symbol')} 未对冲 qty={e.get('unhedged_qty')}（{leg}）\n"
                f"时间 {fmt_ts(e.get('ts',''))}")
    if t == "close_retry_exhausted":
        return (f"{PREFIX} 🚨 平仓重试耗尽 {e.get('symbol')} x{e.get('try_count')}，已HALT停开新仓\n"
                f"时间 {fmt_ts(e.get('ts',''))}")
    if t == "pair_close_blocked":
        return f"{PREFIX} 🚨 平仓受阻 {e.get('symbol')}\n时间 {fmt_ts(e.get('ts',''))}"
    if t == "lighter_hedge" and e.get("err"):
        return (f"{PREFIX} ⚠️ Lighter对冲报错 {e.get('symbol')} attempt={e.get('attempt')} err={e.get('err')}\n"
                f"时间 {fmt_ts(e.get('ts',''))}")
    return None

def seed_reduce_pnl(tr, journal=JOURNAL, offset=None):
    """Rebuild open pairs' booked ladder_reduce sums and the set of
    symbols mid-round from journal history up to the persisted
    offset (rows past it are fed live). Closed pairs/rounds are
    dropped so nothing leaks forward; a watcher restart mid-round
    must not re-push that round's adds as a fresh open."""
    try:
        with open(journal, "rb") as f:
            chunk = f.read() if offset is None else f.read(offset)
    except OSError:
        return tr
    for line in chunk.decode(errors="replace").splitlines():
        try:
            e = json.loads(line)
        except Exception:
            continue
        if e.get("event") == "loss_limit_reset":
            tr.unwind_pnl = 0.0
            tr.unwind_count = 0
            tr.round_fee = {}
        elif e.get("event") == "dual_open_parallel_unwind":
            tr.unwind_pnl += float(e.get("net_pnl_usd") or 0)
            tr.unwind_count += 1
        if e.get("event") == "ladder_reduce" and e.get("pair_id"):
            pid = e["pair_id"]
            tr.reduce_pnl[pid] = (tr.reduce_pnl.get(pid, 0.0)
                                  + float(e.get("net_pnl_usd") or 0))
        elif e.get("event") == "pair_closed" and e.get("pair_id"):
            tr.reduce_pnl.pop(e["pair_id"], None)
        if e.get("event") == "pair_closed" and e.get("symbol"):
            sym = e["symbol"]
            tr.round_fee[sym] = (tr.round_fee.get(sym, 0.0)
                                 + float(e.get("io_fee_usd") or 0))
        elif e.get("event") == "round_closed":
            tr.round_fee.pop(e.get("symbol"), None)
        if e.get("event") == "position_open" and e.get("target_position") \
                and e.get("io_filled") and e.get("lt_filled"):
            tr.round_open.add(e.get("symbol"))
        elif e.get("event") == "round_closed":
            tr.round_open.discard(e.get("symbol"))
    return tr

def load_state():
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return None

def save_state(st):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False))
    os.replace(tmp, STATE)

def main():
    env = load_env()
    if not env.get("TG_BOT_TOKEN") or not env.get("TG_CHAT_ID"):
        log("env missing token/chat_id, exiting"); return 1
    st = load_state(); tr = Tracker()
    if st is None:
        offset = JOURNAL.stat().st_size if JOURNAL.exists() else 0
        st = {"offset": offset, "queue": [], "hedge_err_last": {}}
        st["queue"].append(f"{PREFIX} ✅ 推送已上线（开仓/平仓/HALT/裸仓告警，挂单撤单不推）\n当前空仓，NVDA 一对已于 20:02 平仓。\n时间 {now_cst()}")
        save_state(st)
        log(f"first run: seeded offset={offset}, status msg queued")
    seed_reduce_pnl(tr, JOURNAL, st["offset"])
    log(f"watcher up, offset={st['offset']} queued={len(st['queue'])} "
        f"open_reduce_pairs={len(tr.reduce_pnl)}")
    while True:
        try:
            while st["queue"] and time.time() >= _blocked:
                if try_send(env, st["queue"][0]):
                    log(f"sent: {st['queue'][0].splitlines()[0][:60]}")
                    st["queue"].pop(0); save_state(st)
                else:
                    break
            size = JOURNAL.stat().st_size if JOURNAL.exists() else 0
            if size < st["offset"]:
                st["offset"] = 0
            if size > st["offset"]:
                with open(JOURNAL, "rb") as f:
                    f.seek(st["offset"]); chunk = f.read()
                nl = chunk.rfind(b"\n")
                if nl >= 0:
                    chunk = chunk[:nl + 1]
                    st["offset"] += len(chunk)
                    for line in chunk.decode(errors="replace").splitlines():
                        try:
                            e = json.loads(line)
                        except Exception:
                            continue
                        tr.feed(e)
                        if e.get("event") == "lighter_hedge" and e.get("err"):
                            last = st["hedge_err_last"].get(e.get("symbol"), 0)
                            if time.time() - last < 600:
                                continue
                            st["hedge_err_last"][e.get("symbol")] = time.time()
                        msg = event_msg(e, tr)
                        if msg:
                            st["queue"].append(msg)
                    save_state(st)
        except Exception as e:
            log(f"loop error {type(e).__name__}: {e}")
        time.sleep(POLL_SEC)

if __name__ == "__main__":
    sys.exit(main())
