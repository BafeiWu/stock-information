#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号监控

- 收盘后采集资金流向数据
- 与上次状态对比，有变化才推送飞书机器人
- 非交易日或无变化则静默跳过

数据源策略（应对网络环境差异）：
1. 优先使用 AKShare 的 ak.stock_individual_fund_flow（东方财富源，提供
   超大单/大单/中单/小单四档明细）
2. 若东方财富接口不可用，回退到新浪 ssl_bkzj_ssggzj 接口（提供主力 r0
   和散户 r3 资金流向，四档明细不可用时以 N/A 标注）
"""

import json
import os
import sys
import datetime
import requests
import traceback

# ===== 配置 =====
STOCK_CODE = "603993"
MARKET = "sh"
STOCK_NAME = "洛阳钼业"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"

# 代理（沙箱环境通过 HTTP 代理访问外网，requests 自动读取环境变量）
PROXIES = {
    "http": os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy"),
    "https": os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy"),
}
PROXIES = {k: v for k, v in PROXIES.items() if v}

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"


def format_amount(yuan):
    """将元金额格式化为万元/亿元，便于阅读"""
    if yuan is None:
        return "N/A"
    try:
        yuan = float(yuan)
    except (TypeError, ValueError):
        return "N/A"
    abs_val = abs(yuan)
    if abs_val >= 1e8:
        return f"{yuan / 1e8:.2f} 亿"
    elif abs_val >= 1e4:
        return f"{yuan / 1e4:.2f} 万"
    else:
        return f"{yuan:.2f} 元"


def load_state():
    """读取上次保存的状态"""
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"[WARN] 读取状态文件失败，将视为无历史状态: {e}")
    return None


def save_state(state):
    """保存本次状态"""
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        print(f"[INFO] 状态已写入 {STATE_FILE}")
    except Exception as e:
        print(f"[ERROR] 保存状态文件失败: {e}")


# ===== 行情与交易日期（新浪 hq 接口，稳定可用） =====
def get_quote_from_sina():
    """
    从新浪 hq.sinajs.cn 获取实时行情，用于判断交易日日期与佐证行情。
    返回 dict 或 None。
    """
    url = f"https://hq.sinajs.cn/list={MARKET}{STOCK_CODE}"
    headers = {"Referer": "https://finance.sina.com.cn/", "User-Agent": UA}
    r = requests.get(url, headers=headers, proxies=PROXIES, timeout=15)
    r.encoding = "gbk"
    text = r.text
    prefix = f'var hq_str_{MARKET}{STOCK_CODE}="'
    start = text.find(prefix)
    if start < 0:
        return None
    start += len(prefix)
    end = text.find('"', start)
    content = text[start:end]
    if not content:
        return None
    parts = content.split(",")
    if len(parts) < 32:
        return None
    try:
        name = parts[0]
        open_p = float(parts[1])
        prev_close = float(parts[2])
        current = float(parts[3])
        high = float(parts[4])
        low = float(parts[5])
        volume = float(parts[8]) if parts[8] else 0
        amount = float(parts[9]) if parts[9] else 0
        trade_date = parts[30]
        trade_time = parts[31]
        pct_chg = (current - prev_close) / prev_close * 100 if prev_close else 0.0
    except (ValueError, IndexError) as e:
        print(f"[WARN] 解析新浪行情失败: {e}")
        return None
    return {
        "name": name,
        "open": open_p,
        "prev_close": prev_close,
        "current": current,
        "high": high,
        "low": low,
        "volume": volume,
        "amount": amount,
        "trade_date": trade_date,
        "trade_time": trade_time,
        "pct_chg": pct_chg,
    }


# ===== 数据源1: AKShare / 东方财富（四档明细） =====
def fetch_fund_flow_eastmoney():
    """使用 AKShare stock_individual_fund_flow 获取资金流向（含四档明细）"""
    import akshare as ak

    df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
    if df is None or len(df) == 0:
        return None
    latest = df.iloc[-1]

    trade_date_raw = latest["日期"]
    if isinstance(trade_date_raw, (datetime.datetime, datetime.date)):
        trade_date = trade_date_raw.strftime("%Y-%m-%d")
    else:
        trade_date = str(trade_date_raw)[:10]

    def _f(col):
        try:
            return float(latest[col])
        except Exception:
            return None

    return {
        "trade_date": trade_date,
        "close": _f("收盘价"),
        "pct_chg": _f("涨跌幅"),
        "main_net": _f("主力净流入-净额"),
        "super_large_net": _f("超大单净流入-净额"),
        "large_net": _f("大单净流入-净额"),
        "medium_net": _f("中单净流入-净额"),
        "small_net": _f("小单净流入-净额"),
    }


# ===== 数据源2: 新浪 ssl_bkzj_ssggzj（主力/散户资金流向） =====
def fetch_fund_flow_sina():
    """
    从新浪 MoneyFlow.ssl_bkzj_ssggzj 接口获取个股资金流向。
    该接口返回全市场股票列表，需过滤目标股票。
    提供 r0（主力=超大单+大单）和 r3（散户=中单+小单）净流入，
    不提供四档独立明细。
    """
    url = (
        "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php"
        "/MoneyFlow.ssl_bkzj_ssggzj?page=1&num=5000&sort=symbol&asc=1"
    )
    headers = {"Referer": "https://finance.sina.com.cn/", "User-Agent": UA}
    r = requests.get(url, headers=headers, proxies=PROXIES, timeout=25)
    arr = r.json()
    if not isinstance(arr, list):
        return None
    target = f"{MARKET}{STOCK_CODE}"
    for item in arr:
        if item.get("symbol") == target:
            return item
    return None


# ===== 采集主流程 =====
def collect_data():
    """
    采集资金流向数据，返回 (data_dict, source_name) 或 (None, None)。
    优先东方财富，回退新浪。
    """
    # 先获取行情以确定交易日
    hq = get_quote_from_sina()
    if hq is None:
        print("[WARN] 新浪行情接口不可用")
    else:
        print(f"[INFO] 新浪行情: {hq['name']} 日期={hq['trade_date']} "
              f"时间={hq['trade_time']} 现价={hq['current']} 涨跌幅={hq['pct_chg']:.2f}%")

    # 数据源1: 东方财富 (AKShare)
    try:
        em = fetch_fund_flow_eastmoney()
        if em:
            print("[INFO] 数据源: 东方财富(AKShare) - 成功，含四档明细")
            return em, "eastmoney"
    except Exception as e:
        print(f"[WARN] 东方财富(AKShare)接口不可用: {type(e).__name__}: {str(e)[:120]}")

    # 数据源2: 新浪
    try:
        sina = fetch_fund_flow_sina()
        if sina:
            print("[INFO] 数据源: 新浪 - 成功（主力/散户资金流向，四档明细不可用）")
            data = {
                "trade_date": hq["trade_date"] if hq else "",
                "close": float(sina.get("trade", 0)),
                "pct_chg": float(sina.get("changeratio", 0)) * 100,
                "main_net": float(sina.get("r0_net", 0)),
                "super_large_net": None,
                "large_net": None,
                "medium_net": None,
                "small_net": None,
            }
            # 用新浪行情补充日期
            if hq and not data["trade_date"]:
                data["trade_date"] = hq["trade_date"]
            return data, "sina"
    except Exception as e:
        print(f"[WARN] 新浪接口不可用: {type(e).__name__}: {str(e)[:120]}")

    return None, None


def get_signal_direction(main_net):
    """根据主力净流入判断信号方向"""
    if main_net is None:
        return "未知"
    return "买入" if main_net > 0 else ("卖出" if main_net < 0 else "中性")


def is_changed(new_data, old_state):
    """对比关键数值是否发生变化"""
    if old_state is None:
        return True
    if old_state.get("trade_date") != new_data["trade_date"]:
        return True
    new_signal = get_signal_direction(new_data["main_net"])
    # 同一交易日，对比关键数值
    for k in ("main_net", "super_large_net", "large_net"):
        old_v = old_state.get(k)
        new_v = new_data.get(k)
        if old_v is None or new_v is None:
            if old_v != new_v:
                return True
        elif abs(float(old_v) - float(new_v)) > 1.0:
            return True
    # 信号方向变化
    if old_state.get("signal") != new_signal:
        return True
    return False


def build_card(data, source):
    """构建飞书交互式消息卡片"""
    signal = get_signal_direction(data["main_net"])
    template = "green" if signal == "买入" else ("red" if signal == "卖出" else "blue")
    emoji = "📈" if signal == "买入" else ("📉" if signal == "卖出" else "➖")

    title = f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {data['trade_date']}"

    close_str = f"{data['close']:.2f}" if data["close"] is not None else "N/A"
    pct_str = f"{data['pct_chg']:+.2f}%" if data["pct_chg"] is not None else "N/A"

    main_str = format_amount(data["main_net"])
    main_dir = "主力买入信号" if signal == "买入" else (
        "主力卖出信号" if signal == "卖出" else "中性")

    # 四档明细：东方财富有值，新浪为 None
    def _row(label, val):
        if val is None:
            return f"**{label}**: N/A"
        return f"**{label}**: {format_amount(val)} 元"

    lines = [
        f"**收盘价**: {close_str} 元    **涨跌幅**: {pct_str}",
        "",
        f"**主力净流入**: {main_str} 元  （{main_dir}）",
        _row("超大单净流入", data.get("super_large_net")),
        _row("大单净流入", data.get("large_net")),
        _row("中单净流入", data.get("medium_net")),
        _row("小单净流入", data.get("small_net")),
    ]

    if source == "sina":
        lines.append("")
        lines.append("（注：四档明细来自新浪数据源，暂不可用；主力净流入已获取）")

    content = "\n".join(lines)
    conclusion = f"**结论: 主力{signal}** {emoji}"

    card = {
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": template,
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": content}},
            {"tag": "hr"},
            {"tag": "div", "text": {"tag": "lark_md", "content": conclusion}},
        ],
    }
    return card


def send_feishu(card):
    """推送飞书消息，失败重试 1 次"""
    payload = {"msg_type": "interactive", "card": card}
    last_err = None
    for attempt in range(2):
        try:
            resp = requests.post(
                FEISHU_WEBHOOK,
                json=payload,
                headers={"Content-Type": "application/json"},
                proxies=PROXIES,
                timeout=15,
            )
            if resp.status_code == 200:
                try:
                    result = resp.json()
                except Exception:
                    result = {}
                code = result.get("StatusCode", result.get("code"))
                if code == 0 or code == "0":
                    return True, "推送成功"
                last_err = f"飞书返回错误: {result}"
            else:
                last_err = f"HTTP {resp.status_code}: {resp.text[:200]}"
        except Exception as e:
            last_err = f"请求异常: {e}"
        if attempt == 0 and last_err:
            print(f"[WARN] 第 1 次推送失败，准备重试: {last_err}")
    return False, last_err


def main():
    print(f"[INFO] 开始采集 {STOCK_NAME}({STOCK_CODE}) 资金流向 ...")
    today_str = datetime.date.today().strftime("%Y-%m-%d")
    print(f"[INFO] 系统日期: {today_str}")

    # 1. 采集数据
    try:
        data, source = collect_data()
    except Exception as e:
        print(f"[ERROR] 采集过程异常: {e}")
        traceback.print_exc()
        print("[RESULT] 采集失败，本次不推送，流程结束。")
        return

    if data is None:
        print("[RESULT] 所有数据源均不可用，静默跳过。")
        return

    print(f"[INFO] 采集到最新交易日: {data['trade_date']}（数据源: {source}）")

    # 2. 非交易日判断
    if data["trade_date"] != today_str:
        print(
            f"[INFO] 最新交易数据日期({data['trade_date']})不等于今日({today_str})，"
            f"判定为非交易日或数据尚未更新，静默跳过，不推送，不更新状态。"
        )
        print("[RESULT] 非交易日/无新数据，静默跳过。")
        return

    # 3. 信号方向
    signal = get_signal_direction(data["main_net"])
    data["signal"] = signal
    print(f"[INFO] 主力净流入: {format_amount(data['main_net'])} 元, 信号: {signal}")

    # 4. 状态对比
    old_state = load_state()
    if old_state:
        print(f"[INFO] 上次状态: 交易日={old_state.get('trade_date')} "
              f"信号={old_state.get('signal')} "
              f"主力净流入={format_amount(old_state.get('main_net'))}")
    else:
        print("[INFO] 无历史状态文件，视为首次运行。")

    if not is_changed(data, old_state):
        print("[RESULT] 与上次状态一致（同一交易日且关键数值未变化），静默跳过，不推送。")
        return

    print("[INFO] 检测到状态变化（新交易日或数值变化），准备推送飞书 ...")

    # 5. 构建卡片并推送
    card = build_card(data, source)
    ok, msg = send_feishu(card)
    if ok:
        print(f"[INFO] 飞书推送成功: {msg}")
        save_state(data)
        print("[RESULT] 已推送飞书并更新状态。")
        print("  ---- 推送摘要 ----")
        print(f"  标题: {card['header']['title']['content']}")
        print(f"  主力净流入: {format_amount(data['main_net'])} 元 ({signal})")
        print(f"  超大单: {format_amount(data.get('super_large_net'))} | "
              f"大单: {format_amount(data.get('large_net'))} | "
              f"中单: {format_amount(data.get('medium_net'))} | "
              f"小单: {format_amount(data.get('small_net'))}")
        print(f"  结论: 主力{signal}")
    else:
        print(f"[ERROR] 飞书推送失败（已重试）: {msg}")
        print("[RESULT] 推送失败，本次不更新状态。")


if __name__ == "__main__":
    main()
