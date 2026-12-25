# Pre-concurrent backup 2026-12-25

io-first version before concurrent premium test. Backup branch `backup/pre-concurrent-20261225`. Config is `config.example.json` with account/key paths redacted; no keys, tokens, journal, or basis data included.

Rollback: restore bot.py/config.json/test_bot.py/tg_push_io.py from local/Tokyo `*.bak-20261225-1622-pre-concurrent`, restart single instance, verify flat/HALT/config.

---

# Lighter 主网 × Entropy io 差价机器人

结构：io ALO post-only 限价 maker + Lighter 主网 IOC taker 对冲，平仓同理。

## 当前状态（2026-12-18 19:28 暂停，v2 重设计）
- **实盘已暂停**：进程已停、两边持仓全部市价平掉全空、无挂单，
  config `enabled=false, dry_run=true` 防误启。未经用户批准不启用实盘。
- v1 实盘账目（18:00–19:28，fills 含 io 费、资金费未知）：
  10 对全亏，累计已实现 **−$0.716**，与两边余额差精确对上
  （Lighter $100.003→$99.459，HL spot $106.877→$106.705）。
- v1 失败根因（journal 拆账）：挂单报价 entry_locked 均值 +5.7bp，
  成交单报价 +4.2bp，但真实成交锁定仅 −3.2bp（逆向选择约 7.4bp）；
  出场报价目标均值约 +6.8bp，真实出场锁定 −5.0bp。
  roundtrip 估算（进场+假设出场吃 io 远端盘口）系统性高估约 15bp。
  全部 85 次挂单均为 buy_io（基差 LT>io 常驻约 +6bp），META 9 次挂单 0 成交，
  NVDA 0 挂单（旧预热门控）。

## v2 策略（Arcus 式基差偏离均值回归，只 dry-run）
- 基差 = Lighter mid vs io mid，滚动均值窗口 4h，预热至少 30 分钟采样。
- 开仓双门控：基差偏离均值达门槛（方向须利于回归）**且**真实可锁定
  entry_locked（io maker 触价 vs Lighter 可成交 VWAP）≥ 正门槛；
  roundtrip 估算不再作门控。另加 1 分钟 entry_locked 均值确认防单 tick 毛刺。
- 分标的门槛（按 v1 逆选数据：AMD 报价→成交差约 8.3bp 最差，GOOGL 约 3.7bp）：
  AMD entry≥6bp/dev≥5bp；GOOGL entry≥3/dev≥3；META entry≥4/dev≥3；NVDA entry≥3/dev≥3。
- 挂单管理：2 秒复查，Lighter mid 不利移动 >1bp 立即撤单，
  当前 entry_locked <0.5bp 撤单；贴盘口报价不跳 tick。
- 出场：真实成交锁定（fills 算）+ 当前出场报价 −0.6bp 费 ≥2bp，
  且基差偏离已回归至 ≤1bp（或锁定净 ≥4bp 直接走）；超时 4h /
  基差反向走阔 8bp / 单对亏 $2 双边 taker 强平。除息窗口前 1h 平、窗口内不开。
- HALT：日亏 $5、累计亏 $10、growthMode 关闭、盘口陈旧持续 >30s、基差跳变 >15bp、
  对冲不完整。启动恢复与裸仓退避重试同 v1 修复版。
- 每笔 $100/腿、最高同时 2 对、5x。盈亏 fills 口径，资金费 unknown。无 TG 推送。

## 命令（Altare /root/lighter-io/）
```bash
cd /root/lighter-io
python3 bot.py preflight            # 只读验证，不下单
python3 test_bot.py                 # 单元测试（v2 共 21 项）
python3 sample_v2.py 1200 v2_samples.jsonl   # 只读采样基差/entry_locked 1条/秒/标的
python3 analyze_v2_samples.py v2_samples.jsonl  # 偏离信号频率与锁定价差分布
python3 bot.py run                  # dry-run 采样（enabled=false 时绝不下单）
python3 flatten_pause.py            # 停机平仓：撤单+两边市价平全部持仓并回读
python3 bot.py emergency-close --i-confirm   # 只撤 io 挂单并汇报持仓
```

## 启用实盘前置条件（须用户明确批准）
1. dry-run 信号频率与锁定价差分布证明单均期望为正的可能；
2. 基差均值预热 ≥30 分钟（建议先 dry-run 跑满 4h 窗口）；
3. 两边空仓无挂单、余额确认、preflight 通过；
4. 改 config `enabled=true, dry_run=false` 重启，盯首单全程。

## 维护
- 除息日历 config `dividend_windows`，每月复核（2026-12-18 核查：AMD 不分红，
  NVDA/GOOGL/META 本期已过，下一期约 2027-03 未宣布）。
- meta 启动现场解析与 `expected_meta` 校验，不一致停机。
- key 文件 600，勿入 git、勿打印。watchdog 不自动拉起实盘。
