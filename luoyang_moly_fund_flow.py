#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号采集脚本。

流程：
1. 调用 akshare.stock_individual_fund_flow 获取资金流向（若网络受限，回退到东方财富直连接口）
2. 与 /workspace/luoyang_moly_state.json 中上次状态对比
3. 非交易日（当日无新数据）或无变化 -> 静默跳过
4. 有关键变化 -> 推送飞书交互卡片 -> 推送成功后更新状态
"""

import os
import sys
import json
import time
import datetime as dt
import urllib.request
import urllib.parse
import urllib.error
from typing import Optional, Dict, Any

# ===== 配置 =====
STOCK_CODE = "603993"        # 洛阳钼业
STOCK_NAME = "洛阳钼业"
MARKET = "sh"                 # 上海主板
SECID = f"1.{STOCK_CODE}"     # 1 = 上海主板, 0 = 深圳, 0 = 北交所
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"
TZ = dt.timezone(dt.timedelta(hours=8))  # Asia/Shanghai


# ===== 数据采集 =====
def fetch_fund_flow_akshare() -> Optional[Dict[str, Any]]:
    """
    优先调用 akshare.stock_individual_fund_flow。
    若网络受限（push2his.eastmoney.com 被代理拦截等）会抛异常，调用方应回退。
    """
    try:
        import akshare as ak
        df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
        if df is None or len(df) == 0:
            return None
        row = df.iloc[-1]
        return {
            "trade_date": str(row["日期"]),
            "main_net": float(row["主力净流入-净额"]),
            "small_net": float(row["小单净流入-净额"]),
            "medium_net": float(row["中单净流入-净额"]),
            "large_net": float(row["大单净流入-净额"]),
            "super_large_net": float(row["超大单净流入-净额"]),
            "main_pct": float(row["主力净流入-净占比"]),
            "close_price": float(row["收盘价"]),
            "pct_change": float(row["涨跌幅"]),
        }
    except Exception as e:
        print(f"[warn] akshare 调用失败：{e!r}，回退到直连接口", file=sys.stderr)
        return None


def fetch_fund_flow_direct() -> Optional[Dict[str, Any]]:
    """
    直接调用东方财富 emdatah5 资金流向接口（push2his 的等价服务，且可穿透部分代理）。
    返回最新一条记录 dict 或 None。
    """
    url = "https://emdatah5.eastmoney.com/dc/ZJLX/getDBHistoryData"
    params = {
        "secid": SECID,
        "fields1": "f1,f2,f3",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65",
        "ut": "b2884a393a59ad64002292a3e90d46a5",
    }
    full = url + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(full, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": f"https://emdatah5.eastmoney.com/dc/zjlx/stock?fc={SECID}",
    })
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = resp.read().decode("utf-8", "ignore")
    obj = json.loads(raw)
    klines = obj.get("data", {}).get("klines") or []
    if not klines:
        return None
    last = klines[-1].split(",")
    # fields2 顺序: f51..f65 ->
    #   0 日期
    #   1 主力净流入-净额
    #   2 小单净流入-净额
    #   3 中单净流入-净额
    #   4 大单净流入-净额
    #   5 超大单净流入-净额
    #   6 主力净流入-净占比
    #   7 小单净流入-净占比
    #   8 中单净流入-净占比
    #   9 大单净流入-净占比
    #  10 超大单净流入-净占比
    #  11 收盘价
    #  12 涨跌幅
    return {
        "trade_date": last[0],
        "main_net": float(last[1]),
        "small_net": float(last[2]),
        "medium_net": float(last[3]),
        "large_net": float(last[4]),
        "super_large_net": float(last[5]),
        "main_pct": float(last[6]),
        "close_price": float(last[11]),
        "pct_change": float(last[12]),
    }


def fetch_quote_tencent() -> Optional[Dict[str, Any]]:
    """腾讯即时行情，用于佐证（akshare 行情接口同样受代理限制时回退）。"""
    try:
        url = f"http://qt.gtimg.cn/q={MARKET}{STOCK_CODE}"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        raw = urllib.request.urlopen(req, timeout=10).read().decode("gbk", "ignore")
        body = raw.split("=", 1)[1].strip().strip(";").strip('"')
        parts = body.split("~")
        # 1=名称 3=最新价 4=昨收 30=日期时间 31? 视情况而定
        return {
            "name": parts[1],
            "last_price": float(parts[3]),
            "prev_close": float(parts[4]),
            "datetime": parts[30] if len(parts) > 30 else "",
        }
    except Exception as e:
        print(f"[warn] 腾讯行情获取失败：{e!r}", file=sys.stderr)
        return None


# ===== 状态管理 =====
def load_state() -> Dict[str, Any]:
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[warn] 读取状态文件失败：{e!r}", file=sys.stderr)
        return {}


def save_state(state: Dict[str, Any]) -> None:
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def state_changed(prev: Dict[str, Any], curr: Dict[str, Any]) -> bool:
    """关键变化：交易日、主力净流入、超大单净流入、大单净流入、信号方向"""
    keys = ["trade_date", "main_net", "super_large_net", "large_net", "signal"]
    for k in keys:
        if prev.get(k) != curr.get(k):
            return True
    return False


# ===== 飞书推送 =====
def fmt_amount(yuan: float) -> str:
    """金额自动转为万元 / 亿元并带正负号。"""
    sign = "-" if yuan < 0 else ("+" if yuan > 0 else "")
    v = abs(yuan)
    if v >= 1e8:
        return f"{sign}{v/1e8:.2f} 亿元"
    if v >= 1e4:
        return f"{sign}{v/1e4:.2f} 万元"
    return f"{sign}{v:.2f} 元"


def build_card(d: Dict[str, Any], quote: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    signal = d["signal"]
    color = {"buy": "green", "sell": "red", "neutral": "grey"}[signal]
    label = {"buy": "主力买入", "sell": "主力卖出", "neutral": "主力中性"}[signal]

    title = f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {d['trade_date']}"
    pct = d["pct_change"]
    main_pct = d["main_pct"]

    rows = [
        f"**交易日**：{d['trade_date']}",
        f"**收盘价**：{d['close_price']:.2f} 元  ({'+' if pct>=0 else ''}{pct:.2f}%)",
        f"**主力净流入**：<font color='{color}'>{fmt_amount(d['main_net'])}</font>"
        f"  主力净占比 {('+' if main_pct>=0 else '')}{main_pct:.2f}%",
        f"**主力信号**：<font color='{color}'>**{label}**</font>",
        f"**超大单净流入**：{fmt_amount(d['super_large_net'])}",
        f"**大单净流入**：{fmt_amount(d['large_net'])}",
        f"**中单净流入**：{fmt_amount(d['medium_net'])}",
        f"**小单净流入**：{fmt_amount(d['small_net'])}",
    ]
    if quote:
        rows.append(
            f"**行情佐证(腾讯)**：最新 {quote.get('last_price','?')} 元 / "
            f"昨收 {quote.get('prev_close','?')} 元 / 时间 {quote.get('datetime','?')}"
        )
    rows.append(f"\n**结论**：<font color='{color}'>**{label}**</font>（基于主力净流入方向）")

    return {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": color,
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(rows)}},
            ],
        },
    }


def send_feishu(card: Dict[str, Any]) -> bool:
    body = json.dumps(card).encode("utf-8")
    last_err = None
    for attempt in (1, 2):
        try:
            req = urllib.request.Request(
                FEISHU_WEBHOOK, data=body,
                headers={"Content-Type": "application/json", "User-Agent": "luoyang-moly-bot/1.0"},
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                resp_text = resp.read().decode("utf-8", "ignore")
            resp_json = json.loads(resp_text)
            if resp_json.get("StatusCode") == 0 or resp_json.get("code") == 0:
                return True
            last_err = f"feishu non-zero status: {resp_json}"
        except Exception as e:
            last_err = repr(e)
        if attempt == 1:
            time.sleep(1)
    print(f"[error] 飞书推送最终失败：{last_err}", file=sys.stderr)
    return False


# ===== 主流程 =====
def main() -> int:
    today = dt.datetime.now(TZ).date().isoformat()
    print(f"[info] 当前日期(Asia/Shanghai)：{today}")

    # 1. 获取资金流向数据（优先 akshare，失败回退直连接口）
    flow = fetch_fund_flow_akshare()
    src = "akshare(stock_individual_fund_flow)" if flow else None
    if flow is None:
        flow = fetch_fund_flow_direct()
        src = "eastmoney-emdatah5-direct(getDBHistoryData)"
    if flow is None:
        print("[error] 获取资金流向数据失败，本次跳过")
        return 1
    flow["source"] = src
    flow["signal"] = (
        "buy" if flow["main_net"] > 0
        else "sell" if flow["main_net"] < 0
        else "neutral"
    )

    trade_date = flow["trade_date"]
    print(
        f"[info] 数据来源={src} 最新交易日={trade_date} "
        f"主力净流入={flow['main_net']:.0f} 信号={flow['signal']}"
    )

    # 2. 非交易日处理：若最新数据日期早于今天，认为今日无新交易数据，静默跳过
    if trade_date < today:
        print(
            f"[skip] 最新数据日期 {trade_date} 早于今天 {today}，"
            f"疑似非交易日（周末/节假日）或盘前，静默跳过，不推送、不更新状态"
        )
        return 0
    if trade_date > today:
        print(f"[warn] 数据日期 {trade_date} 晚于今天 {today}，仍按新数据处理")

    # 3. 与上次状态对比
    prev = load_state()
    if prev and not state_changed(prev, flow):
        print(
            f"[skip] 与上次状态一致（交易日={prev.get('trade_date')} "
            f"主力净流入={prev.get('main_net')} 超大单={prev.get('super_large_net')} "
            f"大单={prev.get('large_net')} 信号={prev.get('signal')}），静默跳过"
        )
        return 0

    if prev:
        print(
            f"[info] 检测到变化：上次交易日={prev.get('trade_date')} "
            f"主力净流入={prev.get('main_net')} -> 本次 {trade_date} / {flow['main_net']:.0f}"
        )
    else:
        print(f"[info] 首次运行，将推送初始状态")

    # 4. 推送飞书
    quote = fetch_quote_tencent()
    card = build_card(flow, quote)
    if not send_feishu(card):
        print("[error] 飞书推送失败，未更新状态，等待下次重试")
        return 2

    print(
        f"[push] 推送成功：交易日={trade_date} "
        f"主力净流入={fmt_amount(flow['main_net'])} 信号={flow['signal']} "
        f"收盘={flow['close_price']:.2f} 涨跌幅={flow['pct_change']:+.2f}%"
    )

    # 5. 推送成功后写入状态
    save_state({
        "trade_date": flow["trade_date"],
        "main_net": flow["main_net"],
        "super_large_net": flow["super_large_net"],
        "large_net": flow["large_net"],
        "medium_net": flow["medium_net"],
        "small_net": flow["small_net"],
        "main_pct": flow["main_pct"],
        "close_price": flow["close_price"],
        "pct_change": flow["pct_change"],
        "signal": flow["signal"],
        "source": flow["source"],
        "pushed_at": dt.datetime.now(TZ).isoformat(),
    })
    print(f"[state] 已写入状态文件 {STATE_FILE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
