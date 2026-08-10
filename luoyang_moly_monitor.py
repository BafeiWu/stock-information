# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 资金流向信号监控
- 收盘后采集大单流向和主力买卖信号
- 与上次状态对比，有变化才推送飞书
- 非交易日或无变化静默跳过

数据来源：AKShare ak.stock_individual_fund_flow（东方财富 push2his 端点）
若主端点被网络拦截，自动回退到东方财富 H5 端点 emdatah5.eastmoney.com
（返回与主端点完全一致的 klines 格式，由同一后端提供）
"""
import json
import os
import time
import traceback
from datetime import datetime

import akshare as ak
import requests

STOCK_CODE = "603993"
MARKET = "sh"
MARKET_NUM = 1  # sh -> 1
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"

# 东方财富 H5 备用端点（与 push2his 后端相同，返回完全一致的 klines 数据格式）
EM_H5_HISTORY_URL = "https://emdatah5.eastmoney.com/dc/ZJLX/getDBHistoryData"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)


def fmt_amount(val):
    """金额格式化：万元/亿元"""
    try:
        v = float(val)
    except (TypeError, ValueError):
        return "N/A"
    if abs(v) >= 1e8:
        return f"{v/1e8:.2f} 亿元"
    elif abs(v) >= 1e4:
        return f"{v/1e4:.2f} 万元"
    else:
        return f"{v:.2f} 元"


def _parse_klines(klines):
    """
    将东方财富 klines 列表解析为最近一条交易日的资金流向 dict。
    klines 字段顺序（与 ak.stock_individual_fund_flow 完全一致）：
    日期, 主力净流入-净额, 小单净流入-净额, 中单净流入-净额, 大单净流入-净额,
    超大单净流入-净额, 主力净占比, 小单占比, 中单占比, 大单占比, 超大单占比,
    收盘价, 涨跌幅, -, -
    """
    if not klines:
        return None
    last = klines[-1].split(",")
    if len(last) < 13:
        return None
    trade_date = last[0].strip()
    main_net = float(last[1])
    small_net = float(last[2])
    medium_net = float(last[3])
    large_net = float(last[4])
    super_large_net = float(last[5])
    close_price = last[11]
    pct_change = last[12]
    signal = "买入" if main_net >= 0 else "卖出"
    return {
        "trade_date": trade_date,
        "main_net": main_net,
        "super_large_net": super_large_net,
        "large_net": large_net,
        "medium_net": medium_net,
        "small_net": small_net,
        "close_price": close_price,
        "pct_change": pct_change,
        "signal": signal,
    }


def fetch_via_h5():
    """备用：通过东方财富 H5 端点获取历史 klines（与主端点同后端、同格式）"""
    params = {
        "secid": f"{MARKET_NUM}.{STOCK_CODE}",
        "fields1": "f1,f2,f3,f7",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65",
        "klt": "101",
        "lmt": "10",
        "_": int(time.time() * 1000),
    }
    r = requests.get(EM_H5_HISTORY_URL, params=params, headers={"User-Agent": UA}, timeout=15)
    r.raise_for_status()
    data_json = r.json()
    klines = data_json.get("data", {}).get("klines") or []
    return klines


def collect_fund_flow():
    """
    采集当日资金流向数据，返回 dict 或 None（无数据/非交易日）。
    优先使用 ak.stock_individual_fund_flow；失败回退到 H5 端点。
    """
    klines = None
    source = ""

    # 主路：AKShare 标准接口
    try:
        df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
        if df is not None and len(df) > 0:
            # akshare 返回按日期升序，最后一条是最新交易日
            latest = df.iloc[-1]
            trade_date = str(latest.get("日期", "")).strip()
            if trade_date:
                # 重组为 klines 字符串以便复用解析逻辑
                klines = [
                    ",".join([
                        trade_date,
                        str(latest.get("主力净流入-净额", "0")),
                        str(latest.get("小单净流入-净额", "0")),
                        str(latest.get("中单净流入-净额", "0")),
                        str(latest.get("大单净流入-净额", "0")),
                        str(latest.get("超大单净流入-净额", "0")),
                        str(latest.get("主力净流入-净占比", "0")),
                        str(latest.get("小单净流入-净占比", "0")),
                        str(latest.get("中单净流入-净占比", "0")),
                        str(latest.get("大单净流入-净占比", "0")),
                        str(latest.get("超大单净流入-净占比", "0")),
                        str(latest.get("收盘价", "0")),
                        str(latest.get("涨跌幅", "0")),
                        "0", "0",
                    ])
                ]
                source = "akshare(stock_individual_fund_flow)"
    except Exception as e:
        print(f"[WARN] AKShare 主接口异常: {e}")
        print("[INFO] 回退到东方财富 H5 端点（同后端、同数据格式）")

    # 备路：H5 端点
    if not klines:
        try:
            klines = fetch_via_h5()
            source = "eastmoney_h5_fallback"
        except Exception as e:
            print(f"[ERROR] H5 备用端点也失败: {e}")
            raise

    parsed = _parse_klines(klines)
    if parsed is None:
        return None

    # 非交易日判断：最新数据日期不是今天，则静默跳过
    today_str = datetime.now().strftime("%Y-%m-%d")
    if not parsed["trade_date"].startswith(today_str):
        print(f"[INFO] 最新交易日为 {parsed['trade_date']}，今天 {today_str} 非交易日或收盘后数据未更新")
        return None

    parsed["source"] = source
    return parsed


def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def save_state(state):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[WARN] 状态写入失败: {e}")


def has_changed(prev, curr):
    """比较关键数值是否变化"""
    if prev is None:
        return True
    if prev.get("trade_date") != curr.get("trade_date"):
        return True
    keys = ["main_net", "super_large_net", "large_net", "medium_net", "small_net", "signal"]
    for k in keys:
        pv = prev.get(k)
        cv = curr.get(k)
        if k != "signal":
            try:
                if abs(float(pv) - float(cv)) > 1e-6:
                    return True
                continue
            except (TypeError, ValueError):
                pass
        if str(pv) != str(cv):
            return True
    return False


def build_card(curr):
    """构建飞书交互式消息卡片"""
    signal = curr["signal"]
    signal_color = "green" if signal == "买入" else "red"
    main_dir_emoji = "🟢" if signal == "买入" else "🔴"

    title = f"洛阳钼业(603993) 资金流向信号 - {curr['trade_date']}"

    def line(name, val):
        try:
            v = float(val)
            sign = "↑" if v >= 0 else "↓"
        except (TypeError, ValueError):
            sign = ""
        return f"**{name}**：{fmt_amount(val)} {sign}"

    content_lines = [
        f"**交易日期**：{curr['trade_date']}",
        f"**收盘价**：{curr.get('close_price', 'N/A')} 元   **涨跌幅**：{curr.get('pct_change', 'N/A')}%",
        "",
        f"{main_dir_emoji} **主力净流入**：{fmt_amount(curr.get('main_net'))}",
        "",
        line("超大单净流入", curr.get("super_large_net")),
        line("大单净流入", curr.get("large_net")),
        line("中单净流入", curr.get("medium_net")),
        line("小单净流入", curr.get("small_net")),
        "",
        f"**主力信号结论**：主力{signal}信号",
    ]
    content = "\n".join(content_lines)

    card = {
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": signal_color,
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": content}},
            {
                "tag": "note",
                "elements": [
                    {
                        "tag": "plain_text",
                        "content": f"数据来源：AKShare / 东方财富资金流向 603993（via {curr.get('source', 'akshare')}）",
                    }
                ],
            },
        ],
    }
    return {"msg_type": "interactive", "card": card}


def push_feishu(card_body):
    """推送飞书消息，失败重试 1 次"""
    last_err = None
    for attempt in range(2):
        try:
            resp = requests.post(
                FEISHU_WEBHOOK,
                headers={"Content-Type": "application/json"},
                data=json.dumps(card_body, ensure_ascii=False).encode("utf-8"),
                timeout=10,
            )
            if resp.status_code == 200:
                try:
                    rj = resp.json()
                    # 飞书成功响应：StatusCode=0 或 code=0
                    if rj.get("StatusCode") == 0 or rj.get("code") == 0:
                        return True, "推送成功"
                    return False, f"飞书业务错误：{rj}"
                except Exception:
                    return True, "HTTP 200，响应非JSON"
            last_err = f"HTTP {resp.status_code}: {resp.text[:200]}"
        except Exception as e:
            last_err = str(e)
        if attempt == 0:
            print(f"[WARN] 第1次推送失败，重试中... 原因: {last_err}")
    return False, f"推送失败：{last_err}"


def main():
    print(f"=== 洛阳钼业(603993) 资金流向监控 启动 @ {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} ===")

    # 1. 采集数据
    try:
        curr = collect_fund_flow()
    except Exception as e:
        print(f"[ERROR] 数据采集异常: {e}")
        traceback.print_exc()
        print("运行结果：采集失败，本次不推送。")
        return

    if curr is None:
        print("运行结果：当日无新交易数据（非交易日/节假日/数据未更新），静默跳过。")
        return

    print(
        f"[INFO] 采集成功（via {curr.get('source')}） 交易日={curr['trade_date']} "
        f"主力净流入={fmt_amount(curr.get('main_net'))} 信号={curr['signal']}"
    )

    # 2. 状态对比
    prev = load_state()
    if not has_changed(prev, curr):
        print(f"运行结果：同一交易日 {curr['trade_date']} 且关键数值未变化，静默跳过。")
        return

    # 3. 推送飞书
    card_body = build_card(curr)
    ok, msg = push_feishu(card_body)
    print(f"[INFO] 飞书推送：{msg}")

    # 4. 保存状态（仅推送成功后保存）
    if ok:
        save_state({
            "trade_date": curr["trade_date"],
            "main_net": curr.get("main_net"),
            "super_large_net": curr.get("super_large_net"),
            "large_net": curr.get("large_net"),
            "medium_net": curr.get("medium_net"),
            "small_net": curr.get("small_net"),
            "signal": curr["signal"],
            "close_price": curr.get("close_price"),
            "pct_change": curr.get("pct_change"),
            "source": curr.get("source"),
            "pushed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        })
        print("运行结果：检测到变化，已推送到飞书并更新状态文件。")
        print("推送内容摘要：")
        print(f"  - 交易日期：{curr['trade_date']}")
        print(f"  - 收盘价 / 涨跌幅：{curr.get('close_price')} / {curr.get('pct_change')}%")
        print(f"  - 主力净流入：{fmt_amount(curr.get('main_net'))} → 主力{curr['signal']}信号")
        print(f"  - 超大单：{fmt_amount(curr.get('super_large_net'))}")
        print(f"  - 大单：{fmt_amount(curr.get('large_net'))}")
        print(f"  - 中单：{fmt_amount(curr.get('medium_net'))}")
        print(f"  - 小单：{fmt_amount(curr.get('small_net'))}")
    else:
        print("运行结果：检测到变化但推送失败，状态未更新，下次将重试。")


if __name__ == "__main__":
    main()
