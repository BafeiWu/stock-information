#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号监控
- 每个交易日收盘后采集资金流向数据
- 与上次状态对比，有变化才推送到飞书
- 非交易日或无变化则静默跳过
"""

import json
import os
import sys
import traceback
from datetime import datetime

import akshare as ak
import requests

# ============== 配置 ==============
STOCK_CODE = "603993"
STOCK_MARKET = "sh"
STOCK_NAME = "洛阳钼业"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"
TODAY_STR = datetime.now().strftime("%Y-%m-%d")


def load_state():
    """读取上次保存的状态"""
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[WARN] 读取状态文件失败: {e}")
        return None


def save_state(state):
    """保存本次状态"""
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[ERROR] 保存状态文件失败: {e}")


def fetch_fund_flow():
    """获取大单流向数据，返回最新一行 dict 或 None"""
    df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=STOCK_MARKET)
    if df is None or len(df) == 0:
        return None
    # 取最新一行
    latest = df.iloc[-1].to_dict()
    # 将所有值转为字符串方便后续处理
    return latest


def parse_fund_flow(row):
    """
    解析资金流向行，标准化字段名。
    返回 dict: {
        'trade_date', 'close', 'pct_chg',
        'main_net', 'super_large_net', 'large_net', 'medium_net', 'small_net'
    }
    """
    def find_val(keywords, row):
        for k, v in row.items():
            k_str = str(k)
            if all(kw in k_str for kw in keywords):
                return v
        return None

    # 日期字段
    trade_date = None
    for k, v in row.items():
        k_str = str(k)
        if "日期" in k_str:
            trade_date = str(v)[:10] if v is not None else None
            break
    if trade_date is None:
        trade_date = TODAY_STR

    close = find_val(["收盘价"], row)
    pct_chg = find_val(["涨跌幅"], row)
    main_net = find_val(["主力", "净额"], row)
    if main_net is None:
        main_net = find_val(["主力净流入", "净额"], row)
    super_large_net = find_val(["超大单", "净额"], row)
    large_net = find_val(["大单", "净额"], row)
    medium_net = find_val(["中单", "净额"], row)
    small_net = find_val(["小单", "净额"], row)

    def to_float(x):
        if x is None:
            return None
        try:
            return float(x)
        except Exception:
            return None

    return {
        "trade_date": trade_date,
        "close": to_float(close),
        "pct_chg": to_float(pct_chg),
        "main_net": to_float(main_net),
        "super_large_net": to_float(super_large_net),
        "large_net": to_float(large_net),
        "medium_net": to_float(medium_net),
        "small_net": to_float(small_net),
    }


def fetch_spot():
    """获取最新行情作为佐证"""
    try:
        df = ak.stock_zh_a_spot_em()
        if df is None or len(df) == 0:
            return None
        row = df[df["代码"] == STOCK_CODE]
        if len(row) == 0:
            return None
        return row.iloc[0].to_dict()
    except Exception as e:
        print(f"[WARN] 获取最新行情失败: {e}")
        return None


def fmt_amount(v):
    """格式化金额（元），返回易读字符串"""
    if v is None:
        return "N/A"
    try:
        v = float(v)
    except Exception:
        return "N/A"
    sign = "+" if v >= 0 else ""
    abs_v = abs(v)
    if abs_v >= 1e8:
        return f"{sign}{v/1e8:.4f} 亿元"
    elif abs_v >= 1e4:
        return f"{sign}{v/1e4:.2f} 万元"
    else:
        return f"{sign}{v:.2f} 元"


def build_card(data, spot):
    """构建飞书交互式消息卡片"""
    main_net = data["main_net"]
    if main_net is None:
        signal = "数据缺失"
        color = "grey"
    elif main_net > 0:
        signal = "主力买入"
        color = "green"
    elif main_net < 0:
        signal = "主力卖出"
        color = "red"
    else:
        signal = "主力持平"
        color = "grey"

    trade_date = data.get("trade_date", TODAY_STR)

    lines = []
    lines.append(f"**交易日期**：{trade_date}")
    if data.get("close") is not None:
        lines.append(f"**收盘价**：{data['close']:.2f} 元")
    if data.get("pct_chg") is not None:
        pct = data["pct_chg"]
        lines.append(f"**涨跌幅**：{pct:+.2f}%")
    if spot:
        latest_price = spot.get("最新价")
        if latest_price is not None:
            try:
                lines.append(f"**最新价(佐证)**：{float(latest_price):.2f} 元")
            except Exception:
                pass
    lines.append("")
    lines.append(f"**主力净流入**：{fmt_amount(main_net)}  →  **{signal}**")
    lines.append(f"**超大单净流入**：{fmt_amount(data.get('super_large_net'))}")
    lines.append(f"**大单净流入**：{fmt_amount(data.get('large_net'))}")
    lines.append(f"**中单净流入**：{fmt_amount(data.get('medium_net'))}")
    lines.append(f"**小单净流入**：{fmt_amount(data.get('small_net'))}")
    lines.append("")
    lines.append(f"**结论**：{signal}")

    content = "\n".join(lines)

    template = {
        "header_color": color,
        "title": f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {trade_date}",
    }

    card = {
        "header": {
            "title": {"tag": "plain_text", "content": template["title"]},
            "template": template["header_color"],
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": content}},
            {"tag": "hr"},
            {
                "tag": "note",
                "elements": [
                    {
                        "tag": "plain_text",
                        "content": f"数据来源：AKShare | 推送时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                    }
                ],
            },
        ],
    }
    payload = {"msg_type": "interactive", "card": card}
    return payload, signal


def send_feishu(payload):
    """发送飞书消息，失败重试 1 次"""
    headers = {"Content-Type": "application/json"}
    last_err = None
    for attempt in range(2):
        try:
            resp = requests.post(
                FEISHU_WEBHOOK, headers=headers, data=json.dumps(payload), timeout=10
            )
            if resp.status_code == 200:
                rj = resp.json()
                if rj.get("code", 0) == 0 or rj.get("StatusCode", 0) == 0:
                    return True, "推送成功"
                else:
                    last_err = f"飞书返回错误: {rj}"
            else:
                last_err = f"HTTP {resp.status_code}: {resp.text[:200]}"
        except Exception as e:
            last_err = f"请求异常: {e}"
        if attempt == 0:
            print(f"[WARN] 第 1 次推送失败: {last_err}，将重试 1 次")
    return False, last_err


def main():
    print(f"===== 洛阳钼业(603993) 监控运行 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} =====")

    # 1. 采集数据
    try:
        raw_row = fetch_fund_flow()
    except Exception as e:
        print(f"[ERROR] 获取资金流向失败: {e}")
        traceback.print_exc()
        print("本次运行结束：数据采集异常，未推送。")
        return

    if raw_row is None:
        print("今日无资金流向数据（可能为非交易日），静默跳过。")
        return

    data = parse_fund_flow(raw_row)
    print(f"[INFO] 采集到数据：trade_date={data['trade_date']}, main_net={data['main_net']}")

    # 2. 非交易日判断：若数据日期与今天不一致，且今天非交易日，跳过
    #    AKShare 返回的最后一行通常是最近一个交易日的数据
    today = datetime.now().strftime("%Y-%m-%d")
    if data["trade_date"] != today:
        # 检查今天是否是周末
        weekday = datetime.now().weekday()
        if weekday >= 5:
            print(f"[INFO] 今日({today})为周末，无新交易日数据，静默跳过。")
            return
        # 若不是周末但日期仍不匹配，可能是节假日或盘前，跳过
        print(
            f"[INFO] 数据日期({data['trade_date']})非今日({today})，可能为节假日或盘前，静默跳过。"
        )
        return

    # 3. 读取上次状态
    prev_state = load_state()

    # 4. 状态对比
    key_fields = [
        "trade_date",
        "main_net",
        "super_large_net",
        "large_net",
    ]

    def same_state(a, b):
        if a is None or b is None:
            return False
        for k in key_fields:
            av = a.get(k)
            bv = b.get(k)
            if av != bv:
                return False
        return True

    if prev_state is not None and same_state(prev_state, data):
        print(
            f"[INFO] 与上次状态一致（交易日={data['trade_date']}，主力净流入={data['main_net']}），静默跳过。"
        )
        return

    if prev_state is None:
        print("[INFO] 无上次状态，首次运行，将推送。")
    else:
        print(
            f"[INFO] 检测到变化：上次 trade_date={prev_state.get('trade_date')}, main_net={prev_state.get('main_net')}；"
            f"本次 trade_date={data['trade_date']}, main_net={data['main_net']}。将推送。"
        )

    # 5. 获取行情佐证
    spot = None
    try:
        spot = fetch_spot()
    except Exception as e:
        print(f"[WARN] 获取行情佐证失败: {e}")

    # 6. 构建并推送飞书消息
    payload, signal = build_card(data, spot)
    ok, msg = send_feishu(payload)
    if ok:
        print(f"[INFO] 飞书推送成功，信号：{signal}")
        # 7. 保存状态
        save_state(data)
        print(f"[INFO] 状态已保存到 {STATE_FILE}")
        print(f"\n===== 推送摘要 =====")
        print(f"股票：{STOCK_NAME}({STOCK_CODE})")
        print(f"交易日：{data['trade_date']}")
        print(f"主力净流入：{fmt_amount(data['main_net'])}")
        print(f"超大单净流入：{fmt_amount(data.get('super_large_net'))}")
        print(f"大单净流入：{fmt_amount(data.get('large_net'))}")
        print(f"中单净流入：{fmt_amount(data.get('medium_net'))}")
        print(f"小单净流入：{fmt_amount(data.get('small_net'))}")
        print(f"信号结论：{signal}")
    else:
        print(f"[ERROR] 飞书推送失败：{msg}，状态未更新。")

    print("===== 运行结束 =====")


if __name__ == "__main__":
    main()
