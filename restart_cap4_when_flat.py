#!/usr/bin/env python3
"""Wait until Lighter-io bot is flat on BOTH venues (no positions, no open
orders, no in-flight open/close in journal), then restart it so the
cap-4 config (max_pairs=4) takes effect. User 2026-12-20: do NOT restart
with a position. Race guard: SIGSTOP the bot, re-verify flat via venue
APIs while frozen, only then terminate; if a position appeared, SIGCONT
and keep waiting. Gives up after 7 days."""
import asyncio, json, os, signal, subprocess, sys, time
from datetime import datetime, timezone, timedelta

BASE = "/root/lighter-io"
sys.path.insert(0, BASE)
import bot as B

CST = timezone(timedelta(hours=8))
DEADLINE = time.time() + 7 * 86400
POLL_S = 20


def log(*a):
    print(datetime.now(CST).strftime("%F %T"), *a, flush=True)


async def check_flat(hl, lt):
    _, state = await hl.balances()
    io_pos = {}
    for ap in state.get("assetPositions") or []:
        pos = ap.get("position") or {}
        sym = (pos.get("coin") or "").split(":")[-1]
        qty = float(pos.get("szi") or 0)
        if sym and qty != 0:
            io_pos[sym] = qty
    orders = await hl.info({"type": "openOrders", "user": hl.main,
                            "dex": hl.dex}) or []
    auth = await lt.auth_check()
    lt_pos = auth.get("positions") or {}
    lt_orders = int(auth.get("open_order_count") or 0)
    flat = not io_pos and not orders and not lt_pos and lt_orders == 0 \
        and auth.get("ok")
    return flat, {"io_pos": io_pos, "io_orders": len(orders),
                  "lt_pos": lt_pos, "lt_orders": lt_orders,
                  "lt_ok": auth.get("ok")}


def journal_inflight(within_s=90):
    try:
        lines = open(os.path.join(BASE, "journal.jsonl")).readlines()[-80:]
    except OSError:
        return False
    now = time.time()
    for line in lines:
        try:
            r = json.loads(line)
            ts = datetime.fromisoformat(r["ts"]).timestamp()
        except Exception:
            continue
        if now - ts <= within_s and r.get("event") in (
                "dual_open_start", "close_start", "dual_close_start",
                "maker_placed", "position_open"):
            return True
    return False


def bot_pid():
    try:
        return int(open(os.path.join(BASE, "bot.pid")).read().strip())
    except Exception:
        return None


def alive(pid):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        cmd = open(f"/proc/{pid}/cmdline", "rb").read().decode(
            errors="ignore")
        return "bot.py" in cmd
    except OSError:
        return False


def start_bot():
    with open(os.path.join(BASE, "bot.out"), "ab") as out:
        p = subprocess.Popen(["python3", "bot.py", "run"], cwd=BASE,
                             stdout=out, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL,
                             start_new_session=True)
    open(os.path.join(BASE, "bot.pid"), "w").write(str(p.pid) + "\n")
    return p.pid


async def main():
    cfg = json.load(open(os.path.join(BASE, "config.json")))
    assert cfg["max_pairs"] == 4 and cfg["max_pairs_per_symbol"] == 4, cfg
    hl, lt = B.HLClient(cfg), B.LighterClient(cfg)
    log("watcher start, cap4 pending, bot pid", bot_pid())
    while time.time() < DEADLINE:
        try:
            flat, detail = await check_flat(hl, lt)
        except Exception as e:
            log("check error", repr(e))
            await asyncio.sleep(POLL_S)
            continue
        pid = bot_pid()
        if not alive(pid):
            log("bot not alive", pid, detail)
            if flat:
                new = start_bot()
                log("started bot (was down, flat) pid", new)
                return
            log("bot down WITH position; not restarting per user rule")
            return
        if flat and not journal_inflight():
            log("flat candidate", detail)
            await asyncio.sleep(10)
            flat2, detail2 = await check_flat(hl, lt)
            if not flat2 or journal_inflight():
                log("no longer flat", detail2)
                continue
            pid = bot_pid()
            if not alive(pid):
                continue
            os.kill(pid, signal.SIGSTOP)
            try:
                await asyncio.sleep(2)
                flat3, detail3 = await check_flat(hl, lt)
            except Exception as e:
                os.kill(pid, signal.SIGCONT)
                log("frozen check error, resumed", repr(e))
                await asyncio.sleep(60)
                continue
            if not flat3:
                os.kill(pid, signal.SIGCONT)
                log("position appeared while frozen, resumed old bot",
                    detail3)
                await asyncio.sleep(60)
                continue
            log("confirmed flat while frozen, restarting pid", pid, detail3)
            os.kill(pid, signal.SIGTERM)
            os.kill(pid, signal.SIGCONT)
            for _ in range(30):
                if not alive(pid):
                    break
                await asyncio.sleep(0.5)
            if alive(pid):
                os.kill(pid, signal.SIGKILL)
                await asyncio.sleep(2)
            new = start_bot()
            await asyncio.sleep(12)
            log("restarted cap4 bot pid", new, "alive", alive(new))
            try:
                tail = open(os.path.join(BASE, "bot.log")).readlines()[-15:]
                for line in tail:
                    log("bot.log:", line.rstrip())
            except OSError:
                pass
            return
        await asyncio.sleep(POLL_S)
    log("deadline 7d reached, cap4 still pending")


if __name__ == "__main__":
    asyncio.run(main())
