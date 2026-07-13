#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号监控
- 数据来源：AKShare stock_individual_fund_flow (东方财富)
  注：沙箱代理屏蔽了 push2his.eastmoney.com，当 akshare 默认接口不可达时，
  回退到东方财富 H5 镜像接口 emdatah5.eastmoney.com (返回同构 klines 数据)。
- 与上次状态对比，有变化才推送飞书；非交易日静默跳过。
"""

import json
import os
import sys
import datetime as dt
import requests

STOCK_CODE = "603993"
STOCK_NAME = "洛阳钼业"
MARKET = "sh"
SECID = "1.603993"  # market_code.stock_code (sh=1)

STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = (
    "https://open.feishu.cn/open-apis/bot/v2/hook/"
    "2122c649-4529-4ab4-8e9c-24eb437dd9e4"
)

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/81.0.4044.138 Safari/537.36"
)


# ------------------------------------------------------------------
# 数据采集
# ------------------------------------------------------------------
def fetch_via_akshare():
    """优先使用 AKShare 官方接口 stock_individual_fund_flow。"""
    import akshare as ak
    df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
    if df is None or len(df) == 0:
        return None
    last = df.iloc[-1]
    # akshare 列名
    col_date = "日期"
    col_main = "主力净流入-净额"
    col_small = "小单净流入-净额"
    col_medium = "中单净流入-净额"
    col_large = "大单净流入-净额"
    col_super = "超大单净流入-净额"
    col_close = "收盘价"
    col_pct = "涨跌幅"
    trade_date = last[col_date]
    if hasattr(trade_date, "strftime"):
        trade_date = trade_date.strftime("%Y-%m-%d")
    return {
        "trade_date": str(trade_date),
        "main_net": float(last[col_main]),
        "small_net": float(last[col_small]),
        "medium_net": float(last[col_medium]),
        "large_net": float(last[col_large]),
        "super_large_net": float(last[col_super]),
        "close": float(last[col_close]),
        "pct_chg": float(last[col_pct]),
        "source": "akshare",
    }


def fetch_via_emdatah5():
    """
    回退方案：东方财富 H5 镜像接口（沙箱可达）。
    接口与 push2his 同构，返回 data.klines 列表。
    klines 格式：日期,主力净流入,小单净流入,中单净流入,大单净流入,超大单净流入,收盘价,涨跌幅
    """
    url = "https://emdatah5.eastmoney.com/dc/ZJLX/getDBHistoryData"
    params = {
        "secid": SECID,
        "fields1": "f1,f2,f3",
        "fields2": "f51,f52,f53,f54,f55,f56,f62,f63",
        "ut": "b2884a393a59ad64002292a3e90d46a5",
    }
    r = requests.get(url, params=params, headers={"User-Agent": UA}, timeout=15)
    data = r.json()
    klines = (data.get("data") or {}).get("klines") or []
    if not klines:
        return None
    parts = klines[-1].split(",")
    # f51..f56, f62, f63
    return {
        "trade_date": parts[0],
        "main_net": float(parts[1]),
        "small_net": float(parts[2]),
        "medium_net": float(parts[3]),
        "large_net": float(parts[4]),
        "super_large_net": float(parts[5]),
        "close": float(parts[6]),
        "pct_chg": float(parts[7]),
        "source": "emdatah5-mirror",
    }


def fetch_fund_flow():
    """采集最新交易日资金流向，优先 akshare，失败回退镜像。"""
    errs = []
    for fn in (fetch_via_akshare, fetch_via_emdatah5):
        try:
            res = fn()
            if res:
                return res, None
        except Exception as e:  # noqa: BLE001
            errs.append(f"{fn.__name__}: {e}")
    return None, "; ".join(errs)


def fetch_spot_quote():
    """通过腾讯行情接口获取最新价用于佐证（可选）。"""
    try:
        r = requests.get(
            f"https://qt.gtimg.cn/q=sh{STOCK_CODE}",
            headers={"User-Agent": UA},
            timeout=10,
        )
        r.encoding = "gbk"
        # v_sh603993="字段~字段~..."
        line = r.text.strip()
        seg = line.split("~")
        if len(seg) > 35:
            # seg[1]=名称 seg[3]=当前价 seg[4]=昨收 seg[32]=涨跌幅
            return {
                "name": seg[1],
                "price": float(seg[3]),
                "prev_close": float(seg[4]),
                "pct_chg": float(seg[32]),
            }
    except Exception:  # noqa: BLE001
        return None
    return None


# ------------------------------------------------------------------
# 状态管理
# ------------------------------------------------------------------
def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return None


def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def is_changed(prev, curr):
    """对比关键数值是否发生变化。"""
    if not prev:
        return True
    if prev.get("trade_date") != curr["trade_date"]:
        return True
    # 同一交易日，比对关键数值
    for key in ("main_net", "super_large_net", "large_net", "signal"):
        if prev.get(key) != curr[key]:
            return True
    return False


# ------------------------------------------------------------------
# 飞书推送
# ------------------------------------------------------------------
def fmt_yuan(v):
    """金额格式化为亿元，保留2位，带正负号。"""
    yi = v / 1e8
    sign = "+" if yi >= 0 else ""
    return f"{sign}{yi:.2f} 亿元"


def push_feishu(curr, spot):
    """构建并推送飞书交互式消息卡片，失败重试1次。"""
    main_net = curr["main_net"]
    is_buy = main_net > 0
    signal = "主力买入" if is_buy else "主力卖出"
    curr["signal"] = signal

    # 头部颜色：买入绿、卖出红
    header_template = "green" if is_buy else "red"
    signal_arrow = "▲ 买入" if is_buy else "▼ 卖出"

    title = f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {curr['trade_date']}"

    lines = [
        f"**主力信号结论：{signal}**  {signal_arrow}",
        "",
        f"**主力净流入：{fmt_yuan(main_net)}** （{'净流入' if is_buy else '净流出'}）",
        "",
        "**资金流向明细**",
        f"- 超大单净流入：{fmt_yuan(curr['super_large_net'])}",
        f"- 大单净流入：{fmt_yuan(curr['large_net'])}",
        f"- 中单净流入：{fmt_yuan(curr['medium_net'])}",
        f"- 小单净流入：{fmt_yuan(curr['small_net'])}",
        "",
        "**行情佐证**",
        f"- 收盘价：{curr['close']:.2f} 元",
        f"- 涨跌幅：{curr['pct_chg']:+.2f}%",
    ]
    if spot:
        lines.append(
            f"- 腾讯实时价：{spot['price']:.2f} 元（昨收 {spot['prev_close']:.2f}）"
        )
    lines.append("")
    lines.append(f"_数据来源：{curr.get('source', 'akshare')}_")

    payload = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "template": header_template,
                "title": {"tag": "plain_text", "content": title},
            },
            "elements": [
                {
                    "tag": "div",
                    "text": {"tag": "lark_md", "content": "\n".join(lines)},
                }
            ],
        },
    }

    last_err = None
    for attempt in range(2):  # 失败重试1次
        try:
            r = requests.post(
                FEISHU_WEBHOOK,
                headers={"Content-Type": "application/json"},
                json=payload,
                timeout=15,
            )
            resp = r.json()
            # 飞书成功返回 {"code":0,...} 或 {"StatusCode":0,...}
            code = resp.get("code", resp.get("StatusCode", -1))
            if code == 0:
                return True, None
            last_err = f"http={r.status_code} resp={resp}"
        except Exception as e:  # noqa: BLE001
            last_err = str(e)
    return False, last_err


# ------------------------------------------------------------------
# 主流程
# ------------------------------------------------------------------
def main():
    today_str = dt.date.today().strftime("%Y-%m-%d")

    # 1. 采集数据
    curr, err = fetch_fund_flow()
    if curr is None:
        print(f"[SKIP] 采集失败，未推送。原因：{err}")
        return

    # 2. 非交易日处理：最新数据日期 != 今日 => 静默跳过
    if curr["trade_date"] != today_str:
        print(
            f"[SKIP] 非交易日或无新数据（今日 {today_str}，"
            f"最新数据日期 {curr['trade_date']}），静默跳过。"
        )
        return

    # 3. 佐证行情（可选，失败不影响主流程）
    spot = fetch_spot_quote()

    # 4. 计算信号方向
    curr["signal"] = "主力买入" if curr["main_net"] > 0 else "主力卖出"

    # 5. 状态对比
    prev = load_state()
    if not is_changed(prev, curr):
        print(
            f"[SKIP] 同一交易日 {curr['trade_date']} 且关键数值未变化，静默跳过。"
        )
        return

    changed_reason = (
        f"新交易日数据 {curr['trade_date']}"
        if (not prev or prev.get("trade_date") != curr["trade_date"])
        else f"关键数值变化（信号 {prev.get('signal')} -> {curr['signal']}）"
    )

    # 6. 推送飞书
    ok, perr = push_feishu(curr, spot)
    if not ok:
        print(f"[FAIL] 飞书推送失败：{perr}。本次未更新状态文件。")
        return

    # 7. 保存状态
    curr["pushed_at"] = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    save_state(curr)

    # 8. 输出结果摘要
    main_yi = curr["main_net"] / 1e8
    print("[PUSH] 推送成功 ✅")
    print(f"  触发原因：{changed_reason}")
    print(f"  交易日：{curr['trade_date']}")
    print(f"  主力净流入：{main_yi:+.2f} 亿元  =>  {curr['signal']}")
    print(
        f"  超大单 {curr['super_large_net']/1e8:+.2f} | "
        f"大单 {curr['large_net']/1e8:+.2f} | "
        f"中单 {curr['medium_net']/1e8:+.2f} | "
        f"小单 {curr['small_net']/1e8:+.2f} 亿元"
    )
    print(f"  收盘价 {curr['close']:.2f} 元，涨跌幅 {curr['pct_chg']:+.2f}%")
    print(f"  数据来源：{curr.get('source')}")
    if spot:
        print(f"  佐证价（腾讯）：{spot['price']:.2f} 元")
    print(f"  状态已写入 {STATE_FILE}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        print(f"[ERROR] 运行异常：{e}", file=sys.stderr)
        sys.exit(1)
