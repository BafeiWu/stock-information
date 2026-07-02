#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号监控
================================================
- 股票: 洛阳钼业, 代码 603993, 上海主板 (market="sh")
- 数据源: AKShare ak.stock_individual_fund_flow(stock="603993", market="sh")
          行情佐证: ak.stock_zh_a_spot_em() (失败则回退腾讯实时行情)
- 主力买卖信号: 主力净流入为正 -> 主力买入; 为负 -> 主力卖出
- 状态对比: /workspace/luoyang_moly_state.json (有变化才推送)
- 飞书推送: 交互式消息卡片(msg_type=interactive), 失败重试 1 次
- 非交易日: 当日无新交易数据则静默跳过, 不推送, 不更新状态
- 异常处理: 网络/AKShare 接口异常 try/except 捕获, 记录原因但不崩溃

运行: python3 /workspace/luoyang_moly_monitor.py
"""

import os
import sys
import json
import time
import datetime
import traceback

import requests

# ---------------- 配置 ----------------
STOCK_CODE = "603993"
STOCK_MARKET = "sh"
STOCK_NAME = "洛阳钼业"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"

TODAY_STR = datetime.date.today().strftime("%Y-%m-%d")
HTTP_TIMEOUT = 15


def log(msg):
    print(f"[{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


# ---------------- 数据采集 ----------------
def fetch_fund_flow():
    """
    使用 ak.stock_individual_fund_flow 获取资金流向, 返回最新交易日数据 dict, 失败返回 None。
    返回字段: trade_date, close, pct_chg, main_net, main_pct,
             super_net, super_pct, big_net, big_pct,
             mid_net, mid_pct, small_net, small_pct
    """
    import akshare as ak

    df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=STOCK_MARKET)
    if df is None or len(df) == 0:
        return None

    # 兼容不同 akshare 版本的列名(均为中文)
    cols = {c: c for c in df.columns}
    # 构造列名查找助手: 模糊匹配关键字
    def find_col(*keywords):
        for c in df.columns:
            c_str = str(c)
            if all(k in c_str for k in keywords):
                return c
        return None

    c_date = find_col("日期") or find_col("date")
    c_close = find_col("收盘价") or find_col("收盘")
    c_pct = find_col("涨跌幅")
    c_main_net = find_col("主力", "净额") or find_col("主力净流入", "净额")
    c_main_pct = find_col("主力", "净占比") or find_col("主力净流入", "净占比")
    c_super_net = find_col("超大单", "净额")
    c_super_pct = find_col("超大单", "净占比")
    c_big_net = find_col("大单", "净额")
    # 排除"超大单"列: find_col("大单","净额") 已可能命中超大单, 需精确
    for c in df.columns:
        cs = str(c)
        if "大单" in cs and "超" not in cs and "净额" in cs:
            c_big_net = c
            break
    c_big_pct = None
    for c in df.columns:
        cs = str(c)
        if "大单" in cs and "超" not in cs and "净占比" in cs:
            c_big_pct = c
            break
    c_mid_net = find_col("中单", "净额")
    c_mid_pct = find_col("中单", "净占比")
    c_small_net = find_col("小单", "净额")
    c_small_pct = find_col("小单", "净占比")

    def to_float(v):
        try:
            if v is None or v == "" or (isinstance(v, float) and v != v):
                return None
            return float(v)
        except Exception:
            return None

    def to_str(v):
        return str(v).strip() if v is not None else ""

    last = df.iloc[-1]
    trade_date_raw = to_str(last[c_date]) if c_date else ""
    # 统一日期为 YYYY-MM-DD
    trade_date = trade_date_raw.replace("/", "-")
    if len(trade_date) >= 10:
        trade_date = trade_date[:10]

    return {
        "trade_date": trade_date,
        "close": to_float(last[c_close]) if c_close else None,
        "pct_chg": to_float(last[c_pct]) if c_pct else None,
        "main_net": to_float(last[c_main_net]) if c_main_net else None,
        "main_pct": to_float(last[c_main_pct]) if c_main_pct else None,
        "super_net": to_float(last[c_super_net]) if c_super_net else None,
        "super_pct": to_float(last[c_super_pct]) if c_super_pct else None,
        "big_net": to_float(last[c_big_net]) if c_big_net else None,
        "big_pct": to_float(last[c_big_pct]) if c_big_pct else None,
        "mid_net": to_float(last[c_mid_net]) if c_mid_net else None,
        "mid_pct": to_float(last[c_mid_pct]) if c_mid_pct else None,
        "small_net": to_float(last[c_small_net]) if c_small_net else None,
        "small_pct": to_float(last[c_small_pct]) if c_small_pct else None,
    }


def fetch_spot_quote():
    """
    行情佐证: 先尝试 ak.stock_zh_a_spot_em(), 失败则回退腾讯 qt.gtimg.cn。
    返回 dict: {price, pct_chg} 或 None
    """
    # 1) akshare 实时行情
    try:
        import akshare as ak
        spot = ak.stock_zh_a_spot_em()
        if spot is not None and len(spot) > 0:
            code_col = None
            for c in spot.columns:
                if "代码" in str(c) or str(c).lower() == "code":
                    code_col = c
                    break
            price_col = None
            for c in spot.columns:
                if "最新价" in str(c):
                    price_col = c
                    break
            pct_col = None
            for c in spot.columns:
                if "涨跌幅" in str(c):
                    pct_col = c
                    break
            if code_col and price_col:
                row = spot[spot[code_col].astype(str) == STOCK_CODE]
                if len(row) > 0:
                    r = row.iloc[0]
                    try:
                        return {
                            "price": float(r[price_col]),
                            "pct_chg": float(r[pct_col]) if pct_col else None,
                        }
                    except Exception:
                        pass
    except Exception as e:
        log(f"ak.stock_zh_a_spot_em 行情获取失败, 回退腾讯行情: {type(e).__name__}: {e}")

    # 2) 腾讯实时行情回退
    try:
        url = f"https://qt.gtimg.cn/q={STOCK_MARKET}{STOCK_CODE}"
        resp = requests.get(url, timeout=HTTP_TIMEOUT)
        resp.encoding = "gbk"
        txt = resp.text
        # v_sh603993="...~字段~";
        parts = txt.split("~")
        if len(parts) > 35:
            # parts[3]=最新价, parts[32]=涨跌幅
            price = float(parts[3])
            pct = float(parts[32]) if parts[32] else None
            return {"price": price, "pct_chg": pct}
    except Exception as e:
        log(f"腾讯行情获取失败: {type(e).__name__}: {e}")
    return None


# ---------------- 状态对比 ----------------
def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log(f"状态文件读取失败(将视为无状态): {type(e).__name__}: {e}")
        return None


def save_state(state):
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log(f"状态文件写入失败: {type(e).__name__}: {e}")


def state_changed(prev, curr):
    """比较关键数值: trade_date, main_net, super_net, big_net, signal"""
    if prev is None:
        return True
    keys = ["trade_date", "main_net", "super_net", "big_net", "signal"]
    for k in keys:
        if prev.get(k) != curr.get(k):
            return True
    return False


# ---------------- 飞书推送 ----------------
def fmt_amount(v):
    """金额(元)格式化为带单位的可读字符串"""
    if v is None:
        return "—"
    try:
        v = float(v)
    except Exception:
        return "—"
    abs_v = abs(v)
    sign = "+" if v >= 0 else "-"
    if abs_v >= 1e8:
        return f"{sign}{abs_v / 1e8:.2f} 亿元"
    if abs_v >= 1e4:
        return f"{sign}{abs_v / 1e4:.2f} 万元"
    return f"{sign}{abs_v:.0f} 元"


def build_card(data, spot):
    trade_date = data.get("trade_date", "")
    main_net = data.get("main_net")
    signal = data.get("signal", "sell")
    # 买入绿色 / 卖出红色
    template = "green" if signal == "buy" else "red"
    signal_text = "主力买入 📈" if signal == "buy" else "主力卖出 📉"

    def line(label, net, pct=None):
        s = f"**{label}**：{fmt_amount(net)}"
        if pct is not None:
            try:
                s += f"（{float(pct):+.2f}%）"
            except Exception:
                pass
        return s

    md_lines = []
    md_lines.append(f"**交易日期**：{trade_date}")
    if spot:
        price_s = f"{spot.get('price')} 元"
        if spot.get("pct_chg") is not None:
            price_s += f"（{spot['pct_chg']:+.2f}%）"
        md_lines.append(f"**最新行情**：{price_s}")
    md_lines.append("")
    md_lines.append(
        f"**主力净流入**：{fmt_amount(main_net)}　"
        f"<font color='{'green' if signal == 'buy' else 'red'}'>{signal_text}</font>"
    )
    md_lines.append(line("超大单净流入", data.get("super_net"), data.get("super_pct")))
    md_lines.append(line("大单净流入", data.get("big_net"), data.get("big_pct")))
    md_lines.append(line("中单净流入", data.get("mid_net"), data.get("mid_pct")))
    md_lines.append(line("小单净流入", data.get("small_net"), data.get("small_pct")))
    md_lines.append("")
    md_lines.append(f"**主力信号结论**：<font color='{'green' if signal == 'buy' else 'red'}'>{signal_text}</font>")

    content = "\n".join(md_lines)

    card = {
        "header": {
            "title": {
                "tag": "plain_text",
                "content": f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {trade_date}",
            },
            "template": template,
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": content}},
            {
                "tag": "note",
                "elements": [
                    {
                        "tag": "plain_text",
                        "content": f"数据来源: AKShare stock_individual_fund_flow | 推送时间: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                    }
                ],
            },
        ],
    }
    return {"msg_type": "interactive", "card": card}


def push_feishu(card, retry=1):
    """推送飞书, 失败重试 retry 次"""
    last_err = None
    for attempt in range(retry + 1):
        try:
            resp = requests.post(
                FEISHU_WEBHOOK,
                headers={"Content-Type": "application/json"},
                data=json.dumps(card, ensure_ascii=False).encode("utf-8"),
                timeout=HTTP_TIMEOUT,
            )
            if resp.status_code == 200:
                try:
                    rj = resp.json()
                    if rj.get("code", 0) in (0, None) or rj.get("StatusCode", 0) in (0, None):
                        log(f"飞书推送成功 (attempt {attempt + 1})")
                        return True
                    else:
                        last_err = f"飞书业务错误: {rj}"
                        log(last_err)
                except Exception:
                    log(f"飞书推送成功 (attempt {attempt + 1}, 响应非JSON)")
                    return True
            else:
                last_err = f"HTTP {resp.status_code}: {resp.text[:200]}"
                log(f"飞书推送失败 (attempt {attempt + 1}): {last_err}")
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
            log(f"飞书推送异常 (attempt {attempt + 1}): {last_err}")
        if attempt < retry:
            time.sleep(2)
    log(f"飞书推送最终失败: {last_err}")
    return False


# ---------------- 主流程 ----------------
def main():
    log(f"=== 洛阳钼业({STOCK_CODE}) 资金流向监控启动, 今天={TODAY_STR} ===")

    # 1) 采集资金流向
    fund = None
    try:
        fund = fetch_fund_flow()
    except Exception as e:
        log(f"AKShare 资金流向采集异常: {type(e).__name__}: {e}")
        log(traceback.format_exc())

    if not fund:
        log("未获取到资金流向数据(网络/AKShare 接口异常), 本次静默跳过, 不推送, 不更新状态。")
        return

    trade_date = fund.get("trade_date", "")
    log(f"资金流向最新交易日: {trade_date}")

    # 2) 非交易日处理: 当日无新交易数据则静默跳过
    if trade_date != TODAY_STR:
        log(f"当日({TODAY_STR})无新交易数据(最新交易日为 {trade_date}), 疑似非交易日, 静默跳过, 不推送, 不更新状态。")
        return

    # 3) 计算主力信号
    main_net = fund.get("main_net")
    if main_net is None:
        log("主力净流入数据缺失, 无法判断信号, 静默跳过。")
        return
    fund["signal"] = "buy" if float(main_net) >= 0 else "sell"

    # 4) 状态对比
    prev = load_state()
    curr_state = {
        "trade_date": fund["trade_date"],
        "main_net": fund["main_net"],
        "super_net": fund["super_net"],
        "big_net": fund["big_net"],
        "signal": fund["signal"],
        "updated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }

    if not state_changed(prev, curr_state):
        log(f"同一交易日({trade_date})且关键数值未变化, 静默跳过, 不推送。")
        log(f"当前状态: {json.dumps(curr_state, ensure_ascii=False)}")
        return

    reason = "首次运行/无历史状态" if prev is None else (
        "新交易日数据" if prev.get("trade_date") != trade_date else "关键数值发生变化"
    )
    log(f"检测到变化({reason}), 准备推送飞书。")
    log(f"旧状态: {json.dumps(prev, ensure_ascii=False) if prev else None}")
    log(f"新状态: {json.dumps(curr_state, ensure_ascii=False)}")

    # 5) 行情佐证
    spot = None
    try:
        spot = fetch_spot_quote()
    except Exception as e:
        log(f"行情佐证获取异常(忽略, 不影响推送): {type(e).__name__}: {e}")

    # 6) 推送飞书
    card = build_card(fund, spot)
    ok = push_feishu(card, retry=1)

    # 7) 推送成功后更新状态文件
    if ok:
        save_state(curr_state)
        log(f"状态已写入 {STATE_FILE}")
        log("=== 本次运行完成: 已推送飞书 ===")
    else:
        log("推送失败, 不更新状态文件, 下次将重试。")
        log("=== 本次运行完成: 推送失败 ===")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"主流程未捕获异常: {type(e).__name__}: {e}")
        log(traceback.format_exc())
        sys.exit(1)
