#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 资金流向信号监控脚本
- 采集大单流向与主力买卖信号
- 与上次状态对比，有变化才推送飞书
- 非交易日或无变化则静默跳过
"""

import json
import os
import sys
import datetime
import traceback

import requests

# 尝试导入 akshare
try:
    import akshare as ak
except Exception as e:
    print(f"[ERROR] akshare 导入失败: {e}")
    sys.exit(1)


# ===== 配置 =====
STOCK_CODE = "603993"
STOCK_MARKET = "sh"
STOCK_NAME = "洛阳钼业"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"
TODAY_STR = datetime.date.today().strftime("%Y-%m-%d")


def fmt_money(value):
    """格式化金额(元)为更友好的字符串"""
    try:
        v = float(value)
    except Exception:
        return str(value)
    abs_v = abs(v)
    sign = "-" if v < 0 else ""
    if abs_v >= 1e8:
        return f"{sign}{abs_v/1e8:.4f} 亿元"
    elif abs_v >= 1e4:
        return f"{sign}{abs_v/1e4:.2f} 万元"
    else:
        return f"{sign}{abs_v:.2f} 元"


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
        print(f"[ERROR] 保存状态文件失败: {e}")


def fetch_fund_flow():
    """获取个股资金流向，返回最新一日的 dict"""
    df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=STOCK_MARKET)
    if df is None or len(df) == 0:
        return None
    # 取最新一行
    latest = df.iloc[-1].to_dict()
    return latest, df


def fetch_spot():
    """获取最新行情佐证"""
    try:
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


def state_changed(prev, curr):
    """判断关键状态是否发生变化"""
    if prev is None:
        return True
    if prev.get("trade_date") != curr.get("trade_date"):
        return True
    keys = ["main_net", "super_large_net", "large_net", "signal"]
    for k in keys:
        if prev.get(k) != curr.get(k):
            return True
    return False


def build_card(curr, spot):
    """构建飞书交互式消息卡片"""
    signal = curr.get("signal", "未知")
    main_net = curr.get("main_net", 0)
    super_large_net = curr.get("super_large_net", 0)
    large_net = curr.get("large_net", 0)
    medium_net = curr.get("medium_net", 0)
    small_net = curr.get("small_net", 0)
    trade_date = curr.get("trade_date", "")

    # 颜色: 买入绿色, 卖出红色
    if signal == "主力买入":
        signal_color = "green"
        signal_emoji = "🟢"
    elif signal == "主力卖出":
        signal_color = "red"
        signal_emoji = "🔴"
    else:
        signal_color = "grey"
        signal_emoji = "⚪"

    lines = []
    lines.append(f"**交易日**: {trade_date}")
    if spot:
        price = spot.get("最新价", "")
        chg_pct = spot.get("涨跌幅", "")
        lines.append(f"**最新价**: {price}  |  **涨跌幅**: {chg_pct}%")
    lines.append("---")
    lines.append(f"**主力净流入**: {fmt_money(main_net)}")
    lines.append(f"**超大单净流入**: {fmt_money(super_large_net)}")
    lines.append(f"**大单净流入**: {fmt_money(large_net)}")
    lines.append(f"**中单净流入**: {fmt_money(medium_net)}")
    lines.append(f"**小单净流入**: {fmt_money(small_net)}")
    lines.append("---")
    lines.append(f"**主力信号结论**: {signal_emoji} **{signal}**")

    content = "\n".join(lines)

    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {
                "tag": "plain_text",
                "content": f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {trade_date}"
            },
            "template": signal_color
        },
        "elements": [
            {
                "tag": "div",
                "text": {"tag": "lark_md", "content": content}
            }
        ]
    }
    return {"msg_type": "interactive", "card": card}


def push_feishu(payload, retry=1):
    """推送飞书消息, 失败重试一次"""
    for attempt in range(retry + 1):
        try:
            resp = requests.post(
                FEISHU_WEBHOOK,
                headers={"Content-Type": "application/json"},
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                timeout=10
            )
            if resp.status_code == 200:
                rj = resp.json() if resp.text else {}
                if rj.get("StatusCode") == 0 or rj.get("code") == 0 or rj.get("msg") == "success" or "success" in str(rj).lower():
                    return True, rj
                # 有些情况下返回 {"code":0,"msg":"success","data":{}}
                if rj.get("code", 1) == 0:
                    return True, rj
                print(f"[WARN] 飞书返回非成功: {rj}")
                return False, rj
            else:
                print(f"[WARN] 飞书推送 HTTP {resp.status_code}: {resp.text}")
        except Exception as e:
            print(f"[WARN] 飞书推送异常 (attempt {attempt+1}): {e}")
    return False, None


def main():
    print(f"===== 洛阳钼业资金流向监控 {TODAY_STR} =====")

    # 1. 采集数据
    try:
        result = fetch_fund_flow()
    except Exception as e:
        print(f"[ERROR] 获取资金流向失败: {e}")
        traceback.print_exc()
        return

    if result is None:
        print("[INFO] 未获取到资金流向数据, 可能非交易日, 静默跳过")
        return

    latest, df = result
    print(f"[INFO] 资金流向最新一行: {latest}")

    # 解析字段 - akshare 字段名可能为: 日期, 收盘价, 涨跌幅, 主力净流入-净额, 超大单净流入-净额, 大单净流入-净额, 中单净流入-净额, 小单净流入-净额
    # 兼容不同版本字段名
    def pick(keys, default=None):
        for k in keys:
            if k in latest:
                return latest[k]
        return default

    trade_date_raw = pick(["日期", "date", "交易日"], "")
    # 标准化日期格式
    try:
        if hasattr(trade_date_raw, "strftime"):
            trade_date = trade_date_raw.strftime("%Y-%m-%d")
        else:
            s = str(trade_date_raw).strip()
            # 处理 2024-01-01 / 20240101 / 2024/01/01
            s = s.replace("/", "-")
            if s.isdigit() and len(s) == 8:
                trade_date = f"{s[0:4]}-{s[4:6]}-{s[6:8]}"
            else:
                # 取前10位
                trade_date = s[:10]
    except Exception:
        trade_date = str(trade_date_raw)

    main_net = float(pick(["主力净流入-净额", "主力净流入净额", "main_net"], 0) or 0)
    super_large_net = float(pick(["超大单净流入-净额", "超大单净流入净额"], 0) or 0)
    large_net = float(pick(["大单净流入-净额", "大单净流入净额"], 0) or 0)
    medium_net = float(pick(["中单净流入-净额", "中单净流入净额"], 0) or 0)
    small_net = float(pick(["小单净流入-净额", "小单净流入净额"], 0) or 0)

    # 判断信号方向
    if main_net > 0:
        signal = "主力买入"
    elif main_net < 0:
        signal = "主力卖出"
    else:
        signal = "主力持平"

    curr_state = {
        "trade_date": trade_date,
        "main_net": main_net,
        "super_large_net": super_large_net,
        "large_net": large_net,
        "medium_net": medium_net,
        "small_net": small_net,
        "signal": signal
    }

    print(f"[INFO] 当前采集状态: {curr_state}")

    # 2. 判断是否为今日交易数据
    # 如果 trade_date 不是今天, 说明今天可能非交易日(周末/节假日), 静默跳过
    if trade_date != TODAY_STR:
        print(f"[INFO] 最新交易数据日期 {trade_date} != 今日 {TODAY_STR}, 可能非交易日, 静默跳过")
        return

    # 3. 状态对比
    prev_state = load_state()
    if not state_changed(prev_state, curr_state):
        print(f"[INFO] 同一交易日({trade_date})且关键数值未变化, 静默跳过")
        return

    print(f"[INFO] 检测到状态变化, 准备推送飞书")
    if prev_state:
        print(f"[INFO] 上次状态: {prev_state}")

    # 4. 获取行情佐证
    spot = fetch_spot()

    # 5. 构建并推送卡片
    payload = build_card(curr_state, spot)
    ok, resp = push_feishu(payload, retry=1)
    if ok:
        print(f"[INFO] 飞书推送成功, 响应: {resp}")
    else:
        print(f"[ERROR] 飞书推送失败, 响应: {resp}")

    # 6. 推送后更新状态(无论成功失败都更新, 避免重复推送; 若希望失败时不更新可调整)
    save_state(curr_state)
    print(f"[INFO] 状态已更新保存到 {STATE_FILE}")

    # 7. 输出本次运行结果摘要
    print("\n===== 本次运行结果摘要 =====")
    print(f"交易日: {trade_date}")
    print(f"主力净流入: {fmt_money(main_net)}  信号: {signal}")
    print(f"超大单净流入: {fmt_money(super_large_net)}")
    print(f"大单净流入: {fmt_money(large_net)}")
    print(f"中单净流入: {fmt_money(medium_net)}")
    print(f"小单净流入: {fmt_money(small_net)}")
    print(f"推送结果: {'成功' if ok else '失败'}")


if __name__ == "__main__":
    main()
