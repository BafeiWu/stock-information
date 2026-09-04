# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号监控
每个交易日收盘后：
  1. 采集主力/超大单/大单/中单/小单资金流向
  2. 与上次保存的状态对比
  3. 有变化则推送飞书机器人；无变化或非交易日静默跳过
"""

import json
import os
import sys
import datetime
import time
import traceback

import requests

# ---------------- 配置 ----------------
STOCK_CODE = "603993"
STOCK_NAME = "洛阳钼业"
MARKET = "sh"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"
TODAY_STR = datetime.date.today().strftime("%Y-%m-%d")


def log(msg):
    """简单日志输出"""
    print(f"[{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def fmt_amount(val):
    """把元为单位的金额格式化为带中文单位的可读字符串"""
    try:
        v = float(val)
    except (TypeError, ValueError):
        return "N/A"
    sign = "-" if v < 0 else ""
    a = abs(v)
    if a >= 1e8:
        return f"{sign}{a/1e8:.2f} 亿元"
    if a >= 1e4:
        return f"{sign}{a/1e4:.2f} 万元"
    return f"{sign}{a:.0f} 元"


def fetch_fund_flow(retries=6, backoff=8):
    """获取个股资金流向数据，返回最新一行 dict（代理不稳定，带重试）"""
    import akshare as ak
    last_err = None
    for i in range(retries):
        try:
            df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
            if df is None or len(df) == 0:
                return None
            # 取最新一行
            latest = df.iloc[-1].to_dict()
            return latest
        except Exception as e:
            last_err = e
            log(f"获取资金流向第 {i+1}/{retries} 次失败: {str(e)[:80]}")
            if i < retries - 1:
                time.sleep(backoff)
    raise last_err if last_err else RuntimeError("获取资金流向失败")


def fetch_spot_quote():
    """获取最新行情佐证（失败不影响主流程）"""
    try:
        import akshare as ak
        df = ak.stock_zh_a_spot_em()
        if df is None or len(df) == 0:
            return None
        row = df[df["代码"].astype(str) == STOCK_CODE]
        if len(row) == 0:
            return None
        return row.iloc[0].to_dict()
    except Exception as e:
        log(f"获取最新行情失败(非致命): {e}")
        return None


def load_state():
    """读取上次状态"""
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log(f"读取状态文件失败，将视为无状态: {e}")
        return None


def save_state(state):
    """保存状态"""
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def build_signal(main_net):
    """根据主力净流入方向判断信号"""
    try:
        v = float(main_net)
    except (TypeError, ValueError):
        return "未知", "blue"
    if v > 0:
        return "主力买入", "green"
    elif v < 0:
        return "主力卖出", "red"
    return "主力持平", "blue"


def state_changed(prev, curr):
    """
    判断是否需要推送：
      - 不同交易日 -> 需要推送
      - 同一交易日但关键数值变化 -> 需要推送
      - 同一交易日且关键数值未变 -> 不推送
    """
    if prev is None:
        return True
    if prev.get("交易日") != curr.get("交易日"):
        return True
    keys = ["主力净流入", "超大单净流入", "大单净流入", "信号方向"]
    for k in keys:
        if prev.get(k) != curr.get(k):
            return True
    return False


def send_feishu(card_payload, retry=1):
    """推送飞书消息，失败重试一次"""
    headers = {"Content-Type": "application/json; charset=utf-8"}
    last_err = None
    attempts = 1 + max(0, retry)
    for i in range(attempts):
        try:
            resp = requests.post(FEISHU_WEBHOOK, headers=headers,
                                 data=json.dumps(card_payload, ensure_ascii=False).encode("utf-8"),
                                 timeout=15)
            resp.raise_for_status()
            rj = resp.json()
            if rj.get("StatusCode") == 0 or rj.get("code") == 0 or rj.get("msg") == "success" or rj.get("StatusMessage") == "success":
                return True, resp.text
            # 业务错误不重试也无意义，但按要求重试一次
            last_err = f"业务返回非成功: {rj}"
        except Exception as e:
            last_err = f"请求异常: {e}"
        if i < attempts - 1:
            time.sleep(2)
    return False, last_err


def main():
    log("=== 开始执行洛阳钼业资金流向监控 ===")

    # 1. 采集资金流向
    try:
        latest = fetch_fund_flow()
    except Exception as e:
        log(f"采集资金流向失败: {e}")
        traceback.print_exc()
        log("本次运行结束(采集异常，未推送)")
        return

    if latest is None:
        log("未获取到任何资金流向数据，可能为非交易日或接口异常，静默跳过")
        return

    trade_day = str(latest.get("日期", ""))
    if not trade_day:
        log("数据缺少交易日期字段，静默跳过")
        return

    # 非交易日判断：最新数据日期 != 今天 -> 视为无新交易数据
    if trade_day != TODAY_STR:
        log(f"最新数据交易日为 {trade_day}，与今天 {TODAY_STR} 不一致(非交易日或盘前)，静默跳过")
        return

    # 提取关键字段
    try:
        main_net = float(latest.get("主力净流入-净额", 0) or 0)
        super_net = float(latest.get("超大单净流入-净额", 0) or 0)
        big_net = float(latest.get("大单净流入-净额", 0) or 0)
        mid_net = float(latest.get("中单净流入-净额", 0) or 0)
        small_net = float(latest.get("小单净流入-净额", 0) or 0)
        main_pct = float(latest.get("主力净流入-净占比", 0) or 0)
        close_price = latest.get("收盘价", "")
        chg_pct = latest.get("涨跌幅", "")
    except Exception as e:
        log(f"解析资金流向字段失败: {e}")
        traceback.print_exc()
        return

    signal_text, color = build_signal(main_net)

    curr_state = {
        "交易日": trade_day,
        "主力净流入": main_net,
        "超大单净流入": super_net,
        "大单净流入": big_net,
        "中单净流入": mid_net,
        "小单净流入": small_net,
        "信号方向": signal_text,
        "收盘价": close_price,
        "涨跌幅": chg_pct,
    }

    # 2. 状态对比
    prev = load_state()
    if not state_changed(prev, curr_state):
        log(f"同一交易日({trade_day})且关键数值未变化，静默跳过，不推送")
        return

    # 3. 推送飞书
    # 获取最新行情佐证
    spot = fetch_spot_quote()

    spot_line = ""
    if spot:
        try:
            sp = spot.get("最新价", spot.get("收盘", ""))
            pc = spot.get("涨跌幅", "")
            vol = spot.get("成交额", spot.get("成交量", ""))
            spot_line = f"\n最新行情: 价 {sp} | 涨跌幅 {pc}% | 成交额 {vol}"
        except Exception:
            spot_line = ""

    arrow = "↑ 买入" if main_net > 0 else ("↓ 卖出" if main_net < 0 else "→ 持平")

    content_md = (
        f"**交易日期**: {trade_day}\n"
        f"**收盘价**: {close_price} | **涨跌幅**: {chg_pct}%{spot_line}\n"
        "----\n"
        f"**主力净流入**: {fmt_amount(main_net)} ({main_pct}%)  **{arrow}**\n"
        f"**超大单净流入**: {fmt_amount(super_net)}\n"
        f"**大单净流入**: {fmt_amount(big_net)}\n"
        f"**中单净流入**: {fmt_amount(mid_net)}\n"
        f"**小单净流入**: {fmt_amount(small_net)}\n"
        "----\n"
        f"**主力信号结论**: {signal_text}"
    )

    card = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {trade_day}"
                },
                "template": color
            },
            "elements": [
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": content_md
                    }
                },
                {
                    "tag": "hr"
                },
                {
                    "tag": "note",
                    "elements": [
                        {
                            "tag": "plain_text",
                            "content": "数据来源: AKShare | 买入=绿色 卖出=红色 | 本消息仅在数据变化时推送"
                        }
                    ]
                }
            ]
        }
    }

    ok, info = send_feishu(card, retry=1)
    if ok:
        log(f"飞书推送成功: {info[:200]}")
        # 推送成功后保存状态
        save_state(curr_state)
        log(f"状态已保存至 {STATE_FILE}")
        log(f"推送摘要: 交易日={trade_day} | 主力净流入={fmt_amount(main_net)} | 信号={signal_text}")
    else:
        log(f"飞书推送失败: {info}")
        log("推送失败，不更新状态(下次仍会尝试推送)")

    log("=== 执行结束 ===")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"未捕获异常，程序未崩溃: {e}")
        traceback.print_exc()
        sys.exit(0)
