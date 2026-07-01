# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 资金流向信号监控
- 采集 AKShare 大单流向数据
- 与上次状态对比，有变化才推送飞书机器人
- 非交易日 / 无变化 -> 静默跳过
"""
import json
import os
import sys
import time
import traceback
from datetime import datetime

import requests

try:
    import akshare as ak
    import pandas as pd
except ImportError:
    print("[FATAL] 缺少依赖，请先执行: pip install akshare pandas requests")
    sys.exit(1)

# ---------------- 配置 ----------------
STOCK_CODE = "603993"
STOCK_NAME = "洛阳钼业"
MARKET = "sh"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"

FETCH_RETRY = 3          # 数据采集重试次数
FETCH_BACKOFF = 3        # 重试间隔秒
PUSH_RETRY = 1           # 飞书推送失败重试次数(总尝试=2)


# ---------------- 工具函数 ----------------
def find_col(cols, *keywords, exclude=None):
    """按关键字匹配列名，支持排除词。"""
    exclude = exclude or []
    for c in cols:
        if all(k in str(c) for k in keywords):
            if any(e in str(c) for e in exclude):
                continue
            return c
    return None


def fmt_money(val):
    """元 -> 万元(2位小数, 带正负号与千分位)。"""
    try:
        v = float(val)
    except (TypeError, ValueError):
        return "N/A"
    return f"{v / 1e4:+,.2f} 万元"


def to_float(val):
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


# ---------------- 数据采集 ----------------
def fetch_fund_flow():
    """
    调用 ak.stock_individual_fund_flow 获取资金流向, 返回最新一行(dict)。
    失败返回 None。
    """
    last_err = None
    for attempt in range(1, FETCH_RETRY + 1):
        try:
            df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
            if df is None or len(df) == 0:
                last_err = "返回空数据"
                continue
            cols = list(df.columns)
            date_col = find_col(cols, "日期") or cols[0]
            close_col = find_col(cols, "收盘价")
            pct_col = find_col(cols, "涨跌幅")
            main_col = find_col(cols, "主力净流入", "净额")
            super_col = find_col(cols, "超大单", "净额")
            large_col = find_col(cols, "大单净流入", "净额", exclude=["超大单"])
            medium_col = find_col(cols, "中单", "净额")
            small_col = find_col(cols, "小单", "净额")

            row = df.iloc[-1]
            record = {
                "trade_date": str(row[date_col])[:10],
                "close": to_float(row[close_col]) if close_col else None,
                "pct_chg": to_float(row[pct_col]) if pct_col else None,
                "main_net": to_float(row[main_col]) if main_col else None,
                "super_large_net": to_float(row[super_col]) if super_col else None,
                "large_net": to_float(row[large_col]) if large_col else None,
                "medium_net": to_float(row[medium_col]) if medium_col else None,
                "small_net": to_float(row[small_col]) if small_col else None,
            }
            return record
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
            print(f"[WARN] 采集资金流向第 {attempt}/{FETCH_RETRY} 次失败: {last_err}")
            if attempt < FETCH_RETRY:
                time.sleep(FETCH_BACKOFF)
    print(f"[ERROR] 资金流向采集最终失败: {last_err}")
    return None


def fetch_spot():
    """可选: ak.stock_zh_a_spot_em() 获取最新行情佐证, 失败返回 None。"""
    try:
        df = ak.stock_zh_a_spot_em()
        if df is None or len(df) == 0:
            return None
        code_col = find_col(list(df.columns), "代码") or list(df.columns)[1]
        sub = df[df[code_col].astype(str) == STOCK_CODE]
        if len(sub) == 0:
            return None
        r = sub.iloc[0]
        cols = list(df.columns)
        price = to_float(r[find_col(cols, "最新价")]) if find_col(cols, "最新价") else None
        pct = to_float(r[find_col(cols, "涨跌幅")]) if find_col(cols, "涨跌幅") else None
        return {"last_price": price, "pct_chg": pct}
    except Exception as e:
        print(f"[WARN] 行情佐证获取失败(非致命): {type(e).__name__}: {e}")
        return None


# ---------------- 状态读写 ----------------
def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[WARN] 状态文件读取失败, 视为无状态: {e}")
        return None


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def signal_of(main_net):
    if main_net is None:
        return "未知"
    if main_net > 0:
        return "主力买入"
    if main_net < 0:
        return "主力卖出"
    return "中性"


def values_changed(cur, prev):
    """对比关键数值是否变化(按万元取整比较, 避免浮点抖动)。"""
    keys = ["main_net", "super_large_net", "large_net"]
    for k in keys:
        c = cur.get(k)
        p = prev.get(k)
        if c is None or p is None:
            return True  # 缺失视为变化
        if round(c / 1e4) != round(p / 1e4):
            return True
    if signal_of(cur.get("main_net")) != signal_of(prev.get("main_net")):
        return True
    return False


# ---------------- 飞书推送 ----------------
def build_card(record, spot):
    main_net = record.get("main_net")
    signal = signal_of(main_net)
    # 买入=绿色, 卖出=红色
    template = "green" if signal == "主力买入" else ("red" if signal == "主力卖出" else "grey")
    trade_date = record.get("trade_date", "")

    lines = []
    lines.append(f"**主力净流入：{fmt_money(main_net)}**  {signal}")
    close = record.get("close")
    pct = record.get("pct_chg")
    price_parts = []
    if close is not None:
        price_parts.append(f"收盘价 {close}")
    if pct is not None:
        price_parts.append(f"涨跌幅 {pct:+.2f}%")
    if spot and spot.get("last_price") is not None:
        price_parts.append(f"最新价 {spot['last_price']}")
    if price_parts:
        lines.append("  |  ".join(price_parts))

    lines.append("")
    lines.append(f"超大单净流入：{fmt_money(record.get('super_large_net'))}")
    lines.append(f"大单净流入：{fmt_money(record.get('large_net'))}")
    lines.append(f"中单净流入：{fmt_money(record.get('medium_net'))}")
    lines.append(f"小单净流入：{fmt_money(record.get('small_net'))}")
    lines.append("")
    lines.append(f"**结论：{signal}**  （主力净流入{'为正' if signal=='主力买入' else '为负' if signal=='主力卖出' else '持平'}）")

    content = "\n".join(lines)

    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text",
                      "content": f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {trade_date}"},
            "template": template,
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": content}},
            {"tag": "hr"},
            {"tag": "note",
             "elements": [{"tag": "plain_text",
                           "content": f"数据来源: AKShare | 推送时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"}]},
        ],
    }
    return {"msg_type": "interactive", "card": card}


def push_feishu(payload):
    """推送飞书, 失败重试 1 次。返回 (ok, msg)。"""
    attempts = PUSH_RETRY + 1
    last_err = ""
    for i in range(1, attempts + 1):
        try:
            r = requests.post(FEISHU_WEBHOOK, json=payload,
                              headers={"Content-Type": "application/json"}, timeout=15)
            resp = r.json()
            if r.status_code == 200 and resp.get("StatusCode") in (0, None) and resp.get("code", 0) == 0:
                return True, "success"
            last_err = f"HTTP {r.status_code} resp={resp}"
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
        print(f"[WARN] 飞书推送第 {i}/{attempts} 次失败: {last_err}")
        if i < attempts:
            time.sleep(2)
    return False, last_err


# ---------------- 主流程 ----------------
def main():
    today = datetime.now().strftime("%Y-%m-%d")
    print(f"[INFO] 运行日期: {today}, 股票: {STOCK_NAME}({STOCK_CODE})")

    # 1. 采集资金流向
    record = fetch_fund_flow()
    if record is None:
        print("[RESULT] 数据采集失败, 未推送。原因见上方日志。")
        return

    trade_date = record.get("trade_date", "")
    print(f"[INFO] 最新数据交易日: {trade_date}")

    # 2. 非交易日处理: 若最新数据日期早于今天, 视为今日无新交易数据 -> 静默跳过
    if trade_date < today:
        print(f"[RESULT] 当日无新交易数据(最新={trade_date} < 今日={today}), 非交易日或盘前, 静默跳过, 不推送, 不更新状态。")
        return

    # 3. 状态对比
    prev = load_state()
    if prev is not None:
        prev_date = prev.get("trade_date", "")
        if prev_date == trade_date and not values_changed(record, prev):
            print(f"[RESULT] 与上次状态一致(交易日={trade_date}, 关键数值未变化), 静默跳过, 不推送。")
            return
        if prev_date == trade_date and values_changed(record, prev):
            print(f"[INFO] 同一交易日({trade_date})但关键数值发生变化, 将推送更新。")
        else:
            print(f"[INFO] 检测到新交易日数据(上次={prev_date} -> 本次={trade_date}), 将推送。")
    else:
        print(f"[INFO] 无历史状态, 首次运行, 将推送(交易日={trade_date})。")

    # 4. 可选行情佐证
    spot = fetch_spot()

    # 5. 推送飞书
    payload = build_card(record, spot)
    ok, msg = push_feishu(payload)
    if not ok:
        print(f"[RESULT] 飞书推送失败: {msg}")
        return

    # 6. 更新状态
    new_state = {
        "trade_date": trade_date,
        "main_net": record.get("main_net"),
        "super_large_net": record.get("super_large_net"),
        "large_net": record.get("large_net"),
        "medium_net": record.get("medium_net"),
        "small_net": record.get("small_net"),
        "signal": signal_of(record.get("main_net")),
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    save_state(new_state)

    # 7. 结果摘要
    print("[RESULT] 已推送飞书并更新状态。摘要:")
    print(f"  交易日      : {trade_date}")
    print(f"  主力净流入  : {fmt_money(record.get('main_net'))}")
    print(f"  超大单净流入: {fmt_money(record.get('super_large_net'))}")
    print(f"  大单净流入  : {fmt_money(record.get('large_net'))}")
    print(f"  中单净流入  : {fmt_money(record.get('medium_net'))}")
    print(f"  小单净流入  : {fmt_money(record.get('small_net'))}")
    print(f"  信号结论    : {signal_of(record.get('main_net'))}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"[FATAL] 未捕获异常: {type(e).__name__}: {e}")
        traceback.print_exc()
        sys.exit(1)
