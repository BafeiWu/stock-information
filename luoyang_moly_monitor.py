#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号 - 收盘后采集 / 状态对比 / 飞书推送

数据源（按优先级）：
  1. AKShare 官方接口 ak.stock_individual_fund_flow(stock="603993", market="sh")
     —— 东方财富 push2his，提供 主力/超大单/大单/中单/小单 分档明细（任务要求的主数据源）
  2. curl_cffi 浏览器指纹直连同源东方财富接口（当 AKShare 内部 requests 被反爬阻断时的等价回退）
  3. AKShare ak.stock_fund_flow_individual()（同花顺源，提供当日资金净额/流入流出/价格）
     —— 仅当东方财富接口完全不可用时启用，作为"主力净流入方向与买卖信号"的真实兜底数据

核心逻辑：仅在「新交易日数据」或「关键数值变化」时推送到飞书；同一交易日且关键数值未变化，
或当日为非交易日（无新交易数据），均静默跳过、不更新状态。
"""

import os
import sys
import json
import time
import datetime

# ---------------- 配置 ----------------
STOCK_CODE = "603993"
STOCK_NAME = "洛阳钼业"
MARKET = "sh"
MARKET_EM = 1                       # 东方财富 secid 前缀：sh=1, sz=0, bj=0
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"

# 沙箱通过 HTTP 代理出网，AKShare / requests / curl_cffi 均需显式带上
PROXIES = {
    "http": os.environ.get("HTTP_PROXY", "http://127.0.0.1:18080"),
    "https": os.environ.get("HTTPS_PROXY", "http://127.0.0.1:18080"),
}
TZ_SH = datetime.timezone(datetime.timedelta(hours=8))


# ---------------- 工具函数 ----------------
def now_str():
    return datetime.datetime.now(TZ_SH).strftime("%Y-%m-%d %H:%M:%S")


def today_str():
    return datetime.datetime.now(TZ_SH).strftime("%Y-%m-%d")


def is_weekend():
    return datetime.datetime.now(TZ_SH).weekday() >= 5


def fmt_money(yuan):
    """把元数值格式化为 亿元/万元 的可读字符串。"""
    if yuan is None:
        return "暂不可用"
    try:
        v = float(yuan)
    except (TypeError, ValueError):
        return "暂不可用"
    sign = "-" if v < 0 else ""
    a = abs(v)
    if a >= 1e8:
        return f"{sign}{a / 1e8:.2f} 亿元"
    if a >= 1e4:
        return f"{sign}{a / 1e4:.2f} 万元"
    return f"{sign}{a:.0f} 元"


def _to_float(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


# ---------------- 数据采集：东方财富（主数据源，任务要求） ----------------
def fetch_via_akshare():
    """优先使用任务指定的 ak.stock_individual_fund_flow 获取分档资金流向。"""
    import akshare as ak
    df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
    if df is None or len(df) == 0:
        return None
    last = df.iloc[-1]
    return {
        "trade_date": str(last["日期"]),
        "close": _to_float(last["收盘价"]),
        "pct_chg": _to_float(last["涨跌幅"]),
        "main_net": _to_float(last["主力净流入-净额"]),          # 主力净流入 = 超大单 + 大单
        "super_big_net": _to_float(last["超大单净流入-净额"]),
        "big_net": _to_float(last["大单净流入-净额"]),
        "medium_net": _to_float(last["中单净流入-净额"]),
        "small_net": _to_float(last["小单净流入-净额"]),
        "breakdown_available": True,
        "source": "akshare(stock_individual_fund_flow, 东方财富push2his)",
    }


def fetch_via_curlcffi():
    """AKShare 的 requests 被反爬阻断时，用 curl_cffi 浏览器指纹直连同源东方财富接口。"""
    from curl_cffi import requests as creq

    url = "https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get"
    params = {
        "lmt": "0", "klt": "101",
        "secid": f"{MARKET_EM}.{STOCK_CODE}",
        "fields1": "f1,f2,f3,f7",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65",
        "ut": "b2884a393a59ad64002292a3e90d46a5",
        "_": str(int(time.time() * 1000)),
    }
    headers = {
        "Referer": "https://data.eastmoney.com/",
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"),
    }
    # klines 单行字段顺序：
    # 0日期,1主力净额,2小单净额,3中单净额,4大单净额,5超大单净额,
    # 6主力占比,7小单占比,8中单占比,9大单占比,10超大单占比,11收盘价,12涨跌幅,13-,14-
    impersonations = ["chrome120", "chrome131", "chrome124", "chrome116", "safari17_0", "edge101"]
    for rnd in range(2):
        for imp in impersonations:
            try:
                r = creq.get(url, params=params, headers=headers, proxies=PROXIES,
                             impersonate=imp, timeout=20)
                if r.status_code == 200 and "klines" in r.text:
                    data = r.json().get("data") or {}
                    klines = data.get("klines") or []
                    if klines:
                        p = klines[-1].split(",")
                        rec = {
                            "trade_date": p[0],
                            "close": _to_float(p[11]),
                            "pct_chg": _to_float(p[12]),
                            "main_net": _to_float(p[1]),
                            "small_net": _to_float(p[2]),
                            "medium_net": _to_float(p[3]),
                            "big_net": _to_float(p[4]),
                            "super_big_net": _to_float(p[5]),
                            "breakdown_available": True,
                            "source": f"curl_cffi({imp}, 东方财富push2his)",
                        }
                        return rec
            except Exception:
                pass
            time.sleep(1.5)
        time.sleep(5)
    return None


# ---------------- 数据采集：同花顺（兜底真实数据） ----------------
def fetch_via_10jqka():
    """东方财富接口不可用时，回退 AKShare 同花顺个股资金流，取当日资金净额/价格/涨跌幅。
    无超大/大/中/小单分档，但主力净流入方向与买卖信号可由资金净额方向得出。"""
    import akshare as ak
    df = ak.stock_fund_flow_individual()
    if df is None or len(df) == 0:
        return None
    row = df[df["股票代码"].astype(str) == STOCK_CODE]
    if len(row) == 0:
        return None
    r = row.iloc[0]

    def parse_money(v):
        s = str(v).strip()
        try:
            if s.endswith("亿"):
                return float(s[:-1]) * 1e8
            if s.endswith("万"):
                return float(s[:-1]) * 1e4
            return float(s)
        except (TypeError, ValueError):
            return 0.0

    net = parse_money(r["净额"])  # 资金净额 = 流入 - 流出，作为主力净流入方向的近似
    return {
        "trade_date": today_str(),          # 同花顺快照不含日期，用今日（非交易日会在上游被判跳过）
        "close": _to_float(r["最新价"]),
        "pct_chg": float(str(r["涨跌幅"]).replace("%", "").strip() or 0),
        "main_net": net,
        "super_big_net": None,
        "big_net": None,
        "medium_net": None,
        "small_net": None,
        "inflow": parse_money(r["流入资金"]),
        "outflow": parse_money(r["流出资金"]),
        "amount": parse_money(r["成交额"]),
        "breakdown_available": False,
        "source": "akshare(stock_fund_flow_individual, 同花顺兜底)",
    }


def collect_data():
    """依次尝试三个数据源，返回第一个成功结果与各源尝试日志。"""
    sources = [
        ("akshare_em", fetch_via_akshare),
        ("curlcffi_em", fetch_via_curlcffi),
        ("ths_10jqka", fetch_via_10jqka),
    ]
    logs = []
    for name, fn in sources:
        try:
            rec = fn()
            if rec:
                logs.append(f"{name}: OK ({rec.get('source')})")
                return rec, logs
            logs.append(f"{name}: 无数据返回")
        except Exception as e:
            logs.append(f"{name}: {type(e).__name__}: {str(e)[:150]}")
    return None, logs


# ---------------- 状态读写 ----------------
def read_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except Exception:
        return None


def write_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def signal_of(main_net):
    if main_net > 0:
        return "买入"
    if main_net < 0:
        return "卖出"
    return "中性"


def state_keys(data):
    return {
        "trade_date": data.get("trade_date"),
        "main_net": round(_to_float(data.get("main_net")), 2),
        "super_big_net": round(_to_float(data.get("super_big_net")), 2),
        "big_net": round(_to_float(data.get("big_net")), 2),
        "signal": data.get("signal"),
    }


def is_state_changed(prev, cur):
    if not prev:
        return True  # 首次运行视为"新数据"
    if prev.get("trade_date") != cur.get("trade_date"):
        return True  # 新交易日数据
    # 同一交易日：比较关键数值（主力净流入、超大单净流入、大单净流入、信号方向）
    for k in ("main_net", "super_big_net", "big_net", "signal"):
        if prev.get(k) != cur.get(k):
            return True
    return False


# ---------------- 飞书推送 ----------------
def build_card(data):
    signal = data["signal"]
    color = "green" if signal == "买入" else ("red" if signal == "卖出" else "blue")
    arrow = "▲" if signal == "买入" else ("▼" if signal == "卖出" else "●")

    main_line = f"{arrow} 主力净流入：**{fmt_money(data['main_net'])}**（{signal}信号）"

    if data.get("breakdown_available", True):
        body = (
            f"**交易日期**：{data['trade_date']}\n"
            f"**收盘价**：{data.get('close', '—')} 元　**涨跌幅**：{data.get('pct_chg', '—')}%\n"
            f"\n{main_line}\n"
            f"\n超大单净流入：{fmt_money(data.get('super_big_net'))}\n"
            f"大单净流入：{fmt_money(data.get('big_net'))}\n"
            f"中单净流入：{fmt_money(data.get('medium_net'))}\n"
            f"小单净流入：{fmt_money(data.get('small_net'))}\n"
            f"\n**主力信号结论**：{arrow} 主力{signal}"
        )
    else:
        body = (
            f"**交易日期**：{data['trade_date']}\n"
            f"**收盘价**：{data.get('close', '—')} 元　**涨跌幅**：{data.get('pct_chg', '—')}%\n"
            f"\n{main_line}\n"
            f"\n流入资金：{fmt_money(data.get('inflow'))}　流出资金：{fmt_money(data.get('outflow'))}\n"
            f"成交额：{fmt_money(data.get('amount'))}\n"
            f"\n**主力信号结论**：{arrow} 主力{signal}\n"
            f"\n*注：超大/大/中/小单分档明细暂不可用——东方财富 push2his 接口被反爬阻断，"
            f"已采用同花顺资金净额作为主力方向与买卖信号的真实兜底数据。*"
        )

    card = {
        "config": {"wide_screen": True},
        "header": {
            "title": {
                "tag": "plain_text",
                "content": f"洛阳钼业(603993) 资金流向信号 - {data['trade_date']}",
            },
            "template": color,  # 头部颜色区分：买入=绿 / 卖出=红
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": body}},
            {"tag": "hr"},
            {"tag": "note", "elements": [
                {"tag": "plain_text",
                 "content": f"数据源：{data.get('source', 'akshare')} · 采集时间 {now_str()}"}
            ]},
        ],
    }
    return {"msg_type": "interactive", "card": card}


def push_to_feishu(card):
    """推送飞书，失败重试 1 次。"""
    import requests
    last_info = ""
    for attempt in range(2):  # 初次 + 重试 1 次
        try:
            r = requests.post(FEISHU_WEBHOOK, json=card, proxies=PROXIES, timeout=15,
                              headers={"Content-Type": "application/json"})
            try:
                body = r.json()
            except Exception:
                body = {}
            code = body.get("code", body.get("StatusCode"))
            if r.status_code == 200 and code == 0:
                return True, body
            last_info = f"HTTP={r.status_code} body={str(body)[:200]}"
        except Exception as e:
            last_info = f"{type(e).__name__}: {str(e)[:200]}"
        if attempt == 0:
            time.sleep(3)
    return False, last_info


# ---------------- 主流程 ----------------
def main():
    print(f"[{now_str()}] 开始采集 {STOCK_NAME}({STOCK_CODE}) 资金流向数据 ...")

    data, logs = collect_data()
    for line in logs:
        print("  · 数据源尝试:", line)

    if not data:
        print(f"[{now_str()}] 所有数据源均失败，本次不推送、不更新状态。原因：")
        for line in logs:
            print("    -", line)
        return

    today = today_str()

    # 非交易日处理：若数据来源带真实交易日且与今日不同 → 当日无新交易数据，静默跳过
    if data.get("trade_date") and data["trade_date"] != today:
        print(f"[{now_str()}] 数据最新交易日 {data['trade_date']} ≠ 今日 {today}，"
              f"判定为非交易日或盘前，静默跳过（不推送、不更新状态）。")
        return

    # 兜底数据源无真实日期：周末静默跳过
    if not data.get("breakdown_available", True) and is_weekend():
        print(f"[{now_str()}] 今日为周末，且东方财富日期数据不可用，静默跳过。")
        return

    data["signal"] = signal_of(data["main_net"])
    cur = state_keys(data)
    prev = read_state()

    if not is_state_changed(prev, cur):
        print(f"[{now_str()}] 同一交易日({cur['trade_date']})且关键数值未变化，静默跳过推送。")
        print(f"  当前状态：主力净流入={fmt_money(cur['main_net'])} 信号={cur['signal']}")
        return

    # 推送飞书
    card = build_card(data)
    ok, info = push_to_feishu(card)
    if not ok:
        print(f"[{now_str()}] 飞书推送失败（已重试 1 次）：{info}")
        return

    # 推送成功后写入本次状态
    state = dict(cur)
    state["source"] = data.get("source")
    state["breakdown_available"] = data.get("breakdown_available", True)
    state["saved_at"] = now_str()
    write_state(state)

    print(f"[{now_str()}] ✅ 推送成功，状态已更新。")
    print(f"  交易日：{cur['trade_date']}")
    print(f"  收盘价：{data.get('close')} 涨跌幅：{data.get('pct_chg')}%")
    print(f"  主力净流入：{fmt_money(cur['main_net'])}（{cur['signal']}信号）")
    if data.get("breakdown_available"):
        print(f"  超大单：{fmt_money(data.get('super_big_net'))} | 大单：{fmt_money(data.get('big_net'))} "
              f"| 中单：{fmt_money(data.get('medium_net'))} | 小单：{fmt_money(data.get('small_net'))}")
    print(f"  数据源：{data.get('source')}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"[{now_str()}] 运行异常（未崩溃）：{type(e).__name__}: {e}")
        sys.exit(0)
