#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号监控

流程：
  1. 通过 AKShare 采集 603993 当日资金流向（主力/超大单/大单/中单/小单净流入）
  2. 与 /workspace/luoyang_moly_state.json 中上次状态对比
       - 同一交易日且关键数值未变化 -> 静默跳过
       - 新交易日或关键数值变化 -> 推送飞书并更新状态
  3. 非交易日（当日无新交易数据）/ 收盘前 -> 静默跳过，不推送、不更新状态
  4. 飞书交互式卡片推送（买入绿色 / 卖出红色），失败重试 1 次
  5. 网络/接口异常 try/except 捕获，记录原因但不崩溃

数据来源：AKShare
  - ak.stock_individual_fund_flow(stock="603993", market="sh")  主力资金流向
  - ak.stock_zh_a_spot_em()                                       最新行情佐证（best-effort）
"""

import json
import os
import sys
import time
import traceback
from datetime import datetime, timezone, timedelta

# ============================================================
# 时区：统一使用 Asia/Shanghai（沙箱系统时钟为 UTC，必须显式转换）
# ============================================================
CST = timezone(timedelta(hours=8))

# ============================================================
# 网络兜底：沙箱出网代理对 eastmoney 的请求不稳定（偶发 ProxyError）
# 此处对 requests.get 做轻量包装：
#   - 移除 akshare 内部设置的低版本 UA（代理对默认 UA 更友好）
#   - 对代理类错误做指数退避重试
# ============================================================
import requests
from requests.exceptions import (
    ProxyError,
    ConnectTimeout,
    ConnectionError as ReqConnError,
    Timeout,
    ReadTimeout,
)

_RETRYABLE = (ProxyError, ConnectTimeout, ReqConnError, Timeout, ReadTimeout)

_ORIG_GET = requests.get


def _robust_get(url, params=None, headers=None, timeout=30, **kwargs):
    h = dict(headers or {})
    # 移除自定义 UA，使用 requests 默认 UA（代理成功率更高）
    h.pop("User-Agent", None)
    last_err = None
    for attempt in range(6):
        try:
            return _ORIG_GET(url, params=params, headers=h, timeout=timeout, **kwargs)
        except _RETRYABLE as e:
            last_err = e
            time.sleep(2 + attempt * 3)  # 退避: 2,5,8,11,14
    raise last_err


requests.get = _robust_get

import akshare as ak  # noqa: E402  (在 patch requests 之后导入)
import pandas as pd  # noqa: E402

# ============================================================
# 配置
# ============================================================
STOCK = "603993"
MARKET = "sh"
STOCK_NAME = "洛阳钼业"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = (
    "https://open.feishu.cn/open-apis/bot/v2/hook/"
    "2122c649-4529-4ab4-8e9c-24eb437dd9e4"
)
CLOSE_HOUR = 15  # A 股收盘 15:00（上海时间）
# 与上次状态对比的关键字段
STATE_KEYS = ["trading_date", "main_net", "super_large_net", "large_net", "signal"]


# ============================================================
# 工具函数
# ============================================================
def now_cst():
    return datetime.now(CST)


def to_float(v, default=0.0):
    try:
        return float(v)
    except Exception:
        return default


def fmt_wan(yuan):
    """元 -> 万元（2 位小数）"""
    return f"{to_float(yuan) / 1e4:.2f}"


def fmt_yi(yuan):
    """元 -> 亿元（2 位小数）"""
    return f"{to_float(yuan) / 1e8:.2f}"


def signal_of(main_net):
    v = to_float(main_net)
    if v > 0:
        return "买入"
    if v < 0:
        return "卖出"
    return "中性"


def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def state_changed(prev, cur):
    if not prev:
        return True
    for k in STATE_KEYS:
        if prev.get(k) != cur.get(k):
            return True
    return False


# ============================================================
# 数据采集
# ============================================================
def fetch_fund_flow():
    """
    ak.stock_individual_fund_flow 返回列：
      日期, 收盘价, 涨跌幅, 主力净流入-净额, 主力净流入-净占比,
      超大单净流入-净额, 超大单净流入-净占比, 大单净流入-净额, 大单净流入-净占比,
      中单净流入-净额, 中单净流入-净占比, 小单净流入-净额, 小单净流入-净占比
    取最新交易日一行。
    """
    df = ak.stock_individual_fund_flow(stock=STOCK, market=MARKET)
    if df is None or len(df) == 0:
        raise ValueError("资金流向数据为空")
    df = df.copy()
    df["日期"] = df["日期"].astype(str)
    df = df.sort_values("日期").reset_index(drop=True)
    return df.iloc[-1]


def fetch_spot():
    """获取最新行情佐证（best-effort，失败返回 None）"""
    try:
        sdf = ak.stock_zh_a_spot_em()
        if sdf is None or len(sdf) == 0:
            return None
        row = sdf[sdf["代码"].astype(str) == STOCK]
        if row.empty:
            return None
        r = row.iloc[0]
        return {
            "name": str(r.get("名称", "")),
            "price": str(r.get("最新价", "")),
            "pct": str(r.get("涨跌幅", "")),
        }
    except Exception:
        return None


# ============================================================
# 飞书卡片
# ============================================================
def build_card(latest, spot):
    td = str(latest["日期"])
    main_net = to_float(latest["主力净流入-净额"])
    super_net = to_float(latest["超大单净流入-净额"])
    large_net = to_float(latest["大单净流入-净额"])
    medium_net = to_float(latest["中单净流入-净额"])
    small_net = to_float(latest["小单净流入-净额"])
    close_price = str(latest.get("收盘价", ""))
    pct = str(latest.get("涨跌幅", ""))

    sig = signal_of(main_net)
    if sig == "买入":
        color, arrow = "green", "▲"
        header_tpl = "green"
    elif sig == "卖出":
        color, arrow = "red", "▼"
        header_tpl = "red"
    else:
        color, arrow = "grey", "▶"
        header_tpl = "blue"

    lines = []
    lines.append(f"**交易日：** {td}")
    if spot and spot.get("price") not in ("", "None", None):
        lines.append(
            f"**最新价：** {spot.get('price','')}   **涨跌幅：** {spot.get('pct','')}%"
        )
    else:
        lines.append(f"**收盘价：** {close_price}   **涨跌幅：** {pct}%")
    lines.append("")
    lines.append(
        f"**主力净流入：** {fmt_yi(main_net)} 亿元（{fmt_wan(main_net)} 万元）"
    )
    lines.append(f"  <font color='{color}'>**{arrow} 主力{sig}信号**</font>")
    lines.append("")
    lines.append("**资金流向明细：**")
    lines.append(f"- 超大单净流入：{fmt_wan(super_net)} 万元（{fmt_yi(super_net)} 亿）")
    lines.append(f"- 大单净流入：{fmt_wan(large_net)} 万元（{fmt_yi(large_net)} 亿）")
    lines.append(f"- 中单净流入：{fmt_wan(medium_net)} 万元（{fmt_yi(medium_net)} 亿）")
    lines.append(f"- 小单净流入：{fmt_wan(small_net)} 万元（{fmt_yi(small_net)} 亿）")
    lines.append("")
    lines.append(f"**结论：** <font color='{color}'>**主力{sig}**</font>")
    content = "\n".join(lines)

    card = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": f"{STOCK_NAME}({STOCK}) 资金流向信号 - {td}",
                },
                "template": header_tpl,
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": content}},
                {"tag": "hr"},
                {
                    "tag": "note",
                    "elements": [
                        {
                            "tag": "plain_text",
                            "content": "数据来源：AKShare（东方财富）；收盘后自动采集，有变化才推送",
                        }
                    ],
                },
            ],
        },
    }
    return card


def push_feishu(card):
    """推送飞书，失败重试 1 次（共 2 次）。返回 (ok, info)"""
    last_err = "unknown"
    for attempt in range(2):
        try:
            resp = requests.post(FEISHU_WEBHOOK, json=card, timeout=15)
            body = resp.text
            # 飞书成功返回 {"code":0,...} 或 {"StatusCode":0,...}
            ok_code = False
            try:
                j = resp.json()
                ok_code = int(j.get("code", -1)) == 0 or int(
                    j.get("StatusCode", -1)
                ) == 0
            except Exception:
                ok_code = ('"code":0' in body) or ('"StatusCode":0' in body)
            if resp.status_code == 200 and ok_code:
                return True, body[:200]
            last_err = f"HTTP {resp.status_code}, body={body[:200]}"
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
        if attempt == 0:
            time.sleep(2)
    return False, last_err


# ============================================================
# 主流程
# ============================================================
def main():
    result = {"action": "skip", "reason": "", "summary": ""}
    try:
        now = now_cst()
        today_str = now.strftime("%Y-%m-%d")

        # 1. 采集资金流向
        try:
            latest = fetch_fund_flow()
        except Exception as e:
            result["reason"] = f"采集资金流向失败: {type(e).__name__}: {e}"
            print(result["reason"])
            return result

        latest_date = str(latest["日期"])

        # 2. 非交易日 / 当日无新数据判断（最新数据日 != 今天）
        if latest_date != today_str:
            result["reason"] = (
                f"非交易日或当日无新交易数据"
                f"（今天={today_str}, 最新数据日={latest_date}），静默跳过"
            )
            print(result["reason"])
            return result

        # 3. 收盘前判断（上海时间 15:00 前）
        if now.hour < CLOSE_HOUR:
            result["reason"] = (
                f"当前上海时间 {now.strftime('%H:%M')}，未到收盘({CLOSE_HOUR}:00)，"
                f"静默跳过"
            )
            print(result["reason"])
            return result

        # 4. 组装当前状态
        main_net = to_float(latest["主力净流入-净额"])
        super_net = to_float(latest["超大单净流入-净额"])
        large_net = to_float(latest["大单净流入-净额"])
        medium_net = to_float(latest["中单净流入-净额"])
        small_net = to_float(latest["小单净流入-净额"])
        sig = signal_of(main_net)

        cur_state = {
            "trading_date": latest_date,
            "main_net": round(main_net, 2),
            "super_large_net": round(super_net, 2),
            "large_net": round(large_net, 2),
            "medium_net": round(medium_net, 2),
            "small_net": round(small_net, 2),
            "signal": sig,
            "close_price": str(latest.get("收盘价", "")),
            "pct_change": str(latest.get("涨跌幅", "")),
            "updated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        }

        # 5. 与上次状态对比
        prev = load_state()
        if not state_changed(prev, cur_state):
            result["reason"] = (
                f"与上次状态一致（交易日={latest_date}, "
                f"主力净流入={cur_state['main_net']}, 信号=主力{sig}），静默跳过"
            )
            print(result["reason"])
            return result

        # 6. 推送飞书（先取行情佐证，best-effort）
        spot = fetch_spot()
        card = build_card(latest, spot)
        ok, info = push_feishu(card)
        if ok:
            save_state(cur_state)
            result["action"] = "pushed"
            result["summary"] = (
                f"已推送 | 交易日={latest_date} | "
                f"主力净流入={fmt_yi(main_net)}亿({fmt_wan(main_net)}万元) | "
                f"超大单={fmt_wan(super_net)}万 | 大单={fmt_wan(large_net)}万 | "
                f"中单={fmt_wan(medium_net)}万 | 小单={fmt_wan(small_net)}万 | "
                f"结论=主力{sig}"
            )
            print(result["summary"])
        else:
            result["action"] = "push_failed"
            result["reason"] = f"飞书推送失败: {info}"
            print(result["reason"])
        return result

    except Exception as e:
        result["action"] = "error"
        result["reason"] = (
            f"运行异常: {type(e).__name__}: {e}\n{traceback.format_exc()}"
        )
        print(result["reason"])
        return result


if __name__ == "__main__":
    r = main()
    print("\n===== 本次运行结果 =====")
    print(f"动作: {r['action']}")
    if r["summary"]:
        print(f"摘要: {r['summary']}")
    if r["reason"]:
        print(f"说明: {r['reason']}")
    sys.exit(0)
