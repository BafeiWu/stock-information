#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号监控

流程：
1. 收盘后采集个股资金流向数据
   - 主数据源：AKShare 的 ak.stock_individual_fund_flow(stock="603993", market="sh")
   - 兜底数据源：当 AKShare 接口不可达时，使用腾讯实时行情(q=sh603993)解析
     外盘/内盘作为主力买卖信号的近似（会在消息与状态中明确标注 data_source）
2. 与 /workspace/luoyang_moly_state.json 中的上次状态对比
   - 同一交易日且关键数值未变化 -> 静默跳过
   - 新交易日数据或关键数值变化 -> 推送飞书并更新状态
3. 非交易日（无新交易数据）-> 静默跳过，不推送、不更新状态
4. 飞书推送使用交互式消息卡片(msg_type=interactive)
5. 网络异常 / AKShare 接口异常 try/except 捕获，失败记录原因但不崩溃；
   飞书推送失败重试 1 次
"""

import datetime
import json
import os
import sys

import requests

# ============================================================
# 配置
# ============================================================
STOCK_CODE = "603993"
MARKET = "sh"
STOCK_NAME = "洛阳钼业"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = (
    "https://open.feishu.cn/open-apis/bot/v2/hook/"
    "2122c649-4529-4ab4-8e9c-24eb437dd9e4"
)
TENCENT_QUOTE_URL = f"http://qt.gtimg.cn/q={MARKET}{STOCK_CODE}"


# ============================================================
# 工具函数
# ============================================================
def log(msg):
    print(f"[{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def format_amount(value):
    """金额格式化：单位元 -> 万元/亿元"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "N/A"
    if abs(v) >= 1e8:
        return f"{v / 1e8:.4f} 亿元"
    elif abs(v) >= 1e4:
        return f"{v / 1e4:.4f} 万元"
    else:
        return f"{v:.2f} 元"


def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log(f"读取状态文件失败，忽略旧状态: {e}")
        return None


def save_state(state):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        log(f"状态已写入 {STATE_FILE}")
    except Exception as e:
        log(f"写入状态文件失败: {e}")


# ============================================================
# 数据采集 - 主数据源：AKShare
# ============================================================
def fetch_fund_flow_akshare():
    """
    使用 AKShare 获取个股资金流向，返回 (latest_dict, data_source)。
    latest_dict 字段：trade_date, close, pct_change,
                      main_net, super_large_net, large_net,
                      medium_net, small_net
    失败返回 (None, None)
    """
    try:
        import akshare as ak
    except Exception as e:
        log(f"导入 akshare 失败: {e}")
        return None, None

    try:
        df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
    except Exception as e:
        log(f"AKShare stock_individual_fund_flow 调用失败: {e}")
        return None, None

    if df is None or len(df) == 0:
        log("AKShare 返回空数据")
        return None, None

    latest = df.iloc[-1].to_dict()

    def _f(key, default=0.0):
        v = latest.get(key, default)
        try:
            return float(v)
        except (TypeError, ValueError):
            return default

    trade_date_raw = latest.get("日期", "")
    try:
        trade_date = str(trade_date_raw).split(" ")[0]
    except Exception:
        trade_date = str(trade_date_raw)

    record = {
        "trade_date": trade_date,
        "close": _f("收盘价"),
        "pct_change": _f("涨跌幅"),
        "main_net": _f("主力净流入-净额"),
        "super_large_net": _f("超大单净流入-净额"),
        "large_net": _f("大单净流入-净额"),
        "medium_net": _f("中单净流入-净额"),
        "small_net": _f("小单净流入-净额"),
    }
    return record, "akshare"


