#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号监控

每个交易日收盘后:
1. 采集东方财富个股资金流向 (主力/超大单/大单/中单/小单净流入)
2. 与 /workspace/luoyang_moly_state.json 中上次状态对比
3. 同一交易日且关键数值未变化 -> 静默跳过
   新交易日或关键数值变化 -> 推送飞书机器人交互式卡片
4. 非交易日 (无当日新数据) -> 静默跳过

数据源: AKShare ak.stock_individual_fund_flow(stock="603993", market="sh")
        该接口底层为东方财富 push2his.eastmoney.com。
        注: 当前沙箱网络中 push2his 会丢弃 HTTP/1.1 请求 (返回空响应),
        因此当 akshare 调用失败时, 自动回退到用 HTTP/1.0 直连同一接口,
        解析逻辑与 akshare 完全一致, 返回相同结构的 DataFrame。
"""

import json
import os
import socket
import subprocess
import time
from datetime import datetime
from urllib.parse import urlencode

import requests

# 全局兜底超时, 防止网络挂死
socket.setdefaulttimeout(30)

STOCK = "603993"
MARKET = "sh"
SECID = "1.603993"  # 上海主板 market=1
NAME = "洛阳钼业"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"

EM_FFLOW_URL = "https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get"
SINA_HQ_URL = "https://hq.sinajs.cn/list=sh603993"

# 东方财富 fields2 顺序 (与 akshare 一致):
# 日期, 主力净额, 小单净额, 中单净额, 大单净额, 超大单净额,
# 主力占比, 小单占比, 中单占比, 大单占比, 超大单占比, 收盘价, 涨跌幅, -, -
EM_COLUMNS = [
    "日期", "主力净流入-净额", "小单净流入-净额", "中单净流入-净额", "大单净流入-净额",
    "超大单净流入-净额", "主力净流入-净占比", "小单净流入-净占比", "中单净流入-净占比",
    "大单净流入-净占比", "超大单净流入-净占比", "收盘价", "涨跌幅", "-", "-",
]
EM_SELECT = [
    "日期", "收盘价", "涨跌幅", "主力净流入-净额", "主力净流入-净占比",
    "超大单净流入-净额", "超大单净流入-净占比", "大单净流入-净额", "大单净流入-净占比",
    "中单净流入-净额", "中单净流入-净占比", "小单净流入-净额", "小单净流入-净占比",
]


def _coerce_df(df):
    """将原始字符串 DataFrame 转换为 akshare 一致的类型 (复刻 akshare 逻辑)。"""
    import pandas as pd

    df = df[EM_SELECT].copy()
    df["日期"] = pd.to_datetime(df["日期"], errors="coerce").dt.date
    for c in EM_SELECT:
        if c == "日期":
            continue
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def fetch_via_akshare():
    """主路径: 使用 AKShare 开源库 (用户指定接口)。"""
    import akshare as ak

    df = ak.stock_individual_fund_flow(stock=STOCK, market=MARKET)
    if df is None or len(df) == 0:
        raise RuntimeError("akshare 返回空数据")
    return df


def fetch_via_http10():
    """回退路径: 用 HTTP/1.0 直连东方财富 push2his 同一接口 (该服务器在当前网络丢弃 HTTP/1.1)。
    解析逻辑与 akshare.stock_individual_fund_flow 完全一致。"""
    import pandas as pd

    params = {
        "lmt": "0",
        "klt": "101",
        "secid": SECID,
        "fields1": "f1,f2,f3,f7",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65",
        "ut": "b2884a393a59ad64002292a3e90d46a5",
        "_": str(int(time.time() * 1000)),
    }
    url = EM_FFLOW_URL + "?" + urlencode(params)
    proc = subprocess.run(
        [
            "curl", "-s", "-m", "30", "--http1.0",
            "-H", "User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "-H", "Referer: https://data.eastmoney.com/zjlx/603993.html",
            "-H", "Accept: */*",
            url,
        ],
        capture_output=True,
        text=True,
        timeout=40,
    )
    out = (proc.stdout or "").strip()
    if not out:
        raise RuntimeError(
            f"push2his 空响应 (curl rc={proc.returncode}, stderr={proc.stderr[:200]!r})"
        )
    data_json = json.loads(out)
    if not data_json.get("data") or not data_json["data"].get("klines"):
        raise RuntimeError(f"push2his 返回无 klines 数据: {out[:200]}")
    klines = data_json["data"]["klines"]
    rows = [item.split(",") for item in klines]
    raw = pd.DataFrame(rows, columns=EM_COLUMNS)
    return _coerce_df(raw)


def _retry(fn, attempts, backoff, label):
    """带退避的重试封装。成功返回结果, 全部失败抛最后一次异常。"""
    last_err = None
    for i in range(attempts):
        try:
            return fn()
        except Exception as e:
            last_err = e
            if i < attempts - 1:
                time.sleep(backoff)
    raise RuntimeError(f"{label} 重试 {attempts} 次均失败: {last_err!r}")


def fetch_fund_flow():
    """采集资金流向: 先 akshare (带重试), 失败则 HTTP/1.0 直连同一接口 (带重试)。
    返回 (df, source)。东方财富 push2his 在当前网络偶发丢连接, 故加重试退避。"""
    ak_err = None
    try:
        df = _retry(fetch_via_akshare, attempts=3, backoff=4, label="akshare")
        return df, "akshare"
    except Exception as e:
        ak_err = e

    try:
        df = _retry(fetch_via_http10, attempts=4, backoff=5, label="http1.0")
        return df, f"http1.0-fallback (akshare 失败: {ak_err!r})"
    except Exception as e2:
        raise RuntimeError(
            f"数据采集全部失败: akshare={ak_err!r}; http1.0={e2!r}"
        )


def fetch_sina_spot():
    """辅以新浪最新行情佐证 (可选, 失败不影响主流程)。"""
    try:
        r = requests.get(
            SINA_HQ_URL,
            headers={"Referer": "https://finance.sina.com.cn/"},
            timeout=10,
        )
        r.encoding = "gbk"
        line = r.text.strip()
        # var hq_str_sh603993="名称,今开,昨收,最新价,最高,最低,...,日期,时间,...";
        if "=" in line and '"' in line:
            payload = line.split('="', 1)[1].rstrip('";')
            parts = payload.split(",")
            if len(parts) >= 4:
                return {
                    "name": parts[0],
                    "open": parts[1],
                    "prev_close": parts[2],
                    "price": parts[3],
                    "high": parts[4],
                    "low": parts[5],
                    "date": parts[30] if len(parts) > 30 else "",
                    "time": parts[31] if len(parts) > 31 else "",
                }
    except Exception:
        return None
    return None


def fmt_yuan(val):
    """元 -> 亿元字符串 (保留2位, 带正负号)。"""
    if val is None:
        return "--"
    yi = float(val) / 1e8
    sign = "+" if yi >= 0 else ""
    return f"{sign}{yi:.2f} 亿元"


def fmt_pct(val):
    if val is None:
        return "--"
    return f"{float(val):+.2f}%"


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


def state_equal(prev, cur):
    """同一交易日且关键数值未变化。"""
    if not prev:
        return False
    if prev.get("trade_date") != cur.get("trade_date"):
        return False
    keys = ["main_net", "super_large_net", "large_net", "signal"]
    for k in keys:
        pv = prev.get(k)
        cv = cur.get(k)
        if isinstance(pv, (int, float)) and isinstance(cv, (int, float)):
            if round(float(pv)) != round(float(cv)):
                return False
        elif pv != cv:
            return False
    return True


def build_card(cur, spot, signal):
    """构建飞书交互式消息卡片。买入绿色 / 卖出红色。"""
    is_buy = signal == "买入"
    color = "green" if is_buy else "red"
    arrow = "⬆️ 主力买入" if is_buy else "⬇️ 主力卖出"
    main_str = fmt_yuan(cur["main_net"])

    title = f"{NAME}({STOCK}) 资金流向信号 - {cur['trade_date']}"

    def colored(text, c):
        return f"<font color='{c}'>{text}</font>"

    main_line = colored(f"主力净流入: {main_str}  {arrow}", color)

    detail_lines = [
        f"超大单净流入: {fmt_yuan(cur['super_large_net'])}  ({fmt_pct(cur['super_large_pct'])})",
        f"大单净流入:   {fmt_yuan(cur['large_net'])}  ({fmt_pct(cur['large_pct'])})",
        f"中单净流入:   {fmt_yuan(cur['medium_net'])}  ({fmt_pct(cur['medium_pct'])})",
        f"小单净流入:   {fmt_yuan(cur['small_net'])}  ({fmt_pct(cur['small_pct'])})",
    ]
    detail = "\n".join(detail_lines)

    quote = f"收盘价 {cur['close']}  涨跌幅 {fmt_pct(cur['pct'])}"
    if spot and spot.get("price"):
        quote += f"\n最新行情(新浪): 现价 {spot['price']}  时间 {spot.get('date','')} {spot.get('time','')}"

    conclusion = colored(f"结论: 主力{signal}", color)

    card = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": color,
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": main_line}},
                {"tag": "hr"},
                {"tag": "div", "text": {"tag": "lark_md", "content": detail}},
                {"tag": "hr"},
                {"tag": "div", "text": {"tag": "lark_md", "content": quote}},
                {"tag": "div", "text": {"tag": "lark_md", "content": conclusion}},
            ],
        },
    }
    return card


def push_feishu(card):
    """推送飞书, 失败重试1次。返回 (ok, info)。"""
    last_err = None
    for attempt in range(2):
        try:
            r = requests.post(
                FEISHU_WEBHOOK,
                headers={"Content-Type": "application/json"},
                data=json.dumps(card, ensure_ascii=False).encode("utf-8"),
                timeout=15,
            )
            body = r.text
            if r.status_code == 200:
                try:
                    resp = r.json()
                    if resp.get("StatusCode", resp.get("code", 0)) in (0, None) or \
                       resp.get("StatusMessage", resp.get("msg", "")) in ("success", ""):
                        return True, f"推送成功 (attempt={attempt+1}) resp={body[:120]}"
                    # 飞书成功通常返回 {"StatusCode":0,"StatusMessage":"success"} 或 {"code":0,...}
                    if "success" in body.lower() or '"StatusCode":0' in body or '"code":0' in body:
                        return True, f"推送成功 (attempt={attempt+1}) resp={body[:120]}"
                    last_err = f"飞书业务错误 resp={body[:200]}"
                except Exception:
                    last_err = f"飞书响应非JSON resp={body[:200]}"
            else:
                last_err = f"HTTP {r.status_code} resp={body[:200]}"
        except Exception as e:
            last_err = f"请求异常: {e!r}"
        if attempt == 0:
            time.sleep(2)
    return False, last_err or "推送失败"


def main():
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 开始采集 {NAME}({STOCK}) 资金流向...")

    # 1. 采集资金流向
    try:
        df, source = fetch_fund_flow()
    except Exception as e:
        print(f"[跳过] 数据采集失败, 不推送不更新状态: {e}")
        return

    print(f"[采集] 数据来源: {source}; 共 {len(df)} 条记录")

    # 2. 取最新一行
    latest = df.iloc[-1]
    trade_date = latest["日期"]  # date 对象
    trade_date_str = trade_date.strftime("%Y-%m-%d") if hasattr(trade_date, "strftime") else str(trade_date)

    today_str = datetime.now().strftime("%Y-%m-%d")
    print(f"[采集] 最新交易日: {trade_date_str}; 系统今日: {today_str}")

    # 3. 非交易日处理: 最新数据日期 < 今日 -> 今日无新交易数据, 静默跳过
    if trade_date_str < today_str:
        print(f"[跳过] 最新交易数据为 {trade_date_str}, 非今日交易日 (周末/节假日或盘前), 静默跳过。")
        return
    if trade_date_str > today_str:
        print(f"[跳过] 数据日期 {trade_date_str} 异常(晚于今日), 静默跳过。")
        return

    # 4. 组装当前状态
    cur = {
        "trade_date": trade_date_str,
        "main_net": float(latest["主力净流入-净额"]),
        "main_pct": float(latest["主力净流入-净占比"]),
        "super_large_net": float(latest["超大单净流入-净额"]),
        "super_large_pct": float(latest["超大单净流入-净占比"]),
        "large_net": float(latest["大单净流入-净额"]),
        "large_pct": float(latest["大单净流入-净占比"]),
        "medium_net": float(latest["中单净流入-净额"]),
        "medium_pct": float(latest["中单净流入-净占比"]),
        "small_net": float(latest["小单净流入-净额"]),
        "small_pct": float(latest["小单净流入-净占比"]),
        "close": float(latest["收盘价"]),
        "pct": float(latest["涨跌幅"]),
    }
    cur["signal"] = "买入" if cur["main_net"] > 0 else ("卖出" if cur["main_net"] < 0 else "中性")

    print(
        f"[数据] {trade_date_str} | 主力净流入 {fmt_yuan(cur['main_net'])} ({fmt_pct(cur['main_pct'])}) "
        f"| 超大单 {fmt_yuan(cur['super_large_net'])} | 大单 {fmt_yuan(cur['large_net'])} "
        f"| 收盘 {cur['close']} {fmt_pct(cur['pct'])} | 信号: 主力{cur['signal']}"
    )

    # 5. 状态对比
    prev = load_state()
    if state_equal(prev, cur):
        print(f"[跳过] 与上次状态相同 (交易日 {trade_date_str}, 关键数值未变化), 静默跳过, 不推送。")
        return

    reason = "首次运行" if prev is None else (
        f"新交易日 (上次: {prev.get('trade_date')})" if prev.get("trade_date") != trade_date_str
        else "关键数值发生变化"
    )
    print(f"[变更] 触发推送原因: {reason}")

    # 6. 辅以新浪最新行情佐证 (可选)
    spot = fetch_sina_spot()
    if spot:
        print(f"[佐证] 新浪行情: 现价 {spot.get('price')} ({spot.get('date')} {spot.get('time')})")
    else:
        print("[佐证] 新浪行情获取失败或为空, 已忽略 (不影响推送)")

    # 7. 推送飞书
    card = build_card(cur, spot, cur["signal"])
    ok, info = push_feishu(card)
    if ok:
        print(f"[推送] {info}")
        # 推送成功后写入状态
        save_state(cur)
        print(f"[状态] 已保存最新状态到 {STATE_FILE}")
    else:
        print(f"[推送失败] {info} (状态未更新, 下次运行会重试推送)")


if __name__ == "__main__":
    main()
