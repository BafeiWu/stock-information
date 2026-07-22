#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 资金流向信号监控
- 采集当日主力 / 超大单 / 大单 / 中单 / 小单 资金流向
- 与上次状态对比，有变化才推送到飞书机器人
- 非交易日或数据无变化则静默跳过

数据源策略（优先使用 AKShare，失败则回退到腾讯资金流向接口）：
  1) ak.stock_individual_fund_flow(stock="603993", market="sh")  —— 东方财富（含大单分级）
  2) 腾讯 cgi/cgi-bin/fundflow/hsfundtab                            —— 含主力/超大单/大单/中单/小单
行情佐证：新浪 hq.sinajs.cn（失败则用腾讯 historyFundFlow 价格推算）
"""

import json
import os
import sys
import time
import datetime as dt
import traceback

import requests

# ----------------------------- 配置 -----------------------------
STOCK_CODE = "603993"
STOCK_NAME = "洛阳钼业"
MARKET = "sh"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"
TZ_SHANGHAI = dt.timezone(dt.timedelta(hours=8))

TENCENT_FUND_URL = (
    "https://proxy.finance.qq.com/cgi/cgi-bin/fundflow/hsfundtab"
    "?code={code}&type=historyFundFlow,fiveDayFundFlow,todayFundTrend,todayFundFlow&klineNeedDay=20"
)
SINA_QUOTE_URL = "https://hq.sinajs.cn/list={market}{code}"

HTTP_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Referer": "https://gu.qq.com/sh603993/zjlx",
}


# ----------------------------- 工具函数 -----------------------------
def today_str() -> str:
    """当前北京日期 YYYY-MM-DD"""
    return dt.datetime.now(TZ_SHANGHAI).strftime("%Y-%m-%d")


def fmt_amount(yuan: float) -> str:
    """元 -> 亿/万 可读字符串，带正负号"""
    if yuan is None:
        return "—"
    sign = "+" if yuan >= 0 else "-"
    v = abs(yuan)
    if v >= 1e8:
        return f"{sign}{v / 1e8:.2f} 亿"
    if v >= 1e4:
        return f"{sign}{v / 1e4:.2f} 万"
    return f"{sign}{v:.0f} 元"


def signal_of(main_net: float) -> str:
    """主力净流入方向 -> 信号"""
    if main_net > 0:
        return "主力买入"
    if main_net < 0:
        return "主力卖出"
    return "主力中性"


def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"[WARN] 读取状态文件失败，将视为无历史状态: {e}")
    return {}


def save_state(state: dict) -> None:
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


# ----------------------------- 数据采集 -----------------------------
def fetch_via_akshare():
    """
    使用 AKShare 的东方财富个股资金流向接口。
    返回标准 dict 或抛出异常。
    """
    import akshare as ak
    import pandas as pd

    df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
    if df is None or len(df) == 0:
        raise ValueError("AKShare 返回空数据")

    # 兼容列名
    cols = {c: c for c in df.columns}
    def pick(*keys):
        for k in keys:
            for c in df.columns:
                if k in str(c):
                    return c
        return None

    row = df.iloc[-1]
    date_col = pick("日期")
    trade_date = str(row[date_col].date() if hasattr(row[date_col], "date") else row[date_col])[:10]

    def num(col_key):
        c = pick(col_key)
        if c is None:
            return None
        try:
            return float(row[c])
        except Exception:
            return None

    main_net = num("主力净流入-净额") or num("主力净流入")
    super_net = num("超大单净流入-净额") or num("超大单净流入")
    big_net = num("大单净流入-净额") or num("大单净流入")
    normal_net = num("中单净流入-净额") or num("中单净流入")
    small_net = num("小单净流入-净额") or num("小单净流入")
    pct = num("涨跌幅")
    close = num("收盘价")

    return {
        "source": "AKShare(东方财富)",
        "trade_date": trade_date,
        "price": close,
        "pct_chg": pct,
        "main_net": main_net,
        "super_net": super_net,
        "big_net": big_net,
        "normal_net": normal_net,
        "small_net": small_net,
        "main_in": None,
        "main_out": None,
        "rank_info": None,
        "summary_text": None,
    }


def fetch_via_tencent():
    """
    回退：腾讯资金流向接口。返回标准 dict 或抛出异常。
    主力 = 超大单 + 大单；散户 = 中单 + 小单。
    """
    url = TENCENT_FUND_URL.format(code=f"{MARKET}{STOCK_CODE}")
    r = requests.get(url, timeout=15, headers=HTTP_HEADERS)
    r.raise_for_status()
    payload = r.json()
    if payload.get("code") != 0 or not payload.get("data"):
        raise ValueError(f"腾讯接口返回异常: {payload.get('msg')}")

    data = payload["data"]
    today = data.get("todayFundFlow") or {}
    hist = data.get("historyFundFlow") or {}
    kline = hist.get("oneDayKlineList") or []

    if not kline:
        raise ValueError("腾讯接口无历史资金流向数据")

    last = kline[-1]
    trade_date = last.get("date", "")
    price = float(last["price"]) if last.get("price") not in (None, "") else None

    # 涨跌幅：用最近两日收盘价推算
    pct = None
    if len(kline) >= 2 and price:
        prev_close = float(kline[-2]["price"])
        if prev_close:
            pct = (price - prev_close) / prev_close * 100.0

    def f(x):
        try:
            return float(x)
        except Exception:
            return None

    main_net = f(today.get("mainNetIn"))
    super_net = f(today.get("superFlow"))
    big_net = f(today.get("bigFlow"))
    normal_net = f(today.get("normalFlow"))
    small_net = f(today.get("smallFlow"))
    main_in = f(today.get("mainIn"))
    main_out = f(today.get("mainOut"))

    summary = today.get("summary") or {}
    rank_info = summary.get("rank")
    summary_text = summary.get("s0")

    return {
        "source": "腾讯资金流向",
        "trade_date": trade_date,
        "price": price,
        "pct_chg": pct,
        "main_net": main_net,
        "super_net": super_net,
        "big_net": big_net,
        "normal_net": normal_net,
        "small_net": small_net,
        "main_in": main_in,
        "main_out": main_out,
        "rank_info": rank_info,
        "summary_text": summary_text,
    }


def enrich_quote(info: dict) -> None:
    """用新浪实时行情补充/校正价格与涨跌幅"""
    try:
        url = SINA_QUOTE_URL.format(market=MARKET, code=STOCK_CODE)
        r = requests.get(url, timeout=10, headers={
            "User-Agent": HTTP_HEADERS["User-Agent"],
            "Referer": "https://finance.sina.com.cn",
        })
        r.encoding = "gbk"
        seg = r.text.split('"')[1] if '"' in r.text else ""
        fields = seg.split(",")
        if len(fields) > 5 and fields[0]:
            cur = float(fields[3])
            prev_close = float(fields[2])
            if cur > 0 and prev_close > 0:
                info["price"] = cur
                info["pct_chg"] = (cur - prev_close) / prev_close * 100.0
                info["quote_source"] = "新浪实时"
                return
    except Exception as e:
        print(f"[INFO] 新浪行情获取失败，沿用资金接口价格: {e}")
    info["quote_source"] = info.get("quote_source", "资金接口")


def collect() -> dict:
    """采集资金流向数据，优先 AKShare，失败回退腾讯"""
    last_err = None
    try:
        info = fetch_via_akshare()
        info["quote_source"] = "AKShare"
        return info
    except Exception as e:
        last_err = e
        print(f"[INFO] AKShare 采集失败，回退腾讯接口: {type(e).__name__}: {str(e)[:160]}")
    info = fetch_via_tencent()
    enrich_quote(info)
    return info


# ----------------------------- 状态对比 -----------------------------
def state_changed(prev: dict, cur: dict) -> bool:
    """关键数值是否发生变化"""
    keys = ["main_net", "super_net", "big_net", "normal_net", "small_net"]
    for k in keys:
        pv = prev.get(k)
        cv = cur.get(k)
        if pv is None or cv is None:
            # 任一缺失即视为变化（需推送）
            if pv != cv:
                return True
            continue
        if abs(float(pv) - float(cv)) > 1e-6:
            return True
    if prev.get("signal") != cur.get("signal"):
        return True
    return False


# ----------------------------- 飞书推送 -----------------------------
def build_card(cur: dict) -> dict:
    signal = cur["signal"]
    is_buy = signal == "主力买入"
    template = "green" if is_buy else ("red" if signal == "主力卖出" else "grey")

    title = f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {cur['trade_date']}"

    pct = cur.get("pct_chg")
    price = cur.get("price")
    pct_txt = f"{pct:+.2f}%" if pct is not None else "—"
    price_txt = f"{price:.2f}" if price is not None else "—"

    direction_tag = "买入信号 ▲" if is_buy else ("卖出信号 ▼" if signal == "主力卖出" else "中性")

    lines = []
    lines.append(f"**{direction_tag}** ｜ 最新价 **{price_txt}** ｜ 涨跌幅 **{pct_txt}**")
    lines.append("")
    lines.append(f"**主力净流入**：{fmt_amount(cur['main_net'])} "
                 f"（流入 {fmt_amount(cur.get('main_in'))} / 流出 {fmt_amount(cur.get('main_out'))}）")
    lines.append(f"超大单净流入：{fmt_amount(cur['super_net'])}")
    lines.append(f"大单净流入：{fmt_amount(cur['big_net'])}")
    lines.append(f"中单净流入：{fmt_amount(cur['normal_net'])}")
    lines.append(f"小单净流入：{fmt_amount(cur['small_net'])}")

    if cur.get("rank_info"):
        lines.append(f"主力净流入市场排名：{cur['rank_info']}")
    if cur.get("summary_text"):
        lines.append("")
        lines.append(f"_{cur['summary_text']}_")

    content = "\n".join(lines)

    elements = [
        {"tag": "div", "text": {"tag": "lark_md", "content": content}},
        {"tag": "hr"},
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": f"**主力信号结论：{signal}**"
                           + ("（主力净流入为正）" if is_buy else
                              ("（主力净流入为负）" if signal == "主力卖出" else "（主力净流入为零）")),
            },
        },
        {
            "tag": "note",
            "elements": [
                {"tag": "plain_text",
                 "content": f"数据来源：{cur.get('source','')}；行情：{cur.get('quote_source','')}；采集于 {dt.datetime.now(TZ_SHANGHAI).strftime('%Y-%m-%d %H:%M:%S')}"}
            ],
        },
    ]

    return {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": template,
            },
            "elements": elements,
        },
    }


def push_feishu(card: dict) -> bool:
    """推送飞书消息，失败重试 1 次。成功判定：HTTP 200 且 StatusCode/code 为 0"""
    for attempt in range(2):
        try:
            r = requests.post(FEISHU_WEBHOOK, json=card, timeout=15,
                              headers={"Content-Type": "application/json"})
            resp = r.json()
            code = resp.get("StatusCode", resp.get("code"))
            if r.status_code == 200 and code == 0:
                return True
            print(f"[WARN] 飞书返回非成功(第{attempt+1}次): HTTP {r.status_code} body={r.text[:200]}")
        except Exception as e:
            print(f"[WARN] 飞书推送异常(第{attempt+1}次): {type(e).__name__}: {e}")
        if attempt == 0:
            time.sleep(2)
    return False


# ----------------------------- 主流程 -----------------------------
def main() -> int:
    print(f"=== 洛阳钼业({STOCK_CODE}) 资金流向监控启动 {dt.datetime.now(TZ_SHANGHAI).strftime('%Y-%m-%d %H:%M:%S')} ===")

    # 1. 采集
    try:
        cur = collect()
    except Exception as e:
        print(f"[ERROR] 数据采集失败，本次跳过: {type(e).__name__}: {e}")
        traceback.print_exc()
        return 2

    cur["signal"] = signal_of(cur["main_net"] if cur["main_net"] is not None else 0)
    print(f"[INFO] 采集成功 | 来源={cur['source']} 交易日={cur['trade_date']} "
          f"主力净流入={fmt_amount(cur['main_net'])} 信号={cur['signal']}")

    # 2. 非交易日判断：最新交易日 != 今日 -> 静默跳过
    today = today_str()
    if cur["trade_date"] != today:
        print(f"[SKIP] 当日无新交易数据（今日 {today}，最新交易日 {cur['trade_date']}），"
              f"疑似非交易日，静默跳过，不推送不更新状态。")
        return 0

    # 3. 状态对比
    prev = load_state()
    if prev:
        same_day = prev.get("trade_date") == cur["trade_date"]
        if same_day and not state_changed(prev, cur):
            print(f"[SKIP] 与上次状态一致（同一交易日 {cur['trade_date']} 且关键数值未变化），静默跳过。")
            return 0
        reason = ("新交易日数据" if not same_day else "关键数值发生变化")
        print(f"[INFO] 检测到变化触发推送：{reason}")
    else:
        print("[INFO] 无历史状态，首次运行，触发推送。")

    # 4. 推送飞书
    card = build_card(cur)
    ok = push_feishu(card)
    if not ok:
        print("[ERROR] 飞书推送失败（已重试），本次不更新状态。")
        return 3

    # 5. 推送成功后写入状态
    state = {
        "trade_date": cur["trade_date"],
        "main_net": cur["main_net"],
        "super_net": cur["super_net"],
        "big_net": cur["big_net"],
        "normal_net": cur["normal_net"],
        "small_net": cur["small_net"],
        "signal": cur["signal"],
        "updated_at": dt.datetime.now(TZ_SHANGHAI).strftime("%Y-%m-%d %H:%M:%S"),
        "source": cur.get("source"),
    }
    save_state(state)
    print(f"[DONE] 已推送并更新状态文件 {STATE_FILE}")
    print("------ 推送摘要 ------")
    print(f"  标题: 洛阳钼业(603993) 资金流向信号 - {cur['trade_date']}")
    print(f"  主力净流入: {fmt_amount(cur['main_net'])}  信号: {cur['signal']}")
    print(f"  超大单: {fmt_amount(cur['super_net'])}  大单: {fmt_amount(cur['big_net'])}")
    print(f"  中单: {fmt_amount(cur['normal_net'])}  小单: {fmt_amount(cur['small_net'])}")
    print(f"  最新价: {cur.get('price')}  涨跌幅: {cur.get('pct_chg')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
