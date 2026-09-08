#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 资金流向监控脚本
- 采集大单流向与主力买卖信号
- 与上次状态对比，有变化才推送到飞书机器人
- 非交易日或无变化则静默跳过
"""

import json
import os
import datetime
import time
import requests
import akshare as ak

# ====== 配置 ======
STOCK_CODE = "603993"
STOCK_MARKET = "sh"
STOCK_NAME = "洛阳钼业"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"


def fmt_money(val):
    """把金额格式化为带单位的可读字符串（元）。"""
    try:
        v = float(val)
    except (TypeError, ValueError):
        return "N/A"
    if abs(v) >= 1e8:
        return f"{v/1e8:.4f} 亿元"
    if abs(v) >= 1e4:
        return f"{v/1e4:.4f} 万元"
    return f"{v:.2f} 元"


def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[WARN] 读取状态文件失败: {e}，视为无上次状态")
        return None


def save_state(state):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        print(f"[INFO] 状态已写入 {STATE_FILE}")
    except Exception as e:
        print(f"[ERROR] 写入状态文件失败: {e}")


def collect_fund_flow():
    """使用 ak.stock_individual_fund_flow 获取当日资金流向。"""
    df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=STOCK_MARKET)
    if df is None or len(df) == 0:
        return None, "接口返回空数据"

    # 字段名称兼容：不同版本 akshare 列名略有差异
    cols = list(df.columns)
    # 找日期列
    date_col = None
    for c in cols:
        if "日期" in str(c):
            date_col = c
            break
    if date_col is None:
        date_col = cols[0]

    # 取最新一行
    latest = df.iloc[-1]

    def pick(keywords):
        for c in cols:
            cs = str(c)
            if all(k in cs for k in keywords):
                return latest[c]
        return None

    # 主力净流入 = 超大单+大单 净额；akshare 通常直接给出"主力净流入-净额"列
    main_net = pick(["主力净流入", "净额"])
    if main_net is None:
        # 退化：超大单净额 + 大单净额
        super_large = pick(["超大单", "净额"])
        large = pick(["大单", "净额"])
        try:
            main_net = (float(super_large) if super_large is not None else 0) + \
                       (float(large) if large is not None else 0)
        except Exception:
            main_net = None

    super_large_net = pick(["超大单", "净额"])
    large_net = pick(["大单", "净额"])
    medium_net = pick(["中单", "净额"])
    small_net = pick(["小单", "净额"])

    trade_date = str(latest[date_col])

    def to_float(x):
        try:
            return float(x)
        except (TypeError, ValueError):
            return None

    result = {
        "trade_date": trade_date,
        "main_net": to_float(main_net),
        "super_large_net": to_float(super_large_net),
        "large_net": to_float(large_net),
        "medium_net": to_float(medium_net),
        "small_net": to_float(small_net),
    }
    return result, None


def is_trading_day():
    """简单判断今日是否可能为交易日：周一~周五。"""
    today = datetime.date.today()
    return today.weekday() < 5  # 0=Mon ... 4=Fri


def build_card(state):
    main_net = state.get("main_net")
    signal = "主力买入" if (main_net is not None and main_net > 0) else "主力卖出"
    # 颜色：买入绿、卖出红（飞书 lark_md 文本中用 emoji 区分）
    if main_net is not None and main_net > 0:
        signal_color = "green"
        signal_emoji = "🟢"
    else:
        signal_color = "red"
        signal_emoji = "🔴"

    trade_date = state.get("trade_date", "")

    lines = []
    lines.append(f"**交易日期**：{trade_date}")
    lines.append("")
    lines.append(f"{signal_emoji} **主力净流入**：{fmt_money(main_net)}")
    lines.append(f"**主力信号**：<font color='{signal_color}'>{signal}</font>")
    lines.append("")
    lines.append("**资金流向明细**：")
    lines.append(f"- 超大单净流入：{fmt_money(state.get('super_large_net'))}")
    lines.append(f"- 大单净流入：{fmt_money(state.get('large_net'))}")
    lines.append(f"- 中单净流入：{fmt_money(state.get('medium_net'))}")
    lines.append(f"- 小单净流入：{fmt_money(state.get('small_net'))}")
    content = "\n".join(lines)

    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {
                "tag": "plain_text",
                "content": f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {trade_date}"
            },
            "template": "green" if signal_color == "green" else "red"
        },
        "elements": [
            {
                "tag": "div",
                "text": {"tag": "lark_md", "content": content}
            }
        ]
    }
    return {"msg_type": "interactive", "card": card}


def push_to_feishu(payload, retry=1):
    """推送到飞书，失败重试一次。"""
    headers = {"Content-Type": "application/json"}
    for attempt in range(retry + 1):
        try:
            resp = requests.post(FEISHU_WEBHOOK, headers=headers,
                                 data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                 timeout=10)
            if resp.status_code == 200:
                body = resp.json()
                if body.get("StatusCode") == 0 or body.get("code") == 0 or "Success" in body:
                    print(f"[INFO] 飞书推送成功：{body}")
                    return True
                else:
                    print(f"[WARN] 飞书返回非0状态：{body}")
            else:
                print(f"[WARN] 飞书HTTP状态 {resp.status_code}：{resp.text}")
        except Exception as e:
            print(f"[ERROR] 飞书推送异常(第{attempt+1}次)：{e}")
        if attempt < retry:
            time.sleep(2)
    return False


def main():
    print(f"[INFO] 开始采集 {STOCK_NAME}({STOCK_CODE}) 资金流向，当前时间：{datetime.datetime.now()}")

    # 非交易日（周末）静默跳过；节假日由接口返回空数据时再判断
    if not is_trading_day():
        print("[INFO] 今日非工作日（周末），静默跳过。")
        return

    # 采集数据
    try:
        current, err = collect_fund_flow()
    except Exception as e:
        print(f"[ERROR] 采集资金流向异常：{e}")
        return

    if current is None:
        print(f"[INFO] 未获取到当日交易数据（可能是节假日或接口异常）：{err}，静默跳过。")
        return

    # 读取上次状态
    prev = load_state()

    # 状态对比
    need_push = True
    skip_reason = ""
    if prev is not None:
        if prev.get("trade_date") == current.get("trade_date"):
            # 同一交易日，比较关键数值
            keys = ["main_net", "super_large_net", "large_net", "medium_net", "small_net"]
            changed = any(prev.get(k) != current.get(k) for k in keys)
            if not changed:
                need_push = False
                skip_reason = (f"同一交易日({current.get('trade_date')})且关键数值未变化，"
                               f"静默跳过推送。")
            else:
                print(f"[INFO] 同一交易日但数值发生变化，需推送。")
        else:
            print(f"[INFO] 检测到新交易日数据({current.get('trade_date')})，需推送。")
    else:
        print("[INFO] 无上次状态，视为首次运行，需推送。")

    if not need_push:
        print(f"[INFO] {skip_reason}")
        return

    # 推送飞书
    payload = build_card(current)
    ok = push_to_feishu(payload, retry=1)
    if ok:
        print("[INFO] 推送成功，更新状态文件。")
        save_state(current)
    else:
        print("[ERROR] 飞书推送最终失败，不更新状态（下次仍会尝试推送）。")

    # 简要输出本次运行结果
    print("=" * 50)
    print("本次运行结果摘要：")
    print(f"  股票：{STOCK_NAME}({STOCK_CODE})")
    print(f"  交易日：{current.get('trade_date')}")
    print(f"  主力净流入：{fmt_money(current.get('main_net'))}")
    signal = "主力买入" if (current.get('main_net') is not None and current.get('main_net') > 0) else "主力卖出"
    print(f"  信号方向：{signal}")
    print(f"  推送结果：{'成功' if ok else '失败'}")
    print("=" * 50)


if __name__ == "__main__":
    main()
