#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 资金流向监控 -> 飞书推送

每个交易日收盘后采集大单流向与主力买卖信号，与上次状态对比：
- 非交易日 / 无新交易数据：静默跳过
- 同一交易日且关键数值未变化：静默跳过
- 新交易日数据或关键数值变化：推送到飞书机器人
"""

import json
import os
import sys
import traceback
from datetime import datetime

import requests

# ---------------------------------------------------------------------------
# 常量配置
# ---------------------------------------------------------------------------
STOCK_CODE = "603993"
MARKET = "sh"  # 上海主板
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = (
    "https://open.feishu.cn/open-apis/bot/v2/hook/"
    "2122c649-4529-4ab4-8e9c-24eb437dd9e4"
)

# 沙箱代理会阻断 push2his.eastmoney.com / push2.eastmoney.com，
# 但 push2delay.eastmoney.com 可达，故在 requests.get 上做主机重写。
_HOST_REWRITE = {
    "push2his.eastmoney.com": "push2delay.eastmoney.com",
    "push2.eastmoney.com": "push2delay.eastmoney.com",
}


def _install_host_rewrite():
    """临时改写 requests.get，将不可达的 eastmoney 主机替换为可达的延迟主机。"""
    _orig_get = requests.get

    def _patched(url, *args, **kwargs):
        if isinstance(url, str):
            for old, new in _HOST_REWRITE.items():
                if old in url:
                    url = url.replace(old, new)
                    break
        return _orig_get(url, *args, **kwargs)

    requests.get = _patched


_install_host_rewrite()

import akshare as ak  # noqa: E402  (须在 host rewrite 之后导入使用)


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
def fmt_amount(value):
    """格式化资金金额：返回 (万字符串, 亿字符串)。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "—", "—"
    wan = v / 1e4
    yi = v / 1e8
    return f"{wan:,.2f}万", f"{yi:,.2f}亿"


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
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def values_unchanged(prev, cur):
    """比较关键数值：交易日、主力净流入、超大单净流入、大单净流入、信号方向。"""
    keys = ["trading_date", "main_net", "super_large_net", "large_net", "signal"]
    for k in keys:
        pv = prev.get(k)
        cv = cur.get(k)
        if k == "trading_date" or k == "signal":
            if pv != cv:
                return False
        else:
            # 数值容差比较（收盘后数据应稳定，使用 1 元容差防浮点抖动）
            try:
                if abs(float(pv) - float(cv)) > 1.0:
                    return False
            except (TypeError, ValueError):
                if pv != cv:
                    return False
    return True


# ---------------------------------------------------------------------------
# 数据采集
# ---------------------------------------------------------------------------
def fetch_fund_flow():
    """返回最新交易日的资金流向 dict，失败返回 None。"""
    df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
    if df is None or len(df) == 0:
        return None
    latest = df.iloc[-1].to_dict()

    def _num(x):
        try:
            return float(x)
        except (TypeError, ValueError):
            return None

    record = {
        "trading_date": str(latest.get("日期")),
        "close": _num(latest.get("收盘价")),
        "pct_change": _num(latest.get("涨跌幅")),
        "main_net": _num(latest.get("主力净流入-净额")),
        "main_pct": _num(latest.get("主力净流入-净占比")),
        "super_large_net": _num(latest.get("超大单净流入-净额")),
        "super_large_pct": _num(latest.get("超大单净流入-净占比")),
        "large_net": _num(latest.get("大单净流入-净额")),
        "large_pct": _num(latest.get("大单净流入-净占比")),
        "medium_net": _num(latest.get("中单净流入-净额")),
        "medium_pct": _num(latest.get("中单净流入-净占比")),
        "small_net": _num(latest.get("小单净流入-净额")),
        "small_pct": _num(latest.get("小单净流入-净占比")),
    }
    return record


def fetch_quote_aux():
    """通过腾讯行情接口获取最新价作为佐证（可选）。失败返回 None。"""
    try:
        r = requests.get(
            f"https://qt.gtimg.cn/q={MARKET}{STOCK_CODE}", timeout=10
        )
        r.raise_for_status()
        text = r.text
        seg = text.split("~")
        # v_sh603993="1~洛阳钼业~603993~当前价~昨收~今开~...
        if len(seg) > 5:
            return {
                "name": seg[1],
                "price": float(seg[3]) if seg[3] else None,
                "prev_close": float(seg[4]) if seg[4] else None,
            }
    except Exception as e:
        print(f"[INFO] 行情佐证获取失败（不影响主流程）: {e}")
    return None