# ============================================================
# 数据采集 - 兜底数据源：腾讯实时行情
# ============================================================
def fetch_fund_flow_tencent():
    """
    当 AKShare 不可达时，使用腾讯实时行情(q=sh603993)作为兜底。
    通过 外盘(主动买)/内盘(主动卖) 近似主力净流入方向，标注 data_source=tencent_quote_fallback。
    注意：该兜底不含 超大单/大单/中单/小单 分级，相关字段记为 None。
    """
    try:
        resp = requests.get(TENCENT_QUOTE_URL, timeout=10)
        # 腾讯行情为 GBK 编码
        resp.encoding = "gbk"
        text = resp.text.strip()
    except Exception as e:
        log(f"腾讯行情获取失败: {e}")
        return None, None

    # v_sh603993="1~洛阳钼业~603993~...~";
    if "=" not in text or "~" not in text:
        log(f"腾讯行情返回格式异常: {text[:80]}")
        return None, None

    try:
        payload = text.split("=", 1)[1].strip().strip(";").strip('"')
        fields = payload.split("~")
    except Exception as e:
        log(f"解析腾讯行情失败: {e}")
        return None, None

    if len(fields) < 40:
        log(f"腾讯行情字段数不足: {len(fields)}")
        return None, None

    def _num(idx, default=0.0):
        try:
            return float(fields[idx])
        except (IndexError, ValueError, TypeError):
            return default

    name = fields[1]
    current_price = _num(3)
    yesterday_close = _num(4)
    open_price = _num(5)
    volume_shou = _num(6)         # 成交量(手)
    outer_buy = _num(7)           # 外盘(主动买, 手)
    inner_sell = _num(8)          # 内盘(主动卖, 手)
    # 注：field[29] 为空占位；field[30] 才是日期时间 yyyyMMddHHmmss
    datetime_raw = fields[30] if len(fields) > 30 else ""
    price_change = _num(31)
    pct_change = _num(32)
    high = _num(33)
    low = _num(34)
    amount_yuan = _num(37) * 1e4  # field[37] 单位为万元 -> 元
    trade_date = ""
    if len(datetime_raw) >= 8:
        try:
            dt = datetime.datetime.strptime(datetime_raw[:8], "%Y%m%d")
            trade_date = dt.strftime("%Y-%m-%d")
        except Exception:
            trade_date = ""

    # 主力净流入近似：(外盘 - 内盘) × 100股/手 × 当前价
    # 外盘>内盘 表示主动买盘占优 -> 主力买入信号；反之卖出信号
    if current_price <= 0:
        avg_price = yesterday_close if yesterday_close > 0 else 0.0
    else:
        avg_price = current_price
    main_net_proxy = (outer_buy - inner_sell) * 100 * avg_price  # 单位：元

    record = {
        "trade_date": trade_date,
        "close": current_price,
        "pct_change": pct_change,
        "main_net": main_net_proxy,
        "super_large_net": None,   # 兜底源不提供分级
        "large_net": None,
        "medium_net": None,
        "small_net": None,
        # 兜底源附加信息
        "outer_buy_shou": outer_buy,
        "inner_sell_shou": inner_sell,
        "volume_shou": volume_shou,
        "amount_yuan": amount_yuan,
        "open": open_price,
        "high": high,
        "low": low,
        "yesterday_close": yesterday_close,
        "price_change": price_change,
    }
    return record, "tencent_quote_fallback"


def fetch_spot_em():
    """使用 AKShare 获取最新行情作为佐证（失败不致命）"""
    try:
        import akshare as ak
        df = ak.stock_zh_a_spot_em()
        if df is None or len(df) == 0:
            return None
        row = df[df["代码"] == STOCK_CODE]
        if len(row) == 0:
            return None
        return row.iloc[0].to_dict()
    except Exception as e:
        log(f"获取 AKShare 最新行情失败(非致命): {e}")
        return None


