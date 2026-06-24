#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号监控
- 收集当日资金流向数据
- 与上次状态对比，有变化才推送到飞书机器人
- 非交易日或无变化则静默跳过

数据源：
  主源：ak.stock_individual_fund_flow(stock="603993", market="sh")  (东方财富)
  备源：同花顺 stockpage.10jqka.com.cn 页面抓取（当主源不可达时自动降级）
  行情佐证：ak.stock_zh_a_spot_em() 或新浪 hq.sinajs.cn
"""

import json
import os
import sys
import datetime
import traceback

import requests
from bs4 import BeautifulSoup

try:
    import akshare as ak
except Exception as e:
    print(f"[ERROR] 导入 akshare 失败: {e}")
    sys.exit(1)


# ===== 配置 =====
STOCK_CODE = "603993"
MARKET = "sh"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"
THS_FUNDS_URL = f"http://stockpage.10jqka.com.cn/{STOCK_CODE}/funds/"
SINA_QUOTE_URL = f"https://hq.sinajs.cn/list=sh{STOCK_CODE}"

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"


def fmt_amount(val):
    """格式化金额（元 -> 万/亿），保留 2 位小数"""
    try:
        v = float(val)
    except Exception:
        return str(val)
    if v == 0:
        return "0"
    unit = "元"
    num = v
    if abs(v) >= 1e8:
        num = v / 1e8
        unit = "亿元"
    elif abs(v) >= 1e4:
        num = v / 1e4
        unit = "万元"
    return f"{num:.2f}{unit}"


def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[WARN] 读取状态文件失败: {e}")
        return None


def save_state(state):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[ERROR] 写入状态文件失败: {e}")


# ===== 数据采集 =====

def fetch_fund_flow_em():
    """
    主源：东方财富 ak.stock_individual_fund_flow
    返回最新一行 dict，字段：日期、收盘价、涨跌幅、主力净流入-净额、超大单净流入-净额、
    大单净流入-净额、中单净流入-净额、小单净流入-净额
    单位：元
    """
    df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
    if df is None or len(df) == 0:
        return None
    latest = df.iloc[-1].to_dict()
    return latest


def fetch_fund_flow_ths():
    """
    备源：同花顺 stockpage 个股资金流向页面抓取
    返回最新一行 dict，字段与主源对齐
    单位：元（页面为万元，这里 *10000 转换）
    """
    r = requests.get(
        THS_FUNDS_URL,
        headers={"User-Agent": UA},
        timeout=15,
    )
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "lxml")

    # 优先取 id=history_table（标准历史资金流），其次 history_table_free（自由流通）
    table = soup.find("div", id="history_table")
    if table is None:
        table = soup.find("div", id="history_table_free")
    if table is None:
        # 退化：取第一个 m_table_3
        table = soup.find("table", class_="m_table_3")
    if table is None:
        return None

    tbl = table.find("table")
    if tbl is None:
        return None

    rows = tbl.find_all("tr")
    if len(rows) < 3:
        return None

    # 表头结构（2 行表头 + 数据行）:
    # 日期 | 收盘价 | 涨跌幅 | 资金净流入 | 5日主力净额 | 大单(主力)净额 | 净占比 | 中单净额 | 净占比 | 小单净额 | 净占比
    data_row = rows[2]
    cells = [c.get_text(strip=True) for c in data_row.find_all("td")]
    if len(cells) < 11:
        return None

    trade_date_raw = cells[0]  # 20260624
    close_price = cells[1]
    chg_pct = cells[2]
    total_net_wan = cells[3]  # 资金净流入（万元）
    _5d_main_wan = cells[4]   # 5日主力净额（万元）
    main_net_wan = cells[5]   # 大单(主力)净额（万元）
    main_pct = cells[6]
    mid_net_wan = cells[7]    # 中单净额（万元）
    mid_pct = cells[8]
    small_net_wan = cells[9]  # 小单净额（万元）
    small_pct = cells[10]

    # 日期格式统一为 YYYY-MM-DD
    try:
        d = datetime.datetime.strptime(trade_date_raw, "%Y%m%d").date()
        trade_date = d.isoformat()
    except Exception:
        trade_date = trade_date_raw

    def to_yuan(s):
        try:
            return float(s) * 1e4  # 万元 -> 元
        except Exception:
            return 0.0

    return {
        "日期": trade_date,
        "收盘价": float(close_price),
        "涨跌幅": float(chg_pct.replace("%", "")),
        "主力净流入-净额": to_yuan(main_net_wan),       # 大单(主力)
        "超大单净流入-净额": None,                        # 同花顺不单独提供
        "大单净流入-净额": to_yuan(main_net_wan),         # 同花顺大单=主力
        "中单净流入-净额": to_yuan(mid_net_wan),
        "小单净流入-净额": to_yuan(small_net_wan),
        "_total_net": to_yuan(total_net_wan),
        "_source": "ths",
    }


def fetch_spot_em():
    """东方财富行情，失败返回 None"""
    try:
        df = ak.stock_zh_a_spot_em()
        if df is None or len(df) == 0:
            return None
        row = df[df["代码"] == STOCK_CODE]
        if len(row) == 0:
            return None
        return row.iloc[0].to_dict()
    except Exception as e:
        print(f"[WARN] 获取东方财富行情失败: {e}")
        return None


def fetch_spot_sina():
    """新浪行情，失败返回 None"""
    try:
        r = requests.get(
            SINA_QUOTE_URL,
            headers={"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"},
            timeout=10,
        )
        r.encoding = "gbk"
        line = r.text.strip()
        # var hq_str_sh603993="洛阳钼业,18.9,19.49,18.98,...";
        seg = line.split('"')[1]
        parts = seg.split(",")
        return {
            "name": parts[0],
            "open": float(parts[1]),
            "pre_close": float(parts[2]),
            "price": float(parts[3]),
            "high": float(parts[4]),
            "low": float(parts[5]),
            "date": parts[30],
            "time": parts[31],
        }
    except Exception as e:
        print(f"[WARN] 获取新浪行情失败: {e}")
        return None


# ===== 数据标准化 =====

def normalize(raw):
    """将采集结果标准化为状态 dict（金额单位：元）"""
    def pick(*keys):
        for k in keys:
            if k in raw and raw[k] is not None:
                return raw[k]
        return None

    trade_date = str(pick("日期", "date", "trade_date"))
    main_net = pick("主力净流入-净额", "主力净流入净额", "main_net")
    huge_net = pick("超大单净流入-净额", "超大单净流入净额", "huge_net")
    big_net = pick("大单净流入-净额", "大单净流入净额", "big_net")
    mid_net = pick("中单净流入-净额", "中单净流入净额", "mid_net")
    small_net = pick("小单净流入-净额", "小单净流入净额", "small_net")

    def f(x):
        try:
            return float(x)
        except Exception:
            return 0.0

    main_net_f = f(main_net)
    signal = "买入" if main_net_f >= 0 else "卖出"

    return {
        "trade_date": trade_date,
        "main_net": main_net_f,
        "huge_net": f(huge_net) if huge_net is not None else None,
        "big_net": f(big_net) if big_net is not None else None,
        "mid_net": f(mid_net),
        "small_net": f(small_net),
        "signal": signal,
        "source": raw.get("_source", "em"),
    }


# ===== 状态对比 =====

def state_changed(prev, curr):
    """判断是否需要推送：新交易日 或 关键数值变化"""
    if prev is None:
        return True
    if prev.get("trade_date") != curr.get("trade_date"):
        return True
    # 同一交易日，比较关键数值
    if prev.get("signal") != curr.get("signal"):
        return True
    if abs(float(prev.get("main_net", 0)) - float(curr.get("main_net", 0))) > 1e-6:
        return True
    if abs(float(prev.get("big_net", 0) or 0) - float(curr.get("big_net", 0) or 0)) > 1e-6:
        return True
    if abs(float(prev.get("huge_net", 0) or 0) - float(curr.get("huge_net", 0) or 0)) > 1e-6:
        return True
    return False


# ===== 飞书推送 =====

def build_card(curr, spot):
    """构建飞书交互式消息卡片"""
    main_net = curr["main_net"]
    signal = curr["signal"]
    if signal == "买入":
        signal_color = "green"
        signal_emoji = "🟢"
        signal_text = "主力买入"
    else:
        signal_color = "red"
        signal_emoji = "🔴"
        signal_text = "主力卖出"

    lines = []
    lines.append(f"**交易日期：** {curr['trade_date']}")
    if spot:
        if "price" in spot:
            price = spot.get("price")
            pre = spot.get("pre_close")
            chg = ((price - pre) / pre * 100) if pre else None
            lines.append(
                f"**最新价：** {price}   **涨跌幅：** {chg:.2f}%" if chg is not None else f"**最新价：** {price}"
            )
        elif "最新价" in spot:
            lines.append(f"**最新价：** {spot.get('最新价')}   **涨跌幅：** {spot.get('涨跌幅')}%")
    lines.append(
        f"**主力净流入：** {fmt_amount(main_net)}  {signal_emoji} {signal_text}"
    )
    huge = curr.get("huge_net")
    big = curr.get("big_net")
    if huge is not None:
        lines.append(f"**超大单净流入：** {fmt_amount(huge)}")
    else:
        lines.append("**超大单净流入：** 数据源未单独提供（已并入大单）")
    if big is not None:
        lines.append(f"**大单净流入：** {fmt_amount(big)}")
    else:
        lines.append(f"**大单净流入：** {fmt_amount(main_net)}（含超大单）")
    lines.append(f"**中单净流入：** {fmt_amount(curr['mid_net'])}")
    lines.append(f"**小单净流入：** {fmt_amount(curr['small_net'])}")
    lines.append(f"**主力信号结论：** {signal_emoji} **{signal_text}**")

    src_tag = "东方财富" if curr.get("source") == "em" else "同花顺"
    content = "\n".join(lines)

    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {
                "tag": "plain_text",
                "content": f"洛阳钼业(603993) 资金流向信号 - {curr['trade_date']}",
            },
            "template": signal_color,
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": content}},
            {"tag": "hr"},
            {
                "tag": "note",
                "elements": [
                    {
                        "tag": "plain_text",
                        "content": f"数据来源：AKShare/{src_tag} | 本消息仅在有变化时推送",
                    }
                ],
            },
        ],
    }
    return {"msg_type": "interactive", "card": card}


def push_feishu(payload, retry=1):
    """推送飞书，失败重试 1 次"""
    last_err = None
    for attempt in range(retry + 1):
        try:
            resp = requests.post(
                FEISHU_WEBHOOK,
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=10,
            )
            if resp.status_code == 200:
                data = resp.json()
                code = data.get("code", data.get("StatusCode"))
                if code in (0, None):
                    return True, data
                return False, data
            return False, f"HTTP {resp.status_code}: {resp.text}"
        except Exception as e:
            last_err = e
            print(f"[WARN] 飞书推送第 {attempt+1} 次失败: {e}")
    return False, str(last_err)


# ===== 辅助 =====

def is_today(trade_date):
    """判断 trade_date 是否为今天"""
    try:
        s = str(trade_date).replace("-", "").replace("/", "")
        today = datetime.date.today().strftime("%Y%m%d")
        return s == today
    except Exception:
        return False


# ===== 主流程 =====

def main():
    print(f"===== 洛阳钼业(603993) 监控运行 {datetime.datetime.now()} =====")

    # 1. 采集资金流向数据：先主源，失败降级备源
    raw = None
    source_tag = ""
    try:
        print("[INFO] 尝试主源 ak.stock_individual_fund_flow ...")
        raw = fetch_fund_flow_em()
        if raw is not None:
            source_tag = "em"
            print(f"[INFO] 主源成功: 日期={raw.get('日期')}")
    except Exception as e:
        print(f"[WARN] 主源失败: {e}")

    if raw is None:
        try:
            print("[INFO] 降级备源：同花顺 stockpage 抓取 ...")
            raw = fetch_fund_flow_ths()
            if raw is not None:
                source_tag = "ths"
                print(f"[INFO] 备源成功: 日期={raw.get('日期')}")
        except Exception as e:
            print(f"[ERROR] 备源也失败: {e}")
            traceback.print_exc()

    if raw is None:
        print("运行结果：数据获取失败（主源+备源均不可用），静默退出")
        return

    curr = normalize(raw)
    print(f"[INFO] 最新数据: trade_date={curr['trade_date']} main_net={fmt_amount(curr['main_net'])} signal={curr['signal']} source={curr['source']}")

    # 2. 非交易日过滤
    if not is_today(curr["trade_date"]):
        print(
            f"运行结果：最新数据日期 {curr['trade_date']} 非今日（非交易日或未更新），静默跳过"
        )
        return

    # 3. 状态对比
    prev = load_state()
    if not state_changed(prev, curr):
        print(
            f"运行结果：同一交易日 {curr['trade_date']} 且关键数值未变化，静默跳过"
        )
        return

    # 4. 获取行情佐证
    spot = None
    try:
        spot = fetch_spot_em()
    except Exception as e:
        print(f"[WARN] 东方财富行情异常: {e}")
    if spot is None:
        spot = fetch_spot_sina()

    # 5. 推送飞书
    payload = build_card(curr, spot)
    ok, info = push_feishu(payload, retry=1)
    if ok:
        save_state(curr)
        print(f"运行结果：已推送飞书 ✅ 信号={curr['signal']} 主力净流入={fmt_amount(curr['main_net'])}")
        print(f"[推送内容摘要] 交易日={curr['trade_date']} 信号={curr['signal']} "
              f"主力={fmt_amount(curr['main_net'])} "
              f"大单={fmt_amount(curr['big_net']) if curr['big_net'] is not None else 'N/A'} "
              f"超大单={fmt_amount(curr['huge_net']) if curr['huge_net'] is not None else 'N/A'} "
              f"中单={fmt_amount(curr['mid_net'])} 小单={fmt_amount(curr['small_net'])}")
    else:
        print(f"运行结果：飞书推送失败 ❌ 原因: {info}")


if __name__ == "__main__":
    main()
