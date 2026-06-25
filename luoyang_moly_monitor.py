#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 资金流向与主力买卖信号监控
- 采集大单流向数据
- 与上次状态对比，有变化才推送到飞书
- 非交易日或无变化则静默跳过
"""

import json
import os
import sys
import datetime
import requests
import akshare as ak

# ============== 配置 ==============
STOCK_CODE = "603993"
MARKET = "sh"
STOCK_NAME = "洛阳钼业"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"


def fmt_money(value):
    """将金额（元）格式化为易读字符串"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "N/A"
    sign = "-" if v < 0 else ""
    av = abs(v)
    if av >= 1e8:
        return f"{sign}{av/1e8:.4f} 亿元"
    elif av >= 1e4:
        return f"{sign}{av/1e4:.2f} 万元"
    else:
        return f"{sign}{av:.2f} 元"


def load_state():
    """读取上次状态"""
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
        print(f"[INFO] 状态已保存至 {STATE_FILE}")
    except Exception as e:
        print(f"[ERROR] 保存状态文件失败: {e}")


def fetch_fund_flow(max_retries=10):
    """获取大单流向数据，返回最新一行 dict 或 None（含重试）"""
    import time
    last_err = None
    for i in range(max_retries):
        try:
            df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
            if df is None or len(df) == 0:
                return None
            return df.iloc[-1].to_dict()
        except Exception as e:
            last_err = e
            # 代理偶发 ProxyError，退避后重试
            time.sleep(1.5)
    print(f"[ERROR] 资金流向数据获取重试 {max_retries} 次仍失败: {last_err}")
    return None


def fetch_spot(max_retries=5):
    """获取最新行情（佐证交易）"""
    import time
    for i in range(max_retries):
        try:
            df = ak.stock_zh_a_spot_em()
            if df is None or len(df) == 0:
                return None
            row = df[df["代码"] == STOCK_CODE]
            if len(row) == 0:
                return None
            return row.iloc[0].to_dict()
        except Exception as e:
            time.sleep(1.5)
    print(f"[WARN] 获取行情失败(忽略，不影响推送)")
    return None


def is_today_trading_data(latest):
    """判断 fund_flow 数据的最新日期是否为今天"""
    today = datetime.date.today()
    # 字段名为 '日期'，类型可能为字符串或 Timestamp
    trade_date = latest.get("日期")
    if trade_date is None:
        return False
    try:
        if hasattr(trade_date, "date"):
            d = trade_date.date()
        else:
            d = datetime.datetime.strptime(str(trade_date), "%Y-%m-%d").date()
        return d == today
    except Exception:
        return False


def build_signal(latest):
    """从 fund_flow 行提取关键数值与信号方向"""
    def to_float(x):
        try:
            return float(x)
        except (TypeError, ValueError):
            return 0.0

    main_net = to_float(latest.get("主力净流入-净额", 0))
    super_large_net = to_float(latest.get("超大单净流入-净额", 0))
    large_net = to_float(latest.get("大单净流入-净额", 0))
    mid_net = to_float(latest.get("中单净流入-净额", 0))
    small_net = to_float(latest.get("小单净流入-净额", 0))

    trade_date = latest.get("日期")
    if hasattr(trade_date, "strftime"):
        trade_date_str = trade_date.strftime("%Y-%m-%d")
    else:
        trade_date_str = str(trade_date)

    signal = "主力买入" if main_net >= 0 else "主力卖出"
    return {
        "trade_date": trade_date_str,
        "main_net": main_net,
        "super_large_net": super_large_net,
        "large_net": large_net,
        "mid_net": mid_net,
        "small_net": small_net,
        "signal": signal,
    }


def state_equal(old, new):
    """判断关键数值是否一致"""
    if old is None:
        return False
    keys = ["trade_date", "main_net", "super_large_net", "large_net", "signal"]
    for k in keys:
        if old.get(k) != new.get(k):
            return False
    return True


