"""Pause flatten: cancel io orders, market-close all io/Lighter positions.
Run on Altare in /root/lighter-io. Prints fills; appends journal events."""
import asyncio, json, time, urllib.request, uuid
import bot as B

async def main():
    cfg = json.load(open('/root/lighter-io/config.json'))
    bot = B.Bot(cfg)
    await bot.validate_meta()
    # cancel io open orders
    orders = await bot.hl.info({"type": "openOrders", "user": bot.hl.main, "dex": bot.hl.dex})
    for o in orders or []:
        sym = o["coin"].split(":")[-1]
        if sym in bot.symbols:
            print("cancel", sym, o["oid"], await bot.hl.cancel(sym, o["oid"]))
    await asyncio.sleep(1)
    # io positions
    _, state = await bot.hl.balances()
    io_pos = {}
    for p in state.get("assetPositions", []):
        q = p["position"]; szi = float(q["szi"])
        if szi != 0:
            io_pos[q["coin"].split(":")[-1]] = (szi, float(q["entryPx"]))
    auth = await bot.lt.auth_check()
    lt_pos = auth.get("positions_detail", {})
    print("io_pos", io_pos)
    print("lt_pos", lt_pos)
    results = {}
    for sym in sorted(set(io_pos) | set(lt_pos)):
        res = {}
        # io close IOC at current bid/ask -/+ 20bp
        if sym in io_pos:
            szi, entry = io_pos[sym]
            book = await bot.hl.info({"type": "l2Book", "coin": f"io:{sym}"})
            lv = book["levels"]
            bid, ask = float(lv[0][0]["px"]), float(lv[1][0]["px"])
            is_buy = szi < 0
            px = ask * 1.002 if is_buy else bid * 0.998
            cloid = "0x" + uuid.uuid4().hex
            r = await bot.hl.place_ioc(sym, is_buy, px, abs(szi), True, cloid)
            print(sym, "io IOC", "buy" if is_buy else "sell", abs(szi), "px", px, "bid/ask", bid, ask, json.dumps(r)[:500])
            res["io_resp"] = r; res["io_qty"] = szi; res["io_entry"] = entry
            res["io_book"] = [bid, ask]
        # lighter close IOC at current ask/bid +/- 20bp
        if sym in lt_pos:
            qty = lt_pos[sym]["qty"]; entry = lt_pos[sym]["entry_px"]
            mid = bot.lt.meta[sym]["market_id"]
            url = f"https://mainnet.zklighter.elliot.ai/api/v1/orderBookOrders?market_id={mid}&limit=5"
            d = json.load(urllib.request.urlopen(url, timeout=10))
            lt_ask = min(float(x["price"]) for x in d["asks"]) if d.get("asks") else None
            lt_bid = max(float(x["price"]) for x in d["bids"]) if d.get("bids") else None
            is_ask = qty > 0  # long -> sell(ask); short -> buy
            worst = (lt_bid * 0.998) if is_ask else (lt_ask * 1.002)
            filled, quote, err = await bot.lt.ioc_order(sym, is_ask, abs(qty), worst, True, bot.next_client_idx())
            print(sym, "lt IOC", "sell" if is_ask else "buy", abs(qty), "worst", worst,
                  "bid/ask", lt_bid, lt_ask, "filled", filled, "quote", quote, "err", err)
            res["lt_filled"] = filled; res["lt_quote"] = quote; res["lt_err"] = err
            res["lt_qty"] = qty; res["lt_entry"] = entry; res["lt_book"] = [lt_bid, lt_ask]
        results[sym] = res
        bot.journal.write("manual_flatten_pause", symbol=sym, **{k: v for k, v in res.items() if k != "io_resp"},
                          io_resp=json.dumps(res.get("io_resp"))[:800] if res.get("io_resp") else None)
    await asyncio.sleep(2)
    _, state = await bot.hl.balances()
    print("io positions after:", [(p["position"]["coin"], p["position"]["szi"]) for p in state.get("assetPositions", []) if float(p["position"]["szi"]) != 0])
    orders = await bot.hl.info({"type": "openOrders", "user": bot.hl.main, "dex": bot.hl.dex})
    print("io open orders after:", orders)
    auth = await bot.lt.auth_check()
    print("lt positions after:", auth.get("positions"), "avail", auth.get("available_balance"), "collat", auth.get("collateral"))
    spot = await bot.hl.info({"type": "spotClearinghouseState", "user": bot.hl.main})
    print("spot:", [(b["coin"], b["total"]) for b in spot["balances"] if float(b["total"]) > 0])

asyncio.run(main())
