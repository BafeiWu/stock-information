#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向 & 主力买卖信号 监控
- 收盘后采集资金流向，与上次状态对比，有变化推送到飞书机器人
- 非交易日或无变化则静默跳过
"""
import os
import sys
import json
import datetime
import traceback

import requests

STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"
STOCK_CODE = "603993"
STOCK_MARKET = "sh"
STOCK_NAME = "洛阳钼业"


def fmt_yi(amount):
    """金额(元) -> 亿元字符串"""
    if amount is None:
        return "0.00"
    return f"{amount / 1e8:.2f}"


def fmt_wan(amount):
    """金额(元) -> 万元字符串"""
    if amount is None:
        return "0.00"
    return f"{amount / 1e4:.2f}"


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return None
    return None


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def fetch_fund_flow():
    """获取资金流向数据，返回最新一日 dict 或 None"""
    import akshare as ak
    df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=STOCK_MARKET)
    if df is None or len(df) == 0:
        return None
    # 取最新一行
    latest = df.iloc[-1].to_dict()
    return latest


def fetch_spot():
    """获取最新行情佐证"""
    try:
        import akshare as ak
        df = ak.stock_zh_a_spot_em()
        row = df[df["代码"] == STOCK_CODE]
        if len(row) > 0:
            return row.iloc[0].to_dict()
    except Exception as e:
        print(f"[warn] 行情佐证获取失败: {e}")
    return None


def build_card(flow, spot, trade_date):
    """构建飞书卡片消息体"""
    # 字段名兼容: 主力净流入-金额, 超大单净流入-净额, 大单净流入-净额, 中单净流入-净额, 小单净流入-净额
    main_net = flow.get("主力净流入-净额", flow.get("主力净流入-金额", 0)) or 0
    huge_net = flow.get("超大单净流入-净额", flow.get("超大单净流入-金额", 0)) or 0
    big_net = flow.get("大单净流入-净额", flow.get("大单净流入-金额", 0)) or 0
    mid_net = flow.get("中单净流入-净额", flow.get("中单净流入-金额", 0)) or 0
    small_net = flow.get("小单净流入-净额", flow.get("小单净流入-金额", 0)) or 0

    # 信号方向
    signal = "主力买入" if main_net > 0 else ("主力卖出" if main_net < 0 else "主力观望")
    # 颜色: 买入绿色 / 卖出红色
    if main_net > 0:
        color_tag = "green"
        signal_text = "🟢 主力买入信号"
    elif main_net < 0:
        color_tag = "red"
        signal_text = "🔴 主力卖出信号"
    else:
        color_tag = "grey"
        signal_text = "⚪ 主力观望"

    # 行情佐证
    spot_line = ""
    if spot:
        price = spot.get("最新价", "-")
        chg = spot.get("涨跌幅", 0)
        amt = spot.get("成交额", 0)
        spot_line = f"\n**最新行情**: 价格 {price}  涨跌幅 {chg}%  成交额 {fmt_yi(amt)}亿元"

    content_lines = [
        f"**交易日期**: {trade_date}",
        f"**{signal_text}**",
        f"",
        f"**主力净流入**: {fmt_yi(main_net)} 亿元",
        f"**超大单净流入**: {fmt_yi(huge_net)} 亿元",
        f"**大单净流入**: {fmt_yi(big_net)} 亿元",
        f"**中单净流入**: {fmt_yi(mid_net)} 亿元",
        f"**小单净流入**: {fmt_yi(small_net)} 亿元",
        f"",
        f"**结论**: {signal}" + spot_line,
    ]
    md_content = "\n".join(content_lines)

    card = {
        "header": {
            "title": {
                "tag": "plain_text",
                "content": f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {trade_date}"
            },
            "template": color_tag
        },
        "elements": [
            {
                "tag": "div",
                "text": {"tag": "lark_md", "content": md_content}
            }
        ]
    }
    return card, {
        "trade_date": trade_date,
        "main_net": float(main_net),
        "huge_net": float(huge_net),
        "big_net": float(big_net),
        "mid_net": float(mid_net),
        "small_net": float(small_net),
        "signal": signal,
    }


def push_feishu(card):
    """推送飞书, 失败重试1次"""
    payload = {"msg_type": "interactive", "card": card}
    for attempt in range(2):
        try:
            r = requests.post(FEISHU_WEBHOOK, json=payload, timeout=10)
            r.raise_for_status()
            data = r.json()
            if data.get("StatusCode", data.get("code", 0)) == 0 or data.get("code", 0) == 0:
                return True, "ok"
            # 业务错误也重试一次
            err = data
        except Exception as e:
            err = str(e)
            print(f"[warn] 飞书推送第{attempt+1}次失败: {e}")
    return False, err


def main():
    print(f"=== 洛阳钼业监控运行 {datetime.datetime.now()} ===")
    try:
        flow = fetch_fund_flow()
    except Exception as e:
        print(f"[error] 获取资金流向失败: {e}")
        traceback.print_exc()
        return

    if not flow:
        print("[skip] 无数据返回 (可能为非交易日), 静默跳过")
        return

    # 提取交易日期: 字段名通常为 "日期"
    trade_date = None
    for key in ["日期", "date", "交易日期"]:
        if key in flow:
            v = flow[key]
            if hasattr(v, "strftime"):
                trade_date = v.strftime("%Y-%m-%d")
            else:
                trade_date = str(v)
            break
    if not trade_date:
        # fallback: 用今天
        trade_date = datetime.date.today().strftime("%Y-%m-%d")
        print(f"[warn] 未能识别交易日期字段, 使用今天: {trade_date}")

    # 非交易日判断: 如果数据日期 != 今天, 且今天是周末, 跳过
    today = datetime.date.today()
    is_weekend = today.weekday() >= 5
    # 如果采集到的日期与今天不符且今天是周末, 说明没有最新交易日数据
    if is_weekend and not trade_date.startswith(today.strftime("%Y-%m-%d")):
        # 进一步检查: 如果数据日期就是最近交易日, 仍然要继续(只是不推送当日)
        print(f"[skip] 今日为周末({today}), 数据日期 {trade_date}, 检查是否已有状态")
        # 这种情况通常不算"新交易日数据变化", 但仍允许推送(只要状态变了)
        # 这里按需求: 非交易日静默跳过
        prev = load_state()
        if prev and prev.get("trade_date") == trade_date:
            print("[skip] 周末且数据未变化, 静默跳过")
            return
        # 否则继续(可能是周末运行但拿到周五数据, 且尚未推送过)

    # 行情佐证
    spot = fetch_spot()

    # 构建卡片 & 提取状态
    card, new_state = build_card(flow, spot, trade_date)

    # 状态对比
    prev = load_state()
    if prev:
        # 同一交易日且关键数值未变化 -> 静默跳过
        same_trade = prev.get("trade_date") == trade_date
        keys = ["main_net", "huge_net", "big_net", "mid_net", "small_net", "signal"]
        unchanged = all(
            abs(float(prev.get(k, 0)) - float(new_state.get(k, 0))) < 1.0
            for k in keys if k != "signal"
        ) and prev.get("signal") == new_state.get("signal")
        if same_trade and unchanged:
            print(f"[skip] 同一交易日({trade_date})且关键数值未变化, 静默跳过推送")
            return
        print(f"[info] 状态变化: trade_date {prev.get('trade_date')} -> {trade_date}, 推送")
    else:
        print(f"[info] 无历史状态, 首次推送")

    # 推送飞书
    ok, msg = push_feishu(card)
    if ok:
        print(f"[ok] 飞书推送成功")
        save_state(new_state)
        print(f"[ok] 状态已保存: {json.dumps(new_state, ensure_ascii=False)}")
        # 简要摘要
        print(f"\n=== 推送摘要 ===")
        print(f"股票: {STOCK_NAME}({STOCK_CODE})")
        print(f"交易日: {trade_date}")
        print(f"主力净流入: {fmt_yi(new_state['main_net'])} 亿元")
        print(f"信号: {new_state['signal']}")
        print(f"超大单: {fmt_yi(new_state['huge_net'])} 亿 | 大单: {fmt_yi(new_state['big_net'])} 亿 | 中单: {fmt_yi(new_state['mid_net'])} 亿 | 小单: {fmt_yi(new_state['small_net'])} 亿")
    else:
        print(f"[error] 飞书推送失败: {msg}")


if __name__ == "__main__":
    main()