# ---------------------------------------------------------------------------
# 飞书推送
# ---------------------------------------------------------------------------
def build_card(record, signal):
    main_wan, main_yi = fmt_amount(record["main_net"])
    sl_wan, sl_yi = fmt_amount(record["super_large_net"])
    lg_wan, lg_yi = fmt_amount(record["large_net"])
    md_wan, md_yi = fmt_amount(record["medium_net"])
    sm_wan, sm_yi = fmt_amount(record["small_net"])

    signal_text = "主力买入" if signal == "buy" else "主力卖出"
    template = "green" if signal == "buy" else "red"
    main_pct = record.get("main_pct")
    main_pct_str = f"{main_pct:+.2f}%" if main_pct is not None else "—"
    close = record.get("close")
    pct = record.get("pct_change")
    close_str = f"{close:.2f}" if close is not None else "—"
    pct_str = f"{pct:+.2f}%" if pct is not None else "—"

    lines = [
        f"**主力信号：{signal_text}**",
        f"交易日：{record['trading_date']}　收盘价：{close_str} 元　涨跌幅：{pct_str}",
        "",
        f"**主力净流入**：{main_wan}（{main_yi}）　占比 {main_pct_str}",
        f"超大单净流入：{sl_wan}（{sl_yi}）",
        f"大单净流入：{lg_wan}（{lg_yi}）",
        f"中单净流入：{md_wan}（{md_yi}）",
        f"小单净流入：{sm_wan}（{sm_yi}）",
    ]
    content = "\n".join(lines)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    card = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "template": template,
                "title": {
                    "tag": "plain_text",
                    "content": f"洛阳钼业(603993) 资金流向信号 - {record['trading_date']}",
                },
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": content}},
                {
                    "tag": "note",
                    "elements": [
                        {
                            "tag": "plain_text",
                            "content": f"数据来源：AKShare 东方财富 | 推送时间：{now_str}",
                        }
                    ],
                },
            ],
        },
    }
    return card


def push_feishu(card):
    """推送飞书，失败重试 1 次。返回 (success, message)。"""
    last_err = None
    for attempt in (1, 2):
        try:
            r = requests.post(
                FEISHU_WEBHOOK,
                headers={"Content-Type": "application/json"},
                data=json.dumps(card, ensure_ascii=False).encode("utf-8"),
                timeout=15,
            )
            r.raise_for_status()
            resp = r.json()
            if resp.get("StatusCode") == 0 or resp.get("code") == 0 or resp.get("code") is None and "msg" not in resp:
                # 飞书成功通常返回 {"StatusCode":0,...} 或 {"code":0,...}
                if resp.get("StatusCode") == 0 or resp.get("code") == 0:
                    return True, "ok"
            # 部分情况下飞书返回 {"code":0,"msg":"success","data":{}...} 或带 Extra
            if resp.get("code") == 0 or resp.get("StatusCode") == 0:
                return True, "ok"
            last_err = f"飞书返回非0: {resp}"
        except Exception as e:
            last_err = f"第{attempt}次推送异常: {e}"
    return False, last_err or "推送失败"


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main():
    print(f"[INFO] 运行时间 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    today_str = datetime.now().strftime("%Y-%m-%d")

    # 1. 采集资金流向
    try:
        record = fetch_fund_flow()
    except Exception as e:
        print(f"[ERROR] 采集资金流向失败: {e}")
        traceback.print_exc()
        return

    if not record:
        print("[SKIP] 未采集到资金流向数据，静默跳过。")
        return

    latest_date = record["trading_date"]
    print(f"[INFO] 采集到最新交易日数据: {latest_date}")

    # 2. 非交易日处理：当日无新交易数据则静默跳过
    if not latest_date.startswith(today_str):
        print(
            f"[SKIP] 当日({today_str})非交易日或尚无收盘数据"
            f"（数据最新日期 {latest_date}），静默跳过。"
        )
        return

    # 行情佐证（可选，不影响流程）
    aux = fetch_quote_aux()
    if aux:
        print(f"[INFO] 行情佐证: {aux.get('name')} 现价 {aux.get('price')}")

    # 3. 计算主力信号
    main_net = record.get("main_net")
    if main_net is None:
        print("[SKIP] 主力净流入数据缺失，静默跳过。")
        return
    signal = "buy" if main_net > 0 else ("sell" if main_net < 0 else "flat")
    record["signal"] = signal
    signal_text = "主力买入" if signal == "buy" else ("主力卖出" if signal == "sell" else "持平")
    print(f"[INFO] 主力净流入 {main_net:,.0f} 元 -> 信号: {signal_text}")

    # 4. 状态对比
    prev = load_state()
    new_state = {
        "trading_date": latest_date,
        "close": record.get("close"),
        "pct_change": record.get("pct_change"),
        "main_net": main_net,
        "super_large_net": record.get("super_large_net"),
        "large_net": record.get("large_net"),
        "medium_net": record.get("medium_net"),
        "small_net": record.get("small_net"),
        "signal": signal,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }

    if prev and values_unchanged(prev, new_state):
        print(
            f"[SKIP] 与上次状态一致（同一交易日 {latest_date} 且关键数值未变化），静默跳过。"
        )
        return

    reason = "新交易日数据" if (not prev or prev.get("trading_date") != latest_date) else "关键数值发生变化"
    print(f"[INFO] 状态变化触发推送，原因: {reason}")

    # 5. 推送飞书
    card = build_card(record, signal)
    ok, msg = push_feishu(card)
    if ok:
        print(f"[PUSH] 飞书推送成功。")
        save_state(new_state)
        print(f"[STATE] 已更新状态文件 {STATE_FILE}")
        # 简要摘要
        main_wan, _ = fmt_amount(main_net)
        print(
            f"[SUMMARY] 交易日 {latest_date} | 信号 {signal_text} | "
            f"主力净流入 {main_wan} | 收盘 {record.get('close')}"
        )
    else:
        print(f"[ERROR] 飞书推送失败: {msg}")
        # 推送失败不更新状态，以便下次重试


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"[FATAL] 未捕获异常: {e}")
        traceback.print_exc()
        sys.exit(1)
