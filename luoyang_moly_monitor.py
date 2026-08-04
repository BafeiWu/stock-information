#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号监控

流程：
  1. 通过 AKShare 采集当日资金流向（主力/超大单/大单/中单/小单）
  2. 非交易日或当日无新交易数据 -> 静默跳过
  3. 与上次保存的状态对比：同一交易日且关键数值未变化 -> 静默跳过
  4. 新交易日数据或关键数值变化 -> 推送飞书交互式卡片
  5. 推送成功后更新本地状态文件
"""
import json
import os
import time
from datetime import datetime

import requests

# ---------------- 配置 ----------------
STATE_FILE = "/workspace/luoyang_moly_state.json"
WEBHOOK_URL = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"
STOCK_CODE = "603993"
STOCK_NAME = "洛阳钼业"
MARKET = "sh"


# ---------------- 工具函数 ----------------
def fmt_amount(yuan):
    """将元金额转换为可读字符串（亿元/万元/元）。"""
    try:
        v = float(yuan)
    except (ValueError, TypeError):
        return str(yuan)
    if abs(v) >= 1e8:
        return f"{v / 1e8:.2f} 亿元"
    elif abs(v) >= 1e4:
        return f"{v / 1e4:.2f} 万元"
    else:
        return f"{v:.2f} 元"


def fmt_pct(p):
    try:
        return f"{float(p):+.2f}%"
    except (ValueError, TypeError):
        return str(p)


def judge_signal(main_net):
    """根据主力净流入判断信号方向。"""
    if main_net > 0:
        return "买入"
    elif main_net < 0:
        return "卖出"
    else:
        return "中性"


def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[warn] 读取状态文件失败: {e}")
        return None


def save_state(state):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[warn] 写入状态文件失败: {e}")


# ---------------- 数据采集 ----------------
def fetch_fund_flow():
    """获取个股资金流向，返回最新一条交易日数据。带重试以应对代理/网络抖动。"""
    import akshare as ak
    last_err = None
    for attempt in range(4):
        try:
            df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
            if df is None or len(df) == 0:
                return None
            latest = df.iloc[-1]
            trade_date = str(latest["日期"])[:10]  # 统一为 YYYY-MM-DD
            return {
                "trade_date": trade_date,
                "close": latest.get("收盘价"),
                "pct_chg": latest.get("涨跌幅"),
                "main_net": float(latest["主力净流入-净额"]),
                "main_pct": latest.get("主力净流入-净占比"),
                "xl_net": float(latest["超大单净流入-净额"]),
                "l_net": float(latest["大单净流入-净额"]),
                "m_net": float(latest["中单净流入-净额"]),
                "s_net": float(latest["小单净流入-净额"]),
            }
        except Exception as e:
            last_err = e
            print(f"[warn] 获取资金流向第 {attempt + 1} 次失败: {e}")
            time.sleep(2)
    raise last_err


def fetch_spot():
    """可选佐证：实时行情快照。失败返回 None。"""
    try:
        import akshare as ak
        df = ak.stock_zh_a_spot_em()
        row = df[df["代码"] == STOCK_CODE]
        if len(row) > 0:
            r = row.iloc[0]
            return {"price": r.get("最新价"), "pct_chg": r.get("涨跌幅")}
    except Exception as e:
        print(f"[warn] 获取实时行情失败（不影响主流程）: {e}")
    return None


# ---------------- 飞书推送 ----------------
def build_card(data, spot=None):
    signal = judge_signal(data["main_net"])
    color = {"买入": "green", "卖出": "red"}.get(signal, "grey")
    icon = {"买入": "🟢", "卖出": "🔴"}.get(signal, "⚪")

    lines = [
        f"**交易日期**：{data['trade_date']}",
        f"**收盘价**：{data.get('close')}　**涨跌幅**：{fmt_pct(data.get('pct_chg'))}",
    ]
    if spot and spot.get("price") is not None:
        lines.append(f"**实时价（佐证）**：{spot['price']}　{fmt_pct(spot.get('pct_chg'))}")
    lines += [
        "",
        f"**主力净流入**：{fmt_amount(data['main_net'])}（占比 {data.get('main_pct')}%）",
        f"**超大单净流入**：{fmt_amount(data['xl_net'])}",
        f"**大单净流入**：{fmt_amount(data['l_net'])}",
        f"**中单净流入**：{fmt_amount(data['m_net'])}",
        f"**小单净流入**：{fmt_amount(data['s_net'])}",
        "",
        f"{icon} **主力信号结论：主力{signal}**",
    ]

    card = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {data['trade_date']}",
                },
                "template": color,
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}}
            ],
        },
    }
    return card


def send_to_feishu(card):
    """推送飞书，失败重试 1 次。返回 (是否成功, 信息)。"""
    last_err = None
    for attempt in range(2):
        try:
            resp = requests.post(WEBHOOK_URL, json=card, timeout=15)
            body = resp.json()
            if resp.status_code == 200 and (
                body.get("StatusCode") == 0 or body.get("code") == 0
            ):
                return True, body
            last_err = f"HTTP {resp.status_code} body={body}"
        except Exception as e:
            last_err = str(e)
    return False, last_err


# ---------------- 主流程 ----------------
def main():
    today = datetime.now().strftime("%Y-%m-%d")
    print(f"[info] 运行时间 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} | 今日 {today}")

    # 1. 采集资金流向
    try:
        data = fetch_fund_flow()
    except Exception as e:
        print(f"[error] 获取资金流向失败: {e}")
        return
    if not data:
        print("[skip] 未获取到资金流向数据，静默退出")
        return

    signal = judge_signal(data["main_net"])
    print(
        f"[info] 最新交易日 {data['trade_date']} | 主力净流入 {fmt_amount(data['main_net'])} | 信号 {signal}"
    )

    # 2. 非交易日 / 当日无新数据：最新数据日期 != 今日 -> 静默跳过
    if data["trade_date"] != today:
        print(
            f"[skip] 最新数据日期 {data['trade_date']} != 今日 {today}（非交易日或收盘数据未更新），静默跳过，不推送不更新状态"
        )
        return

    # 3. 状态对比
    cur = {
        "trade_date": data["trade_date"],
        "main_net": data["main_net"],
        "xl_net": data["xl_net"],
        "l_net": data["l_net"],
        "signal": signal,
    }
    prev = load_state()
    if prev:
        same_day = prev.get("trade_date") == cur["trade_date"]
        same_keys = all(prev.get(k) == cur[k] for k in ["main_net", "xl_net", "l_net", "signal"])
        if same_day and same_keys:
            print(f"[skip] 同一交易日 {cur['trade_date']} 且关键数值未变化，静默跳过")
            return
        print(f"[info] 检测到变化（旧状态: {json.dumps(prev, ensure_ascii=False)}）")

    # 4. 可选实时行情佐证
    spot = fetch_spot()

    # 5. 构建卡片并推送
    card = build_card(data, spot)
    ok, info = send_to_feishu(card)
    if ok:
        print("[push] 飞书推送成功")
        # 6. 推送成功后保存状态
        save_state(cur)
        print(f"[done] 状态已保存: {json.dumps(cur, ensure_ascii=False)}")
    else:
        print(f"[push] 飞书推送失败（已重试）: {info}")
        print("[info] 推送失败，不更新状态，下次运行将重试")


if __name__ == "__main__":
    main()
