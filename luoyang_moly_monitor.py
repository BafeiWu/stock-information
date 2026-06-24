#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号监控
- 收盘后采集资金流向数据
- 与上次状态对比，有变化才推送到飞书
- 非交易日或无变化则静默跳过

数据源策略（按优先级）：
1. AKShare ak.stock_individual_fund_flow（东方财富 push2his，标准 4 档：主力/超大单/大单/中单/小单）
2. 同花顺个股资金流向页面 stockpage.10jqka.com.cn/{code}/funds/（3 档：大单(主力)/中单/小单）
3. AKShare ak.stock_fund_flow_individual（同花顺排名，仅总净额，用于兜底信号方向）
"""

import json
import os
import re
import traceback
from datetime import datetime

import akshare as ak
import requests
from bs4 import BeautifulSoup

# ============== 配置 ==============
STOCK_CODE = "603993"
MARKET = "sh"
STOCK_NAME = "洛阳钼业"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"
TODAY_STR = datetime.now().strftime("%Y-%m-%d")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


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
        print(f"[INFO] 状态已写入 {STATE_FILE}")
    except Exception as e:
        print(f"[ERROR] 写入状态文件失败: {e}")


def to_float(v):
    if v is None:
        return 0.0
    try:
        return float(str(v).replace(",", "").replace("%", "").strip())
    except Exception:
        return 0.0


def fmt_amount(v):
    """金额（元）格式化"""
    if v is None:
        return "0"
    v = float(v)
    if abs(v) >= 1e8:
        return f"{v/1e8:.2f} 亿元"
    elif abs(v) >= 1e4:
        return f"{v/1e4:.2f} 万元"
    else:
        return f"{v:.2f} 元"


# ============== 数据源 1：东方财富（标准 4 档） ==============
def fetch_em_fund_flow():
    """ak.stock_individual_fund_flow，返回最新一天 dict 或 None"""
    df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
    if df is None or df.empty:
        return None
    df.columns = [str(c).strip() for c in df.columns]
    latest = df.iloc[-1]

    date_col = next((c for c in df.columns if "日期" in c), None)
    trade_date = str(latest[date_col]) if date_col else TODAY_STR
    try:
        trade_date = datetime.strptime(str(trade_date).split(" ")[0], "%Y-%m-%d").strftime("%Y-%m-%d")
    except Exception:
        pass

    def pick(kw):
        for c in df.columns:
            if kw in c:
                return latest[c]
        return 0.0

    main_net = to_float(pick("主力净流入-净额"))
    super_large_net = to_float(pick("超大单净流入-净额"))
    large_net = to_float(pick("大单净流入-净额"))
    medium_net = to_float(pick("中单净流入-净额"))
    small_net = to_float(pick("小单净流入-净额"))

    return {
        "source": "eastmoney",
        "trade_date": trade_date,
        "main_net": main_net,
        "super_large_net": super_large_net,
        "large_net": large_net,
        "medium_net": medium_net,
        "small_net": small_net,
        "signal": "买入" if main_net > 0 else ("卖出" if main_net < 0 else "中性"),
    }


# ============== 数据源 2：同花顺个股资金流向页面（3 档） ==============
def fetch_ths_fund_flow():
    """解析 stockpage.10jqka.com.cn/{code}/funds/ 历史资金表，返回最新一天 dict 或 None"""
    url = f"https://stockpage.10jqka.com.cn/{STOCK_CODE}/funds/"
    r = requests.get(url, headers={"User-Agent": UA}, timeout=15)
    r.encoding = "utf-8"
    soup = BeautifulSoup(r.text, "lxml")
    tables = soup.find_all("table")
    # 找含 "日期"/"收盘价"/"资金净流入" 表头的历史资金表
    target = None
    for t in tables:
        head_txt = t.get_text(separator=" ", strip=True)
        if "日期" in head_txt and "收盘价" in head_txt and "资金净流入" in head_txt and "大单" in head_txt:
            target = t
            break
    if target is None:
        return None

    rows = target.find_all("tr")
    # 表头占前 2 行（含合并单元格），数据从第 3 行起
    data_rows = rows[2:] if len(rows) > 2 else rows[1:]
    if not data_rows:
        return None

    # 列顺序：日期, 收盘价, 涨跌幅, 资金净流入, 5日主力净额,
    #         大单(主力)净额, 大单(主力)净占比, 中单净额, 中单净占比, 小单净额, 小单净占比
    first = [c.get_text(strip=True) for c in data_rows[0].find_all(["td", "th"])]
    if len(first) < 10:
        return None

    raw_date = first[0]
    try:
        trade_date = datetime.strptime(str(raw_date), "%Y%m%d").strftime("%Y-%m-%d")
    except Exception:
        trade_date = str(raw_date)

    close_price = to_float(first[1]) if len(first) > 1 else 0.0
    change_pct = first[2] if len(first) > 2 else ""
    total_net = to_float(first[3]) * 1e4 if len(first) > 3 else 0.0      # 万元 -> 元
    main_net = to_float(first[5]) * 1e4 if len(first) > 5 else 0.0        # 大单(主力)净额 万元 -> 元
    medium_net = to_float(first[7]) * 1e4 if len(first) > 7 else 0.0      # 中单净额
    small_net = to_float(first[9]) * 1e4 if len(first) > 9 else 0.0       # 小单净额

    # 同花顺将 超大单+大单 合并为 "大单(主力)"，无法单独拆分超大单
    return {
        "source": "ths_stockpage",
        "trade_date": trade_date,
        "close_price": close_price,
        "change_pct": change_pct,
        "main_net": main_net,            # 大单(主力)净额
        "super_large_net": None,         # 同花顺不单独提供，含于大单(主力)
        "large_net": main_net,           # 同花顺大单即主力
        "medium_net": medium_net,
        "small_net": small_net,
        "total_net": total_net,
        "signal": "买入" if main_net > 0 else ("卖出" if main_net < 0 else "中性"),
    }


# ============== 数据源 3：同花顺排名（兜底，仅总净额） ==============
def fetch_ths_rank_flow():
    """ak.stock_fund_flow_individual，从全市场排名中取本股，返回 dict 或 None"""
    df = ak.stock_fund_flow_individual(symbol="即时")
    if df is None or df.empty:
        return None
    df.columns = [str(c).strip() for c in df.columns]
    code_col = next((c for c in df.columns if "代码" in c), None)
    if code_col is None:
        return None
    row = df[df[code_col].astype(str).str.contains(STOCK_CODE)]
    if row.empty:
        return None
    r = row.iloc[0]

    def get(kw):
        for c in df.columns:
            if kw in c:
                return r[c]
        return None

    # 净额可能是 "亿"/"万" 字符串
    net_str = str(get("净额") or "0")
    net_val = parse_cn_amount(net_str)
    return {
        "source": "ths_rank",
        "trade_date": TODAY_STR,
        "main_net": net_val,             # 总净额作为主力净流入近似
        "super_large_net": None,
        "large_net": None,
        "medium_net": None,
        "small_net": None,
        "total_net": net_val,
        "signal": "买入" if net_val > 0 else ("卖出" if net_val < 0 else "中性"),
    }


def parse_cn_amount(s):
    """解析 '34.03亿' / '-6.56亿' / '1234.5万' 为元"""
    if not s:
        return 0.0
    s = str(s).strip().replace(",", "")
    m = re.match(r"^([-+]?\d+\.?\d*)\s*(亿|万)?$", s)
    if not m:
        try:
            return float(s)
        except Exception:
            return 0.0
    val = float(m.group(1))
    unit = m.group(2)
    if unit == "亿":
        val *= 1e8
    elif unit == "万":
        val *= 1e4
    return val


# ============== 行情佐证 ==============
def fetch_quote():
    """新浪实时行情"""
    try:
        url = f"https://hq.sinajs.cn/list={MARKET}{STOCK_CODE}"
        r = requests.get(url, headers={"Referer": "https://finance.sina.com.cn/", "User-Agent": UA}, timeout=10)
        r.encoding = "gbk"
        m = re.search(r'"([^"]+)"', r.text)
        if not m:
            return None
        parts = m.group(1).split(",")
        if len(parts) < 4:
            return None
        # 0:名称 1:今开 2:昨收 3:最新 4:高 5:低
        price = to_float(parts[3])
        prev_close = to_float(parts[2])
        change_pct = ((price - prev_close) / prev_close * 100) if prev_close else 0.0
        return {"price": price, "change_pct": round(change_pct, 2)}
    except Exception as e:
        print(f"[WARN] 获取新浪行情失败: {e}")
        return None


# ============== 状态对比 ==============
def has_changed(prev, curr):
    if prev is None:
        return True
    if prev.get("trade_date") != curr.get("trade_date"):
        return True
    # 同一交易日，比较关键数值
    for k in ("main_net", "large_net", "signal"):
        if k == "signal":
            if prev.get(k) != curr.get(k):
                return True
        else:
            if abs(to_float(prev.get(k, 0)) - to_float(curr.get(k, 0))) > 1e-6:
                return True
    return False


# ============== 飞书卡片 ==============
def build_card(data, quote):
    signal = data["signal"]
    if signal == "买入":
        color, signal_text = "green", "🟢 主力买入"
    elif signal == "卖出":
        color, signal_text = "red", "🔴 主力卖出"
    else:
        color, signal_text = "grey", "⚪ 主力中性"

    main_dir = "↑ 买入" if data["main_net"] > 0 else ("↓ 卖出" if data["main_net"] < 0 else "— 中性")

    def line_net(label, val):
        if val is None:
            return f"**{label}**：N/A（数据源未单独提供）"
        return f"**{label}**：{fmt_amount(val)}"

    lines = [
        f"**交易日期**：{data['trade_date']}",
    ]
    if quote:
        lines.append(f"**最新价**：{quote['price']} 元  涨跌幅：{quote['change_pct']}%")
    elif data.get("close_price"):
        lines.append(f"**收盘价**：{data['close_price']} 元  涨跌幅：{data.get('change_pct','')}")
    lines.append("---")
    lines.append(f"**主力净流入**：{fmt_amount(data['main_net'])}  ({main_dir})")
    lines.append(line_net("超大单净流入", data.get("super_large_net")))
    lines.append(line_net("大单净流入", data.get("large_net")))
    lines.append(line_net("中单净流入", data.get("medium_net")))
    lines.append(line_net("小单净流入", data.get("small_net")))
    if data.get("total_net") is not None:
        lines.append(f"**资金净流入(总)**：{fmt_amount(data['total_net'])}")
    lines.append("---")
    lines.append(f"**主力信号结论**：{signal_text}")
    lines.append(f"\n数据来源：{data.get('source','未知')}  |  推送时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

    content = "\n".join(lines)
    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text",
                      "content": f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {data['trade_date']}"},
            "template": color,
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": content}},
        ],
    }
    return {"msg_type": "interactive", "card": card}


def push_feishu(payload, retry=1):
    last_err = None
    for attempt in range(retry + 1):
        try:
            resp = requests.post(
                FEISHU_WEBHOOK, json=payload,
                headers={"Content-Type": "application/json"}, timeout=10,
            )
            if resp.status_code == 200:
                rj = resp.json()
                if rj.get("code", 0) == 0 or rj.get("StatusCode", 0) == 0:
                    print("[INFO] 飞书推送成功")
                    return True
                print(f"[WARN] 飞书返回非0: {rj}")
                last_err = str(rj)
            else:
                print(f"[WARN] 飞书HTTP状态码: {resp.status_code}, body: {resp.text[:200]}")
                last_err = f"HTTP {resp.status_code}"
        except Exception as e:
            print(f"[WARN] 飞书推送异常(第{attempt+1}次): {e}")
            last_err = str(e)
    print(f"[ERROR] 飞书推送最终失败: {last_err}")
    return False


# ============== 主流程 ==============
def collect_fund_flow():
    """按优先级尝试各数据源，返回 (data, source_name) 或 (None, reason)"""
    # 1. 东方财富（标准 4 档）
    try:
        print("[INFO] 尝试数据源1: 东方财富 ak.stock_individual_fund_flow ...")
        d = fetch_em_fund_flow()
        if d:
            print(f"[INFO] 东方财富取数成功: 日期={d['trade_date']} 主力净流入={fmt_amount(d['main_net'])}")
            return d
    except Exception as e:
        print(f"[WARN] 东方财富数据源失败: {e}")

    # 2. 同花顺个股资金流向页面（3 档）
    try:
        print("[INFO] 尝试数据源2: 同花顺个股资金流向页面 ...")
        d = fetch_ths_fund_flow()
        if d:
            print(f"[INFO] 同花顺页面取数成功: 日期={d['trade_date']} 主力(大单)净流入={fmt_amount(d['main_net'])}")
            return d
    except Exception as e:
        print(f"[WARN] 同花顺页面数据源失败: {e}")
        traceback.print_exc()

    # 3. 同花顺排名（兜底）
    try:
        print("[INFO] 尝试数据源3: 同花顺排名 ak.stock_fund_flow_individual ...")
        d = fetch_ths_rank_flow()
        if d:
            print(f"[INFO] 同花顺排名取数成功: 总净额={fmt_amount(d['main_net'])}")
            return d
    except Exception as e:
        print(f"[WARN] 同花顺排名数据源失败: {e}")
        traceback.print_exc()

    return None


def main():
    print(f"=== {STOCK_NAME}({STOCK_CODE}) 资金流向监控 - 运行时间 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} ===")

    # 1. 采集数据
    data = collect_fund_flow()
    if data is None:
        print("[结果] 所有数据源均取数失败（可能为非交易日或网络异常），静默跳过。")
        return

    # 2. 非交易日判断：最新数据日期不是今天，则静默跳过
    if data["trade_date"] != TODAY_STR:
        print(f"[结果] 最新交易日为 {data['trade_date']}，非今日({TODAY_STR})交易数据，静默跳过。")
        return

    # 3. 行情佐证
    quote = fetch_quote()

    # 4. 状态对比
    prev = load_state()
    if not has_changed(prev, data):
        print(f"[结果] 同一交易日({data['trade_date']})且关键数值未变化，静默跳过，不推送。")
        return

    print(f"[INFO] 检测到变化（或首次运行），准备推送。")
    print(f"       本次: 来源={data.get('source')} 交易日={data['trade_date']} "
          f"主力净流入={fmt_amount(data['main_net'])} 信号={data['signal']}")
    if prev:
        print(f"       上次: 交易日={prev.get('trade_date')} "
              f"主力净流入={fmt_amount(prev.get('main_net',0))} 信号={prev.get('signal')}")

    # 5. 推送飞书
    payload = build_card(data, quote)
    ok = push_feishu(payload, retry=1)

    # 6. 推送成功后更新状态
    if ok:
        save_state(data)
        print("[结果] 已推送到飞书并更新状态。")
    else:
        print("[结果] 飞书推送失败，未更新状态，下次运行将重试。")


if __name__ == "__main__":
    main()
