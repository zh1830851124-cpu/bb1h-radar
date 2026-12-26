#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""1h 顺势空 · 云端雷达（GitHub Actions 定时版）

与本地 watch_bb1h.py 完全同口径，只把"常驻轮询"换成"定时单轮"：
  日线 EMA9 < EMA21 => 偏空；
  1h 首根 high >= 布林上轨(20,2) 且该根收盘 RSI(14) > 70；
  之后第 2 或第 3 根已收盘 K 线收盘跌破首根低点 => 触发；
  进场=确认根收盘，止损=首根高，止盈=1.5R，超时 30 根浮动结算。

相对本地版的差异（都是为了适配"每 10 分钟一次、可能延迟启动"）：
  1. 首根候选扫最近 6 根（本地是 4 根），容忍 Actions 延迟；
  2. 确认根收盘超过 90 分钟才推的，标"延迟补推"并附现价，避免误当刚触发；
  3. 无状态依赖：去重靠 state.json 里的 touch_t 记账。

用法：
  python radar.py                 # 线上单轮（有 FEISHU_WEBHOOK 就推）
  python radar.py --no-push       # 只判定不推
  python radar.py --replay 40     # 回放最近 40 天，打印全部信号，不推
"""
import json, os, sys, time, math, datetime, urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE, "state.json")
HEARTBEAT = os.path.join(BASE, "heartbeat.txt")

MAX_HOLD = 30
TP_R = 1.5
RSI_SHORT_MIN = 70
BB_PERIOD, BB_K = 20, 2
LATE_PUSH_MIN = 90          # 确认根收盘超过这么多分钟 => 标"延迟补推"

WEBHOOK_URL = os.environ.get("FEISHU_WEBHOOK", "").strip()
PUSH_KEYWORD = "HBAR"       # 飞书安全关键词，不含则自动补前缀

SYMBOLS = ["HBARUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT",
           "ETHUSDT", "LINKUSDT", "AVAXUSDT", "SUIUSDT",
           "BNBUSDT", "LTCUSDT", "ADAUSDT"]
PER_SYM = {
    "HBARUSDT": {"decimals": 5, "gate": "HBAR_USDT"},
    "SOLUSDT":  {"decimals": 3, "gate": "SOL_USDT"},
    "XRPUSDT":  {"decimals": 4, "gate": "XRP_USDT"},
    "DOGEUSDT": {"decimals": 5, "gate": "DOGE_USDT"},
    "ETHUSDT":  {"decimals": 2, "gate": "ETH_USDT"},
    "LINKUSDT": {"decimals": 3, "gate": "LINK_USDT"},
    "AVAXUSDT": {"decimals": 3, "gate": "AVAX_USDT"},
    "SUIUSDT":  {"decimals": 4, "gate": "SUI_USDT"},
    "BNBUSDT":  {"decimals": 2, "gate": "BNB_USDT"},
    "LTCUSDT":  {"decimals": 2, "gate": "LTC_USDT"},
    "ADAUSDT":  {"decimals": 4, "gate": "ADA_USDT"},
}

BJ = datetime.timezone(datetime.timedelta(hours=8))


def bj(ts=None):
    t = datetime.datetime.now(BJ) if ts is None else datetime.datetime.fromtimestamp(ts, BJ)
    return t.strftime("%m-%d %H:%M")


def log(msg):
    print(f"[{datetime.datetime.now(BJ).strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def fetch_json(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 bb1h-radar"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _norm_gate(kl):
    out = []
    for k in kl:
        if isinstance(k, dict):
            out.append({"t": int(k["t"]), "o": float(k["o"]), "h": float(k["h"]),
                        "l": float(k["l"]), "c": float(k["c"]), "v": float(k["v"])})
        else:
            out.append({"t": int(k[0]), "o": float(k[1]), "h": float(k[2]), "l": float(k[3]),
                        "c": float(k[4]), "v": float(k[5])})
    return sorted(out, key=lambda x: x["t"])


def fetch_klines(gate_sym, interval, limit=200, to=None):
    """Gate 永续，升序。带 3 次重试；Actions 常见瞬时 503。"""
    last = ""
    for attempt in range(4):
        try:
            url = (f"https://api.gateio.ws/api/v4/futures/usdt/candlesticks"
                   f"?contract={gate_sym}&interval={interval}&limit={limit}")
            if to:
                url += f"&to={to}"
            kl = _norm_gate(fetch_json(url))
            if kl:
                return kl, "gate"
        except Exception as e:
            last = f"#{attempt}:{e}"
            time.sleep(2 + attempt * 2)
    raise RuntimeError("行情源失败 " + last)


def fetch_history(gate_sym, interval, bars):
    """回放用：从最新往前翻页取够 bars 根。"""
    out, to = [], None
    while len(out) < bars:
        kl, _ = fetch_klines(gate_sym, interval, limit=1000, to=to)
        if not out:
            out = kl
        else:
            out = [k for k in kl if k["t"] < out[0]["t"]] + out
        if len(kl) < 1000:
            break
        to = out[0]["t"] - 1
        time.sleep(0.3)
    return out


# ---------- 指标（与 watch_bb1h.py 逐行同口径） ----------
def ema_series(vals, period):
    k = 2 / (period + 1)
    out, e = [], vals[0]
    for i, v in enumerate(vals):
        e = v if i == 0 else v * k + e * (1 - k)
        out.append(e)
    return out


def rsi_series(closes, period=14):
    out = [None] * len(closes)
    ag = al = None
    for i in range(1, len(closes)):
        ch = closes[i] - closes[i - 1]
        g, l = max(ch, 0.0), max(-ch, 0.0)
        if i <= period:
            ag = (ag or 0) + g
            al = (al or 0) + l
            if i == period:
                ag, al = ag / period, al / period
                out[i] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
        else:
            ag = (ag * (period - 1) + g) / period
            al = (al * (period - 1) + l) / period
            out[i] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    return out


def boll_series(closes, period=BB_PERIOD, k=BB_K):
    up = [None] * len(closes)
    for i in range(len(closes)):
        if i < period - 1:
            continue
        seg = closes[i - period + 1:i + 1]
        m = sum(seg) / period
        sd = math.sqrt(sum((x - m) ** 2 for x in seg) / period)
        up[i] = m + k * sd
    return up


def daily_trend(daily, ts):
    closes = [k["c"] for k in daily]
    if len(closes) < 21:
        return None
    e9, e21 = ema_series(closes, 9), ema_series(closes, 21)
    idx = -1
    for j in range(len(daily) - 1, -1, -1):
        if daily[j]["t"] + 86400 <= ts:
            idx = j
            break
    if idx < 21:
        return None
    if e9[idx] < e21[idx]:
        return "down"
    if e9[idx] > e21[idx]:
        return "up"
    return None


# ---------- 形态 ----------
def find_signals(kl, daily, scan=6):
    """返回所有命中的形态（升序，touch 早的在前）。口径与 find_signal 一致，扫最近 scan 根首根。"""
    closed = kl[:-1]
    n = len(closed)
    if n < 30:
        return []
    closes = [k["c"] for k in closed]
    rsi = rsi_series(closes)
    up = boll_series(closes)
    hits = []
    for i in range(max(2, n - scan), n - 1):
        if up[i] is None or rsi[i] is None:
            continue
        high_i, low_i = closed[i]["h"], closed[i]["l"]
        if not (high_i >= up[i] and rsi[i] > RSI_SHORT_MIN):
            continue
        j = None
        for k in (1, 2):
            m = i + k
            if m < n and closed[m]["c"] < low_i:
                j = m
                break
        if j is None:
            continue
        if daily_trend(daily, closed[j]["t"]) != "down":
            continue
        entry, stop = closed[j]["c"], high_i
        dist = stop - entry
        if dist <= 0 or dist / entry > 0.05:
            continue
        hits.append({"touch_t": closed[i]["t"], "conf_t": closed[j]["t"],
                     "entry": entry, "stop": stop, "tp1": round(entry - TP_R * dist, 8),
                     "dist": round(dist, 10), "rsi": rsi[i], "up": up[i]})
    return hits


def settle_open(trades, symbol, closed):
    closed_now = []
    for t in trades:
        if t["symbol"] != symbol or t["status"] != "open":
            continue
        after = [k for k in closed if k["t"] > t["open_t"]]
        if not after:
            continue
        bars, result, exit_p, r = 0, None, None, None
        for k in after:
            bars += 1
            if k["h"] >= t["stop"]:
                result, exit_p, r = "止损", t["stop"], -1.0
                break
            if k["l"] <= t["tp1"]:
                result, exit_p, r = "止盈1", t["tp1"], TP_R
                break
        if result is None:
            if bars < MAX_HOLD:
                t["bars"] = bars
                continue
            exit_p = after[-1]["c"]
            r = (t["entry"] - exit_p) / t["dist"]
            result = "超时浮动"
        t["status"] = "closed"
        t["close_t"] = int(time.time() * 1000)
        t["close_label"] = bj()
        t["result"] = result
        t["r"] = round(r, 2)
        t["exit"] = round(exit_p, t["dec"])
        t["pct"] = round((t["entry"] - exit_p) / t["entry"] * 100, 2)
        t["bars"] = bars
        closed_now.append(t)
    return closed_now


# ---------- 推送 ----------
def push(text):
    if not WEBHOOK_URL:
        log("! 未配置 FEISHU_WEBHOOK，只判定不推")
        return False
    if PUSH_KEYWORD and PUSH_KEYWORD not in text:
        text = f"[{PUSH_KEYWORD}监控] " + text
    body = json.dumps({"msg_type": "text", "content": {"text": text}},
                      ensure_ascii=False).encode("utf-8")
    for attempt in range(3):
        try:
            req = urllib.request.Request(WEBHOOK_URL, data=body,
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=15) as r:
                resp = json.loads(r.read().decode())
            if resp.get("code") == 0 or resp.get("StatusCode") == 0:
                log("飞书推送成功")
                return True
            log(f"飞书推送失败: {str(resp)[:200]}")
            return False
        except Exception as e:
            log(f"飞书推送异常: {e}")
            time.sleep(3)
    return False


def build_signal_msg(t, delay_min, cur_price=None):
    d = t["dec"]
    head = f"【{t['label']} 1h顺势空】进场 {t['entry']:.{d}f}（1h 收盘确认）"
    if delay_min > LATE_PUSH_MIN:
        head = (f"【{t['label']} 1h顺势空 · 延迟补推】确认根收盘于 {bj(t['open_t'])}"
                f"（已过 {delay_min} 分钟）\n进场 {t['entry']:.{d}f}｜现价 "
                f"{cur_price:.{d}f}｜追不追自己判断")
    return (head + "\n"
            f"依据：日线 EMA9<EMA21 偏空；1h 触布林上轨 + RSI {t['rsi']:.0f}；"
            f"确认根收盘跌破首根低点\n"
            f"止损 {t['stop']:.{d}f}（首根高点）\n"
            f"止盈 {t['tp1']:.{d}f}（1.5R）")


def build_settle_msg(t):
    d = t["dec"]
    verdict = "盈利" if t["r"] > 0.05 else ("亏损" if t["r"] < -0.05 else "保本浮动")
    return (f"【{t['label']} 1h顺势空 · 已结算·{verdict}】进场 {t['entry']:.{d}f} → "
            f"出场 {t['exit']:.{d}f}｜盈亏 {t['r']:+.2f}R（{t['pct']:+.2f}%）｜"
            f"{t['result']}｜持仓 {t['bars']} 根(约{t['bars']}h)")


# ---------- 状态 ----------
def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            d.setdefault("trades", [])
            d.setdefault("seen", [])
            return d
        except Exception as e:
            log(f"state 读取失败，按空表重建: {e}")
    return {"trades": [], "seen": []}


def save_state(st):
    st["last_run"] = datetime.datetime.now(BJ).strftime("%Y-%m-%d %H:%M:%S")
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)
    with open(HEARTBEAT, "w", encoding="utf-8") as f:
        f.write(datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))


# ---------- 主流程 ----------
def run_once(push_on=True):
    st = load_state()
    trades, seen = st["trades"], st["seen"]
    now_ms = int(time.time() * 1000)
    found, errors = 0, 0

    for symbol in SYMBOLS:
        lab = symbol.replace("USDT", "")
        cfg = PER_SYM[symbol]
        dec, gate = cfg["decimals"], cfg["gate"]
        try:
            kl, _ = fetch_klines(gate, "1h", 200)
            time.sleep(0.4)
            daily, _ = fetch_klines(gate, "1d", 80)
            closed = kl[:-1]
            time.sleep(0.4)

            for t in settle_open(trades, symbol, closed):
                save_state(st)
                log(f"[{lab}] 结算 {t['r']:+.2f}R（{t['result']}）")
                if push_on:
                    push(build_settle_msg(t))

            hits = find_signals(kl, daily)
            if not hits:
                log(f"[{lab}] 价 {kl[-1]['c']:.{dec}f} 观望")
                continue
            for sig in hits:
                if any(x["symbol"] == symbol and x.get("touch_t") == sig["touch_t"]
                       for x in trades) or sig["touch_t"] in seen:
                    log(f"[{lab}] 信号已记过，去重 @ {sig['entry']:.{dec}f}")
                    continue
                delay = max(0, int((now_ms / 1000 - (sig["conf_t"] + 3600)) / 60))
                t = {
                    "id": f"BB1H-{symbol}-{datetime.datetime.now(BJ).strftime('%m%d%H%M%S')}",
                    "symbol": symbol, "label": lab, "side": "做空",
                    "entry": round(sig["entry"], dec), "stop": round(sig["stop"], dec),
                    "tp1": round(sig["tp1"], dec), "dist": sig["dist"], "dec": dec,
                    "touch_t": sig["touch_t"], "open_t": sig["conf_t"], "conf_t": sig["conf_t"],
                    "open_label": bj(sig["conf_t"]),
                    "rsi": round(sig["rsi"], 1), "status": "open",
                    "close_t": None, "close_label": None, "result": None,
                    "r": None, "pct": None, "exit": None, "bars": None,
                    "delay_min": delay, "src": "gate",
                }
                trades.append(t)
                seen.append(sig["touch_t"])
                save_state(st)
                found += 1
                log(f"[{lab}] 触发1h顺势空 @ {t['entry']:.{dec}f} 止损 {t['stop']:.{dec}f} "
                    f"止盈 {t['tp1']:.{dec}f} RSI {t['rsi']:.0f} 延迟{delay}分")
                if push_on:
                    push(build_signal_msg(t, delay, kl[-1]["c"]))
        except Exception as e:
            errors += 1
            log(f"[{lab}] 检查异常: {e}")

    save_state(st)
    log(f"=== 本轮完成：新信号 {found} 个，异常 {errors} 币 ===")
    return found, errors


def replay(days):
    """回放：指标只算一次（只用当根及之前数据，无未来函数），逐根判形态。仅打印。"""
    print(f"回放最近 {days} 天（Gate 永续，北京时间）")
    total = []
    for symbol in SYMBOLS:
        cfg = PER_SYM[symbol]
        dec, gate = cfg["decimals"], cfg["gate"]
        lab = symbol.replace("USDT", "")
        try:
            kl = fetch_history(gate, "1h", days * 24 + 60)
            daily = fetch_history(gate, "1d", 120)
        except Exception as e:
            print(f"  取数失败 {symbol}: {e}")
            continue
        lo_t = kl[-1]["t"] - days * 86400
        closed = kl[:-1]
        n = len(closed)
        closes = [k["c"] for k in closed]
        rsi = rsi_series(closes)
        up = boll_series(closes)
        allhits = []
        for i in range(2, n - 1):
            if closed[i]["t"] < lo_t:
                continue
            if up[i] is None or rsi[i] is None:
                continue
            high_i, low_i = closed[i]["h"], closed[i]["l"]
            if not (high_i >= up[i] and rsi[i] > RSI_SHORT_MIN):
                continue
            j = None
            for k in (1, 2):
                m = i + k
                if m < n and closed[m]["c"] < low_i:
                    j = m
                    break
            if j is None:
                continue
            if daily_trend([d for d in daily if d["t"] < closed[j]["t"] + 86400],
                           closed[j]["t"]) != "down":
                continue
            entry, stop = closed[j]["c"], high_i
            dist = stop - entry
            if dist <= 0 or dist / entry > 0.05:
                continue
            allhits.append({"touch_t": closed[i]["t"], "conf_t": closed[j]["t"],
                            "entry": entry, "stop": stop,
                            "tp1": round(entry - TP_R * dist, 8), "rsi": rsi[i]})
        for h in sorted(allhits, key=lambda x: x["touch_t"]):
            entry, stop, tp = h["entry"], h["stop"], h["tp1"]
            dist = stop - entry
            after = [k for k in kl if k["t"] > h["conf_t"]]
            bars, res, r = 0, "未结束", None
            for k in after[:MAX_HOLD]:
                bars += 1
                if k["h"] >= stop:
                    res, r = "止损", -1.0
                    break
                if k["l"] <= tp:
                    res, r = "止盈1", TP_R
                    break
            if res == "未结束" and len(after) >= MAX_HOLD:
                exit_p = after[MAX_HOLD - 1]["c"]
                r = (entry - exit_p) / dist
                res = "超时浮动"
            total.append({"label": lab, "t": h["touch_t"], "entry": entry,
                          "rsi": h["rsi"], "res": res, "r": r, "dec": dec})
        time.sleep(0.5)
    total.sort(key=lambda x: x["t"])
    for i, x in enumerate(total, 1):
        rr = "—" if x["r"] is None else f"{x['r']:+.2f}R"
        print(f"{i:2}. {bj(x['t'])} {x['label']:5} 进场 {x['entry']:.{x['dec']}f} "
              f"RSI14 {x['rsi']:.0f}  {x['res']:6} {rr}")
    done = [x for x in total if x["r"] is not None]
    if done:
        wins = sum(1 for x in done if x["r"] > 0)
        print(f"\n合计 {len(total)} 笔，已结束 {len(done)} 笔，胜 {wins} "
              f"({wins/len(done)*100:.1f}%)，累计 {sum(x['r'] for x in done):+.2f}R")


def main():
    args = sys.argv[1:]
    if "--test-push" in args:
        ok = push(f"[测试] 云端盯盘推送通道测试 {datetime.datetime.now(BJ).strftime('%m-%d %H:%M')}｜11币雷达在线，这是测试消息")
        sys.exit(0 if ok else 1)
    if "--replay" in args:
        idx = args.index("--replay")
        days = int(args[idx + 1]) if idx + 1 < len(args) else 30
        replay(days)
        return
    run_once(push_on="--no-push" not in args)


if __name__ == "__main__":
    main()