def send_feishu(card, retry=1):
    """推送到飞书机器人，失败重试 1 次"""
    payload = {"msg_type": "interactive", "card": card}
    for attempt in range(2):
        try:
            resp = requests.post(
                FEISHU_WEBHOOK,
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=10,
            )
            if resp.status_code == 200:
                body = resp.json()
                if body.get("StatusCode") == 0 or body.get("code") == 0 or body.get("msg") == "success":
                    print(f"[INFO] 飞书推送成功")
                    return True
                else:
                    print(f"[WARN] 飞书返回非成功: {body}")
            else:
                print(f"[WARN] 飞书 HTTP {resp.status_code}: {resp.text}")
        except Exception as e:
            print(f"[WARN] 飞书推送异常 (尝试 {attempt+1}/2): {e}")
        if attempt < retry:
            import time
            time.sleep(2)
    return False


def build_card(sig, spot=None):
    """构建飞书交互式消息卡片"""
    is_buy = sig["signal"] == "主力买入"
    # 买入绿色，卖出红色
    color = "green" if is_buy else "red"
    signal_emoji = "🟢" if is_buy else "🔴"

    title = f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {sig['trade_date']}"

    # 行情佐证
    spot_line = ""
    if spot:
        price = spot.get("最新价")
        chg = spot.get("涨跌幅")
        spot_line = f"\n**最新价**：{price}　**涨跌幅**：{chg}%"

    md_content = (
        f"**交易日期**：{sig['trade_date']}{spot_line}\n"
        f"---\n"
        f"### {signal_emoji} 主力信号：{sig['signal']}\n"
        f"**主力净流入**：{fmt_money(sig['main_net'])}\n\n"
        f"**超大单净流入**：{fmt_money(sig['super_large_net'])}\n"
        f"**大单净流入**：{fmt_money(sig['large_net'])}\n"
        f"**中单净流入**：{fmt_money(sig['mid_net'])}\n"
        f"**小单净流入**：{fmt_money(sig['small_net'])}\n\n"
        f"> 方向：买入为资金流入，卖出为资金流出"
    )

    card = {
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": color,
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": md_content}},
            {
                "tag": "note",
                "elements": [
                    {
                        "tag": "plain_text",
                        "content": f"数据来源：AKShare · 自动监控 · {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                    }
                ],
            },
        ],
    }
    return card


def main():
    print(f"[INFO] 开始运行 {STOCK_NAME}({STOCK_CODE}) 监控，时间 {datetime.datetime.now().isoformat()}")
    old_state = load_state()

    # 1. 采集大单流向
    try:
        latest = fetch_fund_flow()
    except Exception as e:
        print(f"[ERROR] 获取资金流向数据失败: {e}")
        return

    if latest is None:
        print("[INFO] 未获取到资金流向数据，跳过")
        return

    # 2. 非交易日判断：若最新数据日期不是今天，则静默跳过
    if not is_today_trading_data(latest):
        td = latest.get("日期")
        td_str = td.strftime("%Y-%m-%d") if hasattr(td, "strftime") else str(td)
        today = datetime.date.today().isoformat()
        print(f"[INFO] 非交易日或当日无新数据 (今日={today}, 数据日期={td_str})，静默跳过")
        return

    # 3. 计算信号
    sig = build_signal(latest)

    # 行情佐证
    spot = None
    try:
        spot = fetch_spot()
    except Exception as e:
        print(f"[WARN] 获取行情异常(忽略): {e}")

    print(f"[INFO] 采集结果：trade_date={sig['trade_date']} main_net={fmt_money(sig['main_net'])} signal={sig['signal']}")

    # 4. 状态对比
    if state_equal(old_state, sig):
        print("[INFO] 与上次状态一致，静默跳过推送")
        return

    if old_state is not None:
        print(f"[INFO] 状态发生变化，准备推送")
        print(f"  - 上次: trade_date={old_state.get('trade_date')} main_net={fmt_money(old_state.get('main_net',0))} signal={old_state.get('signal')}")
        print(f"  - 本次: trade_date={sig['trade_date']} main_net={fmt_money(sig['main_net'])} signal={sig['signal']}")
    else:
        print(f"[INFO] 无历史状态，首次推送")

    # 5. 推送飞书
    card = build_card(sig, spot)
    ok = send_feishu(card, retry=1)
    if not ok:
        print("[ERROR] 飞书推送失败，已重试 1 次")
        return

    # 6. 保存状态
    save_state(sig)
    print("[INFO] 运行结束：已推送并更新状态")


if __name__ == "__main__":
    main()
