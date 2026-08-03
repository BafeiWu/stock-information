#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号监控
- 采集交易日收盘后的主力/超大单/大单/中单/小单资金流向
- 与上次状态对比，有变化才推送到飞书机器人
- 非交易日或无变化则静默跳过
"""

import json
import os
import sys
import time
import datetime
import traceback

import requests

# ============== 配置 ==============
STOCK_CODE = "603993"
STOCK_NAME = "洛阳钼业"
MARKET = "sh"                      # 上海主板
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"

# 东方财富 push2his 接口（akshare stock_individual_fund_flow 底层使用的接口）
EM_FFLOW_URL = "https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get"
# 腾讯实时行情接口（备用，沙箱代理允许）
TENCENT_QUOTE_URL = "https://qt.gtimg.cn/q=sh603993"

# 用于状态对比的关键字段
STATE_KEYS = ["trade_date", "main_net", "super_large_net", "large_net"]


# ============== 工具函数 ==============
def fmt_amount(yuan):
    """把净流入金额(元)格式化为易读字符串"""
    try:
        v = float(yuan)
    except (TypeError, ValueError):
        return "0"
    if abs(v) >= 1e8:
        return f"{v/1e8:.2f} 亿元"
    if abs(v) >= 1e4:
        return f"{v/1e4:.2f} 万元"
    return f"{v:.0f} 元"


def is_weekend(d):
    return d.weekday() >= 5  # 5=周六, 6=周日


# ============== 数据采集：东方财富个股资金流向（主） ==============
def fetch_fund_flow_em():
    """
    优先使用 akshare.stock_individual_fund_flow 获取个股资金流向；
    若 akshare 失败，则直接请求东方财富 push2his 接口。
    返回 dict 或 None。
    """
    # ---- 方式1: akshare ----
    try:
        import akshare as ak
        df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
        if df is None or len(df) == 0:
            print("[warn] akshare 返回空数据")
        else:
            # 取最新一行
            latest = df.iloc[-1]
            trade_date = str(latest["日期"])
            # akshare 返回的日期可能是 datetime.date 对象
            if hasattr(trade_date, "strftime"):
                trade_date = trade_date.strftime("%Y-%m-%d")
            else:
                # 截断到 YYYY-MM-DD
                trade_date = trade_date[:10]
            record = {
                "trade_date": trade_date,
                "main_net": float(latest["主力净流入-净额"]),
                "super_large_net": float(latest["超大单净流入-净额"]),
                "large_net": float(latest["大单净流入-净额"]),
                "medium_net": float(latest["中单净流入-净额"]),
                "small_net": float(latest["小单净流入-净额"]),
                "close": float(latest["收盘价"]),
                "pct_chg": float(latest["涨跌幅"]),
                "source": "akshare(em-push2his)",
            }
            print(f"[ok] akshare 取到数据，交易日={trade_date}")
            return record
    except Exception as e:
        print(f"[warn] akshare 获取失败: {type(e).__name__}: {str(e)[:200]}")

    # ---- 方式2: 直接请求东方财富 push2his 接口 ----
    try:
        params = {
            "lmt": "0",
            "klt": "101",
            "secid": f"1.{STOCK_CODE}",  # 1=上海, 0=深圳/北京
            "fields1": "f1,f2,f3,f7",
            "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65",
            "ut": "b2884a393a59ad64002292a3e90d46a5",
            "_": str(int(time.time() * 1000)),
        }
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/81.0.4044.138 Safari/537.36",
            "Referer": "https://data.eastmoney.com/",
        }
        r = requests.get(EM_FFLOW_URL, params=params, headers=headers, timeout=15)
        data_json = r.json()
        klines = data_json.get("data", {}).get("klines", [])
        if not klines:
            print("[warn] 东方财富 push2his 返回空 klines")
        else:
            # 字段顺序: 日期,主力净流入,小单,中单,大单,超大单,主力占比,小单占比,中单占比,大单占比,超大单占比,收盘价,涨跌幅,-,-
            last = klines[-1].split(",")
            record = {
                "trade_date": last[0],
                "main_net": float(last[1]),
                "small_net": float(last[2]),
                "medium_net": float(last[3]),
                "large_net": float(last[4]),
                "super_large_net": float(last[5]),
                "close": float(last[11]),
                "pct_chg": float(last[12]),
                "source": "em-push2his-direct",
            }
            print(f"[ok] push2his 直连取到数据，交易日={last[0]}")
            return record
    except Exception as e:
        print(f"[warn] 东方财富 push2his 直连失败: {type(e).__name__}: {str(e)[:200]}")

    return None


# ============== 数据采集：腾讯实时行情（备用） ==============
def fetch_tencent_quote():
    """
    当东方财富资金流向接口不可达时（如沙箱代理限制），
    使用腾讯实时行情接口(qt.gtimg.cn)解析最新行情，并基于
    外盘/内盘(主动买/主动卖)近似判断主力买卖方向。
    返回 dict 或 None。
    """
    try:
        headers = {"User-Agent": "Mozilla/5.0"}
        r = requests.get(TENCENT_QUOTE_URL, headers=headers, timeout=15)
        r.encoding = "gbk"
        text = r.text.strip()
        # 形如: v_sh603993="1~洛阳钼业~603993~19.18~...";
        if "=" not in text or "~" not in text:
            print("[warn] 腾讯行情返回格式异常")
            return None
        body = text.split("=", 1)[1].strip().strip('"').strip(";")
        fields = body.split("~")
        if len(fields) < 35:
            print(f"[warn] 腾讯行情字段数不足: {len(fields)}")
            return None

        # 字段索引（腾讯标准行情）
        # 1=名称, 2=代码, 3=现价, 4=昨收, 5=开盘, 6=成交量(手),
        # 7=外盘(主动买), 8=内盘(主动卖), 30=日期时间(YYYYMMDDHHMMSS),
        # 31=涨跌额, 32=涨跌幅, 33=最高, 34=最低, 37=成交额(万)
        name = fields[1]
        cur_price = float(fields[3]) if fields[3] else 0.0
        pre_close = float(fields[4]) if fields[4] else 0.0
        volume = float(fields[6]) if fields[6] else 0.0
        outer = float(fields[7]) if fields[7] else 0.0   # 外盘=主动买
        inner = float(fields[8]) if fields[8] else 0.0   # 内盘=主动卖
        dt_str = fields[30] if len(fields) > 30 else ""
        trade_date = f"{dt_str[:4]}-{dt_str[4:6]}-{dt_str[6:8]}" if len(dt_str) >= 8 else ""
        chg = float(fields[31]) if len(fields) > 31 and fields[31] else 0.0
        pct_chg = float(fields[32]) if len(fields) > 32 and fields[32] else 0.0
        high = float(fields[33]) if len(fields) > 33 and fields[33] else 0.0
        low = float(fields[34]) if len(fields) > 34 and fields[34] else 0.0
        amount_wan = float(fields[37]) if len(fields) > 37 and fields[37] else 0.0

        # 外盘-内盘 近似主力净流入(手数 -> 元，按现价折算)
        net_volume = outer - inner            # 单位: 手 (1手=100股)
        net_amount = net_volume * 100 * cur_price if cur_price else 0.0

        record = {
            "trade_date": trade_date,
            "main_net": net_amount,           # 近似主力净流入(元)
            "super_large_net": 0.0,           # 腾讯行情无此细分
            "large_net": 0.0,
            "medium_net": 0.0,
            "small_net": 0.0,
            "close": cur_price,
            "pct_chg": pct_chg,
            "outer": outer,
            "inner": inner,
            "volume": volume,
            "amount_wan": amount_wan,
            "high": high,
            "low": low,
            "source": "tencent-quote(外盘内盘近似)",
        }
        print(f"[ok] 腾讯行情取到数据，交易日={trade_date} 现价={cur_price} 外盘={outer} 内盘={inner}")
        return record
    except Exception as e:
        print(f"[warn] 腾讯行情获取失败: {type(e).__name__}: {str(e)[:200]}")
        return None


# ============== 非交易日判断 ==============
def is_trading_day(today, latest_trade_date):
    """
    简单的非交易日判断:
    1. 周末直接判为非交易日
    2. 若数据最新交易日 != 今天(且今天是工作日)，则可能是节假日，视为非交易日
    """
    if is_weekend(today):
        return False, "今日为周末"
    today_str = today.strftime("%Y-%m-%d")
    if latest_trade_date and latest_trade_date != today_str:
        # 数据不是今天的 -> 可能是节假日，或盘前数据未更新
        return False, f"今日非交易日或盘后数据未更新(最新数据日={latest_trade_date})"
    return True, "交易日"


# ============== 状态对比 ==============
def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[warn] 状态文件读取失败: {e}")
        return None


def save_state(state):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        print(f"[ok] 状态已保存: {STATE_FILE}")
    except Exception as e:
        print(f"[error] 状态保存失败: {e}")


def state_changed(prev, curr):
    """对比关键状态字段是否有变化"""
    if prev is None:
        return True, "首次运行"
    for k in STATE_KEYS:
        pv = prev.get(k)
        cv = curr.get(k)
        # 同一交易日且数值未变化 -> 无变化
        if pv != cv:
            return True, f"字段 {k} 由 {pv} 变为 {cv}"
    return False, "同一交易日且关键数值无变化"


# ============== 飞书推送 ==============
def build_card(record):
    """构建飞书交互式消息卡片"""
    main_net = record["main_net"]
    signal = "主力买入" if main_net >= 0 else "主力卖出"
    # 买入绿色(green) / 卖出红色(red)
    template = "green" if main_net >= 0 else "red"
    arrow = "↑" if main_net >= 0 else "↓"

    src = record.get("source", "")
    src_note = f"\n\n> 数据来源: `{src}`" if "tencent" in src else ""

    # 主力信号行（带颜色标记，lark_md 不支持行内颜色，用 emoji/符号 + 卡片头部颜色区分）
    signal_emoji = "🟢" if main_net >= 0 else "🔴"
    lines = [
        f"**{signal_emoji} 主力信号：{signal}** {arrow}",
        "",
        f"**主力净流入**：{fmt_amount(main_net)}",
        f"**超大单净流入**：{fmt_amount(record.get('super_large_net', 0))}",
        f"**大单净流入**：{fmt_amount(record.get('large_net', 0))}",
        f"**中单净流入**：{fmt_amount(record.get('medium_net', 0))}",
        f"**小单净流入**：{fmt_amount(record.get('small_net', 0))}",
        "",
        f"收盘价：{record.get('close', '-')}　涨跌幅：{record.get('pct_chg', '-')}%",
    ]
    if "outer" in record:
        lines.append("")
        lines.append(f"外盘(主动买)：{record.get('outer', 0):.0f}手　内盘(主动卖)：{record.get('inner', 0):.0f}手")

    content = "\n".join(lines) + src_note

    card = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": f"洛阳钼业(603993) 资金流向信号 - {record['trade_date']}"
                },
                "template": template,
            },
            "elements": [
                {
                    "tag": "div",
                    "text": {"tag": "lark_md", "content": content}
                },
                {
                    "tag": "note",
                    "elements": [
                        {
                            "tag": "plain_text",
                            "content": f"生成时间: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
                        }
                    ]
                }
            ],
        },
    }
    return card


def push_feishu(card):
    """推送飞书消息，失败重试1次"""
    headers = {"Content-Type": "application/json"}
    last_err = None
    for attempt in range(2):
        try:
            r = requests.post(FEISHU_WEBHOOK, headers=headers, data=json.dumps(card), timeout=15)
            resp = r.json()
            # 飞书成功返回 {"StatusCode":0,"StatusMessage":"success"} 或 {"code":0,...}
            code = resp.get("StatusCode", resp.get("code", -1))
            if code == 0 or r.status_code == 200 and "success" in str(resp).lower():
                print(f"[ok] 飞书推送成功 (attempt={attempt+1})")
                return True
            else:
                last_err = f"HTTP {r.status_code} resp={resp}"
                print(f"[warn] 飞书推送返回非成功 (attempt={attempt+1}): {last_err}")
        except Exception as e:
            last_err = f"{type(e).__name__}: {str(e)[:200]}"
            print(f"[warn] 飞书推送异常 (attempt={attempt+1}): {last_err}")
        if attempt == 0:
            time.sleep(2)
    print(f"[error] 飞书推送最终失败: {last_err}")
    return False


# ============== 主流程 ==============
def main():
    today = datetime.date.today()
    print(f"==== 洛阳钼业(603993) 资金流向监控 {today} ====")

    # 1. 采集数据
    record = fetch_fund_flow_em()
    if record is None:
        print("[info] 东方财富资金流向接口不可达，降级使用腾讯实时行情...")
        record = fetch_tencent_quote()
    if record is None:
        print("[error] 所有数据源均获取失败，本次运行终止")
        return

    # 2. 非交易日判断
    trading, reason = is_trading_day(today, record.get("trade_date"))
    if not trading:
        print(f"[skip] 静默跳过: {reason}")
        return

    # 3. 状态对比
    prev_state = load_state()
    changed, change_reason = state_changed(prev_state, record)
    if not changed:
        print(f"[skip] 静默跳过: {change_reason}")
        return
    print(f"[info] 检测到变化: {change_reason}")

    # 4. 推送飞书
    card = build_card(record)
    ok = push_feishu(card)
    if not ok:
        print("[error] 飞书推送失败，不更新状态文件，下次重试")
        return

    # 5. 保存状态
    save_state({
        "trade_date": record["trade_date"],
        "main_net": record["main_net"],
        "super_large_net": record.get("super_large_net", 0),
        "large_net": record.get("large_net", 0),
        "medium_net": record.get("medium_net", 0),
        "small_net": record.get("small_net", 0),
        "signal": "主力买入" if record["main_net"] >= 0 else "主力卖出",
        "source": record.get("source", ""),
        "pushed_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    })

    # 6. 输出本次运行结果摘要
    print("\n==== 本次运行结果 ====")
    print(f"交易日: {record['trade_date']}")
    print(f"主力净流入: {fmt_amount(record['main_net'])} 信号: {'主力买入' if record['main_net'] >= 0 else '主力卖出'}")
    print(f"超大单: {fmt_amount(record.get('super_large_net', 0))}")
    print(f"大单: {fmt_amount(record.get('large_net', 0))}")
    print(f"中单: {fmt_amount(record.get('medium_net', 0))}")
    print(f"小单: {fmt_amount(record.get('small_net', 0))}")
    print(f"数据来源: {record.get('source', '')}")
    print(f"飞书推送: {'成功' if ok else '失败'}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"[fatal] 未捕获异常: {type(e).__name__}: {e}")
        traceback.print_exc()
        sys.exit(1)
