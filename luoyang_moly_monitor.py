#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号监控

流程:
1. 通过 AKShare 采集当日资金流向 (stock_individual_fund_flow) 及最新行情 (stock_zh_a_spot_em)
2. 与 /workspace/luoyang_moly_state.json 中上次状态对比
3. 非交易日 / 同一交易日且关键数值未变化 -> 静默跳过
4. 新交易日或关键数值变化 -> 推送飞书交互式卡片, 推送成功后写入状态文件
5. 异常 try/except 捕获, 飞书推送失败重试 1 次

数据源列(ak.stock_individual_fund_flow 返回):
  日期, 主力净流入-净额, 小单净流入-净额, 中单净流入-净额,
  大单净流入-净额, 超大单净流入-净额, 主力净流入-净占比, ...
"""

import datetime
import json
import os
import sys
import time

import requests

# ---------------- 配置 ----------------
STOCK_CODE = "603993"          # 洛阳钼业
MARKET = "sh"                   # 上海主板
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"

# 采集重试次数(可通过环境变量覆盖, 便于在网络抖动/受限代理环境下加大重试)
FETCH_RETRIES = int(os.environ.get("LUOYANG_FETCH_RETRIES", "5"))
FETCH_DELAY = float(os.environ.get("LUOYANG_FETCH_DELAY", "2.0"))


def log(msg: str) -> None:
    print(f"[{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def to_float(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def call_with_retry(func, *args, retries=FETCH_RETRIES, delay=FETCH_DELAY, what="", **kwargs):
    """带重试的函数调用, 适用于 AKShare / 网络请求"""
    last_err = None
    for i in range(retries):
        try:
            return func(*args, **kwargs)
        except Exception as e:
            last_err = e
            log(f"  {what}尝试 {i + 1}/{retries} 失败: {type(e).__name__}: {str(e)[:160]}")
            if i < retries - 1:
                time.sleep(delay)
    raise last_err


# ---------------- 数据采集 ----------------
def fetch_fund_flow():
    """返回 (df, latest_row) 或 (None, None)"""
    import akshare as ak
    df = call_with_retry(
        ak.stock_individual_fund_flow,
        stock=STOCK_CODE, market=MARKET,
        retries=FETCH_RETRIES, delay=FETCH_DELAY,
        what="资金流向采集 ",
    )
    if df is None or len(df) == 0:
        return None, None
    df = df.copy()
    df["日期"] = df["日期"].astype(str)
    return df, df.iloc[-1]


def fetch_quote():
    """使用 stock_zh_a_spot_em 获取最新行情佐证(非致命)"""
    import akshare as ak
    try:
        qdf = call_with_retry(
            ak.stock_zh_a_spot_em,
            retries=max(2, FETCH_RETRIES // 2), delay=FETCH_DELAY,
            what="行情采集 ",
        )
        if qdf is None or qdf.empty:
            return None
        row = qdf[qdf["代码"] == STOCK_CODE]
        if row.empty:
            return None
        r = row.iloc[0]
        return {
            "name": str(r.get("名称", "")),
            "price": to_float(r.get("最新价", 0)),
            "pct": to_float(r.get("涨跌幅", 0)),
        }
    except Exception as e:
        log(f"  行情采集失败(非致命, 已忽略): {type(e).__name__}: {str(e)[:160]}")
        return None


# ---------------- 状态文件 ----------------
def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log(f"  状态文件读取失败(将视为无历史状态): {type(e).__name__}: {str(e)[:120]}")
        return None


def save_state(state: dict) -> None:
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


# ---------------- 格式化 ----------------
def fmt_money(v) -> str:
    """金额(元)格式化为 亿元/万元"""
    v = to_float(v, float("nan"))
    if v != v:  # nan
        return "N/A"
    yi = v / 1e8
    if abs(yi) >= 1:
        return f"{yi:+.4f} 亿元"
    return f"{v / 1e4:+.2f} 万元"


# ---------------- 飞书卡片 ----------------
def build_card(trade_date, latest, quote):
    main_net = to_float(latest["主力净流入-净额"])
    super_net = to_float(latest["超大单净流入-净额"])
    big_net = to_float(latest["大单净流入-净额"])
    mid_net = to_float(latest["中单净流入-净额"])
    small_net = to_float(latest["小单净流入-净额"])

    if main_net > 0:
        signal, arrow, template = "主力买入", "🟢 主力买入", "green"
    elif main_net < 0:
        signal, arrow, template = "主力卖出", "🔴 主力卖出", "red"
    else:
        signal, arrow, template = "主力中性", "⚪ 主力中性", "grey"

    lines = [
        f"**交易日：** {trade_date}",
    ]
    if quote:
        lines.append(f"**最新行情：** {quote['name']}  最新价 {quote['price']}  涨跌幅 {quote['pct']}%")
    lines += [
        "",
        f"**主力净流入：** {fmt_money(main_net)}  →  **{arrow}**",
        f"**超大单净流入：** {fmt_money(super_net)}",
        f"**大单净流入：** {fmt_money(big_net)}",
        f"**中单净流入：** {fmt_money(mid_net)}",
        f"**小单净流入：** {fmt_money(small_net)}",
        "",
        f"**主力信号结论：{signal}**",
    ]
    content = "\n".join(lines)

    card = {
        "header": {
            "title": {"tag": "plain_text", "content": f"洛阳钼业(603993) 资金流向信号 - {trade_date}"},
            "template": template,
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": content}},
            {"tag": "hr"},
            {"tag": "note", "elements": [
                {"tag": "plain_text",
                 "content": "数据来源: AKShare 东方财富 | 主力净流入为正=买入信号, 为负=卖出信号"}
            ]},
        ],
    }
    return {"msg_type": "interactive", "card": card}


def push_feishu(payload):
    """推送飞书, 失败重试 1 次. 返回 (ok, err_msg)"""
    last_err = ""
    for attempt in range(2):  # 初次 + 重试 1 次
        try:
            r = requests.post(FEISHU_WEBHOOK, json=payload, timeout=15)
            body = ""
            try:
                body_json = r.json()
                code = body_json.get("code", body_json.get("StatusCode", -1))
                ok = (r.status_code == 200 and code in (0, None))
                body = json.dumps(body_json, ensure_ascii=False)[:200]
            except Exception:
                ok = False
                body = r.text[:200]
            if ok:
                return True, ""
            last_err = f"http={r.status_code} body={body}"
        except Exception as e:
            last_err = f"{type(e).__name__}: {str(e)[:160]}"
        if attempt == 0:
            log(f"  飞书推送失败, 准备重试 1 次: {last_err}")
            time.sleep(2)
    return False, last_err


# ---------------- 主流程 ----------------
def main():
    log("==== 洛阳钼业(603993) 资金流向监控开始 ====")
    today_str = datetime.date.today().strftime("%Y-%m-%d")

    # 1. 采集资金流向
    try:
        df, latest = fetch_fund_flow()
    except Exception as e:
        log(f"资金流向采集异常, 本次终止(未推送/未更新状态): {type(e).__name__}: {str(e)[:200]}")
        return

    if df is None or latest is None:
        log("未获取到资金流向数据(可能为非交易日或接口异常), 静默跳过。")
        return

    trade_date = str(latest["日期"])

    # 2. 非交易日判断: 最新数据日期 != 今天 => 当日无新交易数据(周末/节假日), 静默跳过
    if trade_date != today_str:
        log(f"当日({today_str})无新交易数据, 最新交易日为 {trade_date}, 判定为非交易日, 静默跳过。")
        return

    main_net = to_float(latest["主力净流入-净额"])
    super_net = to_float(latest["超大单净流入-净额"])
    big_net = to_float(latest["大单净流入-净额"])
    signal = "买入" if main_net > 0 else ("卖出" if main_net < 0 else "中性")

    # 行情佐证(非致命)
    quote = fetch_quote()

    cur_snapshot = {
        "trade_date": trade_date,
        "main_net": main_net,
        "super_net": super_net,
        "big_net": big_net,
        "signal": signal,
    }

    # 3. 状态对比
    prev = load_state()
    if prev:
        prev_td = prev.get("trade_date")
        same_day = (prev_td == trade_date)
        same_vals = (
            prev.get("main_net") == main_net
            and prev.get("super_net") == super_net
            and prev.get("big_net") == big_net
            and prev.get("signal") == signal
        )
        if same_day and same_vals:
            log(f"同一交易日({trade_date})且关键数值(主力/超大单/大单净流入/信号)均未变化, 静默跳过, 不推送。")
            return
        if same_day and not same_vals:
            log(f"同一交易日({trade_date})但关键数值发生变化, 将推送更新。")
        else:
            log(f"检测到新交易日数据({trade_date}), 上次交易日为 {prev_td}, 将推送。")
    else:
        log(f"无历史状态(首次运行), 将推送交易日 {trade_date} 数据。")

    # 4. 构建卡片并推送
    payload = build_card(trade_date, latest, quote)
    ok, err = push_feishu(payload)
    if ok:
        log(f"飞书推送成功: 交易日={trade_date} 信号={signal} 主力净流入={fmt_money(main_net)}。")
        # 推送成功后才写入状态, 避免推送失败时丢失重试机会
        save_state({
            **cur_snapshot,
            "pushed_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        })
        log(f"状态已写入 {STATE_FILE}。")
    else:
        log(f"飞书推送失败(已重试1次): {err}。未更新状态文件, 下次运行将重试推送。")

    log("==== 运行结束 ====")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"未捕获异常(已兜底, 不崩溃): {type(e).__name__}: {str(e)[:200]}")
        sys.exit(1)
