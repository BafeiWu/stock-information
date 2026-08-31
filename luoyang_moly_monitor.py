#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 每交易日收盘后大单流向 / 主力买卖信号采集
- 与上次状态对比，仅在有变化(新交易日或关键数值变动)时推送飞书卡片
- 非交易日(周末/节假日，当日无新交易数据)静默跳过，不推送、不更新状态

数据源策略(按优先级):
  1. 主源(规格指定): ak.stock_individual_fund_flow(stock="603993", market="sh")  —— 东方财富
     提供完整 主力/超大单/大单/中单/小单 净流入
  2. 兜底源(沙箱/网络受限时): ak.stock_fund_flow_individual(symbol="即时") 过滤 603993 —— 同花顺
     提供 主力净额(=主力净流入) + 流入/流出资金 + 成交额 + 最新价 + 涨跌幅
     (超大单/大单/中单/小单 细分在此源不可用，卡片中标注 N/A)
  交易日判定: 腾讯行情 qt.gtimg.cn 返回的最新行情时间戳日期 == 今日 => 交易日

状态文件: /workspace/luoyang_moly_state.json
"""

import os
import re
import json
import time
import datetime
import traceback

import requests
import akshare as ak

# ---------------- 配置 ----------------
STOCK_CODE = "603993"
STOCK_NAME = "洛阳钼业"
MARKET = "sh"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"

# 沙箱使用 HTTP 代理出网；akshare 内部 requests 会自动读取环境变量，
# 但本脚本自身的 requests 调用显式带上代理，确保走出网路径。
_PROXY = os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY") or \
    os.environ.get("https_proxy") or os.environ.get("http_proxy")
PROXIES = {"http": _PROXY, "https": _PROXY} if _PROXY else None

HTTP_TIMEOUT = 15


# ---------------- 工具函数 ----------------
def today_str():
    return datetime.date.today().strftime("%Y-%m-%d")


def now_str():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def parse_amount_cn(text):
    """解析中文金额字符串为 元(浮点)。
    例: '1837.00万' -> 18370000.0 ; '18.82亿' -> 1882000000.0 ; '-5.3万' -> -53000.0
    无法解析返回 None。
    """
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return float(text)
    s = str(text).strip().replace(",", "")
    if s in ("", "-", "--", "N/A", "nan", "None"):
        return None
    m = re.match(r"^([+-]?\d+(?:\.\d+)?)\s*(万亿|亿|万|元)?$", s)
    if not m:
        return None
    num = float(m.group(1))
    unit = m.group(2)
    if unit == "万":
        num *= 1e4
    elif unit == "亿":
        num *= 1e8
    elif unit == "万亿":
        num *= 1e12
    return num


def fmt_yuan(val):
    """把 元 数值格式化为带单位的可读字符串。"""
    if val is None:
        return "N/A"
    v = float(val)
    sign = "+" if v >= 0 else ""
    av = abs(v)
    if av >= 1e8:
        return f"{sign}{v / 1e8:.2f} 亿"
    if av >= 1e4:
        return f"{sign}{v / 1e4:.2f} 万"
    return f"{sign}{v:.2f} 元"


def fetch_tencent_quote():
    """获取腾讯实时行情，用于交易日判定与价格佐证。
    返回 dict(trade_date, price, pct, prev_close) 或 None。
    """
    url = f"https://qt.gtimg.cn/q={MARKET}{STOCK_CODE}"
    try:
        r = requests.get(url, proxies=PROXIES, timeout=HTTP_TIMEOUT,
                         headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        # 示例: v_sh603993="1~洛阳钼业~603993~19.06~19.51~18.88~...~20260831150728~-0.45~-2.31~..."
        m = re.search(r'"([^"]+)"', r.text)
        if not m:
            return None
        parts = m.group(1).split("~")
        # 字段约定(腾讯 v_sh 串): idx1=名称 idx3=当前价 idx4=昨收
        #   idx30=时间戳(yyyymmddhhmmss) idx31=涨跌额 idx32=涨跌幅 idx33=最高 idx34=最低
        trade_ts = parts[30] if len(parts) > 30 else ""
        trade_date = ""
        if len(trade_ts) >= 8:
            trade_date = f"{trade_ts[0:4]}-{trade_ts[4:6]}-{trade_ts[6:8]}"
        price = float(parts[3]) if len(parts) > 3 and parts[3] else None
        prev_close = float(parts[4]) if len(parts) > 4 and parts[4] else None
        pct = None
        if len(parts) > 32 and parts[32]:
            try:
                pct = float(parts[32])
            except ValueError:
                pct = None
        return {"trade_date": trade_date, "price": price,
                "prev_close": prev_close, "pct": pct}
    except Exception as e:
        print(f"[warn] 腾讯行情获取失败: {e}")
        return None


# ---------------- 数据源 1: 东方财富(规格指定) ----------------
def fetch_eastmoney():
    """主源: ak.stock_individual_fund_flow —— 完整主力/超大/大/中/小单净流入。
    返回 dict 或 None(获取失败 / 当日无新交易日数据)。
    """
    try:
        df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
        if df is None or df.empty:
            return None
        last = df.iloc[-1]
        trade_date = str(last["日期"])[:10]  # 日期已为 date 对象
        # 当日无新交易数据(非交易日) => 跳过
        if trade_date != today_str():
            print(f"[info] 东方财富最新交易日 {trade_date} != 今日 {today_str()}，视为非交易日/数据未就绪")
            return "NO_NEW_TRADE"
        super_big = to_float(last.get("超大单净流入-净额"))
        big = to_float(last.get("大单净流入-净额"))
        medium = to_float(last.get("中单净流入-净额"))
        small = to_float(last.get("小单净流入-净额"))
        main_net = to_float(last.get("主力净流入-净额"))
        price = to_float(last.get("收盘价"))
        pct = to_float(last.get("涨跌幅"))
        return {
            "source": "eastmoney",
            "trade_date": trade_date,
            "main_net": main_net,
            "super_big_net": super_big,
            "big_net": big,
            "medium_net": medium,
            "small_net": small,
            "price": price,
            "pct": pct,
            "inflow": None,
            "outflow": None,
            "amount": None,
        }
    except Exception as e:
        print(f"[warn] 东方财富资金流向获取失败: {e}")
        return None


def to_float(v):
    try:
        if v is None or v == "" or (isinstance(v, float) and pd_isnan(v)):
            return None
        return float(v)
    except Exception:
        return None


def pd_isnan(v):
    try:
        import math
        return math.isnan(v)
    except Exception:
        return False


# ---------------- 数据源 2: 同花顺个股资金流排名(兜底) ----------------
def fetch_ths_ranking(quote):
    """兜底源: ak.stock_fund_flow_individual(symbol='即时') 过滤 603993。
    quote: 腾讯行情 dict，用于交易日判定与价格佐证。
    返回 dict 或 None。
    """
    # 非交易日判定: 腾讯行情最新日期 != 今日 => 跳过
    if not quote or not quote.get("trade_date"):
        print("[info] 未能确认最新交易日(无腾讯行情)，视为非交易日，跳过")
        return "NO_NEW_TRADE"
    if quote["trade_date"] != today_str():
        print(f"[info] 最新行情日期 {quote['trade_date']} != 今日 {today_str()}，非交易日，跳过")
        return "NO_NEW_TRADE"

    try:
        df = ak.stock_fund_flow_individual(symbol="即时")
        if df is None or df.empty:
            print("[warn] 同花顺资金流排名为空")
            return None
        row = df[df["股票代码"].astype(str) == STOCK_CODE]
        if row.empty:
            print(f"[warn] 同花顺排名中未找到 {STOCK_CODE}")
            return None
        row = row.iloc[0]
        main_net = parse_amount_cn(row.get("净额"))
        inflow = parse_amount_cn(row.get("流入资金"))
        outflow = parse_amount_cn(row.get("流出资金"))
        amount = parse_amount_cn(row.get("成交额"))
        price = to_float(row.get("最新价"))
        pct = parse_pct(row.get("涨跌幅"))
        # 价格/涨跌幅 优先用腾讯行情(更实时)
        if quote.get("price"):
            price = quote["price"]
        if quote.get("pct") is not None:
            pct = quote["pct"]
        return {
            "source": "ths_ranking",
            "trade_date": quote["trade_date"],
            "main_net": main_net,
            # 兜底源不提供超大/大/中/小单细分
            "super_big_net": None,
            "big_net": None,
            "medium_net": None,
            "small_net": None,
            "price": price,
            "pct": pct,
            "inflow": inflow,
            "outflow": outflow,
            "amount": amount,
        }
    except Exception as e:
        print(f"[warn] 同花顺资金流排名获取失败: {e}")
        traceback.print_exc()
        return None


def parse_pct(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace("%", "").replace("+", "")
    try:
        return float(s)
    except ValueError:
        return None


# ---------------- 状态对比 ----------------
def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[warn] 读取状态文件失败: {e}")
        return None


def save_state(state):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[warn] 写入状态文件失败: {e}")


def has_changed(prev, curr):
    """判定是否有变化 => 需要推送。
    - 无上次状态 => 推送(首次)
    - 新交易日(trade_date 变) => 推送
    - 同一交易日但 主力净流入 / 信号方向 变化 => 推送
    - 同一交易日且关键值未变 => 静默跳过
    """
    if not prev:
        return True
    if prev.get("trade_date") != curr.get("trade_date"):
        return True
    # 同一交易日: 比较主力净流入与信号方向(数值用四舍五入避免浮点抖动)
    def round_net(x):
        return None if x is None else round(float(x), 0)
    if round_net(prev.get("main_net")) != round_net(curr.get("main_net")):
        return True
    if signal_dir(prev.get("main_net")) != signal_dir(curr.get("main_net")):
        return True
    return False


def signal_dir(main_net):
    """主力净流入>0 => 买入 ; <0 => 卖出 ; ==0/None => 中性"""
    if main_net is None:
        return "中性"
    if float(main_net) > 0:
        return "买入"
    if float(main_net) < 0:
        return "卖出"
    return "中性"


# ---------------- 飞书推送 ----------------
def build_card(curr):
    direction = signal_dir(curr.get("main_net"))
    is_buy = direction == "买入"
    is_sell = direction == "卖出"
    # 头部颜色: 买入=green 卖出=red 中性=blue
    template = "green" if is_buy else ("red" if is_sell else "blue")
    title = f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {curr.get('trade_date','')}"

    main_net = curr.get("main_net")
    main_net_disp = fmt_yuan(main_net) if main_net is not None else "N/A"
    arrow = "▲ 主力买入" if is_buy else ("▼ 主力卖出" if is_sell else "■ 中性")

    def line(label, val):
        return f"**{label}**：{val}"

    lines = []
    lines.append(f"**主力信号：{arrow}**")
    lines.append("")
    lines.append(line("交易日期", curr.get("trade_date", "N/A")))
    lines.append(line("最新价", f"{fmt_num(curr.get('price'))} 元"))
    lines.append(line("涨跌幅", fmt_pct(curr.get("pct"))))
    lines.append(line("主力净流入", f"{main_net_disp}（{direction}）"))
    src = curr.get("source")
    if src == "eastmoney":
        lines.append(line("超大单净流入", fmt_yuan(curr.get("super_big_net"))))
        lines.append(line("大单净流入", fmt_yuan(curr.get("big_net"))))
        lines.append(line("中单净流入", fmt_yuan(curr.get("medium_net"))))
        lines.append(line("小单净流入", fmt_yuan(curr.get("small_net"))))
    else:
        # 兜底源无细分
        na_note = "N/A（兜底数据源不提供细分，主源恢复后自动补全）"
        lines.append(line("超大单净流入", na_note))
        lines.append(line("大单净流入", na_note))
        lines.append(line("中单净流入", na_note))
        lines.append(line("小单净流入", na_note))
        if curr.get("inflow") is not None:
            lines.append(line("流入资金", fmt_yuan(curr.get("inflow"))))
            lines.append(line("流出资金", fmt_yuan(curr.get("outflow"))))
        if curr.get("amount") is not None:
            lines.append(line("成交额", fmt_yuan(curr.get("amount"))))
    lines.append("")
    src_label = {"eastmoney": "东方财富 stock_individual_fund_flow",
                 "ths_ranking": "同花顺 stock_fund_flow_individual（兜底；东方财富接口在当前网络不可达）"}.get(src, src)
    lines.append(f"数据源：{src_label}")
    lines.append(f"更新时间：{now_str()}")

    content = "\n".join(lines)
    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": template,
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": content}},
            {"tag": "hr"},
            {"tag": "note",
             "elements": [{"tag": "plain_text",
                            "content": "本卡片由监控脚本自动生成，仅当数据相对上次有变化时推送。"}]},
        ],
    }
    return {"msg_type": "interactive", "card": card}


def fmt_num(v):
    if v is None:
        return "N/A"
    try:
        return f"{float(v):.2f}"
    except Exception:
        return str(v)


def fmt_pct(v):
    if v is None:
        return "N/A"
    try:
        return f"{float(v):+.2f}%"
    except Exception:
        return str(v)


def push_feishu(card_payload):
    """推送飞书卡片，失败重试 1 次。返回 (ok: bool, msg: str)。"""
    headers = {"Content-Type": "application/json"}
    last_err = ""
    for attempt in (1, 2):
        try:
            r = requests.post(FEISHU_WEBHOOK, json=card_payload,
                              headers=headers, proxies=PROXIES, timeout=HTTP_TIMEOUT)
            data = r.json()
            # 飞书成功响应: {"StatusCode":0,"StatusMessage":"success","code":0,...}
            code = data.get("code", data.get("StatusCode"))
            if r.status_code == 200 and str(code) == "0":
                return True, "success"
            last_err = f"HTTP {r.status_code} resp={data}"
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
        if attempt == 1:
            print(f"[warn] 飞书推送第1次失败({last_err})，1秒后重试...")
            time.sleep(1)
    return False, last_err


# ---------------- 主流程 ----------------
def main():
    print(f"===== 洛阳钼业({STOCK_CODE}) 资金流向监控 运行开始 {now_str()} =====")

    # 1. 腾讯行情(交易日判定 + 价格佐证)
    quote = fetch_tencent_quote()
    if quote:
        print(f"[info] 腾讯行情: 日期={quote.get('trade_date')} 最新价={quote.get('price')} 涨跌幅={quote.get('pct')}")

    # 2. 主源: 东方财富(规格指定)
    print("[info] 尝试主源 东方财富 stock_individual_fund_flow ...")
    curr = fetch_eastmoney()

    # 3. 兜底: 同花顺排名
    if curr is None:
        print("[info] 主源失败/不可用，启用兜底源 同花顺 stock_fund_flow_individual ...")
        curr = fetch_ths_ranking(quote)

    # 非交易日 / 当日无新交易数据 => 静默跳过
    if curr == "NO_NEW_TRADE":
        print("[result] 非交易日或当日无新交易数据，静默跳过，不推送、不更新状态。")
        return
    if curr is None:
        print("[result] 所有数据源均获取失败，本次不推送(不更新状态)。")
        return

    print(f"[info] 采集到数据: source={curr.get('source')} trade_date={curr.get('trade_date')} "
          f"主力净流入={fmt_yuan(curr.get('main_net'))} 信号={signal_dir(curr.get('main_net'))}")

    # 4. 状态对比
    prev = load_state()
    if not has_changed(prev, curr):
        print(f"[result] 同一交易日({curr.get('trade_date')})且关键数值未变化，静默跳过，不推送。")
        return

    print(f"[info] 检测到变化(首次或数值变动)，准备推送飞书卡片 ...")

    # 5. 推送飞书(失败重试1次)
    card = build_card(curr)
    ok, msg = push_feishu(card)

    if ok:
        # 推送成功后写入状态
        save_state({
            "trade_date": curr.get("trade_date"),
            "source": curr.get("source"),
            "main_net": curr.get("main_net"),
            "super_big_net": curr.get("super_big_net"),
            "big_net": curr.get("big_net"),
            "medium_net": curr.get("medium_net"),
            "small_net": curr.get("small_net"),
            "signal": signal_dir(curr.get("main_net")),
            "price": curr.get("price"),
            "pct": curr.get("pct"),
            "updated_at": now_str(),
        })
        print(f"[result] 飞书推送成功。已更新状态文件 {STATE_FILE}")
        print(f"  - 交易日: {curr.get('trade_date')}")
        print(f"  - 主力信号: {signal_dir(curr.get('main_net'))} (主力净流入 {fmt_yuan(curr.get('main_net'))})")
        print(f"  - 数据源: {curr.get('source')}")
    else:
        print(f"[result] 飞书推送失败(已重试1次)：{msg}。不更新状态，下次运行将再次尝试推送。")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[interrupt] 用户中断")
    except Exception as e:
        print(f"[fatal] 未捕获异常: {e}")
        traceback.print_exc()
