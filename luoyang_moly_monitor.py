#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号监控
- 交易日收盘后采集资金流向数据
- 与上次状态对比，有变化才推送飞书
- 非交易日或无变化则静默跳过

数据源策略：
1. 首选 AKShare: ak.stock_individual_fund_flow(stock="603993", market="sh")
   + ak.stock_zh_a_spot_em() 行情佐证
2. 若 AKShare 接口不可用（网络限制等），回退到同花顺 stockpage funds API
   (字段含义等价：mass=超大单, big=大单, 主力=超大单+大单)
   + 新浪 hq.sinajs.cn 行情佐证
"""

import json
import os
import sys
import traceback
from datetime import datetime

import requests

try:
    import akshare as ak
    HAS_AKSHARE = True
except ImportError:
    HAS_AKSHARE = False
    print("[WARN] 未安装 akshare，将仅使用 HTTP 回退数据源。")

STOCK_CODE = "603993"
STOCK_NAME = "洛阳钼业"
MARKET = "sh"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"

# THS 配置（回退数据源）
THS_FUNDS_URL = "https://stockpage.10jqka.com.cn/stock_page/api/v1/stockpage/funds/"
THS_MARKET_ID = "17"  # 17=沪A
SINA_QUOTE_URL = "https://hq.sinajs.cn/list=sh603993"

# 关键字段（用于判断是否发生变化）
KEY_FIELDS = ("trade_date", "main_net", "super_large_net", "large_net", "signal")

HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/100.0.4896.127 Safari/537.36",
}


def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[WARN] 读取状态文件失败: {e}")
        return None


def save_state(state: dict):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[ERROR] 保存状态文件失败: {e}")


# -------------------- 数据源 1: AKShare --------------------
def fetch_via_akshare():
    """使用 AKShare 获取资金流向 + 行情"""
    df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
    if df is None or len(df) == 0:
        return None, None

    cols = list(df.columns)

    def find_col(keyword):
        for c in cols:
            if keyword in str(c):
                return c
        return None

    date_col = find_col("日期")
    main_col = find_col("主力净流入-净额")
    super_col = find_col("超大单净流入-净额")
    large_col = find_col("大单净流入-净额")
    mid_col = find_col("中单净流入-净额")
    small_col = find_col("小单净流入-净额")
    pct_col = find_col("涨跌幅")
    close_col = find_col("收盘价")

    if not all([date_col, main_col, super_col, large_col]):
        return None, None

    df_sorted = df.sort_values(by=date_col).reset_index(drop=True)
    last = df_sorted.iloc[-1]

    def to_float(v):
        try:
            return float(v)
        except Exception:
            return 0.0

    main_net = to_float(last[main_col])
    super_large_net = to_float(last[super_col]) if super_col else 0.0
    large_net = to_float(last[large_col]) if large_col else 0.0
    mid_net = to_float(last[mid_col]) if mid_col else 0.0
    small_net = to_float(last[small_col]) if small_col else 0.0

    trade_date = str(last[date_col])[:10]
    close = to_float(last[close_col]) if close_col else 0.0
    pct_chg = to_float(last[pct_col]) if pct_col else 0.0
    signal = "buy" if main_net > 0 else ("sell" if main_net < 0 else "neutral")

    data = {
        "trade_date": trade_date,
        "close": close,
        "pct_chg": pct_chg,
        "main_net": main_net,
        "super_large_net": super_large_net,
        "large_net": large_net,
        "mid_net": mid_net,
        "small_net": small_net,
        "signal": signal,
        "source": "akshare",
    }

    # 行情佐证
    spot = None
    try:
        spot = fetch_spot_akshare()
    except Exception as e:
        print(f"[WARN] AKShare 行情佐证失败: {e}")
    return data, spot


def fetch_spot_akshare():
    df = ak.stock_zh_a_spot_em()
    if df is None or len(df) == 0:
        return None
    row = df[df["代码"] == STOCK_CODE]
    if len(row) == 0:
        return None
    r = row.iloc[0]
    return {
        "name": str(r.get("名称", "")),
        "latest": float(r.get("最新价", 0) or 0),
        "pct_chg": float(r.get("涨跌幅", 0) or 0),
        "amount": float(r.get("成交额", 0) or 0),
    }


# -------------------- 数据源 2: THS + Sina 回退 --------------------
def fetch_via_ths_sina():
    """回退方案: 同花顺 funds API + 新浪 hq.sinajs.cn"""
    # 1. THS 资金流向
    params = {"code": STOCK_CODE, "marketId": THS_MARKET_ID}
    resp = requests.get(
        THS_FUNDS_URL,
        params=params,
        headers={**HTTP_HEADERS, "Referer": f"https://stockpage.10jqka.com.cn/{STOCK_CODE}/funds/"},
        timeout=10,
    )
    resp.raise_for_status()
    j = resp.json()
    if j.get("status_code") != 0:
        raise RuntimeError(f"THS API error: {j}")
    fd = j["data"]["fundsData"]["largeOrderFlow"]

    big_net = float(fd.get("big_capital_net_inflow", 0))      # 大单净流入
    mass_net = float(fd.get("mass_capital_net_inflow", 0))    # 超大单净流入
    mid_net = float(fd.get("medium_capital_net_inflow", 0))   # 中单净流入
    small_net = float(fd.get("small_capital_net_inflow", 0))  # 小单净流入
    main_net = big_net + mass_net  # 主力 = 超大单 + 大单（与 eastmoney 口径一致）

    # 2. 新浪行情
    spot = fetch_spot_sina()

    # trade_date 取自新浪行情（最新交易日）
    trade_date = spot["trade_date"] if spot else datetime.now().strftime("%Y-%m-%d")
    close = spot["close"] if spot else 0.0
    pct_chg = spot["pct_chg"] if spot else 0.0

    signal = "buy" if main_net > 0 else ("sell" if main_net < 0 else "neutral")

    data = {
        "trade_date": trade_date,
        "close": close,
        "pct_chg": pct_chg,
        "main_net": main_net,
        "super_large_net": mass_net,
        "large_net": big_net,
        "mid_net": mid_net,
        "small_net": small_net,
        "signal": signal,
        "source": "ths+sina",
    }
    return data, spot


def fetch_spot_sina():
    """新浪 hq.sinajs.cn 实时行情"""
    resp = requests.get(
        SINA_QUOTE_URL,
        headers={**HTTP_HEADERS, "Referer": "https://finance.sina.com.cn"},
        timeout=10,
    )
    resp.encoding = "gbk"
    line = resp.text.strip()
    # var hq_str_sh603993="名称,昨收,今开,当前,最高,最低,买1,卖1,成交量,成交额,...,日期,时间,...";
    if "=" not in line or '""' in line:
        return None
    body = line.split('"', 2)[1]
    parts = body.split(",")
    if len(parts) < 31:
        return None
    name = parts[0]
    prev_close = float(parts[2] or 0)
    open_p = float(parts[1] or 0)
    close = float(parts[3] or 0)
    high = float(parts[4] or 0)
    low = float(parts[5] or 0)
    volume = float(parts[8] or 0)
    amount = float(parts[9] or 0)
    trade_date = parts[30] if len(parts) > 30 else ""
    # 日期格式 YYYY-MM-DD
    if len(trade_date) == 10:
        trade_date = trade_date
    pct_chg = ((close - prev_close) / prev_close * 100) if prev_close else 0.0
    return {
        "name": name,
        "open": open_p,
        "close": close,
        "high": high,
        "low": low,
        "prev_close": prev_close,
        "volume": volume,
        "amount": amount,
        "trade_date": trade_date,
        "pct_chg": round(pct_chg, 2),
    }


# -------------------- 业务逻辑 --------------------
def fetch_data():
    """依次尝试 AKShare → THS+Sina，返回 (data, spot) 或 (None, None)"""
    if HAS_AKSHARE:
        try:
            print("[INFO] 尝试 AKShare 数据源...")
            data, spot = fetch_via_akshare()
            if data is not None:
                print("[INFO] AKShare 数据采集成功。")
                return data, spot
            print("[WARN] AKShare 返回空数据，尝试回退数据源。")
        except Exception as e:
            print(f"[WARN] AKShare 采集异常: {e}，尝试回退数据源。")
    else:
        print("[INFO] akshare 未安装，直接使用回退数据源。")

    try:
        print("[INFO] 尝试 THS + Sina 回退数据源...")
        data, spot = fetch_via_ths_sina()
        print("[INFO] THS + Sina 数据采集成功。")
        return data, spot
    except Exception as e:
        print(f"[ERROR] THS + Sina 回退也失败: {e}")
        traceback.print_exc()
        return None, None


def has_changed(new: dict, old: dict) -> bool:
    if old is None:
        return True
    for f in KEY_FIELDS:
        if old.get(f) != new.get(f):
            return True
    return False


def fmt_yuan(v: float) -> str:
    """金额格式化（万元/亿元）"""
    if v == 0:
        return "0"
    abs_v = abs(v)
    if abs_v >= 1e8:
        return f"{v/1e8:.2f} 亿元"
    if abs_v >= 1e4:
        return f"{v/1e4:.2f} 万元"
    return f"{v:.0f} 元"


def build_card(data: dict, spot: dict) -> dict:
    """构建飞书交互式消息卡片"""
    signal = data["signal"]
    if signal == "buy":
        signal_text, signal_color = "主力买入", "green"
    elif signal == "sell":
        signal_text, signal_color = "主力卖出", "red"
    else:
        signal_text, signal_color = "主力观望", "grey"

    main_dir = "↑ 买入" if data["main_net"] > 0 else ("↓ 卖出" if data["main_net"] < 0 else "— 持平")

    spot_line = ""
    if spot:
        latest = spot.get("latest") or spot.get("close") or 0
        spot_pct = spot.get("pct_chg", 0)
        spot_amt = spot.get("amount", 0)
        spot_line = (
            f"\n最新价：**{latest}** 元  |  涨跌幅：**{spot_pct}%**  "
            f"|  成交额：**{fmt_yuan(spot_amt)}**"
        )

    content = (
        f"**交易日期**：{data['trade_date']}\n"
        f"**收盘价**：{data['close']} 元  |  **涨跌幅**：{data['pct_chg']}%{spot_line}\n"
        f"---\n"
        f"**主力净流入**：`{fmt_yuan(data['main_net'])}`  **{main_dir}**\n"
        f"**超大单净流入**：{fmt_yuan(data['super_large_net'])}\n"
        f"**大单净流入**：{fmt_yuan(data['large_net'])}\n"
        f"**中单净流入**：{fmt_yuan(data['mid_net'])}\n"
        f"**小单净流入**：{fmt_yuan(data['small_net'])}\n"
        f"---\n"
        f"**主力信号结论：{signal_text}**"
    )

    card = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": f"洛阳钼业(603993) 资金流向信号 - {data['trade_date']}",
                },
                "template": signal_color,
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": content}},
                {
                    "tag": "note",
                    "elements": [
                        {
                            "tag": "plain_text",
                            "content": f"数据来源：{data.get('source', 'akshare')}  |  生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                        }
                    ],
                },
            ],
        },
    }
    return card


def push_feishu(card: dict) -> bool:
    """推送飞书消息，失败重试 1 次"""
    headers = {"Content-Type": "application/json"}
    last_err = None
    for attempt in range(2):
        try:
            resp = requests.post(
                FEISHU_WEBHOOK,
                headers=headers,
                data=json.dumps(card, ensure_ascii=False).encode("utf-8"),
                timeout=10,
            )
            resp_json = resp.json()
            if resp.status_code == 200 and resp_json.get("code", 0) == 0:
                return True
            last_err = f"HTTP {resp.status_code}, resp={resp_json}"
        except Exception as e:
            last_err = str(e)
        print(f"[WARN] 飞书推送第 {attempt+1} 次失败: {last_err}")
    return False


def main():
    print(f"=== 洛阳钼业(603993) 资金流向监控  运行时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} ===")

    # 1. 采集数据
    data, spot = fetch_data()
    if data is None:
        print("[INFO] 所有数据源均不可用（可能为非交易日或网络异常），静默跳过。")
        return

    trade_date = data["trade_date"]
    today = datetime.now().strftime("%Y-%m-%d")
    print(f"[INFO] 采集到最新交易日数据：{trade_date}  主力净流入={fmt_yuan(data['main_net'])}  信号={data['signal']}  来源={data.get('source')}")

    # 2. 非交易日判断
    if trade_date != today:
        weekday = datetime.now().weekday()
        if weekday >= 5:
            print(f"[INFO] 今日({today})为周末，非交易日，静默跳过。最新交易日={trade_date}")
            return
        print(f"[INFO] 最新交易日({trade_date})非今日({today})，按已有最新交易日数据处理。")

    # 3. 状态对比
    old_state = load_state()
    if not has_changed(data, old_state):
        print(f"[INFO] 与上次状态一致（交易日={trade_date}, 主力净流入={fmt_yuan(data['main_net'])}, 信号={data['signal']}），静默跳过。")
        return

    print(f"[INFO] 状态发生变化（或首次运行），准备推送飞书...")
    if old_state:
        print(f"  旧状态: trade_date={old_state.get('trade_date')}, main_net={fmt_yuan(old_state.get('main_net', 0))}, signal={old_state.get('signal')}")
    else:
        print("  旧状态: 无（首次运行）")

    # 4. 构建卡片并推送
    card = build_card(data, spot)
    ok = push_feishu(card)
    if ok:
        print("[INFO] 飞书推送成功。")
        save_state(data)
        print(f"[INFO] 状态已写入 {STATE_FILE}")
        print(f"\n--- 推送内容摘要 ---")
        print(f"标题: 洛阳钼业(603993) 资金流向信号 - {trade_date}")
        print(f"主力净流入: {fmt_yuan(data['main_net'])}  信号: {data['signal']}")
        print(f"超大单: {fmt_yuan(data['super_large_net'])}  大单: {fmt_yuan(data['large_net'])}")
        print(f"中单: {fmt_yuan(data['mid_net'])}  小单: {fmt_yuan(data['small_net'])}")
    else:
        print("[ERROR] 飞书推送最终失败，未更新状态文件。")

    print("=== 运行结束 ===")


if __name__ == "__main__":
    main()
