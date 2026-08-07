#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 收盘后大单流向 / 主力买卖信号采集 -> 状态对比 -> 飞书推送

- 数据源: AKShare `ak.stock_individual_fund_flow(stock="603993", market="sh")`
  (辅以 `ak.stock_zh_a_spot_em()` 佐证最新行情，失败不影响主流程)
- 状态文件: /workspace/luoyang_moly_state.json
- 仅在「新交易日数据」或「同交易日但关键数值发生变化」时推送飞书;
  非交易日 / 无变化 / 数据不可达 -> 静默跳过。
- 飞书交互式消息卡片(msg_type=interactive), 买入绿色 / 卖出红色。
"""

import os
import sys
import json
import datetime as dt
import traceback

import requests

try:
    import akshare as ak
except Exception as e:  # akshare 未安装等
    print(f"[FATAL] akshare 导入失败: {e}")
    sys.exit(0)

# ---------------- 配置 ----------------
STOCK_CODE = "603993"
MARKET = "sh"
STOCK_NAME = "洛阳钼业"
STATE_FILE = "/workspace/luoyang_moly_state.json"
WEBHOOK_URL = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"
HTTP_TIMEOUT = 15

# 资金流向列名候选 (akshare 不同版本字段名略有差异, 兼容处理)
COL_MAIN = ["主力净流入-净额", "主力净流入净额"]
COL_SUPER = ["超大单净流入-净额", "超大单净流入净额"]
COL_BIG = ["大单净流入-净额", "大单净流入净额"]
COL_MID = ["中单净流入-净额", "中单净流入净额"]
COL_SMALL = ["小单净流入-净额", "小单净流入净额"]
COL_DATE = ["交易日", "日期"]
COL_CLOSE = ["收盘价"]
COL_PCT = ["涨跌幅"]


def _pick(row, candidates, default=None):
    """从 DataFrame 行中按候选列名取值, 找不到返回 default。"""
    for c in candidates:
        if c in row and row[c] is not None:
            return row[c]
    return default


def _to_float(v):
    try:
        return float(v)
    except Exception:
        return None


def fmt_amount(val):
    """金额格式化: 返回 '元' 与 '万' 两种表示, 带正负号。"""
    v = _to_float(val)
    if v is None:
        return "N/A"
    sign = "+" if v >= 0 else ""
    wan = v / 1e4
    return f"{sign}{v:,.2f} 元 ({sign}{wan:,.2f} 万)"


# ---------------- 状态读写 ----------------
def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"[WARN] 状态文件读取失败, 视为无历史状态: {e}")
    return None


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


# ---------------- 数据采集 ----------------
def fetch_fund_flow():
    """
    返回 (latest_row_dict, trade_date_str, reason_or_None)。
    latest_row_dict 为 akshare 返回的最后一行(当日), 失败返回 (None, None, reason)。
    """
    try:
        df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
    except Exception as e:
        return None, None, f"stock_individual_fund_flow 调用异常: {e}"

    if df is None or len(df) == 0:
        return None, None, "stock_individual_fund_flow 返回空数据 (可能非交易日或接口异常)"

    latest = df.iloc[-1].to_dict()
    raw_date = _pick(latest, COL_DATE, default="")
    trade_date = str(raw_date).strip()
    # 统一为 YYYY-MM-DD
    try:
        trade_date = dt.datetime.strptime(trade_date, "%Y-%m-%d").strftime("%Y-%m-%d")
    except Exception:
        # 兼容 20260807 / 其它格式
        for fmt in ("%Y%m%d", "%Y/%m/%d"):
            try:
                trade_date = dt.datetime.strptime(trade_date, fmt).strftime("%Y-%m-%d")
                break
            except Exception:
                continue
    return latest, trade_date, None


def fetch_spot_quote():
    """辅以最新行情佐证 (失败不影响主流程)。返回 dict 或 None。"""
    try:
        df = ak.stock_zh_a_spot_em()
        if df is None or len(df) == 0:
            return None
        hit = df[df["代码"].astype(str) == STOCK_CODE]
        if len(hit) == 0:
            return None
        r = hit.iloc[0].to_dict()
        return {
            "name": r.get("名称"),
            "price": r.get("最新价"),
            "pct": r.get("涨跌幅"),
        }
    except Exception as e:
        print(f"[INFO] 行情佐证(stock_zh_a_spot_em)失败, 跳过佐证: {e}")
        return None


# ---------------- 飞书推送 ----------------
def build_card(latest, trade_date, signal, main_net, super_net, big_net, mid_net, small_net, quote):
    is_buy = signal == "买入"
    template = "green" if is_buy else "red"
    signal_emoji = "🟢" if is_buy else "🔴"

    lines = []
    lines.append(f"**交易日**: {trade_date}")
    if quote:
        name = quote.get("name") or STOCK_NAME
        price = quote.get("price")
        pct = quote.get("pct")
        price_s = f"{price}" if price is not None else "N/A"
        pct_s = f"{pct}%" if pct is not None else "N/A"
        lines.append(f"**最新行情**: {name} 现价 {price_s} 涨跌幅 {pct_s}")
    lines.append("---")
    lines.append(f"**主力净流入**: {fmt_amount(main_net)}  {signal_emoji} **{signal}信号**")
    lines.append(f"**超大单净流入**: {fmt_amount(super_net)}")
    lines.append(f"**大单净流入**: {fmt_amount(big_net)}")
    lines.append(f"**中单净流入**: {fmt_amount(mid_net)}")
    lines.append(f"**小单净流入**: {fmt_amount(small_net)}")
    lines.append("---")
    conclusion = f"**主力信号结论: 主力{signal}**"
    lines.append(conclusion)

    card = {
        "header": {
            "title": {
                "tag": "plain_text",
                "content": f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {trade_date}",
            },
            "template": template,
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}}
        ],
    }
    return {"msg_type": "interactive", "card": card}


def push_to_feishu(payload):
    """飞书推送, 失败重试 1 次 (共 2 次)。返回 (ok: bool, detail: str)。"""
    last_err = ""
    for attempt in (1, 2):
        try:
            r = requests.post(
                WEBHOOK_URL,
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=HTTP_TIMEOUT,
            )
            body = ""
            try:
                body = r.text
            except Exception:
                pass
            if r.status_code == 200:
                try:
                    j = r.json()
                except Exception:
                    j = {}
                # 飞书成功码: StatusCode==0 或 code==0 或 Extra为空
                sc = j.get("StatusCode", j.get("code"))
                if sc == 0 or sc == "0" or (sc is None and r.status_code == 200 and "code" not in j):
                    return True, f"HTTP {r.status_code} body={body[:200]}"
                last_err = f"飞书返回非0: {j}"
            else:
                last_err = f"HTTP {r.status_code} body={body[:200]}"
        except Exception as e:
            last_err = f"请求异常: {e}"
        if attempt == 1:
            print(f"[WARN] 飞书推送第1次失败, 准备重试: {last_err}")
    return False, last_err


# ---------------- 主流程 ----------------
def main():
    today_str = dt.date.today().strftime("%Y-%m-%d")
    print(f"[INFO] 运行日期: {today_str}  股票: {STOCK_NAME}({STOCK_CODE}) market={MARKET}")

    latest, trade_date, err = fetch_fund_flow()
    if latest is None:
        # 需求 7: 异常捕获, 不崩溃; 记录原因, 静默跳过 (不推送, 不更新状态)
        print(f"[SKIP] 数据采集失败, 静默跳过。原因: {err}")
        return

    # 需求 5: 非交易日 (当日无新交易数据) -> 静默跳过
    if trade_date != today_str:
        print(f"[SKIP] 非交易日或当日暂无新数据 (最新交易日={trade_date}, 今天={today_str}), 静默跳过。")
        return

    # 解析关键数值
    main_net = _to_float(_pick(latest, COL_MAIN))
    super_net = _to_float(_pick(latest, COL_SUPER))
    big_net = _to_float(_pick(latest, COL_BIG))
    mid_net = _to_float(_pick(latest, COL_MID))
    small_net = _to_float(_pick(latest, COL_SMALL))

    if main_net is None:
        print(f"[SKIP] 主力净流入字段缺失, 无法判断信号。latest={latest}")
        return

    signal = "买入" if main_net > 0 else ("卖出" if main_net < 0 else "中性")

    new_state = {
        "trade_date": trade_date,
        "main_net_inflow": round(main_net, 2),
        "super_large_net_inflow": round(super_net, 2) if super_net is not None else None,
        "large_net_inflow": round(big_net, 2) if big_net is not None else None,
        "medium_net_inflow": round(mid_net, 2) if mid_net is not None else None,
        "small_net_inflow": round(small_net, 2) if small_net is not None else None,
        "signal": signal,
    }

    # 需求 4: 状态对比 - 同交易日且关键数值未变化 -> 静默跳过
    prev = load_state()
    if prev and prev.get("trade_date") == trade_date:
        keys = ["main_net_inflow", "super_large_net_inflow", "large_net_inflow", "signal"]
        unchanged = all(prev.get(k) == new_state.get(k) for k in keys)
        if unchanged:
            print(f"[SKIP] 同一交易日 {trade_date} 关键数值未变化, 静默跳过不推送。")
            print(f"        状态: 主力净流入={fmt_amount(main_net)} 信号={signal}")
            return
        else:
            print(f"[INFO] 同交易日但数值发生变化, 将推送。")
    else:
        print(f"[INFO] 新交易日数据 (上次={prev.get('trade_date') if prev else '无'}, 本次={trade_date}), 将推送。")

    # 行情佐证 (可选)
    quote = fetch_spot_quote()

    # 推送飞书
    payload = build_card(latest, trade_date, signal, main_net, super_net, big_net,
                         mid_net, small_net, quote)
    ok, detail = push_to_feishu(payload)
    if ok:
        save_state(new_state)
        print(f"[PUSH] 推送成功 ✅")
        print(f"        交易日={trade_date}  信号={signal}  主力净流入={fmt_amount(main_net)}")
        print(f"        超大单={fmt_amount(super_net)}  大单={fmt_amount(big_net)}  "
              f"中单={fmt_amount(mid_net)}  小单={fmt_amount(small_net)}")
        print(f"        飞书响应: {detail}")
        print(f"        状态已写入: {STATE_FILE}")
    else:
        print(f"[FAIL] 飞书推送失败 (已重试1次), 不更新状态。原因: {detail}")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # 兜底: 任何未预期异常都不应导致崩溃
        print("[FATAL] 未预期异常:")
        traceback.print_exc()
