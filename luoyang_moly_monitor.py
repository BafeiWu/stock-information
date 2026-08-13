#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号监控
- 主数据源：AKShare ak.stock_individual_fund_flow(stock="603993", market="sh")
  （东方财富，提供主力/超大单/大单/中单/小单 完整明细）
- 行情佐证 + 交易日闸门：新浪行情 hq.sinajs.cn
- 降级备选：当东方财富端点不可达时，使用同花顺个股资金流即时排行
  （仅提供总净额，无主力明细，会在卡片中标注“数据源降级”）
- 与上次状态对比，有变化才推送到飞书机器人；非交易日或无变化则静默跳过
"""

import json
import os
import re
import traceback
from datetime import datetime
from io import StringIO

import pandas as pd
import requests

# ===== 配置 =====
STOCK_CODE = "603993"
STOCK_NAME = "洛阳钼业"
MARKET = "sh"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"


# ===== 工具函数 =====
def fmt_amount(value):
    """格式化金额：元 -> 亿元/万元"""
    if value is None:
        return "N/A"
    try:
        v = float(value)
    except (TypeError, ValueError):
        return str(value)
    if abs(v) >= 1e8:
        return f"{v / 1e8:.4f} 亿元"
    elif abs(v) >= 1e4:
        return f"{v / 1e4:.4f} 万元"
    else:
        return f"{v:.2f} 元"


def parse_cn_money(text):
    """解析中文金额字符串：'3.42亿' / '-1.39亿' / '757.38万' / '1561.89' -> 元(float)"""
    if text is None:
        return None
    s = str(text).strip()
    if s in ("", "-", "--", "N/A"):
        return None
    m = re.match(r"^(-?\d+(?:\.\d+)?)\s*(亿|万)?$", s)
    if not m:
        return None
    num = float(m.group(1))
    unit = m.group(2)
    if unit == "亿":
        num *= 1e8
    elif unit == "万":
        num *= 1e4
    return num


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


# ===== 数据采集 =====
def fetch_sina_quote():
    """新浪行情：返回 trade_date / price / prev_close / chg_pct 等，用于交易日判定与行情佐证"""
    url = f"http://hq.sinajs.cn/list=sh{STOCK_CODE}"
    try:
        r = requests.get(url, timeout=10,
                         headers={"Referer": "https://finance.sina.com.cn",
                                  "User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        # var hq_str_sh603993="洛阳钼业,19.000,19.000,18.410,19.130,18.300,...,2026-08-13,15:00:00,...";
        m = re.search(r'"([^"]*)"', r.text)
        if not m:
            return None
        parts = m.group(1).split(",")
        if len(parts) < 32 or not parts[0]:
            return None
        name = parts[0]
        open_p = float(parts[1]) if parts[1] else 0.0
        prev_close = float(parts[2]) if parts[2] else 0.0
        cur = float(parts[3]) if parts[3] else 0.0
        high = float(parts[4]) if parts[4] else 0.0
        low = float(parts[5]) if parts[5] else 0.0
        trade_date = parts[30]
        chg_pct = round((cur - prev_close) / prev_close * 100, 2) if prev_close else 0.0
        return {
            "name": name,
            "trade_date": trade_date,
            "price": cur,
            "prev_close": prev_close,
            "open": open_p,
            "high": high,
            "low": low,
            "chg_pct": chg_pct,
        }
    except Exception as e:
        print(f"[WARN] 新浪行情获取失败: {e}")
        return None


def fetch_primary_fund_flow():
    """主数据源：AKShare ak.stock_individual_fund_flow（东方财富，完整主力明细）"""
    import akshare as ak
    df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
    if df is None or len(df) == 0:
        return None
    latest = df.iloc[-1].to_dict()

    def g(*keys):
        for k in keys:
            if k in latest and latest[k] is not None:
                return latest[k]
        return None

    td = g("日期")
    if hasattr(td, "strftime"):
        td = td.strftime("%Y-%m-%d")
    else:
        td = str(td)[:10]

    main_net = float(g("主力净流入-净额") or 0.0)
    return {
        "trade_date": td,
        "main_net": main_net,
        "super_large_net": float(g("超大单净流入-净额") or 0.0),
        "large_net": float(g("大单净流入-净额") or 0.0),
        "medium_net": float(g("中单净流入-净额") or 0.0),
        "small_net": float(g("小单净流入-净额") or 0.0),
        "main_pct": g("主力净流入-净占比"),
        "signal": "买入" if main_net > 0 else ("卖出" if main_net < 0 else "持平"),
        "source": "东方财富(ak.stock_individual_fund_flow)",
        "close": g("收盘价"),
        "chg_pct": g("涨跌幅"),
        "degraded": False,
    }


def fetch_fallback_fund_flow(trade_date):
    """降级备选：同花顺个股资金流即时排行（仅总净额，无主力明细）。
    当东方财富 push2his 端点被网络拦截时使用。"""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": "http://data.10jqka.com.cn/funds/ggzjl/",
        "X-Requested-With": "XMLHttpRequest",
    }
    for page in range(1, 251):
        url = (f"http://data.10jqka.com.cn/funds/ggzjl/field/zdf/order/desc/page/"
               f"{page}/ajax/1/free/1/")
        try:
            r = requests.get(url, timeout=15, headers=headers)
            if r.status_code != 200 or not r.text.strip():
                break
            tables = pd.read_html(StringIO(r.text))
            if not tables:
                break
            df = tables[0]
            if len(df) == 0 or "股票代码" not in df.columns:
                break
            hit = df[df["股票代码"].astype(str) == STOCK_CODE]
            if len(hit) > 0:
                row = hit.iloc[0]
                net = parse_cn_money(row.get("净额(元)"))
                if net is None:
                    net = 0.0
                in_amt = parse_cn_money(row.get("流入资金(元)"))
                out_amt = parse_cn_money(row.get("流出资金(元)"))
                deal_amt = parse_cn_money(row.get("成交额(元)"))
                chg_raw = str(row.get("涨跌幅", ""))
                chg_pct = None
                m = re.search(r"(-?\d+(?:\.\d+)?)", chg_raw)
                if m:
                    chg_pct = float(m.group(1))
                return {
                    "trade_date": trade_date,
                    "main_net": net,  # 总净额近似主力净流入
                    "super_large_net": None,
                    "large_net": None,
                    "medium_net": None,
                    "small_net": None,
                    "main_pct": None,
                    "signal": "买入" if net > 0 else ("卖出" if net < 0 else "持平"),
                    "source": "同花顺(stock_fund_flow_individual 即时, 降级模式)",
                    "close": row.get("最新价"),
                    "chg_pct": chg_pct,
                    "in_amount": in_amt,
                    "out_amount": out_amt,
                    "deal_amount": deal_amt,
                    "degraded": True,
                }
        except ValueError:
            # read_html 在无表格时抛 ValueError，视为已到末页
            break
        except Exception as e:
            print(f"[WARN] 同花顺资金流第 {page} 页解析异常: {e}")
            break
    return None


def fetch_spot_em():
    """东方财富 ak.stock_zh_a_spot_em 行情佐证（可能被网络拦截，失败不影响主流程）"""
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
        print(f"[WARN] ak.stock_zh_a_spot_em 获取失败(非致命): {str(e)[:120]}")
        return None


# ===== 状态对比 =====
def has_changed(prev, curr):
    if prev is None:
        return True
    if prev.get("trade_date") != curr.get("trade_date"):
        return True
    if prev.get("signal") != curr.get("signal"):
        return True
    for k in ("main_net", "super_large_net", "large_net", "medium_net", "small_net"):
        pv = prev.get(k)
        cv = curr.get(k)
        if pv is None and cv is None:
            continue
        try:
            if abs(float(pv or 0) - float(cv or 0)) > 1e-6:
                return True
        except (TypeError, ValueError):
            if pv != cv:
                return True
    return False


# ===== 飞书推送 =====
def send_feishu(card_payload, retry=1):
    headers = {"Content-Type": "application/json"}
    for attempt in range(retry + 1):
        try:
            resp = requests.post(
                FEISHU_WEBHOOK, headers=headers,
                data=json.dumps(card_payload, ensure_ascii=False).encode("utf-8"),
                timeout=15,
            )
            resp.raise_for_status()
            rj = resp.json()
            if rj.get("StatusCode") == 0 or rj.get("code") == 0 or rj.get("msg") == "success":
                print(f"[OK] 飞书推送成功 (attempt={attempt + 1})")
                return True
            print(f"[WARN] 飞书返回异常: {rj} (attempt={attempt + 1})")
        except Exception as e:
            print(f"[ERROR] 飞书推送失败 (attempt={attempt + 1}): {e}")
    return False


def build_card(signal, quote):
    trade_date = signal["trade_date"]
    direction = signal["signal"]
    degraded = signal.get("degraded", False)

    if direction == "买入":
        color, emoji = "green", "📈"
    elif direction == "卖出":
        color, emoji = "red", "📉"
    else:
        color, emoji = "grey", "➖"

    title_text = f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {trade_date}"

    lines = []
    lines.append(f"**{emoji} 主力信号：主力{direction}**")
    lines.append("")
    lines.append(f"**主力净流入**：{fmt_amount(signal['main_net'])}  （方向：{direction}）")

    if not degraded:
        lines.append(f"**超大单净流入**：{fmt_amount(signal['super_large_net'])}")
        lines.append(f"**大单净流入**：{fmt_amount(signal['large_net'])}")
        lines.append(f"**中单净流入**：{fmt_amount(signal['medium_net'])}")
        lines.append(f"**小单净流入**：{fmt_amount(signal['small_net'])}")
    else:
        lines.append("**超大单/大单/中单/小单明细**：N/A（数据源降级，未提供明细）")
        if signal.get("in_amount") is not None:
            lines.append(f"流入资金(总)：{fmt_amount(signal['in_amount'])}")
        if signal.get("out_amount") is not None:
            lines.append(f"流出资金(总)：{fmt_amount(signal['out_amount'])}")
        if signal.get("deal_amount") is not None:
            lines.append(f"成交额：{fmt_amount(signal['deal_amount'])}")

    lines.append("")
    lines.append(f"**结论**：主力{direction}信号")

    # 行情佐证
    price = None
    chg = None
    if quote:
        price = quote.get("price")
        chg = quote.get("chg_pct")
    if price is None and signal.get("close") is not None:
        price = signal.get("close")
    if chg is None and signal.get("chg_pct") is not None:
        chg = signal.get("chg_pct")
    if price is not None:
        lines.append("")
        lines.append(f"**最新价**：{price}    **涨跌幅**：{chg}%")

    if degraded:
        lines.append("")
        lines.append(f"> 数据来源：{signal.get('source')}")

    content = "\n".join(lines)

    card = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {"tag": "plain_text", "content": title_text},
                "template": color,
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": content}},
                {"tag": "hr"},
                {"tag": "note", "elements": [
                    {"tag": "plain_text",
                     "content": f"数据来源：AKShare | 采集时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"}
                ]},
            ],
        },
    }
    return card


# ===== 主流程 =====
def main():
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"===== {STOCK_NAME}({STOCK_CODE}) 资金流向监控开始 {now_str} =====")

    # 1) 行情 + 交易日闸门
    quote = fetch_sina_quote()
    if quote is None:
        print("本次运行结束：无法获取行情数据，静默跳过，未推送。")
        return

    today = datetime.now().strftime("%Y-%m-%d")
    trade_date = quote["trade_date"]
    print(f"[INFO] 新浪行情: 日期={trade_date} 现价={quote['price']} "
          f"昨收={quote['prev_close']} 涨跌幅={quote['chg_pct']}%")

    if trade_date != today:
        print(f"本次运行结束：最新行情日期({trade_date})非今日({today})，"
              f"视为非交易日或无新交易数据，静默跳过，未推送。")
        return

    # 2) 采集资金流向：主源优先，失败降级
    signal = None
    try:
        print("[INFO] 尝试主数据源 ak.stock_individual_fund_flow (东方财富)...")
        signal = fetch_primary_fund_flow()
        if signal:
            print(f"[OK] 主源成功: {signal['source']}")
    except Exception as e:
        print(f"[WARN] 主数据源异常: {str(e)[:200]}")
        traceback.print_exc()

    if signal is None:
        print("[INFO] 主源未取到数据，降级到同花顺资金流即时排行...")
        try:
            signal = fetch_fallback_fund_flow(trade_date)
        except Exception as e:
            print(f"[ERROR] 降级数据源异常: {str(e)[:200]}")
            traceback.print_exc()

    if signal is None:
        print("本次运行结束：所有数据源均未取到资金流向数据，未推送。")
        return

    print(f"[INFO] 资金流向: 交易日={signal['trade_date']} 主力净流入="
          f"{fmt_amount(signal['main_net'])} 信号={signal['signal']} 来源={signal['source']}")

    # 3) 状态对比
    prev = load_state()
    if not has_changed(prev, signal):
        print(f"本次运行结束：与上次状态一致(交易日 {signal['trade_date']} 且关键数值未变化)，"
              f"静默跳过，未推送。")
        return

    # 4) 行情佐证：东方财富 spot（失败则用新浪行情）
    spot = fetch_spot_em()
    if spot is None:
        spot = quote

    # 5) 推送飞书
    card = build_card(signal, spot)
    ok = send_feishu(card, retry=1)
    if ok:
        save_state(signal)
        print(f"本次运行结束：已推送到飞书。交易日={signal['trade_date']} "
              f"主力信号={signal['signal']} 主力净流入={fmt_amount(signal['main_net'])} "
              f"来源={signal['source']}")
    else:
        print(f"本次运行结束：飞书推送失败(已重试)，状态未更新。交易日={signal['trade_date']}")


if __name__ == "__main__":
    main()
