#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号监控
- 采集 AKShare 资金流向数据
- 与上次状态对比，有变化才推送到飞书机器人
- 非交易日或无变化则静默跳过
"""

import json
import os
import sys
import socket
import datetime
import traceback

import requests

# 沙箱环境 IPv6 不通，强制使用 IPv4，避免 eastmoney push2his 等
# 仅返回 AAAA 记录的域名因默认走 IPv6 而连接失败
_orig_getaddrinfo = socket.getaddrinfo


def _ipv4_only_getaddrinfo(host, *args, **kwargs):
    res = _orig_getaddrinfo(host, *args, **kwargs)
    return [r for r in res if r[0] == socket.AF_INET]


socket.getaddrinfo = _ipv4_only_getaddrinfo

# akshare 在导入时即可能触发网络请求，单独 try
try:
    import akshare as ak
except Exception as e:
    print(f"[ERROR] 导入 akshare 失败: {e}")
    sys.exit(1)


# ============== 配置 ==============
STOCK_CODE = "603993"
MARKET = "sh"
STOCK_NAME = "洛阳钼业"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"
TODAY_STR = datetime.date.today().strftime("%Y%m%d")


# ============== 工具函数 ==============
def fmt_amount(val):
    """格式化金额(元)为带单位的可读字符串"""
    try:
        v = float(val)
    except (TypeError, ValueError):
        return "N/A"
    if v == 0:
        return "0 元"
    unit = "元"
    abs_v = abs(v)
    if abs_v >= 1e8:
        unit = "亿元"
        v = v / 1e8
    elif abs_v >= 1e4:
        unit = "万元"
        v = v / 1e4
    return f"{v:+.2f} {unit}"


def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[WARN] 读取状态文件失败，将视为无历史状态: {e}")
        return None


def save_state(state):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[ERROR] 保存状态文件失败: {e}")


def is_trading_day(today_str):
    """通过对比 akshare 交易日历判断 today_str(%Y%m%d) 是否为交易日"""
    try:
        df = ak.tool_trade_date_hist_sina()
        if df is None or len(df) == 0:
            return True  # 拿不到日历时按 True 处理，交给后续数据校验
        trade_dates = set(d.strftime("%Y%m%d") for d in df["trade_date"])
        return today_str in trade_dates
    except Exception as e:
        print(f"[WARN] 获取交易日历失败: {e}，按交易日处理")
        return True


def fetch_fund_flow():
    """获取大单流向数据，返回 dict 或 None"""
    df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
    if df is None or len(df) == 0:
        return None
    # 取最新一行
    latest = df.iloc[-1].to_dict()

    # 兼容字段命名差异，做归一化
    def pick(*keys):
        for k in keys:
            if k in latest:
                return latest[k]
        return None

    # 日期字段
    date_val = pick("日期", "date", "trade_date")
    if hasattr(date_val, "strftime"):
        date_str = date_val.strftime("%Y%m%d")
    else:
        date_str = str(date_val).replace("-", "").replace("/", "")[:8]

    fund = {
        "trade_date": date_str,
        "main_net": pick("主力净流入-净额", "主力净流入"),
        "super_large_net": pick("超大单净流入-净额", "超大单净流入"),
        "large_net": pick("大单净流入-净额", "大单净流入"),
        "medium_net": pick("中单净流入-净额", "中单净流入"),
        "small_net": pick("小单净流入-净额", "小单净流入"),
        "main_pct": pick("主力净流入-净占比", "主力净流入占比"),
    }
    # 信号方向
    try:
        main_v = float(fund["main_net"]) if fund["main_net"] is not None else 0.0
    except (TypeError, ValueError):
        main_v = 0.0
    fund["signal"] = "主力买入" if main_v > 0 else "主力卖出" if main_v < 0 else "持平"
    return fund


def fetch_quote():
    """获取最新行情做佐证，返回 dict 或 None"""
    try:
        df = ak.stock_zh_a_spot_em()
        if df is None or len(df) == 0:
            return None
        row = df[df["代码"] == STOCK_CODE]
        if len(row) == 0:
            return None
        r = row.iloc[0].to_dict()

        def safe(k):
            return r.get(k) if k in r else None

        return {
            "name": safe("名称"),
            "price": safe("最新价"),
            "change_pct": safe("涨跌幅"),
            "amount": safe("成交额"),
        }
    except Exception as e:
        print(f"[WARN] 获取行情失败: {e}")
        return None


def state_changed(prev, curr):
    """判断关键数据是否发生变化"""
    if prev is None:
        return True
    if prev.get("trade_date") != curr.get("trade_date"):
        return True
    keys = ["main_net", "super_large_net", "large_net", "signal"]
    for k in keys:
        prev_v = prev.get(k)
        curr_v = curr.get(k)
        # 数值比较做容差
        if k == "signal":
            if prev_v != curr_v:
                return True
        else:
            try:
                if abs(float(prev_v) - float(curr_v)) > 1e-6:
                    return True
            except (TypeError, ValueError):
                if prev_v != curr_v:
                    return True
    return False


# ============== 飞书推送 ==============
def build_card(fund, quote):
    signal = fund.get("signal", "持平")
    # 买入绿色，卖出红色
    if signal == "主力买入":
        signal_color = "green"
        signal_emoji = "▲"
    elif signal == "主力卖出":
        signal_color = "red"
        signal_emoji = "▼"
    else:
        signal_color = "grey"
        signal_emoji = "—"

    trade_date_disp = fund.get("trade_date", "")
    if len(trade_date_disp) == 8:
        trade_date_disp = f"{trade_date_disp[:4]}-{trade_date_disp[4:6]}-{trade_date_disp[6:8]}"

    lines = []
    lines.append(f"**交易日期**: {trade_date_disp}")
    if quote:
        price = quote.get("price")
        chg = quote.get("change_pct")
        name = quote.get("name") or STOCK_NAME
        price_str = f"{price}" if price is not None else "N/A"
        chg_str = f"{chg}%" if chg is not None else "N/A"
        lines.append(f"**最新行情**: {name} 现价 {price_str}  涨跌幅 {chg_str}")
    lines.append("")
    lines.append(f"**主力净流入**: {fmt_amount(fund.get('main_net'))}")
    if fund.get("main_pct") is not None:
        lines.append(f"  主力净流入占比: {fund.get('main_pct')}%")
    lines.append(f"**超大单净流入**: {fmt_amount(fund.get('super_large_net'))}")
    lines.append(f"**大单净流入**: {fmt_amount(fund.get('large_net'))}")
    lines.append(f"**中单净流入**: {fmt_amount(fund.get('medium_net'))}")
    lines.append(f"**小单净流入**: {fmt_amount(fund.get('small_net'))}")
    lines.append("")
    lines.append(f"**主力信号结论**: <font color='{signal_color}'>{signal_emoji} {signal}</font>")

    content = "\n".join(lines)
    card = {
        "header": {
            "title": {
                "tag": "plain_text",
                "content": f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {trade_date_disp}",
            },
            "template": "blue" if signal == "主力买入" else ("red" if signal == "主力卖出" else "grey"),
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": content}},
            {"tag": "hr"},
            {
                "tag": "note",
                "elements": [
                    {"tag": "plain_text", "content": "数据来源: AKShare | 仅在有变化时推送"}
                ],
            },
        ],
    }
    return {"msg_type": "interactive", "card": card}


def push_feishu(payload, retry=1):
    for attempt in range(retry + 1):
        try:
            resp = requests.post(
                FEISHU_WEBHOOK,
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=10,
            )
            data = resp.json()
            if resp.status_code == 200 and data.get("code", 0) == 0:
                return True, "ok"
            return False, f"http={resp.status_code}, resp={data}"
        except Exception as e:
            err = f"attempt {attempt + 1}: {e}"
            print(f"[WARN] 飞书推送失败 {err}")
            if attempt < retry:
                continue
            return False, err


# ============== 主流程 ==============
def main():
    print(f"==== 洛阳钼业资金流向监控 {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} ====")
    print(f"今天: {TODAY_STR}")

    # 1. 非交易日判断
    if not is_trading_day(TODAY_STR):
        print("[SKIP] 今日非交易日，静默跳过。")
        return

    # 2. 采集资金流向
    try:
        fund = fetch_fund_flow()
    except Exception as e:
        print(f"[ERROR] 采集资金流向失败: {e}")
        traceback.print_exc()
        return

    if fund is None:
        print("[SKIP] 未获取到资金流向数据(可能非交易日)，静默跳过。")
        return

    # 校验数据日期是否为今日，避免节假日返回上次交易日数据误推送
    if fund.get("trade_date") != TODAY_STR:
        print(f"[SKIP] 数据日期 {fund.get('trade_date')} 非今日 {TODAY_STR}，静默跳过。")
        return

    print(f"[INFO] 采集数据: {fund}")

    # 3. 行情佐证(可选)
    quote = None
    try:
        quote = fetch_quote()
    except Exception as e:
        print(f"[WARN] 行情获取异常: {e}")

    # 4. 状态对比
    prev = load_state()
    if not state_changed(prev, fund):
        print("[SKIP] 与上次状态一致，静默跳过推送。")
        return

    print(f"[INFO] 状态发生变化(旧: {prev} -> 新: {fund})，准备推送。")

    # 5. 推送飞书
    payload = build_card(fund, quote)
    ok, msg = push_feishu(payload, retry=1)
    if not ok:
        print(f"[ERROR] 飞书推送最终失败: {msg}")
        return

    # 6. 保存状态
    save_state(fund)
    print(f"[DONE] 推送成功。主力净流入={fmt_amount(fund.get('main_net'))}, 信号={fund.get('signal')}")


if __name__ == "__main__":
    main()