# ============================================================
# 飞书推送
# ============================================================
def build_card(latest, spot, data_source):
    """构建飞书交互式消息卡片"""
    trade_date = latest.get("trade_date", "")
    main_net = latest.get("main_net", 0) or 0
    xl_net = latest.get("super_large_net")
    l_net = latest.get("large_net")
    m_net = latest.get("medium_net")
    s_net = latest.get("small_net")

    close_price = latest.get("close", "N/A")
    pct_change = latest.get("pct_change", "N/A")

    signal = "主力买入" if main_net > 0 else ("主力卖出" if main_net < 0 else "主力持平")
    direction_emoji = "🟢" if main_net > 0 else ("🔴" if main_net < 0 else "⚪")

    def _fmt(v):
        return "N/A（兜底数据源未提供）" if v is None else format_amount(v)

    # 数据来源说明
    if data_source == "akshare":
        src_line = "**数据来源**：AKShare（stock_individual_fund_flow）"
    else:
        outer_buy = latest.get("outer_buy_shou")
        inner_sell = latest.get("inner_sell_shou")
        vol = latest.get("volume_shou")
        amt = latest.get("amount_yuan")
        src_line = (
            "**数据来源**：腾讯实时行情（兜底）⚠️ AKShare 接口不可达，"
            "主力净流入由 外盘-内盘 近似，超大单/大单/中单/小单分级暂不可用\n"
            f"**外盘(主动买)**：{outer_buy} 手 | **内盘(主动卖)**：{inner_sell} 手 | "
            f"**成交量**：{vol} 手 | **成交额**：{format_amount(amt)}"
        )

    # 行情佐证
    spot_line = ""
    if spot:
        spot_line = (
            f"\n**行情佐证(AKShare)**：最新价 {spot.get('最新价', 'N/A')} | "
            f"涨跌幅 {spot.get('涨跌幅', 'N/A')}%"
        )

    md_content = (
        f"**交易日期**：{trade_date}\n"
        f"**收盘价**：{close_price} | **涨跌幅**：{pct_change}%{spot_line}\n"
        f"---\n"
        f"**主力净流入**：{direction_emoji} {format_amount(main_net)} （{signal}）\n"
        f"**超大单净流入**：{_fmt(xl_net)}\n"
        f"**大单净流入**：{_fmt(l_net)}\n"
        f"**中单净流入**：{_fmt(m_net)}\n"
        f"**小单净流入**：{_fmt(s_net)}\n"
        f"---\n"
        f"{src_line}\n"
        f"---\n"
        f"**主力信号结论**：{signal}"
    )

    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {
                "tag": "plain_text",
                "content": f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {trade_date}",
            },
            "template": "green" if main_net > 0 else ("red" if main_net < 0 else "blue"),
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": md_content}},
            {
                "tag": "note",
                "elements": [
                    {
                        "tag": "plain_text",
                        "content": "数据来源：AKShare / 腾讯行情(兜底) | 仅在有变化时推送",
                    }
                ],
            },
        ],
    }
    return {"msg_type": "interactive", "card": card}


def push_feishu(payload, retry=1):
    """推送到飞书机器人，失败重试一次"""
    last_err = ""
    for attempt in range(retry + 1):
        try:
            resp = requests.post(
                FEISHU_WEBHOOK,
                headers={"Content-Type": "application/json"},
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                timeout=10,
            )
            resp_json = resp.json()
            if resp_json.get("code", 0) == 0 or resp_json.get("StatusCode", 0) == 0:
                log("飞书推送成功")
                return True, None
            else:
                last_err = f"飞书返回异常: {resp_json}"
                log(f"{last_err} (尝试 {attempt + 1}/{retry + 1})")
        except Exception as e:
            last_err = f"请求异常: {e}"
            log(f"飞书推送{last_err} (尝试 {attempt + 1}/{retry + 1})")
    return False, last_err


