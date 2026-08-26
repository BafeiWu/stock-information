#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 资金流向监控 -> 飞书机器人推送

流程:
1. 采集当日资金流向数据(主力/超大单/大单/中单/小单净流入)及主力买卖信号
2. 与 /workspace/luoyang_moly_state.json 上次状态对比
   - 同一交易日且关键数值未变化 -> 静默退出, 不推送
   - 新交易日数据或关键数值变化 -> 推送飞书, 并更新状态文件
3. 非交易日(周末/节假日, 当日无新交易数据) -> 静默跳过, 不推送不更新
4. 异常捕获不崩溃; 飞书推送失败重试 1 次

数据源(优先级):
- 主源: akshare ak.stock_individual_fund_flow(stock="603993", market="sh")
        (东方财富 push2his, 含主力/超大单/大单/中单/小单完整净额)
- 降级源(主源不可达时): 腾讯 qt.gtimg.cn
        实时行情 q=sh603993 + 盘口大单分析 q=s_pksh603993
        按大单买卖占比与成交额推算主力/大单净流入(标注为估算值)
"""

import json
import os
import socket
import sys
import time
import traceback
from datetime import datetime, date

import requests

# ============== 配置 ==============
STOCK_CODE = "603993"
STOCK_MARKET = "sh"          # akshare market 参数
STOCK_NAME = "洛阳钼业"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = (
    "https://open.feishu.cn/open-apis/bot/v2/hook/"
    "2122c649-4529-4ab4-8e9c-24eb437dd9e4"
)
TENCENT_QUOTE_URL = "https://qt.gtimg.cn/q=sh{code}"
TENCENT_PK_URL = "https://qt.gtimg.cn/q=s_pksh{code}"
HTTP_TIMEOUT = 25            # 单次请求超时(秒)
FEISHU_RETRY = 1             # 飞书推送失败重试次数
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# 给 akshare 内部 requests 调用设置默认 socket 超时, 避免代理重试时长时间挂起
socket.setdefaulttimeout(HTTP_TIMEOUT)


# ============== 状态读写 ==============
def load_state():
    """读取上次状态, 不存在返回 None"""
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    except Exception as e:
        print(f"[WARN] 读取状态文件失败: {type(e).__name__}: {e}")
        return None


def save_state(state):
    """保存本次状态"""
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[WARN] 写入状态文件失败: {type(e).__name__}: {e}")


# ============== 数据采集 ==============
def _to_float(v):
    try:
        if v is None:
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def fetch_akshare():
    """
    主源: akshare 东方财富个股资金流向(日频, 含五档净额).
    返回 dict(trade_date, main_net, super_large_net, large_net, medium_net,
            small_net, signal, source) 或 None.
    """
    try:
        import akshare as ak
        df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=STOCK_MARKET)
        if df is None or len(df) == 0:
            print("[akshare] 返回空数据")
            return None

        # 列名(akshare 固定): 日期 / 主力净流入-净额 / 超大单净流入-净额 /
        #                      大单净流入-净额 / 中单净流入-净额 / 小单净流入-净额 ...
        last = df.iloc[-1]
        trade_date = last.get("日期")
        main_net = _to_float(last.get("主力净流入-净额"))
        super_large_net = _to_float(last.get("超大单净流入-净额"))
        large_net = _to_float(last.get("大单净流入-净额"))
        medium_net = _to_float(last.get("中单净流入-净额"))
        small_net = _to_float(last.get("小单净流入-净额"))

        # 日期归一化为 YYYY-MM-DD 字符串
        try:
            trade_date_str = str(trade_date)[:10]
        except Exception:
            trade_date_str = str(trade_date)

        signal = "买入" if (main_net or 0) >= 0 else "卖出"
        print(f"[akshare] 取数成功 交易日={trade_date_str} 主力净流入={main_net}")
        return {
            "source": "akshare-eastmoney",
            "trade_date": trade_date_str,
            "main_net": main_net,
            "super_large_net": super_large_net,
            "large_net": large_net,
            "medium_net": medium_net,
            "small_net": small_net,
            "signal": signal,
            "price": None,
            "change_pct": None,
        }
    except Exception as e:
        print(f"[akshare] 取数失败: {type(e).__name__}: {e}")
        return None


def fetch_tencent_fallback():
    """
    降级源: 腾讯实时行情 + 盘口大单/小单买卖占比.
    用 成交额 × (买盘大单占比 - 卖盘大单占比) 推算主力/大单净流入(估算值).
    返回 dict 或 None.
    """
    headers = {"User-Agent": UA, "Referer": "https://gu.qq.com/"}
    sess = requests.Session()
    sess.headers.update(headers)

    # --- 实时行情 (GBK 编码) ---
    quote_text = None
    try:
        r = sess.get(TENCENT_QUOTE_URL.format(code=STOCK_CODE),
                     timeout=HTTP_TIMEOUT)
        r.encoding = "gbk"
        quote_text = r.text
    except Exception as e:
        print(f"[tencent] 行情请求失败: {type(e).__name__}: {e}")
        return None

    if not quote_text or "v_pv_none_match" in quote_text or "=" not in quote_text:
        print("[tencent] 行情无数据")
        return None

    # v_sh603993="...~..."
    try:
        payload = quote_text.split("=", 1)[1].strip().rstrip(";").strip('"')
        fields = payload.split("~")
        name = fields[1] if len(fields) > 1 else STOCK_NAME
        price = _to_float(fields[3]) if len(fields) > 3 else None
        prev_close = _to_float(fields[4]) if len(fields) > 4 else None
        change_pct = _to_float(fields[32]) if len(fields) > 32 else None
        # 时间字段(如 20260826151411) -> 交易日期
        time_str = fields[30] if len(fields) > 30 else ""
        trade_date_str = ""
        if len(time_str) >= 8 and time_str[:8].isdigit():
            trade_date_str = f"{time_str[:4]}-{time_str[4:6]}-{time_str[6:8]}"
        # 成交额(元): 优先 field37(万)×10000, 回退 field35 第3段
        amount_yuan = None
        if len(fields) > 37:
            amt_wan = _to_float(fields[37])
            if amt_wan is not None:
                amount_yuan = amt_wan * 10000.0
        if amount_yuan is None and len(fields) > 35:
            parts = str(fields[35]).split("/")
            if len(parts) >= 3:
                amount_yuan = _to_float(parts[2])
    except Exception as e:
        print(f"[tencent] 行情解析失败: {type(e).__name__}: {e}")
        return None

    # --- 盘口大单/小单买卖占比 ---
    pk_buy_large = pk_buy_small = pk_sell_large = pk_sell_small = None
    try:
        r2 = sess.get(TENCENT_PK_URL.format(code=STOCK_CODE),
                      timeout=HTTP_TIMEOUT)
        r2.encoding = "gbk"
        pk_text = r2.text
        if pk_text and "=" in pk_text and "v_pv_none_match" not in pk_text:
            pk_payload = pk_text.split("=", 1)[1].strip().rstrip(";").strip('"')
            pk = pk_payload.split("~")
            if len(pk) >= 4:
                pk_buy_large = _to_float(pk[0])     # 买盘大单占比
                pk_buy_small = _to_float(pk[1])    # 买盘小单占比
                pk_sell_large = _to_float(pk[2])   # 卖盘大单占比
                pk_sell_small = _to_float(pk[3])   # 卖盘小单占比
    except Exception as e:
        print(f"[tencent] 盘口请求失败: {type(e).__name__}: {e}")

    # 推算主力/大单净流入(估算)
    main_net_est = None
    if amount_yuan and pk_buy_large is not None and pk_sell_large is not None:
        # 大单净占比 = 买盘大单 - 卖盘大单 (占总成交比例)
        large_net_ratio = pk_buy_large - pk_sell_large
        main_net_est = amount_yuan * large_net_ratio  # 视大单为主力代理

    small_net_est = None
    if amount_yuan and pk_buy_small is not None and pk_sell_small is not None:
        small_net_est = amount_yuan * (pk_buy_small - pk_sell_small)

    signal = "买入" if (main_net_est or 0) >= 0 else "卖出"
    print(f"[tencent] 取数成功 交易日={trade_date_str} "
          f"成交额={amount_yuan} 主力(大单)净流入估算={main_net_est}")

    return {
        "source": "tencent-fallback(估算)",
        "trade_date": trade_date_str,
        "main_net": main_net_est,            # 主力/大单净流入(估算, 元)
        "super_large_net": None,            # 降级源无超大单分档
        "large_net": main_net_est,          # 大单净流入(估算)
        "medium_net": None,
        "small_net": small_net_est,         # 小单净流入(估算)
        "signal": signal,
        "price": price,
        "change_pct": change_pct,
        "name": name,
        "pk_buy_large": pk_buy_large,
        "pk_sell_large": pk_sell_large,
        "pk_buy_small": pk_buy_small,
        "pk_sell_small": pk_sell_small,
        "amount_yuan": amount_yuan,
    }


def collect_data():
    """主源优先, 失败则降级源"""
    data = fetch_akshare()
    if data is None:
        print("[main] akshare 主源不可用, 切换腾讯降级源")
        data = fetch_tencent_fallback()
    return data


# ============== 状态对比 ==============
def _same_value(a, b):
    """数值相等比较: None 视为缺失, 两边都缺失算相同; 否则四舍五入到元比较"""
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    try:
        return round(float(a)) == round(float(b))
    except (TypeError, ValueError):
        return str(a) == str(b)


def has_state_changed(new, old):
    """
    同一交易日且关键数值未变化 -> 返回 False(不推送)
    新交易日或关键数值变化 -> 返回 True(推送)
    """
    if old is None:
        return True  # 首次运行, 视为变化
    if new.get("trade_date") != old.get("trade_date"):
        return True  # 新交易日
    # 关键数值对比
    keys = ["main_net", "super_large_net", "large_net", "medium_net", "small_net", "signal"]
    for k in keys:
        if not _same_value(new.get(k), old.get(k)):
            return True
    return False


# ============== 飞书推送 ==============
def _fmt_yuan(v):
    """金额格式化: 元 -> 亿元/万元可读串"""
    if v is None:
        return "N/A"
    try:
        f = float(v)
    except (TypeError, ValueError):
        return "N/A"
    sign = "+" if f >= 0 else "-"
    abst = abs(f)
    if abst >= 1e8:
        return f"{sign}{abst/1e8:.2f}亿元"
    if abst >= 1e4:
        return f"{sign}{abst/1e4:.2f}万元"
    return f"{sign}{abst:.0f}元"


def build_card(data):
    """构建飞书交互式消息卡片"""
    trade_date = data.get("trade_date", "")
    signal = data.get("signal", "")
    is_buy = signal == "买入"
    header_color = "green" if is_buy else "red"
    arrow = "▲" if is_buy else "▼"
    src = data.get("source", "")

    main_net = data.get("main_net")
    super_large = data.get("super_large_net")
    large_net = data.get("large_net")
    medium_net = data.get("medium_net")
    small_net = data.get("small_net")

    lines = []
    lines.append(f"**{STOCK_NAME}({STOCK_CODE})  资金流向信号**")
    lines.append(f"交易日期: {trade_date}")
    if data.get("price") is not None:
        lines.append(f"最新价: {data['price']}  涨跌幅: {data.get('change_pct')}%")
    lines.append("")
    lines.append(f"主力净流入: **{_fmt_yuan(main_net)}**  {arrow} **主力{signal}**")
    if super_large is not None:
        lines.append(f"超大单净流入: {_fmt_yuan(super_large)}")
    if large_net is not None:
        lines.append(f"大单净流入: {_fmt_yuan(large_net)}")
    if medium_net is not None:
        lines.append(f"中单净流入: {_fmt_yuan(medium_net)}")
    if small_net is not None:
        lines.append(f"小单净流入: {_fmt_yuan(small_net)}")
    # 降级源补充大单买卖占比
    if data.get("pk_buy_large") is not None:
        lines.append("")
        lines.append("— 盘口大单/小单买卖占比(腾讯) —")
        lines.append(
            f"大单: 买{data['pk_buy_large']} / 卖{data.get('pk_sell_large')}"
            f"  小单: 买{data.get('pk_buy_small')} / 卖{data.get('pk_sell_small')}"
        )
    lines.append("")
    lines.append(f"**主力信号结论: {arrow} 主力{signal}**")
    if "估算" in src or "fallback" in src:
        lines.append("")
        lines.append(f"数据源: {src}(主力/大单净流入为按盘口占比推算的估算值, "
                     f"超大单/中单分档暂缺; 主源 akshare(东方财富)不可达时降级)")

    content = "\n".join(lines)
    card = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": f"洛阳钼业(603993) 资金流向信号 - {trade_date}",
                },
                "template": header_color,
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": content}},
            ],
        },
    }
    return card


def push_feishu(card):
    """推送飞书, 失败重试 1 次. 返回 (ok, msg)"""
    last_err = ""
    for attempt in range(FEISHU_RETRY + 1):
        try:
            r = requests.post(FEISHU_WEBHOOK, json=card,
                              headers={"Content-Type": "application/json"},
                              timeout=HTTP_TIMEOUT)
            resp = r.text
            if r.status_code == 200 and '"code":0' in resp:
                return True, "ok"
            last_err = f"HTTP {r.status_code} resp={resp[:200]}"
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
        if attempt < FEISHU_RETRY:
            time.sleep(2)
    return False, last_err


# ============== 主流程 ==============
def main():
    print(f"=== 洛阳钼业(603993) 资金流向监控 运行于 {datetime.now()} ===")

    # 1. 采集数据
    data = collect_data()
    if data is None:
        print("[结果] 数据采集全部失败(主源与降级源均不可用), 不推送. 原因见上.")
        return

    # 2. 非交易日判断: 采集到的交易日期 != 今天(Asia/Shanghai) -> 无新交易数据, 静默跳过
    today_str = date.today().isoformat()
    trade_date = data.get("trade_date", "")
    if not trade_date:
        print("[结果] 未能解析交易日期, 跳过")
        return
    if trade_date != today_str:
        print(f"[结果] 非交易日或当日无新交易数据(最新交易日={trade_date}, 今日={today_str}), 静默跳过, 不推送不更新状态")
        return

    # 3. 状态对比
    old_state = load_state()
    if not has_state_changed(data, old_state):
        print(f"[结果] 同一交易日({trade_date})且关键数值未变化, 静默跳过, 不推送")
        return

    # 4. 推送飞书
    card = build_card(data)
    ok, msg = push_feishu(card)
    if not ok:
        print(f"[结果] 飞书推送失败: {msg}")
        return

    # 5. 更新状态(仅推送成功后)
    save_state({
        "trade_date": data.get("trade_date"),
        "main_net": data.get("main_net"),
        "super_large_net": data.get("super_large_net"),
        "large_net": data.get("large_net"),
        "medium_net": data.get("medium_net"),
        "small_net": data.get("small_net"),
        "signal": data.get("signal"),
        "source": data.get("source"),
        "pushed_at": datetime.now().isoformat(),
    })

    # 6. 简要输出
    print(f"[结果] 已推送飞书 ✅")
    print(f"  交易日  : {data.get('trade_date')}")
    print(f"  数据源  : {data.get('source')}")
    print(f"  主力净流入: {_fmt_yuan(data.get('main_net'))}")
    print(f"  超大单   : {_fmt_yuan(data.get('super_large_net'))}")
    print(f"  大单     : {_fmt_yuan(data.get('large_net'))}")
    print(f"  中单     : {_fmt_yuan(data.get('medium_net'))}")
    print(f"  小单     : {_fmt_yuan(data.get('small_net'))}")
    print(f"  信号结论 : {data.get('signal')}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"[FATAL] 未捕获异常: {type(e).__name__}: {e}")
        traceback.print_exc()
        sys.exit(1)
