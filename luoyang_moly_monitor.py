#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 每日大单流向 / 主力买卖信号采集 + 飞书推送

流程：
1. 优先调用任务指定接口 ak.stock_individual_fund_flow(stock="603993", market="sh")
   （依赖 push2his.eastmoney.com，部分沙箱出口代理会拦截该子域）。
2. 若主接口不可达，回退到可达数据源：
   - ak.stock_fund_flow_individual(symbol="即时")  (同花顺 data.10jqka.com.cn)
   - 腾讯实时行情 qt.gtimg.cn  （日期/最新价 佐证）
3. 非交易日（当日无新交易数据）静默跳过，不推送、不更新状态。
4. 与 /workspace/luoyang_moly_state.json 对比：同一交易日且关键值未变 -> 静默跳过；
   新交易日或关键值变化 -> 推送飞书交互卡片，推送成功后写回状态。
5. 飞书推送失败重试 1 次；网络/AKShare 异常 try/except 捕获不崩溃。
"""

import json
import os
import socket
import subprocess
import sys
import traceback
from datetime import datetime

# ---------- 依赖自检 ----------
def _ensure(pkg, mod=None):
    try:
        __import__(mod or pkg)
    except ImportError:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", pkg])


_ensure("akshare")
_ensure("requests")
import akshare as ak  # noqa: E402
import requests  # noqa: E402

# 防止 akshare 内部 requests.get（未设 timeout）在网络被代理拦截时长时间挂起
socket.setdefaulttimeout(25)

# ---------- 配置 ----------
STOCK_CODE = "603993"
MARKET = "sh"
STATE_FILE = "/workspace/luoyang_moly_state.json"
WEBHOOK_URL = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"
TENCENT_Q = "https://qt.gtimg.cn/q=sh603993"
TODAY = datetime.now().strftime("%Y-%m-%d")


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


# ---------- 工具 ----------
def parse_money(s):
    """'22.70亿' -> 2270000000.0 ; '-4.64亿' -> -464000000.0 ; '50.04亿' -> ... ; 纯数字按元"""
    if s is None:
        return None
    s = str(s).strip().replace(",", "")
    if s in ("", "-", "--", "nan", "None"):
        return None
    try:
        if s.endswith("亿"):
            return float(s[:-1]) * 1e8
        if s.endswith("万"):
            return float(s[:-1]) * 1e4
        return float(s)
    except ValueError:
        return None


def fmt_yi(v):
    """元 -> 'X.XX亿'"""
    if v is None:
        return "N/A"
    return f"{v / 1e8:.2f}亿"


def to_float(x, default=None):
    try:
        if x is None or x == "":
            return default
        return float(str(x).replace("%", "").replace(",", "").strip())
    except (ValueError, TypeError):
        return default


# ---------- 数据采集 ----------
def fetch_primary():
    """任务指定接口：ak.stock_individual_fund_flow，返回分档明细。在不可达时抛异常。"""
    df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
    if df is None or len(df) == 0:
        raise RuntimeError("stock_individual_fund_flow 返回空数据")
    last = df.iloc[-1].to_dict()
    cols = {c: c for c in df.columns}
    g = lambda *keys: next((last[k] for k in keys if k in last), None)  # noqa: E731

    trade_date = str(g("日期") or "")
    try:
        trade_date = datetime.strptime(trade_date, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        pass

    main_net = parse_money(g("主力净流入-净额"))
    super_net = parse_money(g("超大单净流入-净额"))
    large_net = parse_money(g("大单净流入-净额"))
    medium_net = parse_money(g("中单净流入-净额"))
    small_net = parse_money(g("小单净流入-净额"))
    close = to_float(g("收盘价"))
    pct = to_float(g("涨跌幅"))

    return {
        "source": "ak.stock_individual_fund_flow(东财push2his)",
        "trade_date": trade_date,
        "main_net": main_net,
        "super_large_net": super_net,
        "large_net": large_net,
        "medium_net": medium_net,
        "small_net": small_net,
        "close": close,
        "pct": pct,
        "turnover": None,
        "inflow": None,
        "outflow": None,
    }


def fetch_ths():
    """回退：同花顺 个股资金流(即时) + 腾讯实时行情 佐证日期/价格。"""
    df = ak.stock_fund_flow_individual(symbol="即时")
    if df is None or len(df) == 0:
        raise RuntimeError("stock_fund_flow_individual 返回空")
    code_col = "股票代码"
    row = df[df[code_col].astype(str) == STOCK_CODE]
    if row.empty:
        raise RuntimeError(f"同花顺资金流未找到 {STOCK_CODE}")
    r = row.iloc[0]

    inflow = parse_money(r.get("流入资金"))
    outflow = parse_money(r.get("流出资金"))
    net = parse_money(r.get("净额"))
    turnover = parse_money(r.get("成交额"))
    close = to_float(r.get("最新价"))
    pct = to_float(r.get("涨跌幅"))
    turnover_rate = to_float(r.get("换手率"))

    # 腾讯行情获取交易日 + 价格佐证
    tq = tencent_quote()
    trade_date = tq.get("date") if tq else None
    if not trade_date:
        trade_date = TODAY  # 兜底

    return {
        "source": "ak.stock_fund_flow_individual(同花顺)+腾讯行情",
        "trade_date": trade_date,
        "main_net": net,  # 资金净额，作为主力净流入代理指标
        "super_large_net": None,
        "large_net": None,
        "medium_net": None,
        "small_net": None,
        "close": close or (tq.get("price") if tq else None),
        "pct": pct,
        "turnover": turnover,
        "turnover_rate": turnover_rate,
        "inflow": inflow,
        "outflow": outflow,
        "tencent_date": tq.get("date") if tq else None,
    }


def tencent_quote():
    try:
        r = requests.get(
            TENCENT_Q, timeout=10,
            headers={"Referer": "https://gu.qq.com/", "User-Agent": "Mozilla/5.0"},
        )
        r.encoding = "gbk"
        line = r.text.strip()
        if "=" not in line:
            return None
        body = line.split("=", 1)[1].strip().strip(";").strip('"')
        f = body.split("~")
        price = to_float(f[3]) if len(f) > 3 else None
        pct = to_float(f[32]) if len(f) > 32 else None
        prev_close = to_float(f[4]) if len(f) > 4 else None
        # 时间戳字段：yyyymmddhhmmss
        ts = None
        for v in f:
            if len(str(v)) == 14 and str(v).isdigit():
                ts = str(v)
                break
        date_str = None
        if ts:
            date_str = f"{ts[0:4]}-{ts[4:6]}-{ts[6:8]}"
        return {"price": price, "pct": pct, "prev_close": prev_close, "date": date_str, "ts": ts}
    except Exception as e:
        log(f"腾讯行情获取失败: {e}")
        return None


# ---------- 状态 ----------
def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            log(f"读取状态文件失败({e})，视为无历史状态")
    return None


def save_state(st):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)


def is_trading_day(data):
    """当日是否有新交易数据：腾讯行情日期 == 今日。"""
    td = data.get("trade_date")
    if not td:
        return False
    return td == TODAY


# ---------- 飞书推送 ----------
def build_card(data):
    main_net = data.get("main_net")
    signal = "买入" if (main_net is not None and main_net > 0) else "卖出"
    arrow = "▲" if signal == "买入" else "▼"
    template = "green" if signal == "买入" else "red"  # 任务要求：买入绿色/卖出红色
    title = f"洛阳钼业(603993) 资金流向信号 - {data.get('trade_date', '')}"

    lines = []
    lines.append(f"**主力净流入：{fmt_yi(main_net)} {arrow} 主力{signal}**")

    detail_lines = ["**资金流向明细**"]
    if data.get("inflow") is not None:
        detail_lines.append(f"流入资金：{fmt_yi(data.get('inflow'))}")
    if data.get("outflow") is not None:
        detail_lines.append(f"流出资金：{fmt_yi(data.get('outflow'))}")
    detail_lines.append(f"净额：{fmt_yi(main_net)}")
    if data.get("turnover") is not None:
        detail_lines.append(f"成交额：{fmt_yi(data.get('turnover'))}")
    if data.get("turnover_rate") is not None:
        detail_lines.append(f"换手率：{data.get('turnover_rate'):.2f}%")
    lines.append("\n".join(detail_lines))

    quote_lines = ["**行情佐证**"]
    quote_lines.append(f"最新价：{data.get('close')} 元" if data.get("close") else "最新价：N/A")
    if data.get("pct") is not None:
        quote_lines.append(f"涨跌幅：{data.get('pct'):.2f}%")
    lines.append("\n".join(quote_lines))

    tier_lines = ["**分档资金（超大单/大单/中单/小单）**"]
    tier_lines.append(f"超大单净流入：{fmt_yi(data.get('super_large_net'))}")
    tier_lines.append(f"大单净流入：{fmt_yi(data.get('large_net'))}")
    tier_lines.append(f"中单净流入：{fmt_yi(data.get('medium_net'))}")
    tier_lines.append(f"小单净流入：{fmt_yi(data.get('small_net'))}")
    lines.append("\n".join(tier_lines))

    lines.append(f"**结论：主力{signal}**（主力净流入{'为正' if signal == '买入' else '为负'}）")

    note = f"数据来源：{data.get('source')}"
    if all(data.get(k) is None for k in ("super_large_net", "large_net", "medium_net", "small_net")):
        note += "。注：任务指定的 ak.stock_individual_fund_flow(东财 push2his.eastmoney.com) 在本运行环境出口代理被拦截，已自动回退到可达数据源；分档明细暂不可得，主力净流入以同花顺个股资金净额代理。"

    elements = [{"tag": "div", "text": {"tag": "lark_md", "content": ln}} for ln in lines]
    elements.append({"tag": "hr"})
    elements.append({
        "tag": "note",
        "elements": [{"tag": "plain_text", "content": note}],
    })

    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": template,
        },
        "elements": elements,
    }
    return {"msg_type": "interactive", "card": card}, signal


def send_feishu(payload, retry=1):
    last_err = None
    for attempt in range(retry + 1):
        try:
            r = requests.post(
                WEBHOOK_URL, json=payload, timeout=15,
                headers={"Content-Type": "application/json"},
            )
            try:
                resp = r.json()
            except Exception:
                resp = {"text": r.text[:200]}
            # 飞书成功返回 {"StatusCode":0} 或 {"code":0}
            code = resp.get("StatusCode", resp.get("code"))
            if r.status_code == 200 and code in (0, "0"):
                return True, resp
            last_err = f"http={r.status_code} resp={resp}"
        except Exception as e:
            last_err = repr(e)
        if attempt < retry:
            log(f"飞书推送失败({last_err})，重试 1 次...")
    return False, last_err


# ---------- 主流程 ----------
def main():
    log(f"开始采集 洛阳钼业({STOCK_CODE}) 资金流向，今日={TODAY}")

    # 1) 优先任务指定接口
    data = None
    primary_err = None
    try:
        data = fetch_primary()
        log(f"主接口成功：{data['source']} trade_date={data['trade_date']}")
    except Exception as e:
        primary_err = f"{type(e).__name__}: {e}"
        log(f"主接口 ak.stock_individual_fund_flow 不可达：{primary_err}")
        log("回退到可达数据源（同花顺 + 腾讯行情）...")

    # 2) 回退
    if data is None:
        try:
            data = fetch_ths()
            log(f"回退数据成功：{data['source']} trade_date={data['trade_date']} "
                f"main_net={data.get('main_net')}")
        except Exception as e:
            log(f"回退数据采集也失败：{type(e).__name__}: {e}")
            log("本次无任何可用交易数据，静默退出（不推送、不更新状态）。")
            log("---- 运行结束（跳过：数据采集失败）----")
            return

    # 3) 非交易日判断：腾讯行情日期 != 今日 => 当日无新交易数据
    if not is_trading_day(data):
        log(f"当日无新交易数据（trade_date={data.get('trade_date')} != 今日 {TODAY}），"
            f"非交易日，静默跳过（不推送、不更新状态）。")
        log("---- 运行结束（跳过：非交易日）----")
        return

    # 4) 状态对比
    old = load_state()
    new_state = {
        "trade_date": data.get("trade_date"),
        "source": data.get("source"),
        "main_net": data.get("main_net"),
        "super_large_net": data.get("super_large_net"),
        "large_net": data.get("large_net"),
        "medium_net": data.get("medium_net"),
        "small_net": data.get("small_net"),
        "signal": "买入" if (data.get("main_net") is not None and data.get("main_net") > 0) else "卖出",
        "close": data.get("close"),
        "pct": data.get("pct"),
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }

    changed = True
    reason = "首次运行/新交易日"
    if old:
        same_day = old.get("trade_date") == new_state["trade_date"]
        same_main = old.get("main_net") == new_state["main_net"]
        same_signal = old.get("signal") == new_state["signal"]
        if same_day and same_main and same_signal:
            changed = False
            reason = (f"同一交易日({new_state['trade_date']})且关键数值未变化"
                     f"(main_net={new_state['main_net']}, signal={new_state['signal']})")
        elif same_day:
            reason = (f"同一交易日({new_state['trade_date']})但关键数值变化"
                     f"(main_net {old.get('main_net')}->{new_state['main_net']})")
        else:
            reason = (f"新交易日({old.get('trade_date')}->{new_state['trade_date']})")

    if not changed:
        log(f"无变化，静默跳过推送。原因：{reason}")
        log("---- 运行结束（跳过：无变化）----")
        return

    log(f"检测到变化，准备推送。原因：{reason}")

    # 5) 推送飞书
    payload, signal = build_card(data)
    ok, info = send_feishu(payload, retry=1)
    if ok:
        log(f"飞书推送成功。signal={signal} main_net={fmt_yi(data.get('main_net'))}")
        save_state(new_state)
        log(f"状态已写入 {STATE_FILE}")
        log("---- 运行结束（已推送）----")
    else:
        log(f"飞书推送最终失败：{info}（不更新状态，下次运行将重试）")
        log("---- 运行结束（推送失败）----")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log("未捕获异常：")
        traceback.print_exc()
        log("---- 运行结束（异常退出）----")
