#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向 & 主力买卖信号 监控脚本
- 每个交易日收盘后采集资金流向数据
- 与上次状态对比，有变化才推送飞书
- 非交易日或无变化则静默跳过
"""

import json
import os
import sys
import traceback
from datetime import datetime

import requests

# ----------------- 配置 -----------------
STOCK_CODE = "603993"
STOCK_NAME = "洛阳钼业"
MARKET = "sh"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"


# ----------------- 工具函数 -----------------
def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[WARN] 读取状态文件失败: {e}")
        return None


def save_state(state):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[WARN] 写入状态文件失败: {e}")


def fmt_amount(val):
    """金额格式化：元 -> 亿元/万元"""
    try:
        v = float(val)
    except Exception:
        return str(val)
    if abs(v) >= 1e8:
        return f"{v / 1e8:.2f} 亿元"
    elif abs(v) >= 1e4:
        return f"{v / 1e4:.2f} 万元"
    else:
        return f"{v:.2f} 元"


def fetch_fund_flow():
    """获取个股资金流向，返回最新一行 dict 或 None"""
    import akshare as ak
    df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
    if df is None or len(df) == 0:
        return None
    # 取最新一行
    latest = df.iloc[-1].to_dict()
    # 标准化列名（去除空格）
    latest = {str(k).strip(): v for k, v in latest.items()}
    return latest


def fetch_spot():
    """获取最新行情作为佐证，返回 dict 或 None"""
    try:
        import akshare as ak
        df = ak.stock_zh_a_spot_em()
        if df is None or len(df) == 0:
            return None
        row = df[df["代码"] == STOCK_CODE]
        if len(row) == 0:
            return None
        return row.iloc[0].to_dict()
    except Exception as e:
        print(f"[WARN] 获取行情佐证失败: {e}")
        return None


def parse_latest(row):
    """从资金流向行解析出关键指标"""
    # AKShare 列名兼容多种写法
    def pick(*keys):
        for k in keys:
            if k in row:
                return row[k]
        return None

    trade_date = pick("日期", "date", "交易日")
    if trade_date is not None:
        try:
            trade_date = str(trade_date).split(" ")[0]
        except Exception:
            trade_date = str(trade_date)

    main_net = pick("主力净流入-净额", "主力净流入净额", "main_net")
    super_large_net = pick("超大单净流入-净额", "超大单净流入净额")
    large_net = pick("大单净流入-净额", "大单净流入净额")
    medium_net = pick("中单净流入-净额", "中单净流入净额")
    small_net = pick("小单净流入-净额", "小单净流入净额")
    close = pick("收盘价", "close")
    pct = pick("涨跌幅", "涨跌幅(%)")

    def to_float(x):
        try:
            return float(x)
        except Exception:
            return None

    main_net = to_float(main_net)
    super_large_net = to_float(super_large_net)
    large_net = to_float(large_net)
    medium_net = to_float(medium_net)
    small_net = to_float(small_net)

    signal = None
    if main_net is not None:
        signal = "买入" if main_net > 0 else ("卖出" if main_net < 0 else "中性")

    return {
        "trade_date": trade_date,
        "main_net": main_net,
        "super_large_net": super_large_net,
        "large_net": large_net,
        "medium_net": medium_net,
        "small_net": small_net,
        "close": to_float(close) if close is not None else None,
        "pct": to_float(pct) if pct is not None else None,
        "signal": signal,
    }


def is_trading_day_data(parsed, today_str):
    """判断是否为有效交易日数据：trade_date 与今天一致"""
    if not parsed or not parsed.get("trade_date"):
        return False
    return parsed["trade_date"] == today_str


def state_changed(prev, curr):
    """对比关键数值是否发生变化"""
    if prev is None:
        return True
    if prev.get("trade_date") != curr.get("trade_date"):
        return True  # 新交易日
    # 同一交易日，比较关键数值
    keys = ["main_net", "super_large_net", "large_net", "medium_net", "small_net", "signal"]
    for k in keys:
        if prev.get(k) != curr.get(k):
            return True
    return False


# ----------------- 飞书推送 -----------------
def build_card(parsed, spot=None):
    signal = parsed.get("signal", "未知")
    main_net = parsed.get("main_net")
    # 买入绿色 / 卖出红色
    if signal == "买入":
        signal_color = "green"
        signal_text = "主力买入"
        signal_emoji = "▲"
    elif signal == "卖出":
        signal_color = "red"
        signal_text = "主力卖出"
        signal_emoji = "▼"
    else:
        signal_color = "grey"
        signal_text = "主力中性"
        signal_emoji = "●"

    lines = []
    lines.append(f"**交易日期：** {parsed.get('trade_date', '-')}")
    if spot:
        price = spot.get("最新价") or parsed.get("close")
        pct = spot.get("涨跌幅")
        if pct is None:
            pct = parsed.get("pct")
        if price is not None:
            lines.append(f"**最新价：** {price}")
        if pct is not None:
            lines.append(f"**涨跌幅：** {pct}%")
    lines.append("")
    lines.append(f"**主力净流入：** <font color='{signal_color}'>{signal_emoji} {fmt_amount(main_net)} （{signal_text}）</font>")
    lines.append("")
    lines.append("**资金流向明细：**")
    lines.append(f"- 超大单净流入：{fmt_amount(parsed.get('super_large_net'))}")
    lines.append(f"- 大单净流入：{fmt_amount(parsed.get('large_net'))}")
    lines.append(f"- 中单净流入：{fmt_amount(parsed.get('medium_net'))}")
    lines.append(f"- 小单净流入：{fmt_amount(parsed.get('small_net'))}")
    lines.append("")
    lines.append(f"**主力信号结论：** <font color='{signal_color}'>{signal_text}</font>")

    content = "\n".join(lines)

    card = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": f"洛阳钼业(603993) 资金流向信号 - {parsed.get('trade_date', '-')}"
                }
            },
            "elements": [
                {
                    "tag": "div",
                    "text": {"tag": "lark_md", "content": content}
                }
            ]
        }
    }
    return card


def push_feishu(card):
    """推送飞书，失败重试 1 次"""
    headers = {"Content-Type": "application/json"}
    last_err = None
    for attempt in range(2):
        try:
            resp = requests.post(FEISHU_WEBHOOK, headers=headers,
                                 data=json.dumps(card, ensure_ascii=False).encode("utf-8"),
                                 timeout=10)
            resp.raise_for_status()
            rj = resp.json()
            if rj.get("StatusCode", 0) == 0 or rj.get("code", 0) == 0 or rj.get("msg") == "success":
                return True, rj
            last_err = f"飞书返回非成功: {rj}"
        except Exception as e:
            last_err = str(e)
        print(f"[WARN] 飞书推送第 {attempt + 1} 次失败: {last_err}")
    return False, last_err


# ----------------- 主流程 -----------------
def main():
    today_str = datetime.now().strftime("%Y-%m-%d")
    print(f"[INFO] 运行时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}  今日: {today_str}")

    # 1. 采集资金流向
    try:
        row = fetch_fund_flow()
    except Exception as e:
        print(f"[ERROR] 采集资金流向异常: {e}")
        traceback.print_exc()
        print("[RESULT] 采集异常，本次不推送。")
        return

    if not row:
        print("[RESULT] 未获取到资金流向数据（可能为非交易日），静默跳过。")
        return

    parsed = parse_latest(row)
    print(f"[INFO] 最新数据: {parsed}")

    # 2. 非交易日判断：若最新数据日期 != 今日，则静默跳过
    if not is_trading_day_data(parsed, today_str):
        print(f"[RESULT] 最新数据日期 {parsed.get('trade_date')} 非今日({today_str})，视为非交易日，静默跳过。")
        return

    # 3. 状态对比
    prev = load_state()
    if not state_changed(prev, parsed):
        print("[RESULT] 与上次状态一致（同一交易日且关键数值未变化），静默跳过，不推送。")
        return

    # 4. 获取行情佐证
    spot = None
    try:
        spot = fetch_spot()
    except Exception as e:
        print(f"[WARN] 行情佐证获取异常: {e}")

    # 5. 构建卡片并推送
    card = build_card(parsed, spot)
    ok, info = push_feishu(card)
    if ok:
        print(f"[RESULT] 推送成功。信号: {parsed.get('signal')}  主力净流入: {fmt_amount(parsed.get('main_net'))}")
        # 6. 推送成功后保存状态
        save_state(parsed)
        print("[INFO] 状态已更新。")
    else:
        print(f"[RESULT] 推送失败: {info}，不更新状态。")


if __name__ == "__main__":
    main()
