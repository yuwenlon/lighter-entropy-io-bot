"""Read-only v2 dry-run sampler: record basis/entry_locked per symbol 1/s.
Usage: python3 sample_v2.py <seconds> <outfile>. Never places orders."""
import asyncio, json, sys, time
import bot as B

async def main():
    dur = float(sys.argv[1]); out = sys.argv[2]
    cfg = json.load(open('/root/lighter-io/config.json'))
    cfg['enabled'] = False; cfg['dry_run'] = True  # sampler read-only, never orders
    # v2.2: AMD/GOOGL/META stopped trading (low io volume) but keep sampling
    for s in ('AMD', 'GOOGL', 'META'):
        cfg['symbols'].setdefault(s, {'io_isolated': s != 'GOOGL', 'ttl_s': 120,
                                      'entry_locked_min_bps': 99,
                                      'basis_deviation_min_bps': 99})
    bot = B.Bot(cfg)
    await bot.validate_meta()
    tasks = [asyncio.create_task(bot.hl_ws()), asyncio.create_task(bot.lt_ws())]
    await asyncio.sleep(5)
    t0 = time.time(); n = 0
    with open(out, 'a') as f:
        while time.time() - t0 < dur:
            now = time.time()
            for s in bot.symbols:
                io_b, lt_b = bot.io_books[s], bot.lt_books[s]
                if io_b.age(now) > 3 or lt_b.age(now) > 3:
                    continue
                sp = B.locked_spreads(io_b, lt_b, cfg['notional_usd'])
                if not sp:
                    continue
                f.write(json.dumps({
                    'ts': now, 'symbol': s, 'basis': sp['basis_bps'],
                    'entry_buy': sp['buy_io']['entry'], 'exit_buy': sp['buy_io']['exit'],
                    'entry_sell': sp['sell_io']['entry'], 'exit_sell': sp['sell_io']['exit'],
                    'io_bid': io_b.bid, 'io_ask': io_b.ask,
                    'lt_bid': lt_b.bid, 'lt_ask': lt_b.ask}) + '\n')
                n += 1
            f.flush()
            await asyncio.sleep(1)
    for t in tasks:
        t.cancel()
    print('samples', n, 'elapsed', round(time.time() - t0, 1))

asyncio.run(main())
