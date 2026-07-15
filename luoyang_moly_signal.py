# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号监控
- 每个交易日收盘后采集资金流向数据
- 与上次状态对比，有变化才推送飞书
- 非交易日或无变化则静默跳过

数据来源：
  1. 首选 AKShare ak.stock_individual_fund_flow(stock="603993", market="sh")
     （东方财富 push2his 接口，部分网络环境可能不可达）
  2. 兜底：腾讯资金流向接口 proxy.finance.qq.com/cgi/cgi-bin/fundflow/hsfundtab
     （同样提供 主力/超大单/大单/中单/小单 净流入）
  3. 行情与交易日期：新浪 hq.sinajs.cn （佐证）
"""

import json
import os
import sys
import time
import datetime
import traceback

import requests

try:
    import akshare as ak
except ImportError:
    ak = None
    print("[WARN] AKShare 未安装，将使用腾讯接口作为数据源。")


# ====================== 配置 ======================
STOCK_CODE = "603993"
MARKET = "sh"
SINA_SYMBOL = "sh603993"
TENCENT_SYMBOL = "sh603993"
STOCK_NAME = "洛阳钼业"

STATE_FILE = "/workspace/luoyang_moly_state.json"

FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"

TIMEOUT = 12


# ====================== 工具函数 ======================
def fmt_money(yuan):
    """金额格式化：元 -> 友好显示"""
    try:
        v = float(yuan)
    except (TypeError, ValueError):
        return "0"
    sign = "-" if v < 0 else ""
    av = abs(v)
    if av >= 1e8:
        return f"{sign}{av / 1e8:.2f} 亿元"
    if av >= 1e4:
        return f"{sign}{av / 1e4:.2f} 万元"
    return f"{sign}{av:.2f} 元"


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
        print(f"[ERROR] 保存状态文件失败: {e}")


def to_float(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


# ====================== 行情与交易日期（新浪，可靠） ======================
def fetch_quote():
    """新浪行情，返回 (trade_date, name, close, pct_chg) 或 None"""
    try:
        r = requests.get(
            f"https://hq.sinajs.cn/list={SINA_SYMBOL}",
            headers={"Referer": "https://finance.sina.com.cn",
                     "User-Agent": "Mozilla/5.0"},
            timeout=TIMEOUT,
        )
        r.encoding = "gbk"
        text = r.text
        if '=""' in text or "=" not in text:
            return None
        seg = text.split('"', 2)[1]
        if not seg:
            return None
        f = seg.split(",")
        # 0 名称, 1 今开, 2 昨收, 3 当前价, ... 30 日期, 31 时间
        name = f[0]
        close = to_float(f[3], 0.0)
        prev_close = to_float(f[2], 0.0)
        pct_chg = (close - prev_close) / prev_close * 100 if prev_close else 0.0
        trade_date = f[30]
        return {
            "name": name,
            "close": close,
            "pct_chg": round(pct_chg, 2),
            "trade_date": trade_date,
        }
    except Exception as e:
        print(f"[WARN] 新浪行情获取失败: {e}")
        return None


# ====================== 数据采集：AKShare（首选） ======================
def fetch_via_akshare():
    """使用 AKShare 获取个股资金流向（东方财富），返回标准化 dict 或 None"""
    if ak is None:
        return None
    try:
        df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
    except Exception as e:
        print(f"[INFO] AKShare 接口不可用: {str(e)[:120]}")
        return None
    if df is None or df.empty:
        return None
    df.columns = [str(c).strip() for c in df.columns]
    latest = df.iloc[-1]

    def gv(*keys):
        for k in keys:
            for c in df.columns:
                if k in str(c):
                    return to_float(latest[c], 0.0)
        return 0.0

    date_col = next((c for c in df.columns if "日期" in c), None)
    if date_col is None:
        return None
    raw = str(latest[date_col]).split(" ")[0]
    if len(raw) == 8 and raw.isdigit():
        raw = f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
    return {
        "trade_date": raw,
        "主力净流入-净额": gv("主力净流入-净额", "主力净流入"),
        "超大单净流入-净额": gv("超大单净流入-净额", "超大单净流入"),
        "大单净流入-净额": gv("大单净流入-净额", "大单净流入"),
        "中单净流入-净额": gv("中单净流入-净额", "中单净流入"),
        "小单净流入-净额": gv("小单净流入-净额", "小单净流入"),
        "_source": "akshare-eastmoney",
    }


# ====================== 数据采集：腾讯资金流向（兜底，可靠） ======================
def fetch_via_tencent(trade_date):
    """腾讯资金流向接口，返回标准化 dict 或 None。
    字段映射：mainNetIn=主力净流入, superFlow=超大单, bigFlow=大单,
              normalFlow=中单, smallFlow=小单
    """
    try:
        r = requests.get(
            "https://proxy.finance.qq.com/cgi/cgi-bin/fundflow/hsfundtab",
            params={"code": TENCENT_SYMBOL},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=TIMEOUT,
        )
        data = r.json()
    except Exception as e:
        print(f"[WARN] 腾讯资金流向接口失败: {e}")
        return None

    tf = (data.get("data") or {}).get("todayFundFlow")
    if not tf:
        return None
    try:
        main = to_float(tf.get("mainNetIn"), 0.0)
        super_ = to_float(tf.get("superFlow"), 0.0)
        big = to_float(tf.get("bigFlow"), 0.0)
        normal = to_float(tf.get("normalFlow"), 0.0)
        small = to_float(tf.get("smallFlow"), 0.0)
    except Exception:
        return None

    summary = tf.get("summary") or {}
    return {
        "trade_date": trade_date,
        "主力净流入-净额": main,
        "超大单净流入-净额": super_,
        "大单净流入-净额": big,
        "中单净流入-净额": normal,
        "小单净流入-净额": small,
        "主力买入额": to_float(tf.get("mainIn"), 0.0),
        "主力卖出额": to_float(tf.get("mainOut"), 0.0),
        "市场排名": summary.get("rank", ""),
        "摘要": summary.get("s0", ""),
        "_source": "tencent",
    }


# ====================== 状态对比 ======================
def state_changed(prev, curr):
    if prev is None:
        return True
    if prev.get("trade_date") != curr.get("trade_date"):
        return True
    for k in ["主力净流入-净额", "超大单净流入-净额", "大单净流入-净额"]:
        if to_float(prev.get(k)) != to_float(curr.get(k)):
            return True
    if prev.get("signal") != curr.get("signal"):
        return True
    return False


# ====================== 飞书推送 ======================
def build_card(flow, quote):
    main_net = to_float(flow.get("主力净流入-净额"))
    signal = "主力买入" if main_net >= 0 else "主力卖出"
    signal_emoji = "🟢" if signal == "主力买入" else "🔴"
    header_template = "green" if signal == "主力买入" else "red"

    lines = []
    for k, label in [
        ("主力净流入-净额", "主力净流入"),
        ("超大单净流入-净额", "超大单净流入"),
        ("大单净流入-净额", "大单净流入"),
        ("中单净流入-净额", "中单净流入"),
        ("小单净流入-净额", "小单净流入"),
    ]:
        v = to_float(flow.get(k))
        arrow = "🟢" if v >= 0 else "🔴"
        lines.append(f"**{label}**：{arrow} {fmt_money(v)}")

    quote_line = ""
    if quote:
        quote_line = (
            f"\n\n**最新价**：{quote.get('close')}   "
            f"**涨跌幅**：{quote.get('pct_chg')}%"
        )

    rank = flow.get("市场排名") or ""
    rank_line = f"\n**主力净流入市场排名**：{rank}" if rank else ""
    summary = flow.get("摘要") or ""
    summary_line = f"\n**摘要**：{summary}" if summary else ""

    content = (
        f"**交易日期**：{flow['trade_date']}\n\n"
        + "\n".join(lines)
        + quote_line
        + rank_line
        + summary_line
        + f"\n\n---\n"
        f"## {signal_emoji} 主力信号结论：{signal}\n"
        f"（主力净流入为 {'正 → 买入信号' if main_net >= 0 else '负 → 卖出信号'}）"
    )

    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": header_template,
            "title": {
                "tag": "plain_text",
                "content": f"洛阳钼业(603993) 资金流向信号 - {flow['trade_date']}",
            },
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": content}},
            {"tag": "hr"},
            {"tag": "note", "elements": [
                {"tag": "plain_text",
                 "content": f"数据来源：{flow.get('_source','')} | 自动监控脚本"}
            ]},
        ],
    }
    return {"msg_type": "interactive", "card": card}


def push_feishu(payload, retry=1):
    for attempt in range(retry + 1):
        try:
            resp = requests.post(
                FEISHU_WEBHOOK,
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=10,
            )
            data = resp.json()
            if resp.status_code == 200 and (data.get("StatusCode", 0) == 0 or data.get("code", 0) == 0):
                print(f"[OK] 飞书推送成功 (attempt={attempt + 1})")
                return True
            print(f"[WARN] 飞书推送返回异常: status={resp.status_code}, body={data}")
        except Exception as e:
            print(f"[ERROR] 飞书推送请求失败 (attempt={attempt + 1}): {e}")
        if attempt < retry:
            time.sleep(2)
    return False


# ====================== 主流程 ======================
def main():
    print(f"===== 洛阳钼业(603993) 监控运行 {datetime.datetime.now()} =====")

    # 1. 先取行情与交易日期（新浪，可靠）
    quote = fetch_quote()
    if quote is None:
        print("[SKIP] 无法获取行情数据（可能非交易日或网络异常），静默跳过。")
        return

    trade_date = quote.get("trade_date", "")
    today = datetime.date.today().strftime("%Y-%m-%d")
    print(f"[INFO] 今日={today}, 行情交易日={trade_date}, "
          f"收盘={quote.get('close')}, 涨跌幅={quote.get('pct_chg')}%")

    # 2. 非交易日判断：行情日期与今日不一致且相差较远，则视为非交易日静默跳过
    try:
        td = datetime.datetime.strptime(trade_date, "%Y-%m-%d").date()
        days_diff = (datetime.date.today() - td).days
        if days_diff > 3:
            print(f"[SKIP] 最新行情日期 {trade_date} 距今 {days_diff} 天，"
                  f"疑似非交易日或数据未更新，静默跳过。")
            return
    except Exception:
        pass

    # 3. 采集资金流向：首选 AKShare，兜底腾讯
    flow = fetch_via_akshare()
    if flow is None:
        print("[INFO] AKShare 不可用，改用腾讯资金流向接口。")
        flow = fetch_via_tencent(trade_date)
    if flow is None:
        print("[SKIP] 所有数据源均未能获取资金流向，静默跳过。")
        return

    # 以新浪行情日期为准（akshare 返回的日期也通常是同一交易日）
    flow["trade_date"] = trade_date

    # 4. 计算主力信号
    main_net = to_float(flow.get("主力净流入-净额"))
    flow["signal"] = "主力买入" if main_net >= 0 else "主力卖出"
    print(f"[INFO] 数据源={flow.get('_source')}, 主力净流入={main_net}, "
          f"signal={flow.get('signal')}")

    # 5. 状态对比
    prev = load_state()
    if not state_changed(prev, flow):
        print(f"[SKIP] 同一交易日({trade_date})且关键数值未变化，静默跳过。")
        return

    print("[INFO] 状态发生变化（或首次运行），准备推送飞书。")
    if prev:
        print(f"  上次: trade_date={prev.get('trade_date')}, "
              f"主力净流入={prev.get('主力净流入-净额')}, signal={prev.get('signal')}")
    print(f"  本次: trade_date={trade_date}, 主力净流入={main_net}, "
          f"signal={flow.get('signal')}")

    # 6. 推送飞书
    payload = build_card(flow, quote)
    ok = push_feishu(payload, retry=1)

    if ok:
        save_state(flow)
        print("[DONE] 推送成功，状态已更新。")
    else:
        print("[DONE] 推送失败，状态未更新，下次将重试。")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"[FATAL] 脚本异常: {e}")
        traceback.print_exc()
