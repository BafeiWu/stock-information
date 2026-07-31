#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号监控
- 每个交易日收盘后采集资金流向数据
- 与上次状态对比，有变化时推送到飞书机器人
- 无变化或非交易日则静默跳过
"""

import json
import os
import sys
import time
import traceback
from datetime import datetime

import pandas as pd
import requests
import akshare as ak

# ==================== 配置 ====================
STOCK_CODE = "603993"
STOCK_MARKET = "sh"
STOCK_NAME = "洛阳钼业"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"
TODAY_STR = datetime.now().strftime("%Y-%m-%d")


# ==================== 工具函数 ====================
def fmt_money(value):
    """将金额格式化为带单位的可读字符串，单位：元"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "N/A"
    sign = "-" if v < 0 else ""
    av = abs(v)
    if av >= 1e8:
        return f"{sign}{av / 1e8:.4f} 亿元"
    elif av >= 1e4:
        return f"{sign}{av / 1e4:.2f} 万元"
    else:
        return f"{sign}{av:.2f} 元"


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
        print(f"[ERROR] 写入状态文件失败: {e}")


def fetch_fund_flow():
    """获取个股资金流向数据，返回最新一行 dict。
    优先使用 AKShare；若 AKShare 因网络/代理异常失败，回退到东方财富可达主机直连。
    """
    # ---- 方式1: AKShare ----
    try:
        df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=STOCK_MARKET)
        if df is not None and len(df) > 0:
            latest = df.iloc[-1].to_dict()
            print("[INFO] 数据来源: AKShare(stock_individual_fund_flow)")
            return latest
    except Exception as e:
        print(f"[WARN] AKShare 获取资金流向失败，尝试回退方案: {e}")

    # ---- 方式2: 直连东方财富可达主机(与AKShare同接口同字段) ----
    # 说明: 部分网络环境对 push2his.eastmoney.com 有限制，改用可达的 push2delay 主机
    try:
        latest = fetch_fund_flow_direct()
        if latest is not None:
            print("[INFO] 数据来源: 东方财富直连(push2delay.eastmoney.com)")
            return latest
    except Exception as e:
        print(f"[ERROR] 直连获取资金流向也失败: {e}")
    return None


def fetch_fund_flow_direct():
    """直连东方财富资金流向接口(使用可达主机)，返回与 AKShare 同字段的 dict。"""
    market_map = {"sh": 1, "sz": 0, "bj": 0}
    url = "https://push2delay.eastmoney.com/api/qt/stock/fflow/daykline/get"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/81.0.4044.138 Safari/537.36",
    }
    params = {
        "lmt": "0",
        "klt": "101",
        "secid": f"{market_map[STOCK_MARKET]}.{STOCK_CODE}",
        "fields1": "f1,f2,f3,f7",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65",
        "ut": "b2884a393a59ad64002292a3e90d46a5",
        "_": int(time.time() * 1000),
    }
    r = requests.get(url, params=params, headers=headers, timeout=15)
    data_json = r.json()
    content_list = data_json.get("data", {}).get("klines", [])
    if not content_list:
        return None
    # 字段顺序与 AKShare 完全一致
    cols = [
        "日期", "主力净流入-净额", "小单净流入-净额", "中单净流入-净额",
        "大单净流入-净额", "超大单净流入-净额", "主力净流入-净占比",
        "小单净流入-净占比", "中单净流入-净占比", "大单净流入-净占比",
        "超大单净流入-净占比", "收盘价", "涨跌幅", "-", "-",
    ]
    df = pd.DataFrame([item.split(",") for item in content_list])
    df.columns = cols
    latest = df.iloc[-1].to_dict()
    return latest


def fetch_spot():
    """获取最新行情佐证，返回 dict 或 None。
    优先使用 AKShare；失败时回退到腾讯行情接口。
    """
    # ---- 方式1: AKShare ----
    try:
        df = ak.stock_zh_a_spot_em()
        if df is not None and len(df) > 0:
            row = df[df["代码"] == STOCK_CODE]
            if len(row) > 0:
                return row.iloc[0].to_dict()
    except Exception as e:
        print(f"[WARN] AKShare 获取行情失败，尝试腾讯接口: {e}")

    # ---- 方式2: 腾讯行情接口 ----
    try:
        r = requests.get(f"https://qt.gtimg.cn/q={STOCK_MARKET}{STOCK_CODE}", timeout=10)
        text = r.text
        # 格式: v_sh603993="1~洛阳钼业~603993~最新价~昨收~今开~...~涨跌幅~..."
        parts = text.split('"')[1].split("~")
        if len(parts) > 35:
            return {
                "最新价": parts[3],
                "涨跌幅": parts[32],
            }
    except Exception as e:
        print(f"[WARN] 腾讯行情接口也失败(非致命): {e}")
    return None


def extract_signals(row):
    """从资金流向数据行中提取关键指标"""
    # AKShare 列名兼容处理
    def pick(*keys):
        for k in keys:
            if k in row and row[k] is not None:
                return row[k]
        return None

    main_net = pick("主力净流入-净额", "主力净流入净额")
    super_big_net = pick("超大单净流入-净额", "超大单净流入净额")
    big_net = pick("大单净流入-净额", "大单净流入净额")
    mid_net = pick("中单净流入-净额", "中单净流入净额")
    small_net = pick("小单净流入-净额", "小单净流入净额")
    close = pick("收盘价")
    pct_chg = pick("涨跌幅")

    try:
        main_net_f = float(main_net)
    except (TypeError, ValueError):
        main_net_f = 0.0
    signal = "买入" if main_net_f >= 0 else "卖出"

    return {
        "trade_date": str(row.get("日期", "")),
        "close": close,
        "pct_chg": pct_chg,
        "main_net": main_net_f,
        "super_big_net": float(super_big_net) if super_big_net is not None else 0.0,
        "big_net": float(big_net) if big_net is not None else 0.0,
        "mid_net": float(mid_net) if mid_net is not None else 0.0,
        "small_net": float(small_net) if small_net is not None else 0.0,
        "signal": signal,
    }


