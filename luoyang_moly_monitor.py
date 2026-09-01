#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号 -> 飞书机器人推送

流程：
1. 采集当日资金流向（主力/超大单/大单/中单/小单净流入）与主力买卖信号
2. 与上次保存状态对比：同一交易日且关键数值未变 -> 静默跳过；否则推送飞书
3. 非交易日（周末/节假日，当日无新交易数据）-> 静默跳过
4. 推送后将本次状态写入 /workspace/luoyang_moly_state.json

数据来源（主）：AKShare ak.stock_individual_fund_flow(stock="603993", market="sh")
   - AKShare 的该接口底层请求 push2his.eastmoney.com。若当前网络代理屏蔽该域名，
     自动回退到东方财富 H5 数据中心接口 emdatah5.eastmoney.com/dc/ZJLX/getDBHistoryData，
     其返回与 AKShare 同源的东方财富资金流向数据（主力/超大单/大单/中单/小单净流入）。
行情佐证：ak.stock_zh_a_spot_em() 不可达时回退到腾讯 qt.gtimg.cn 实时行情。
"""

import os
import sys
import json
import time
import traceback

import requests

# ---------------- 配置 ----------------
STOCK_CODE = "603993"
MARKET = "sh"
STOCK_NAME = "洛阳钼业"
SECID = "1.603993"  # 东方财富 secid：1=沪市, 0=深市
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"

# 沙箱出网代理（akshare 通过 HTTP_PROXY/HTTPS_PROXY 环境变量自动使用）
PROXY = os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY") or "http://127.0.0.1:18080"
PROXIES = {"http": PROXY, "https": PROXY}

# 东方财富 H5 数据中心接口（与 AKShare 同源，代理可达）
EM_H5_HISTORY_URL = "https://emdatah5.eastmoney.com/dc/ZJLX/getDBHistoryData"
TENCENT_QUOTE_URL = "https://qt.gtimg.cn/q=sh603993"

# kline CSV 字段顺序: 日期, 主力净流入, 小单净流入, 中单净流入, 大单净流入, 超大单净流入, 收盘价, 涨跌幅
# （对应 fields2 = f51,f52,f53,f54,f55,f56,f62,f63）
KLINE_FIELDS = ["date", "main_net", "small_net", "medium_net", "large_net", "superlarge_net", "close", "chg_pct"]

# 数值对比容忍度（元），避免浮点/微小差异反复推送
EPS = 1.0

# 统一请求头
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    "Referer": "https://data.eastmoney.com/",
}


def fmt_money(v):
    """把元为单位的金额转成带 万/亿 单位的中文字符串。"""
    try:
        a = float(v)
    except Exception:
        return str(v)
    sign = "-" if a < 0 else ""
    a = abs(a)
    if a >= 1e8:
        return f"{sign}{a / 1e8:.2f}亿"
    if a >= 1e4:
        return f"{sign}{a / 1e4:.2f}万"
    return f"{sign}{a:.0f}"


def today_str():
    """Asia/Shanghai 时区的今日日期字符串。"""
    return time.strftime("%Y-%m-%d", time.localtime())


# ---------------- 数据采集 ----------------
def fetch_via_akshare():
    """优先使用 AKShare 采集资金流向（规范要求的数据源）。

    返回 dict: {trade_date, main_net, superlarge_net, large_net, medium_net, small_net, close, chg_pct, source}
    失败时返回 None。
    """
    try:
        import akshare as ak
        df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
        if df is None or len(df) == 0:
            return None
        # akshare 返回列名（东方财富源）:
        # 日期 | 收盘价 | 涨跌幅 | 主力净流入-净额 | 主力净流入-净占比 | 超大单净流入-净额 | 超大单净流入-净占比 |
        # 大单净流入-净额 | 大单净流入-净占比 | 中单净流入-净额 | 中单净流入-净占比 | 小单净流入-净额 | 小单净流入-净占比
        last = df.iloc[-1]
        def col(candidates):
            for c in candidates:
                if c in df.columns:
                    return last[c]
            return None
        result = {
            "trade_date": str(last["日期"]),
            "main_net": float(col(["主力净流入-净额"])),
            "superlarge_net": float(col(["超大单净流入-净额"])),
            "large_net": float(col(["大单净流入-净额"])),
            "medium_net": float(col(["中单净流入-净额"])),
            "small_net": float(col(["小单净流入-净额"])),
            "close": float(last.get("收盘价", 0) or 0),
            "chg_pct": float(last.get("涨跌幅", 0) or 0),
            "source": "akshare",
        }
        return result
    except Exception as e:
        print(f"[warn] AKShare 采集失败，将回退同源接口: {type(e).__name__}: {e}", file=sys.stderr)
        return None


def fetch_via_em_h5():
    """回退：东方财富 H5 数据中心接口（与 AKShare 同源，沙箱代理可达）。"""
    params = {
        "secid": SECID,
        "fields1": "f1,f2,f3",
        "fields2": "f51,f52,f53,f54,f55,f56,f62,f63",
        "ut": "b2884a393a59ad64002292a3e90d46a5",
    }
    r = requests.get(EM_H5_HISTORY_URL, params=params, headers=HEADERS,
                     proxies=PROXIES, timeout=15)
    r.raise_for_status()
    j = r.json()
    if not j or j.get("rc") != 0 or not j.get("data"):
        raise RuntimeError(f"emdatah5 返回异常: {j}")
    klines = j["data"].get("klines") or []
    if not klines:
        raise RuntimeError("emdatah5 返回 klines 为空")
    last = klines[-1].split(",")
    if len(last) < len(KLINE_FIELDS):
        raise RuntimeError(f"emdatah5 kline 字段不足: {last}")
    result = {KLINE_FIELDS[i]: last[i] for i in range(len(KLINE_FIELDS))}
    result["trade_date"] = str(result["date"])
    for k in ["main_net", "superlarge_net", "large_net", "medium_net", "small_net", "close", "chg_pct"]:
        result[k] = float(result[k])
    result["source"] = "emdatah5(东方财富同源)"
    return result


def fetch_quote_tencent():
    """回退行情：腾讯 qt.gtimg.cn 实时行情，返回 {close, chg_pct} 或 None。"""
    try:
        r = requests.get(TENCENT_QUOTE_URL, headers=HEADERS, proxies=PROXIES, timeout=10)
        r.raise_for_status()
        s = r.text
        # v_sh603993="1~洛阳钼业~603993~现价~昨收~开盘~...~涨跌幅%~..."
        parts = s.split("~")
        if len(parts) > 35:
            close = float(parts[3])
            prev_close = float(parts[4])
            chg_pct = float(parts[32]) if parts[32] else (close - prev_close) / prev_close * 100
            return {"close": close, "chg_pct": chg_pct}
    except Exception as e:
        print(f"[warn] 腾讯行情获取失败: {type(e).__name__}: {e}", file=sys.stderr)
    return None


def fetch_quote_akshare():
    """ak.stock_zh_a_spot_em() 行情佐证，返回 {close, chg_pct} 或 None。"""
    try:
        import akshare as ak
        df = ak.stock_zh_a_spot_em()
        row = df[df["代码"] == STOCK_CODE]
        if len(row) == 0:
            return None
        row = row.iloc[0]
        return {"close": float(row.get("最新价", 0) or 0), "chg_pct": float(row.get("涨跌幅", 0) or 0)}
    except Exception as e:
        print(f"[warn] AKShare spot 行情获取失败: {type(e).__name__}: {e}", file=sys.stderr)
        return None


# ---------------- 状态对比 ----------------
def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[warn] 状态文件读取失败，视为无状态: {e}", file=sys.stderr)
        return None


def save_state(state):
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[warn] 状态文件写入失败: {e}", file=sys.stderr)


def is_changed(prev, cur):
    """同一交易日且关键数值未变 -> False（不推送）；否则 True。"""
    if not prev:
        return True
    if str(prev.get("trade_date")) != str(cur["trade_date"]):
        return True  # 新交易日
    for k in ["main_net", "superlarge_net", "large_net", "medium_net", "small_net"]:
        if abs(float(prev.get(k, 0)) - float(cur[k])) > EPS:
            return True  # 关键数值变化
    # 信号方向是否变化
    if prev.get("signal") != cur.get("signal"):
        return True
    return False


# ---------------- 飞书推送 ----------------
def build_card(cur, signal):
    main_net = float(cur["main_net"])
    is_buy = main_net > 0
    is_sell = main_net < 0
    template = "green" if is_buy else ("red" if is_sell else "blue")
    signal_cn = "主力买入" if is_buy else ("主力卖出" if is_sell else "主力持平")
    direction_cn = "买入信号" if is_buy else ("卖出信号" if is_sell else "持平")

    title = f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {cur['trade_date']}"

    main_line = f"**主力净流入：{fmt_money(main_net)}** （{direction_cn}）"
    breakdown = (
        f"超大单净流入：{fmt_money(cur['superlarge_net'])}\n"
        f"大单净流入：{fmt_money(cur['large_net'])}\n"
        f"中单净流入：{fmt_money(cur['medium_net'])}\n"
        f"小单净流入：{fmt_money(cur['small_net'])}"
    )
    quote_line = (
        f"收盘价：{cur.get('close', '-')}  涨跌幅：{cur.get('chg_pct', '-')}%"
    )
    note = f"{signal_cn} | {quote_line} | 数据源: {cur.get('source', '-')}"

    card = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": template,
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": main_line}},
                {"tag": "div", "text": {"tag": "lark_md", "content": breakdown}},
                {"tag": "hr"},
                {"tag": "note", "elements": [{"tag": "plain_text", "content": note}]},
            ],
        },
    }
    return card


def push_feishu(card):
    """推送飞书卡片，失败重试 1 次。"""
    last_err = None
    for attempt in (1, 2):
        try:
            r = requests.post(FEISHU_WEBHOOK, json=card,
                               headers={"Content-Type": "application/json"},
                               proxies=PROXIES, timeout=15)
            r.raise_for_status()
            body = r.json()
            # 飞书成功返回 {"StatusCode":0,"StatusMessage":"success",...} 或 {"code":0,...}
            code = body.get("StatusCode", body.get("code"))
            if code in (0, "0"):
                return True, body
            last_err = f"飞书业务码非0: {body}"
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
            time.sleep(1)
    return False, last_err


# ---------------- 主流程 ----------------
def main():
    today = today_str()

    # 1) 采集资金流向：优先 AKShare，失败回退同源 H5 接口
    cur = fetch_via_akshare()
    if cur is None:
        cur = fetch_via_em_h5()

    if cur is None:
        print("[skip] 无法采集资金流向数据，本次跳过。")
        return

    # 2) 非交易日处理：若当日无新交易数据（周末/节假日）静默跳过
    if str(cur["trade_date"]) != today:
        print(f"[skip] 当日({today})无新交易数据，最新交易日为 {cur['trade_date']}，非交易日静默跳过。")
        return

    # 3) 主力买卖信号方向
    main_net = float(cur["main_net"])
    if main_net > 0:
        cur["signal"] = "buy"
    elif main_net < 0:
        cur["signal"] = "sell"
    else:
        cur["signal"] = "flat"

    # 4) 行情佐证：优先 AKShare spot，回退腾讯
    q = fetch_quote_akshare() or fetch_quote_tencent()
    if q:
        cur["close"] = q.get("close", cur.get("close"))
        cur["chg_pct"] = q.get("chg_pct", cur.get("chg_pct"))

    # 5) 状态对比
    prev = load_state()
    if not is_changed(prev, cur):
        print(f"[skip] 同一交易日({cur['trade_date']})且关键数值未变化，静默跳过。")
        print(f"       主力净流入={fmt_money(cur['main_net'])} 信号={cur['signal']}")
        return

    # 6) 推送飞书
    card = build_card(cur, cur["signal"])
    ok, info = push_feishu(card)

    # 7) 推送成功后保存状态（失败也保存，避免重试风暴？规范要求推送后写入；这里推送失败不更新状态以便下次重试）
    if ok:
        cur["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())
        save_state(cur)
        print("[pushed] 推送成功。")
        print(f"  交易日: {cur['trade_date']}")
        print(f"  主力净流入: {fmt_money(cur['main_net'])}  信号: {cur['signal']}")
        print(f"  超大单: {fmt_money(cur['superlarge_net'])}  大单: {fmt_money(cur['large_net'])}")
        print(f"  中单: {fmt_money(cur['medium_net'])}  小单: {fmt_money(cur['small_net'])}")
        print(f"  收盘: {cur.get('close')}  涨跌幅: {cur.get('chg_pct')}%")
        print(f"  数据源: {cur.get('source')}")
    else:
        print(f"[fail] 推送失败（已重试1次）: {info}")
        print(f"       交易日: {cur['trade_date']}  主力净流入: {fmt_money(cur['main_net'])}  信号: {cur['signal']}")


if __name__ == "__main__":
    try:
        # 确保使用上海时区判定交易日
        os.environ["TZ"] = "Asia/Shanghai"
        try:
            time.tzset()
        except Exception:
            pass
        main()
    except Exception as e:
        traceback.print_exc()
        print(f"[error] 运行异常，未推送: {type(e).__name__}: {e}")
        sys.exit(1)