# ============================================================
# 主流程
# ============================================================
def main():
    log(f"开始监控 {STOCK_NAME}({STOCK_CODE}) ...")

    today = datetime.date.today().strftime("%Y-%m-%d")

    # 1. 采集资金流向（主 AKShare，兜底腾讯行情）
    latest, data_source = fetch_fund_flow_akshare()
    if latest is None:
        log("AKShare 主数据源不可用，尝试腾讯行情兜底 ...")
        latest, data_source = fetch_fund_flow_tencent()

    if not latest:
        log("所有数据源均不可用（可能是非交易日或网络异常），静默跳过。")
        print("\n运行结果：跳过\n原因：所有数据源均不可用")
        return

    trade_date = latest.get("trade_date", "")
    if not trade_date:
        log("未能解析交易日期，静默跳过。")
        print("\n运行结果：跳过\n原因：未能解析交易日期")
        return

    # 2. 非交易日判断：若最新交易日 < 今天，说明今日无新交易数据
    try:
        latest_date_obj = datetime.datetime.strptime(trade_date, "%Y-%m-%d").date()
    except Exception:
        latest_date_obj = None

    # 3. 行情佐证（非致命）
    spot = fetch_spot_em()

    # 4. 关键字段
    try:
        main_net = float(latest.get("main_net", 0) or 0)
    except (TypeError, ValueError):
        main_net = 0.0
    xl_net = latest.get("super_large_net")  # 可能为 None
    l_net = latest.get("large_net")
    m_net = latest.get("medium_net")
    s_net = latest.get("small_net")

    signal = "买入" if main_net > 0 else ("卖出" if main_net < 0 else "持平")

    current_state = {
        "trade_date": trade_date,
        "data_source": data_source,
        "main_net": main_net,
        "super_large_net": xl_net,
        "large_net": l_net,
        "medium_net": m_net,
        "small_net": s_net,
        "signal": signal,
        "close": latest.get("close"),
        "pct_change": latest.get("pct_change"),
        "updated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }

    # 5. 与上次状态对比（核心：有变化才推送）
    prev_state = load_state()
    need_push = True
    skip_reason = ""

    if prev_state is not None:
        prev_trade_date = prev_state.get("trade_date", "")
        prev_source = prev_state.get("data_source", "")
        prev_main = prev_state.get("main_net", None)
        prev_xl = prev_state.get("super_large_net", None)
        prev_l = prev_state.get("large_net", None)
        prev_signal = prev_state.get("signal", "")

        same_day = (prev_trade_date == trade_date)
        same_source = (prev_source == data_source)

        def _close(a, b):
            if a is None or b is None:
                return a is None and b is None
            try:
                return abs(float(a) - float(b)) < 1e-6
            except (TypeError, ValueError):
                return False

        same_main = _close(prev_main, main_net)
        same_xl = _close(prev_xl, xl_net)
        same_l = _close(prev_l, l_net)
        same_signal = (prev_signal == signal)

        # 同一交易日 + 同一数据源 + 关键数值未变 -> 静默
        if same_day and same_source and same_main and same_xl and same_l and same_signal:
            need_push = False
            skip_reason = (
                f"同一交易日({trade_date})且数据源({data_source})一致、"
                f"关键数值(主力/超大单/大单净流入及信号)未变化，静默跳过"
            )

    # 非交易日补充判断：今日非交易日且数据与上次一致 -> 静默
    if latest_date_obj is not None and latest_date_obj.strftime("%Y-%m-%d") != today:
        if prev_state is not None and prev_state.get("trade_date", "") == trade_date:
            if not need_push:
                skip_reason = (
                    f"今日({today})为非交易日，最新交易日({trade_date})数据"
                    f"与上次状态一致，静默跳过"
                )
            else:
                # 非交易日但数据源/数值发生变化（如数据源切换），仍按需推送
                pass

    # 6. 推送或跳过
    if not need_push:
        log(f"跳过推送：{skip_reason}")
        print(f"\n运行结果：跳过\n原因：{skip_reason}")
        return

    log(
        f"检测到变化/新交易日，准备推送：交易日={trade_date} "
        f"数据源={data_source} 主力净流入={main_net} 信号={signal}"
    )
    payload = build_card(latest, spot, data_source)
    ok, err = push_feishu(payload, retry=1)

    if ok:
        save_state(current_state)
        print("\n========== 运行结果 ==========")
        print(f"状态：已推送")
        print(f"交易日：{trade_date}")
        print(f"数据源：{data_source}")
        print(f"主力净流入：{format_amount(main_net)} （信号：{signal}）")
        if xl_net is not None:
            print(f"超大单净流入：{format_amount(xl_net)}")
            print(f"大单净流入：{format_amount(l_net)}")
            print(f"中单净流入：{format_amount(m_net)}")
            print(f"小单净流入：{format_amount(s_net)}")
        else:
            print("超大单/大单/中单/小单分级：N/A（兜底数据源未提供）")
            print(f"外盘(主动买)：{latest.get('outer_buy_shou')} 手")
            print(f"内盘(主动卖)：{latest.get('inner_sell_shou')} 手")
            print(f"成交额：{format_amount(latest.get('amount_yuan', 0))}")
        print(f"收盘价：{latest.get('close')} | 涨跌幅：{latest.get('pct_change')}%")
        print(f"状态文件已更新：{STATE_FILE}")
        print("==============================")
    else:
        print(f"\n运行结果：推送失败（{err}），未更新状态文件")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"主流程异常: {e}")
        sys.exit(1)
