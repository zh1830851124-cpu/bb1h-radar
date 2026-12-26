# bb1h-radar · 云端 1h 顺势空雷达

把本地 `watch_bb1h.py` 的常驻轮询换成 GitHub Actions 定时单轮：**不用开电脑，7×24 推飞书**。
规则与本地版逐行同口径，只改了工程细节（容忍 Actions 延迟、用 state.json 去重）。

## 目录

```
radar.py                      判定 + 推送主程序（纯标准库，无第三方依赖）
state.json                    记账与去重（运行后自动更新，需要随仓库一起提交）
heartbeat.txt                 运行心跳（每天变一次，防止 60 天无活动被停 schedule）
.github/workflows/radar.yml   定时任务定义
```

## 部署（5 步，约 5 分钟）

1. 建仓库：GitHub 新建仓库，**类型选 public**（已定为 public + 10 分钟，理由见"额度"），把本目录全部文件推上去（`.github/` 是隐藏目录，别漏）。
2. 加密钥：仓库 `Settings → Secrets and variables → Actions → New repository secret`，名字 `FEISHU_WEBHOOK`，值填你的飞书机器人 webhook。
3. 开权限：`Settings → Actions → General → Workflow permissions` 选 **Read and write permissions**（回写 state 需要）。
4. 手动验一次：`Actions → bb1h-radar → Run workflow`，看日志应有 8 个币的"观望"或信号，最后一行为"本轮完成"。
5. 等定时跑：下个 `:03/:13/:23/...` 时段自动执行。日志里 `新信号 0 个` 是正常的，无信号不打扰。

## 额度与频率（重要）

**本方案定为：public 仓库 + 10 分钟一次。** 保持 `radar.yml` 里的 cron 不动即可，分钟数免费、不用算额度。

| 仓库类型 | Actions 分钟 | cron | 月消耗 |
|---|---|---|---|
| **public（本方案）** | 免费不限 | `3,13,23,33,43,53 * * * *`（10 分钟） | 免费 |
| private（不推荐） | 2000 分钟/月 | 必须改成 `7 * * * *`（每小时） | 约 720 分钟 |

每次运行按分钟取整计费，10 分钟一次约 4300 分钟/月，**private 一定超**。
选 private 还多一个实质代价：每小时才跑一次，信号在整点收线后最多晚 1 小时才推，进场价早就跑掉了——对这套策略等于废掉一半的及时性。
密钥存在 Secrets 里，public 仓库不会泄露 webhook；公开的只是规则逻辑（EMA/布林/RSI 这套），不涉及账号和资金。
真要用 private，改 `radar.yml` 里那一行 cron 即可，脚本不用动。

## 延迟特性（必须知道）

- GitHub 的 schedule **不保证准点**，高峰期常延迟 5–20 分钟，偶尔整次跳过。
- 脚本为此做了两件事：首根候选扫**最近 6 根**（本地版是 4 根）；确认根收盘超过 90 分钟的会推成 **"延迟补推"** 并附现价，不会让你误当成刚触发。
- 所以进场提醒有 0–20 分钟延迟。1h 周期可以接受，5 分钟级不是它的强项。

## 验证

本地跑（有 Python 即可）：

```bash
python radar.py --no-push        # 单轮判定，不推
python radar.py --replay 30      # 回放最近 30 天，打印全部信号
```

当前回放结果（近 30 天，Gate 永续，未扣手续费滑点）：**32 笔，22 胜 68.8%，累计 +16.70R**。
与本地 `watch_bb1h.py` 的 `find_signal` 口径一致——同一笔的进场价、止损、RSI 完全相同。

## 已知问题（口径层面，不是 bug）

1. **相邻首根会重复触发**。同一波拉升里 06:00 和 07:00 两根都可能"触轨+RSI>70"、后续又都破位，于是记两笔（回放里 ETH 12-07、DOGE 12-23、XRP 12-25 各有一次）。本地线上版同样如此，因为去重只按 touch_t，没有"同币持仓中跳过"的锁。
   要开互斥，在 `radar.py` 的 `run_once` 里判 `any(t["symbol"]==symbol and t["status"]=="open" for t in trades)` 就跳过新信号即可——但这会改变历史口径，建议先确认再动。
2. **停止条件**：仓库 60 天没有任何提交，GitHub 会自动停掉 schedule。heartbeat 每天写一次日期，只要仓库活着就不会触发；若你 fork 后长期不动，记得偶尔看一眼。
3. 只推信号与结算，**不下单**。所有数字都是 Gate 永续的收盘口径，不扣手续费与滑点（双边约 0.1–0.15%，止损距离约 2%，扣完 0.21R 级别的单子会转负）。
