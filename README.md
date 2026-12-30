# Lighter 主网 × Entropy io 差价机器人

最新版快照：2026-12-30（与东京实盘核心代码 md5 一致）。

- 标的：NVDA / SNDK（ANTH 已停）
- 执行：io 先成交才 Lighter 对冲；io 零成交被拒不发 Lighter
- 中枢/带宽：NVDA -6.5/2.5bp，SNDK -2.0/3.0bp；边际门 excess 2.0bp
- 目标：$400/腿起，带宽+3bp 满 $1500/腿；单笔 ≤$400，总上限 $1500/腿，10x
- 出场：NVDA 净 0–3bp 滑动减；SNDK 净 1–3bp；反向全清门槛同步
- 年龄门：进场 0.5s，出场 1000ms；亏限 $1.5
- 影子记录：边际/年龄四组合 + Lead-Lag 字段，纯观测不干预实盘

`config.json` / `config.example.json` 为脱敏模板：密钥、token、钱包地址、账户编号均为占位符，真实值只放本地/服务器 600 文件，绝不提交。

目标与硬边界见 `HANDOFF.md`。改代码前先回答其中问题；测试必须隔离，不得写实盘 journal。
