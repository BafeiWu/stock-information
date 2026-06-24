#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号监控
- 每个交易日收盘后采集资金流向数据
- 与上次状态对比，有变化才推送到飞书机器人
- 非交易日或无变化则静默跳过

数据来源（按优先级）：
1. AKShare ak.stock_individual_fund_flow (东方财富 push2his.eastmoney.com)
2. 同花顺资金流向页面 (stockpage.10jqka.com.cn) 兜底
"""

import json
import os
import re
import datetime
import traceback

import requests

# ---------------- 配置 ----------------
STOCK_CODE = "603993"
STOCK_MARKET = "sh"
STOCK_NAME = "洛阳钼业"

STATE_FILE = "/workspace/luoyang_moly_state.json"

FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


# ---------------- 工具函数 ----------------
def fmt_money(value):
    """将金额（元）格式化为可读字符串（万元/亿元）。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "N/A"
    if abs(v) >= 1e8:
        return f"{v / 1e8:.4f} 亿元"
    elif abs(v) >= 1e4:
        return f"{v / 1e4:.4f} 万元"
    else:
        return f"{v:.2f} 元"


def fmt_wan(value):
    """将万元数值格式化展示。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "N/A"
    if abs(v) >= 1e4:
        return f"{v / 1e4:.4f} 亿元"
    return f"{v:.2f} 万元"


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


# ---------------- 数据采集：东方财富 (AKShare) ----------------
def fetch_fund_flow_em():
    """使用 AKShare 获取个股资金流向（东方财富），返回最新一日数据 dict 或 None。"""
    import akshare as ak
    df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=STOCK_MARKET)
    if df is None or df.empty:
        return None

    cols = list(df.columns)
    print(f"[INFO] 东方财富资金流向列名: {cols}")
    latest = df.iloc[-1]

    def get_col(*candidates):
        for c in candidates:
            for real in cols:
                if c in real:
                    return latest[real]
        return None

    trade_date = str(get_col("日期", "date"))
    main_net = get_col("主力净流入-净额", "主力净流入")
    super_large_net = get_col("超大单净流入-净额", "超大单净流入")
    large_net = get_col("大单净流入-净额", "大单净流入")
    medium_net = get_col("中单净流入-净额", "中单净流入")
    small_net = get_col("小单净流入-净额", "小单净流入")
    close_price = get_col("收盘价", "收盘")
    pct_change = get_col("涨跌幅")

    def to_float(x):
        try:
            return float(x) if x is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    main_net_val = to_float(main_net)
    signal = "买入" if main_net_val > 0 else ("卖出" if main_net_val < 0 else "持平")

    return {
        "trade_date": trade_date,
        "main_net": main_net_val,
        "super_large_net": to_float(super_large_net),
        "large_net": to_float(large_net),
        "medium_net": to_float(medium_net),
        "small_net": to_float(small_net),
        "close_price": to_float(close_price),
        "pct_change": to_float(pct_change),
        "signal": signal,
        "source": "东方财富(AKShare)",
        "unit": "元",
    }


# ---------------- 数据采集：同花顺兜底 ----------------
def fetch_fund_flow_ths():
    """从同花顺资金流向页面抓取最新交易日数据，返回 dict 或 None。
    同花顺将 超大单+大单 合并为 '大单(主力)'，故 super_large_net/large_net 置 None。
    金额单位：万元。
    """
    url = f"https://stockpage.10jqka.com.cn/{STOCK_CODE}/funds/"
    headers = {"User-Agent": UA}
    resp = requests.get(url, headers=headers, timeout=15)
    resp.encoding = "utf-8"
    if resp.status_code != 200:
        print(f"[WARN] 同花顺页面返回 HTTP {resp.status_code}")
        return None

    from bs4 import BeautifulSoup
    soup = BeautifulSoup(resp.text, "html.parser")
    tables = soup.find_all("table")
    if not tables:
        print("[WARN] 同花顺页面未找到表格")
        return None

    # 找到含有 '日期' 和 '大单' 表头的表格
    target = None
    for t in tables:
        head_text = t.get_text()
        if "日期" in head_text and "大单" in head_text and "收盘价" in head_text:
            target = t
            break
    if target is None:
        print("[WARN] 同花顺页面未找到资金流向表格")
        return None

    rows = target.find_all("tr")
    # 解析表头
    header_cells = [c.get_text(strip=True) for c in rows[0].find_all(["th", "td"])]
    print(f"[INFO] 同花顺表头: {header_cells}")

    # 数据行：第一行数据为最新交易日
    data_rows = [r for r in rows[1:] if r.find_all("td")]
    if not data_rows:
        print("[WARN] 同花顺表格无数据行")
        return None

    cells = [c.get_text(strip=True) for c in data_rows[0].find_all("td")]
    print(f"[INFO] 同花顺最新行: {cells}")

    # 列顺序: 日期 | 收盘价 | 涨跌幅 | 资金净流入 | 5日主力净额 | 大单(主力)净额 | 大单(主力)净占比 | 中单净额 | 中单净占比 | 小单净额 | 小单净占比
    def parse_num(s):
        if s is None:
            return None
        s = s.replace("%", "").replace(",", "").replace("+", "").strip()
        if s in ("", "-", "--"):
            return None
        try:
            return float(s)
        except ValueError:
            return None

    def parse_date(s):
        s = s.strip()
        # 20260624 -> 2026-06-24
        if re.match(r"^\d{8}$", s):
            return f"{s[0:4]}-{s[4:6]}-{s[6:8]}"
        return s

    trade_date = parse_date(cells[0]) if len(cells) > 0 else ""
    close_price = parse_num(cells[1]) if len(cells) > 1 else None
    pct_change = parse_num(cells[2]) if len(cells) > 2 else None
    total_net = parse_num(cells[3]) if len(cells) > 3 else None  # 资金净流入(万元)
    # cells[4] = 5日主力净额(万元)
    main_net_wan = parse_num(cells[5]) if len(cells) > 5 else None  # 大单(主力)净额(万元)
    # cells[6] = 大单(主力)净占比
    medium_net_wan = parse_num(cells[7]) if len(cells) > 7 else None  # 中单净额(万元)
    small_net_wan = parse_num(cells[9]) if len(cells) > 9 else None  # 小单净额(万元)

    if main_net_wan is None:
        print("[WARN] 同花顺数据解析失败：主力净额为空")
        return None

    # 换算为元
    main_net = main_net_wan * 1e4
    medium_net = (medium_net_wan or 0) * 1e4
    small_net = (small_net_wan or 0) * 1e4
    total_net_yuan = (total_net or 0) * 1e4

    signal = "买入" if main_net > 0 else ("卖出" if main_net < 0 else "持平")

    return {
        "trade_date": trade_date,
        "main_net": main_net,
        "super_large_net": None,  # 同花顺未单独提供
        "large_net": None,        # 同花顺未单独提供
        "medium_net": medium_net,
        "small_net": small_net,
        "total_net": total_net_yuan,
        "close_price": close_price or 0.0,
        "pct_change": pct_change or 0.0,
        "signal": signal,
        "source": "同花顺(10jqka)",
        "unit": "元",
        # 保留万元原值便于展示
        "main_net_wan": main_net_wan,
        "medium_net_wan": medium_net_wan,
        "small_net_wan": small_net_wan,
        "total_net_wan": total_net,
    }


def fetch_fund_flow():
    """优先东方财富，失败则兜底同花顺。"""
    try:
        print("[INFO] 尝试东方财富 AKShare 接口...")
        data = fetch_fund_flow_em()
        if data:
            print(f"[INFO] 东方财富接口成功")
            return data
    except Exception as e:
        print(f"[WARN] 东方财富接口失败: {e}")

    try:
        print("[INFO] 兜底：尝试同花顺资金流向页面...")
        data = fetch_fund_flow_ths()
        if data:
            print(f"[INFO] 同花顺接口成功")
            return data
    except Exception as e:
        print(f"[WARN] 同花顺接口失败: {e}")
        traceback.print_exc()

    return None


# ---------------- 行情佐证 ----------------
def fetch_spot():
    """获取最新行情佐证（东方财富，失败则忽略）。"""
    try:
        import akshare as ak
        df = ak.stock_zh_a_spot_em()
        if df is None or df.empty:
            return None
        row = df[df["代码"] == STOCK_CODE]
        if row.empty:
            return None
        r = row.iloc[0]
        return {
            "name": str(r.get("名称", "")),
            "price": float(r.get("最新价", 0) or 0),
            "pct_change": float(r.get("涨跌幅", 0) or 0),
        }
    except Exception as e:
        print(f"[WARN] 获取最新行情失败(将跳过佐证): {e}")
        return None


# ---------------- 状态对比 ----------------
def has_changed(new_state, old_state):
    """判断关键数据是否发生变化。"""
    if old_state is None:
        return True  # 首次运行
    if new_state["trade_date"] != old_state.get("trade_date"):
        return True  # 新交易日
    # 同一交易日，比较关键数值与信号方向
    for field in ["main_net", "super_large_net", "large_net", "medium_net", "small_net", "signal"]:
        nv = new_state.get(field)
        ov = old_state.get(field)
        if field == "signal":
            if nv != ov:
                return True
        else:
            if nv is None or ov is None:
                if nv != ov:
                    return True
            elif abs(float(nv) - float(ov)) > 1e-6:
                return True
    return False


# ---------------- 飞书推送 ----------------
def build_card(new_state, spot):
    trade_date = new_state["trade_date"]
    signal = new_state["signal"]
    main_net = new_state["main_net"]
    source = new_state.get("source", "")
    unit = new_state.get("unit", "元")
    is_wan_source = "main_net_wan" in new_state  # 同花顺来源

    if signal == "买入":
        signal_color = "green"
        signal_emoji = "🟢"
    elif signal == "卖出":
        signal_color = "red"
        signal_emoji = "🔴"
    else:
        signal_color = "grey"
        signal_emoji = "⚪"

    title = f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {trade_date}"

    def show_money(field, wan_field=None):
        if is_wan_source and wan_field and new_state.get(wan_field) is not None:
            return fmt_wan(new_state.get(wan_field))
        v = new_state.get(field)
        return fmt_money(v) if v is not None else "N/A"

    lines = []
    lines.append(f"**交易日期：** {trade_date}")
    if spot:
        lines.append(f"**最新价：** {spot['price']}  涨跌幅：{spot['pct_change']}%")
    elif new_state.get("close_price"):
        lines.append(f"**收盘价：** {new_state['close_price']}  涨跌幅：{new_state.get('pct_change', 0)}%")

    lines.append("")
    lines.append(f"**主力净流入：** {show_money('main_net','main_net_wan')}  {signal_emoji} 主力{signal}")

    if is_wan_source:
        lines.append(f"**超大单净流入：** 同花顺未单独披露（含于主力）")
        lines.append(f"**大单净流入：** 同花顺未单独披露（含于主力）")
    else:
        lines.append(f"**超大单净流入：** {show_money('super_large_net')}")
        lines.append(f"**大单净流入：** {show_money('large_net')}")

    lines.append(f"**中单净流入：** {show_money('medium_net','medium_net_wan')}")
    lines.append(f"**小单净流入：** {show_money('small_net','small_net_wan')}")
    if new_state.get("total_net_wan") is not None:
        lines.append(f"**资金净流入(合计)：** {fmt_wan(new_state.get('total_net_wan'))}")
    lines.append("")
    lines.append(f"**信号结论：** <font color='{signal_color}'>主力{signal}</font>")
    lines.append(f"**数据来源：** {source}")

    content = "\n".join(lines)

    card = {
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": signal_color,
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": content}},
            {"tag": "hr"},
            {"tag": "note", "elements": [
                {"tag": "plain_text",
                 "content": f"采集时间：{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"}
            ]},
        ],
    }
    return {"msg_type": "interactive", "card": card}


def push_to_feishu(payload, retry=1):
    """推送消息到飞书，失败重试 1 次。"""
    attempts = 0
    last_err = None
    while attempts <= retry:
        try:
            resp = requests.post(
                FEISHU_WEBHOOK,
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=10,
            )
            if resp.status_code == 200:
                data = resp.json()
                if data.get("code", 0) == 0 or data.get("StatusCode", 0) == 0:
                    return True, "ok"
                else:
                    last_err = f"飞书返回错误: {data}"
            else:
                last_err = f"HTTP {resp.status_code}: {resp.text}"
        except Exception as e:
            last_err = str(e)
        attempts += 1
        if attempts <= retry:
            print(f"[WARN] 推送失败，重试中... ({last_err})")
    return False, last_err


# ---------------- 主流程 ----------------
def main():
    print(f"[INFO] 开始采集 {STOCK_NAME}({STOCK_CODE}) 资金流向，时间：{datetime.datetime.now()}")

    # 1. 采集资金流向
    new_state = fetch_fund_flow()
    if new_state is None:
        print("[RESULT] 未获取到资金流向数据（可能为非交易日或接口异常），静默跳过。")
        return

    print(f"[INFO] 采集到数据：交易日={new_state['trade_date']} 来源={new_state.get('source')} "
          f"主力净流入={fmt_money(new_state['main_net'])} 信号={new_state['signal']}")

    # 2. 非交易日判断：若今天是周末且最新数据日期早于今天，则跳过
    today = datetime.date.today()
    try:
        trade_date_obj = datetime.datetime.strptime(new_state["trade_date"], "%Y-%m-%d").date()
    except Exception:
        trade_date_obj = None

    if trade_date_obj and today.weekday() >= 5 and trade_date_obj < today:
        print(f"[RESULT] 今日为非交易日（周末），最新数据日期 {new_state['trade_date']}，静默跳过。")
        return

    # 3. 读取上次状态
    old_state = load_state()

    # 4. 对比
    if not has_changed(new_state, old_state):
        print(f"[RESULT] 同一交易日 {new_state['trade_date']} 且关键数据未变化，静默跳过推送。")
        return

    # 5. 获取行情佐证
    spot = fetch_spot()

    # 6. 推送飞书
    payload = build_card(new_state, spot)
    ok, msg = push_to_feishu(payload, retry=1)
    if ok:
        print(f"[RESULT] 推送成功！信号：主力{new_state['signal']}，主力净流入={fmt_money(new_state['main_net'])}，来源={new_state.get('source')}")
        # 7. 推送成功后更新状态
        save_state(new_state)
        print(f"[INFO] 状态已写入 {STATE_FILE}")
    else:
        print(f"[RESULT] 推送失败：{msg}，本次不更新状态。")


if __name__ == "__main__":
    main()
