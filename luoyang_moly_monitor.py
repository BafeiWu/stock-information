# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号监控
- 采集 AKShare 资金流向数据
- 与上次状态对比，有变化才推送飞书
- 非交易日 / 无变化 静默跳过
"""
import json
import os
import sys
import datetime
import traceback

import requests

STATE_FILE = "/workspace/luoyang_moly_state.json"
STOCK_CODE = "603993"
MARKET = "sh"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"

# 关键对比字段（用于判断是否变化）
KEY_FIELDS = ["main_net", "super_large_net", "large_net", "signal"]


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def fetch_fund_flow():
    """获取大单流向数据，返回最新交易日 dict 或 None"""
    import akshare as ak
    df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
    if df is None or len(df) == 0:
        return None
    # 取最新一行（按日期排序后取最后）
    df = df.sort_values(by="日期").reset_index(drop=True)
    latest = df.iloc[-1]
    # 统一日期为字符串
    trade_date = str(latest["日期"])
    if isinstance(latest["日期"], (datetime.date, datetime.datetime,)):
        trade_date = latest["日期"].strftime("%Y-%m-%d")
    else:
        trade_date = trade_date.split(" ")[0]

    def num(v):
        try:
            return float(v)
        except Exception:
            return 0.0

    main_net = num(latest.get("主力净流入-净额", 0))
    super_large_net = num(latest.get("超大单净流入-净额", 0))
    large_net = num(latest.get("大单净流入-净额", 0))
    mid_net = num(latest.get("中单净流入-净额", 0))
    small_net = num(latest.get("小单净流入-净额", 0))
    signal = "买入" if main_net > 0 else ("卖出" if main_net < 0 else "中性")

    return {
        "trade_date": trade_date,
        "main_net": main_net,
        "super_large_net": super_large_net,
        "large_net": large_net,
        "mid_net": mid_net,
        "small_net": small_net,
        "signal": signal,
        "close": num(latest.get("收盘价", 0)),
        "pct_chg": num(latest.get("涨跌幅", 0)),
    }


def fetch_spot():
    """获取最新行情佐证（可选）"""
    try:
        import akshare as ak
        df = ak.stock_zh_a_spot_em()
        row = df[df["代码"] == STOCK_CODE]
        if len(row) > 0:
            r = row.iloc[0]
            return {
                "name": str(r.get("名称", "")),
                "price": float(r.get("最新价", 0) or 0),
                "pct_chg": float(r.get("涨跌幅", 0) or 0),
            }
    except Exception as e:
        print(f"[warn] 获取行情佐证失败: {e}")
    return None


def fmt_amount(v):
    """金额格式化：元 -> 亿元/万元"""
    if v is None:
        return "0"
    v = float(v)
    if abs(v) >= 1e8:
        return f"{v/1e8:.2f} 亿元"
    elif abs(v) >= 1e4:
        return f"{v/1e4:.2f} 万元"
    else:
        return f"{v:.2f} 元"


def build_card(data, spot):
    signal = data["signal"]
    # 买入绿色 / 卖出红色
    if signal == "买入":
        sig_color = "green"
        sig_text = "主力买入"
    elif signal == "卖出":
        sig_color = "red"
        sig_text = "主力卖出"
    else:
        sig_color = "grey"
        sig_text = "主力中性"

    main_dir = "↑ 净流入" if data["main_net"] > 0 else ("↓ 净流出" if data["main_net"] < 0 else "— 持平")

    lines = []
    lines.append(f"**交易日期：** {data['trade_date']}")
    if spot:
        lines.append(f"**最新价：** {spot['price']} ({spot['pct_chg']:+.2f}%)")
    lines.append(f"**收盘价：** {data['close']} ({data['pct_chg']:+.2f}%)")
    lines.append("")
    lines.append(f"**主力净流入：** <font color='{sig_color}'>{fmt_amount(data['main_net'])} {main_dir}</font>")
    lines.append(f"**超大单净流入：** {fmt_amount(data['super_large_net'])}")
    lines.append(f"**大单净流入：** {fmt_amount(data['large_net'])}")
    lines.append(f"**中单净流入：** {fmt_amount(data['mid_net'])}")
    lines.append(f"**小单净流入：** {fmt_amount(data['small_net'])}")
    lines.append("")
    lines.append(f"**主力信号结论：** <font color='{sig_color}'>{sig_text}</font>")

    card = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": f"洛阳钼业(603993) 资金流向信号 - {data['trade_date']}"
                }
            },
            "elements": [
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": "\n".join(lines),
                    }
                },
                {"tag": "hr"},
                {
                    "tag": "note",
                    "elements": [
                        {
                            "tag": "plain_text",
                            "content": "数据来源：AKShare | 仅作信息参考，不构成投资建议"
                        }
                    ]
                },
            ],
        },
    }
    return card


def push_feishu(card):
    """推送飞书，失败重试 1 次"""
    headers = {"Content-Type": "application/json"}
    last_err = None
    for attempt in range(2):
        try:
            resp = requests.post(FEISHU_WEBHOOK, headers=headers,
                                 data=json.dumps(card), timeout=15)
            if resp.status_code == 200:
                rj = resp.json()
                if rj.get("code", 0) == 0 or rj.get("StatusCode", 0) == 0:
                    return True, "ok"
                last_err = f"飞书返回非0: {rj}"
            else:
                last_err = f"HTTP {resp.status_code}: {resp.text}"
        except Exception as e:
            last_err = str(e)
        if attempt == 0:
            print(f"[warn] 首次推送失败，重试中... 原因: {last_err}")
    return False, last_err


def main():
    today = datetime.date.today().strftime("%Y-%m-%d")
    print(f"[info] 运行日期: {today}")

    # 1. 采集资金流向
    try:
        data = fetch_fund_flow()
    except Exception as e:
        print(f"[error] 采集资金流向失败: {e}")
        traceback.print_exc()
        return

    if not data:
        print("[skip] 未获取到资金流向数据，静默跳过")
        return

    trade_date = data["trade_date"]
    print(f"[info] 最新交易日: {trade_date}")

    # 2. 非交易日处理：若最新数据日期 != 今天，说明今天无新交易数据
    if trade_date != today:
        print(f"[skip] 当日({today})无新交易数据（非交易日），最新数据为 {trade_date}，静默跳过")
        return

    # 3. 状态对比
    prev = load_state()
    prev_trade_date = prev.get("trade_date")
    same_and_unchanged = (
        prev_trade_date == trade_date
        and all(prev.get(k) == data.get(k) for k in KEY_FIELDS)
    )
    if same_and_unchanged:
        print(f"[skip] 同一交易日({trade_date})且关键数值未变化，静默跳过")
        return

    if prev_trade_date == trade_date:
        print("[info] 同一交易日但关键数值发生变化，触发推送")
    else:
        print(f"[info] 检测到新交易日数据({trade_date})，触发推送")

    # 4. 行情佐证
    spot = fetch_spot()

    # 5. 构建卡片并推送
    card = build_card(data, spot)
    ok, msg = push_feishu(card)
    if ok:
        print("[ok] 飞书推送成功")
    else:
        print(f"[error] 飞书推送失败: {msg}")

    # 6. 保存状态（无论推送成功与否，数据已变化则更新）
    save_state({
        "trade_date": trade_date,
        "main_net": data["main_net"],
        "super_large_net": data["super_large_net"],
        "large_net": data["large_net"],
        "mid_net": data["mid_net"],
        "small_net": data["small_net"],
        "signal": data["signal"],
        "pushed_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "push_ok": ok,
    })

    # 7. 输出摘要
    print("\n===== 本次运行摘要 =====")
    print(f"交易日: {trade_date}")
    print(f"主力净流入: {fmt_amount(data['main_net'])} ({data['signal']}信号)")
    print(f"超大单: {fmt_amount(data['super_large_net'])} | 大单: {fmt_amount(data['large_net'])}")
    print(f"中单: {fmt_amount(data['mid_net'])} | 小单: {fmt_amount(data['small_net'])}")
    print(f"推送结果: {'成功' if ok else '失败(' + msg + ')'}")
    print(f"状态已保存: {STATE_FILE}")


if __name__ == "__main__":
    main()
