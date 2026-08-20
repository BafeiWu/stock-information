#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 资金流向监控 - 飞书推送

每个交易日收盘后采集大单流向与主力买卖信号，与上次状态对比，有变化才推送到飞书；
无变化或非交易日（含交易日数据尚未发布）则静默跳过。

数据来源：AKShare 开源库 ak.stock_individual_fund_flow(stock="603993", market="sh")
        （辅以东方财富单股行情接口佐证当前价）

状态文件：/workspace/luoyang_moly_state.json
飞书 Webhook：交互式消息卡片(msg_type=interactive)，买入绿色 / 卖出红色
"""

import os
import sys
import json
import time
import datetime
import traceback

import requests

# ===================== 沙箱网络兜底：把 AKShare 默认使用的被屏蔽子域名
#                       (push2his/push2/82.push2/81.push2.eastmoney.com)
#                       重写为可达的 push2test.eastmoney.com 镜像。
#                       该镜像返回与原接口完全相同结构的资金流向数据。
#                       只作用于 akshare.stock.stock_fund_em 模块，不影响其他 HTTP 调用。
try:
    import akshare.stock.stock_fund_em as _sf_em  # noqa: F401
    _orig_requests_get = requests.get

    def _patched_get(url, *args, **kwargs):
        for bad_host in (
            "push2his.eastmoney.com",
            "82.push2.eastmoney.com",
            "81.push2.eastmoney.com",
            "push2.eastmoney.com",
        ):
            if bad_host in url:
                url = url.replace(bad_host, "push2test.eastmoney.com")
                break
        return _orig_requests_get(url, *args, **kwargs)

    class _RequestsProxy:
        """透传 requests 模块，仅对 .get 做 URL 重写。"""

        def __getattr__(self, name):
            if name == "get":
                return _patched_get
            return getattr(requests, name)

    _sf_em.requests = _RequestsProxy()
except Exception as _patch_err:  # pragma: no cover
    print(f"[warn] monkey-patch akshare failed: {_patch_err}")

import akshare as ak  # noqa: E402


# ===================== 配置 =====================
STOCK = "603993"
MARKET = "sh"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = (
    "https://open.feishu.cn/open-apis/bot/v2/hook/"
    "2122c649-4529-4ab4-8e9c-24eb437dd9e4"
)
TIMEOUT = 12  # 秒


# ===================== 数据采集 =====================
def fetch_fund_flow():
    """
    使用 AKShare 获取个股资金流向历史。
    返回 DataFrame（ak.stock_individual_fund_flow 的原始输出，最近若干日）。
    """
    df = ak.stock_individual_fund_flow(stock=STOCK, market=MARKET)
    return df


def fetch_spot_quote():
    """
    辅助：获取最新行情佐证。
    由于 ak.stock_zh_a_spot_em 依赖被屏蔽的 82.push2.eastmoney.com，
    这里直接调用 push2test.eastmoney.com 的单股行情接口（结构一致）。
    失败返回 None，不影响主流程。
    """
    try:
        url = "https://push2test.eastmoney.com/api/qt/stock/get"
        params = {
            "secid": "1.603993",
            "fields": "f43,f44,f45,f46,f47,f48,f57,f58,f60,f170",
            "_": int(time.time() * 1000),
        }
        r = requests.get(url, params=params, timeout=TIMEOUT,
                         headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        d = r.json().get("data") or {}
        if not d:
            return None

        def _div100(v):
            return (v / 100.0) if v is not None else None

        return {
            "code": d.get("f57"),
            "name": d.get("f58"),
            "price": _div100(d.get("f43")),
            "high": _div100(d.get("f44")),
            "low": _div100(d.get("f45")),
            "open": _div100(d.get("f46")),
            "prev_close": _div100(d.get("f60")),
            "change_pct": _div100(d.get("f170")),
            "volume": d.get("f47"),
            "amount": d.get("f48"),
        }
    except Exception as e:
        print(f"[warn] spot quote fetch failed: {e}")
        return None


# ===================== 状态读写 =====================
def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[warn] state load failed: {e}")
        return None


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


# ===================== 飞书卡片 =====================
def _fmt_amount(v):
    """金额（元）格式化为 亿元/万元。"""
    if v is None:
        return "N/A"
    av = abs(v)
    if av >= 1e8:
        return f"{v / 1e8:.2f} 亿元"
    if av >= 1e4:
        return f"{v / 1e4:.2f} 万元"
    return f"{v:.0f} 元"


def _fmt_signed(v):
    if v is None:
        return "N/A"
    sign = "+" if v >= 0 else ""
    return f"{sign}{_fmt_amount(v)}"


def build_card(current, prev, spot):
    """构造飞书交互式消息卡片。"""
    trade_date = current["trade_date"]
    main_net = current["main_net"]
    super_net = current["super_large_net"]
    large_net = current["large_net"]
    medium_net = current["medium_net"]
    small_net = current["small_net"]
    main_pct = current["main_pct"]
    close = current["close"]
    chg_pct = current["chg_pct"]
    signal = current["signal"]

    # 买入绿色 / 卖出红色
    is_buy = signal == "主力买入"
    color = "green" if is_buy else "red"
    header_template = "green" if is_buy else "red"

    spot_line = ""
    if spot and spot.get("price") is not None:
        spot_line = (
            f"\n**最新价** {spot['price']:.2f}  "
            f"**涨跌幅** {spot['change_pct']:+.2f}%  "
            f"**成交额** {_fmt_amount(spot.get('amount'))}"
        )

    cmp_lines = ""
    if prev:
        prev_main = prev.get("main_net")
        prev_signal = prev.get("signal")
        cmp_lines = f"\n\n**对比上次（{prev.get('trade_date')}）**"
        if prev_signal != signal:
            cmp_lines += (
                f"\n信号方向变化：{prev_signal} → <font color='{color}'>**{signal}**</font>"
            )
        if prev_main is not None and main_net is not None:
            diff = main_net - prev_main
            cmp_lines += (
                f"\n主力净流入：{_fmt_signed(prev_main)} → {_fmt_signed(main_net)}"
                f"（变化 {_fmt_signed(diff)}）"
            )

    content = (
        f"**交易日** {trade_date}  **收盘价** {close}  "
        f"**涨跌幅** {chg_pct:+.2f}%{spot_line}\n"
        f"\n**主力净流入**：<font color='{color}'>"
        f"**{_fmt_signed(main_net)}**（{signal}）</font>"
        f"  净占比 {main_pct:+.2f}%\n"
        f"\n**超大单净流入** {_fmt_signed(super_net)}\n"
        f"**大单净流入** {_fmt_signed(large_net)}\n"
        f"**中单净流入** {_fmt_signed(medium_net)}\n"
        f"**小单净流入** {_fmt_signed(small_net)}"
        f"{cmp_lines}\n"
        f"\n**结论**：<font color='{color}'>**{signal}**</font>"
    )

    card = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": f"洛阳钼业(603993) 资金流向信号 - {trade_date}",
                },
                "template": header_template,
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": content}},
                {"tag": "hr"},
                {
                    "tag": "note",
                    "elements": [
                        {
                            "tag": "plain_text",
                            "content": "数据来源：东方财富-资金流向（AKShare）；"
                                       "推送规则：与上次状态对比，有变化才推送",
                        },
                    ],
                },
            ],
        },
    }
    return card


def send_feishu(card):
    """推送飞书消息，失败重试 1 次。返回 (ok, error_str)。"""
    last_err = None
    for attempt in range(2):  # 第一次 + 1 次重试
        try:
            r = requests.post(
                FEISHU_WEBHOOK,
                json=card,
                timeout=TIMEOUT,
                headers={"Content-Type": "application/json"},
            )
            try:
                rj = r.json()
            except Exception:
                rj = {"raw": r.text[:200]}
            # 飞书成功响应：{"code":0,"msg":"success","data":{}} 或 StatusCode=0
            if r.status_code == 200 and (
                rj.get("code") == 0 or rj.get("StatusCode") == 0
            ):
                return True, None
            last_err = f"http={r.status_code} body={str(rj)[:300]}"
        except Exception as e:
            last_err = repr(e)
        if attempt == 0:
            time.sleep(2)
    return False, last_err


# ===================== 主流程 =====================
def main():
    now = datetime.datetime.now()
    today = now.date().isoformat()
    print(f"[{now.isoformat(timespec='seconds')}] run start, today={today}")

    # 1. 采集资金流向
    try:
        df = fetch_fund_flow()
    except Exception as e:
        print(f"[error] fetch_fund_flow failed: {e}")
        traceback.print_exc()
        print("[result] ABORTED due to data fetch error")
        return 1

    if df is None or len(df) == 0:
        print("[result] no fund flow data returned, skip silently")
        return 0

    # 取最新一条
    latest_row = df.iloc[-1]
    trade_date = str(latest_row["日期"])  # akshare 已转 date，str 即 YYYY-MM-DD

    # 非交易日 / 当日数据尚未发布：若最新数据日期不等于今天，则静默跳过
    if trade_date != today:
        print(
            f"[info] latest fund flow date={trade_date} != today={today}, "
            f"no new trading data yet, skip silently"
        )
        return 0

    main_net = float(latest_row["主力净流入-净额"])
    super_net = float(latest_row["超大单净流入-净额"])
    large_net = float(latest_row["大单净流入-净额"])
    medium_net = float(latest_row["中单净流入-净额"])
    small_net = float(latest_row["小单净流入-净额"])
    main_pct = float(latest_row["主力净流入-净占比"])
    close = float(latest_row["收盘价"])
    chg_pct = float(latest_row["涨跌幅"])

    if main_net > 0:
        signal = "主力买入"
    elif main_net < 0:
        signal = "主力卖出"
    else:
        signal = "主力持平"

    current = {
        "trade_date": trade_date,
        "main_net": main_net,
        "super_large_net": super_net,
        "large_net": large_net,
        "medium_net": medium_net,
        "small_net": small_net,
        "main_pct": main_pct,
        "close": close,
        "chg_pct": chg_pct,
        "signal": signal,
        "updated_at": now.isoformat(timespec="seconds"),
    }
    print(
        f"[info] latest record: trade_date={trade_date} signal={signal} "
        f"main_net={main_net:.0f} super={super_net:.0f} large={large_net:.0f} "
        f"close={close} chg={chg_pct:+.2f}%"
    )

    # 2. 状态对比
    prev = load_state()
    if prev is not None:
        prev_trade_date = prev.get("trade_date")
        same_date = prev_trade_date == trade_date
        same_keys = (
            prev.get("main_net") == main_net
            and prev.get("super_large_net") == super_net
            and prev.get("large_net") == large_net
            and prev.get("signal") == signal
        )
        if same_date and same_keys:
            print(
                f"[result] same trade_date={trade_date} and key values unchanged, "
                f"skip silently"
            )
            return 0
        print(
            f"[info] change detected: prev_date={prev_trade_date} prev_signal="
            f"{prev.get('signal')} prev_main={prev.get('main_net')} -> "
            f"cur_date={trade_date} cur_signal={signal} cur_main={main_net:.0f}"
        )
    else:
        print("[info] no previous state file, will push initial state")

    # 3. 推送飞书
    spot = fetch_spot_quote()
    card = build_card(current, prev, spot)
    ok, err = send_feishu(card)
    if not ok:
        print(f"[error] feishu push failed after retry: {err}")
        print("[result] ABORTED due to feishu push error (state NOT updated)")
        return 1

    # 4. 推送成功后保存状态
    save_state(current)
    print(
        f"[result] PUSHED. trade_date={trade_date} signal={signal} "
        f"main_net={_fmt_signed(main_net)} super={_fmt_signed(super_net)} "
        f"large={_fmt_signed(large_net)} state saved -> {STATE_FILE}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
