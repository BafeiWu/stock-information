#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号监控
- 每个交易日收盘后采集资金流向数据
- 与上次状态对比，有变化才推送到飞书
- 非交易日或无变化静默跳过

数据源策略:
  主: ak.stock_individual_fund_flow(stock="603993", market="sh")  [东方财富-含主力/超大单/大单/中单/小单拆分]
  兜底: ak.stock_fund_flow_individual(symbol="即时") + 过滤 603993 [同花顺-仅总净额]
"""

import json
import os
import datetime
import traceback

import requests

try:
    import akshare as ak
except Exception as e:
    print(f"[ERROR] 导入 akshare 失败: {e}")
    ak = None

# ============ 配置 ============
STOCK_CODE = "603993"
STOCK_NAME = "洛阳钼业"
MARKET = "sh"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"


# ============ 工具函数 ============
def fmt_money(amount):
    """格式化金额：支持字符串带'亿/万'与纯数值"""
    if amount is None:
        return "N/A"
    # 字符串已含单位 (THS 返回 "10.94亿")
    if isinstance(amount, str):
        s = amount.strip()
        if any(u in s for u in ("亿", "万", "元")):
            return s
        try:
            v = float(s)
        except Exception:
            return s
    else:
        try:
            v = float(amount)
        except Exception:
            return str(amount)
    if abs(v) >= 1e8:
        return f"{v / 1e8:.4f} 亿"
    elif abs(v) >= 1e4:
        return f"{v / 1e4:.4f} 万"
    else:
        return f"{v:.2f} 元"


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


# ============ 数据采集 ============
def fetch_em_fund_flow():
    """
    东方财富 stock_individual_fund_flow：返回含 主力/超大单/大单/中单/小单 拆分。
    失败时返回 (None, error_msg)
    """
    df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
    if df is None or len(df) == 0:
        return None, "empty dataframe"

    latest = df.iloc[-1]

    def get_col(keywords):
        for kw in keywords:
            for c in df.columns:
                if kw in str(c):
                    return latest[c]
        return None

    record = {
        "数据源": "东方财富",
        "日期": str(get_col(["日期", "date"])),
        "收盘价": get_col(["收盘价", "收盘"]),
        "涨跌幅": get_col(["涨跌幅"]),
        "主力净流入": get_col(["主力净流入-净额", "主力净流入额"]),
        "主力净流入占比": get_col(["主力净流入-净占比", "主力净流入占比"]),
        "超大单净流入": get_col(["超大单净流入-净额", "超大单净流入额"]),
        "超大单净流入占比": get_col(["超大单净流入-净占比"]),
        "大单净流入": get_col(["大单净流入-净额", "大单净流入额"]),
        "大单净流入占比": get_col(["大单净流入-净占比"]),
        "中单净流入": get_col(["中单净流入-净额", "中单净流入额"]),
        "中单净流入占比": get_col(["中单净流入-净占比"]),
        "小单净流入": get_col(["小单净流入-净额", "小单净流入额"]),
        "小单净流入占比": get_col(["小单净流入-净占比"]),
    }
    return record, None


def fetch_ths_fund_flow():
    """
    同花顺 stock_fund_flow_individual: 返回全部 A 股当日资金流(即时)。
    仅含 流入资金/流出资金/净额/成交额，无主力拆分；以净额近似主力净流入。
    """
    df = ak.stock_fund_flow_individual(symbol="即时")
    if df is None or len(df) == 0:
        return None, "empty dataframe"
    # 过滤目标股票 (可能有重复行)
    rows = df[df["股票代码"].astype(str) == STOCK_CODE]
    if len(rows) == 0:
        return None, f"{STOCK_CODE} not found in THS result"
    r = rows.iloc[0]
    # 同花顺数据为"即时"汇总，无明确日期，使用今日
    today = datetime.date.today()
    record = {
        "数据源": "同花顺(兜底)",
        "日期": today.strftime("%Y-%m-%d"),
        "收盘价": r.get("最新价"),
        "涨跌幅": r.get("涨跌幅"),
        "换手率": r.get("换手率"),
        "主力净流入": r.get("净额"),  # 用总净额近似
        "流入资金": r.get("流入资金"),
        "流出资金": r.get("流出资金"),
        "成交额": r.get("成交额"),
        # 拆分项不可用
        "超大单净流入": None,
        "大单净流入": None,
        "中单净流入": None,
        "小单净流入": None,
    }
    return record, None


def fetch_quote():
    """获取最新行情作为佐证"""
    try:
        df = ak.stock_zh_a_spot_em()
        if df is None or len(df) == 0:
            return None
        row = df[df["代码"].astype(str) == STOCK_CODE]
        if len(row) == 0:
            return None
        r = row.iloc[0]
        return {
            "最新价": r.get("最新价"),
            "涨跌幅": r.get("涨跌幅"),
            "成交量": r.get("成交量"),
            "成交额": r.get("成交额"),
            "换手率": r.get("换手率"),
        }
    except Exception as e:
        print(f"[WARN] 获取最新行情(stock_zh_a_spot_em)失败: {e}")
        return None


def collect_fund_flow():
    """
    主-备数据源采集。
    返回 (record, source_log)
    """
    source_log = []
    # 1) 主源: 东方财富
    try:
        rec, err = fetch_em_fund_flow()
        if rec is not None:
            source_log.append("东方财富 stock_individual_fund_flow OK")
            return rec, source_log
        source_log.append(f"东方财富 empty: {err}")
    except Exception as e:
        source_log.append(f"东方财富 FAIL: {type(e).__name__}: {str(e)[:120]}")
        print(f"[WARN] 东方财富 stock_individual_fund_flow 异常: {e}")

    # 2) 兜底: 同花顺
    try:
        rec, err = fetch_ths_fund_flow()
        if rec is not None:
            source_log.append("同花顺 stock_fund_flow_individual OK (兜底)")
            return rec, source_log
        source_log.append(f"同花顺 empty: {err}")
    except Exception as e:
        source_log.append(f"同花顺 FAIL: {type(e).__name__}: {str(e)[:120]}")
        print(f"[WARN] 同花顺 stock_fund_flow_individual 异常: {e}")

    return None, source_log


# ============ 信号 & 状态对比 ============
def to_float(v):
    if v is None:
        return None
    if isinstance(v, str):
        s = v.strip()
        # 处理 "10.94亿" / "-4656.70万" / "1.23%"
        sign = 1.0
        if s.startswith("-"):
            sign = -1.0
            s = s[1:]
        elif s.startswith("+"):
            s = s[1:]
        try:
            if "亿" in s:
                return sign * float(s.replace("亿", "")) * 1e8
            if "万" in s:
                return sign * float(s.replace("万", "")) * 1e4
            if "元" in s:
                return sign * float(s.replace("元", ""))
            if "%" in s:
                return sign * float(s.replace("%", ""))
            return sign * float(s)
        except Exception:
            return None
    try:
        return float(v)
    except Exception:
        return None


def detect_signal(main_flow):
    v = to_float(main_flow)
    if v is None:
        return "未知"
    if v > 0:
        return "主力买入"
    elif v < 0:
        return "主力卖出"
    else:
        return "持平"


def state_changed(old, new):
    if old is None:
        return True
    keys = ["日期", "主力净流入", "超大单净流入", "大单净流入", "信号方向"]
    for k in keys:
        ov = old.get(k)
        nv = new.get(k)
        if k in ("主力净流入", "超大单净流入", "大单净流入"):
            fov = to_float(ov)
            fnv = to_float(nv)
            if fov is None or fnv is None:
                if str(ov) != str(nv):
                    return True
            else:
                if abs(fov - fnv) > 1e-6:
                    return True
        else:
            if str(ov) != str(nv):
                return True
    return False


# ============ 飞书卡片 ============
def build_card(record, signal, quote, source_log):
    trade_date = record.get("日期", "N/A")
    main_flow = record.get("主力净流入")
    main_val = to_float(main_flow) or 0.0

    if main_val > 0:
        direction = "主力买入 ↑"
        color = "green"
        title_color = "green"
    elif main_val < 0:
        direction = "主力卖出 ↓"
        color = "red"
        title_color = "red"
    else:
        direction = "持平"
        color = "grey"
        title_color = "grey"

    title = f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {trade_date}"

    def line(label, value, c=None):
        if c:
            return f"**{label}**: <font color='{c}'>{value}</font>"
        return f"**{label}**: {value}"

    elements = []
    # 主力信号结论
    elements.append({
        "tag": "div",
        "text": {
            "tag": "lark_md",
            "content": (
                f"**主力信号结论**: <font color='{color}'>{direction}</font>\n"
                + line("主力净流入", fmt_money(main_flow), color)
            ),
        },
    })
    elements.append({"tag": "hr"})

    # 明细
    detail = [
        line("交易日", trade_date),
        line("数据源", record.get("数据源", "N/A")),
        line("收盘价", record.get("收盘价")),
        line("涨跌幅", record.get("涨跌幅")),
        line("主力净流入", fmt_money(main_flow), color),
        line("主力净流入占比", record.get("主力净流入占比", "N/A")),
        line("超大单净流入", fmt_money(record.get("超大单净流入"))),
        line("超大单净流入占比", record.get("超大单净流入占比", "N/A")),
        line("大单净流入", fmt_money(record.get("大单净流入"))),
        line("大单净流入占比", record.get("大单净流入占比", "N/A")),
        line("中单净流入", fmt_money(record.get("中单净流入"))),
        line("中单净流入占比", record.get("中单净流入占比", "N/A")),
        line("小单净流入", fmt_money(record.get("小单净流入"))),
        line("小单净流入占比", record.get("小单净流入占比", "N/A")),
    ]
    # THS 兜底时额外字段
    if record.get("流入资金") is not None:
        detail.append(line("流入资金(总)", fmt_money(record.get("流入资金"))))
        detail.append(line("流出资金(总)", fmt_money(record.get("流出资金"))))
        detail.append(line("成交额", fmt_money(record.get("成交额"))))
        detail.append(line("换手率", record.get("换手率")))
    elements.append({
        "tag": "div",
        "text": {"tag": "lark_md", "content": "\n".join(detail)},
    })

    # 行情佐证 (可选)
    if quote:
        elements.append({"tag": "hr"})
        q = [
            line("实时最新价", quote.get("最新价")),
            line("实时涨跌幅", quote.get("涨跌幅")),
            line("实时成交额", fmt_money(quote.get("成交额"))),
            line("实时换手率", quote.get("换手率")),
        ]
        elements.append({
            "tag": "div",
            "text": {"tag": "lark_md", "content": "**行情佐证(stock_zh_a_spot_em)**\n" + "\n".join(q)},
        })

    # 数据源日志 (note)
    elements.append({"tag": "hr"})
    elements.append({
        "tag": "note",
        "elements": [
            {"tag": "plain_text", "content": "数据源: " + " | ".join(source_log)},
        ],
    })

    card = {
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": title_color,
        },
        "elements": elements,
    }
    return {"msg_type": "interactive", "card": card}


def push_feishu(payload, retry=1):
    last_err = None
    for attempt in range(retry + 1):
        try:
            resp = requests.post(
                FEISHU_WEBHOOK,
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=15,
            )
            if resp.status_code == 200:
                try:
                    data = resp.json()
                except Exception:
                    data = {}
                if data.get("code", 0) == 0 or data.get("StatusCode", 0) == 0 or data.get("code") == 0:
                    return True, "ok"
                else:
                    last_err = f"feishu resp: {data}"
            else:
                last_err = f"http {resp.status_code}: {resp.text[:200]}"
        except Exception as e:
            last_err = str(e)
        if attempt < retry:
            print(f"[WARN] 推送失败，重试中... 原因: {last_err}")
    return False, last_err


# ============ 主流程 ============
def is_today_trade_date(trade_date):
    """判断数据日期是否为今日(交易日)"""
    today = datetime.date.today()
    candidates = [
        today.strftime("%Y-%m-%d"),
        today.strftime("%Y%m%d"),
        today.strftime("%Y/%m/%d"),
    ]
    s = str(trade_date).strip()
    norm = s.replace("-", "").replace("/", "")
    today_norm = today.strftime("%Y%m%d")
    if norm == today_norm:
        return True
    # 兜底数据(同花顺)日期为今日字符串，已通过
    if s in candidates:
        return True
    return False


def main():
    if ak is None:
        print("[SKIP] akshare 不可用，退出")
        return

    # 1) 采集资金流向 (主源 + 兜底)
    record, source_log = collect_fund_flow()
    if record is None:
        print("[SKIP] 所有数据源均失败 (可能非交易日或网络异常)，静默跳过")
        for s in source_log:
            print(f"  - {s}")
        return

    for s in source_log:
        print(f"[SOURCE] {s}")

    # 2) 非交易日判断 (若数据日期 != 今日, 视为非交易日静默跳过)
    trade_date = record.get("日期")
    if not is_today_trade_date(trade_date):
        print(f"[SKIP] 数据日期 {trade_date} != 今日 (非交易日或数据未更新)，静默跳过")
        return

    # 3) 信号方向
    signal = detect_signal(record.get("主力净流入"))
    record["信号方向"] = signal

    # 4) 行情佐证
    quote = fetch_quote()

    # 5) 状态对比
    old_state = load_state()
    if not state_changed(old_state, record):
        print(f"[SKIP] 同一交易日 {trade_date} 且关键数值未变化，静默跳过")
        return

    # 6) 推送飞书
    payload = build_card(record, signal, quote, source_log)
    ok, msg = push_feishu(payload, retry=1)
    if ok:
        print(f"[PUSH] 已推送飞书 | {STOCK_NAME} {trade_date} | 信号: {signal} | 主力净流入: {fmt_money(record.get('主力净流入'))}")
    else:
        print(f"[FAIL] 推送失败: {msg}")

    # 7) 保存状态 (本次有变化即更新)
    save_state(record)
    print(f"[STATE] 状态已写入 {STATE_FILE}")


if __name__ == "__main__":
    main()