def is_changed(prev, curr):
    """对比状态是否发生变化"""
    if prev is None:
        return True
    # 不同交易日 => 视为变化（新交易日数据）
    if prev.get("trade_date") != curr.get("trade_date"):
        return True
    # 数值型字段：允许极小浮点误差
    num_keys = ["main_net", "super_big_net", "big_net", "mid_net", "small_net"]
    for k in num_keys:
        try:
            if abs(float(prev.get(k, 0)) - float(curr.get(k, 0))) > 1e-6:
                return True
        except (TypeError, ValueError):
            if prev.get(k) != curr.get(k):
                return True
    # 字符串字段：信号方向
    if prev.get("signal") != curr.get("signal"):
        return True
    return False


def build_card(data, spot):
    """构建飞书交互式消息卡片"""
    trade_date = data["trade_date"]
    signal = data["signal"]
    # 买入用绿色，卖出用红色
    if signal == "买入":
        sig_color = "green"
        sig_emoji = "▲"
    else:
        sig_color = "red"
        sig_emoji = "▼"

    # 行情佐证
    spot_line = ""
    if spot:
        sp_close = spot.get("最新价", "N/A")
        sp_pct = spot.get("涨跌幅", "N/A")
        spot_line = f"\n最新价: **{sp_close}**  涨跌幅: **{sp_pct}%**"

    content = (
        f"**交易日期**: {trade_date}{spot_line}\n"
        f"---\n"
        f"**主力净流入**: {fmt_money(data['main_net'])}\n"
        f"**主力信号**: <font color='{sig_color}'>{sig_emoji} 主力{signal}</font>\n"
        f"\n"
        f"超大单净流入: {fmt_money(data['super_big_net'])}\n"
        f"大单净流入: {fmt_money(data['big_net'])}\n"
        f"中单净流入: {fmt_money(data['mid_net'])}\n"
        f"小单净流入: {fmt_money(data['small_net'])}\n"
        f"\n"
        f"**结论**: <font color='{sig_color}'>主力{signal}</font>"
    )

    card = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {trade_date}",
                }
            },
            "elements": [
                {
                    "tag": "div",
                    "text": {"tag": "lark_md", "content": content},
                }
            ],
        },
    }
    return card


def push_feishu(card):
    """推送飞书消息，失败重试 1 次"""
    headers = {"Content-Type": "application/json"}
    last_err = None
    for attempt in range(2):
        try:
            resp = requests.post(
                FEISHU_WEBHOOK, headers=headers, data=json.dumps(card), timeout=10
            )
            if resp.status_code == 200:
                rj = resp.json()
                if rj.get("StatusCode", 0) == 0 or rj.get("code", 0) == 0:
                    return True, "推送成功"
                else:
                    last_err = f"飞书返回非0: {rj}"
            else:
                last_err = f"HTTP {resp.status_code}: {resp.text}"
        except Exception as e:
            last_err = str(e)
        if attempt == 0:
            print(f"[WARN] 第1次推送失败，重试中... 原因: {last_err}")
    return False, last_err


# ==================== 主流程 ====================
def main():
    print(f"=== {STOCK_NAME}({STOCK_CODE}) 资金流向监控 ===")
    print(f"今日: {TODAY_STR}")

    # 1. 采集数据
    try:
        row = fetch_fund_flow()
    except Exception as e:
        print(f"[ERROR] 获取资金流向数据异常: {e}")
        traceback.print_exc()
        print("运行结果: 采集失败，静默退出。")
        return

    if row is None:
        print("运行结果: 未获取到数据，静默退出。")
        return

    data = extract_signals(row)
    print(f"采集到最新数据: 交易日={data['trade_date']} 主力净流入={fmt_money(data['main_net'])} 信号={data['signal']}")

    # 2. 非交易日处理：若最新数据日期不等于今日，则视为非交易日，静默跳过
    if data["trade_date"] != TODAY_STR:
        print(f"运行结果: 最新数据日期 {data['trade_date']} 非今日({TODAY_STR})，可能为非交易日，静默跳过。")
        return

    # 3. 读取上次状态并对比
    prev = load_state()
    if not is_changed(prev, data):
        print("运行结果: 同一交易日且关键数值未变化，静默跳过，不推送。")
        return

    print("检测到状态变化（或首次运行），准备推送飞书...")

    # 4. 获取行情佐证
    spot = None
    try:
        spot = fetch_spot()
    except Exception as e:
        print(f"[WARN] 行情佐证获取失败(非致命): {e}")

    # 5. 构建卡片并推送
    card = build_card(data, spot)
    ok, msg = push_feishu(card)
    if ok:
        print(f"[OK] 飞书推送成功: {msg}")
        # 推送成功后更新状态
        save_state(data)
        print("运行结果: 已推送并更新状态文件。")
        print(f"推送摘要: 交易日={data['trade_date']} 主力净流入={fmt_money(data['main_net'])} 信号=主力{data['signal']}")
    else:
        print(f"[ERROR] 飞书推送失败: {msg}")
        print("运行结果: 推送失败，未更新状态文件。")


if __name__ == "__main__":
    main()
