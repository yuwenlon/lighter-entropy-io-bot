#!/usr/bin/env python3
"""Telegram push watcher for Lighter-io v2 bot (read-only).
Tails /root/lighter-io/journal.jsonl only. Pushes position_open
(real entry_locked bp), pair_closed (fills net incl io fees,
funding unknown), halt/naked_leg/hedge-error alerts.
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
    def feed(self, e):
        t, sym = e.get("event"), e.get("symbol")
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

def event_msg(e, tr):
    t = e.get("event")
    if t == "position_open":
        return tr.open_msg(e)
    if t == "pair_closed":
        net = e.get("net_pnl_usd") or 0
        icon = "🟢" if net >= 0 else "🔴"
        return (f"{PREFIX} {icon} 平仓 {e.get('symbol')} 净盈亏 ${net:+.4f}"
                f"（fills含io费 ${e.get('io_fee_usd',0):.4f}，资金费未知）\n"
                f"原因 {e.get('reason')} · {fmt_ts(e.get('ts',''))}")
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
    log(f"watcher up, offset={st['offset']} queued={len(st['queue'])}")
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
