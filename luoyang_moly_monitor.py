#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号监控
- 采集 AKShare 资金流向数据
- 与上次状态对比，有变化才推送到飞书机器人
- 非交易日或无变化时静默跳过
"""

import json
import os
import sys
import traceback
from datetime import datetime

import requests
import akshare as ak

# ============== 配置 ==============
STOCK_CODE = "603993"
MARKET = "sh"
STOCK_NAME = "洛阳钼业"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"
TODAY_STR = datetime.now().strftime("%Y-%m-%d")


def load_state():
    """读取上次保存的状态，不存在则返回 None"""
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[WARN] 读取状态文件失败: {e}")
        return None


def save_state(state):
    """保存本次状态"""
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        print(f"[INFO] 状态已保存到 {STATE_FILE}")
    except Exception as e:
        print(f"[ERROR] 保存状态文件失败: {e}")


EMDATA_H5_URL = "https://emdatah5.eastmoney.com/dc/ZJLX/getDBHistoryData"
EMDATA_REALTIME_URL = "https://emdatah5.eastmoney.com/dc/ZJLX/getZJLXData"
TENCENT_SPOT_URL = "http://qt.gtimg.cn/q=sh603993"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


def fetch_fund_flow():
    """获取个股资金流向数据，返回最新一行 dict 或 None
    优先使用 akshare；若网络不可达则回退到 emdatah5.eastmoney.com 接口
    """
    # 1) 优先 akshare
    try:
        df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
        if df is not None and len(df) > 0:
            df.columns = [str(c).strip() for c in df.columns]
            latest = df.iloc[-1].to_dict()
            print("[INFO] 资金流向数据来源: akshare")
            return latest
    except Exception as e:
        print(f"[WARN] akshare 获取资金流向失败，尝试备用接口: {e}")

    # 2) 备用接口 emdatah5.eastmoney.com
    print("[INFO] 资金流向数据来源: emdatah5.eastmoney.com (备用)")
    headers = {"User-Agent": UA, "Referer": "https://data.eastmoney.com/"}
    params = {
        "secid": f"1.{STOCK_CODE}",
        "fields1": "f1,f2,f3",
        "fields2": "f51,f52,f53,f54,f55,f56,f62,f63",
        "ut": "b2884a393a59ad64002292a3e90d46a5",
    }
    r = requests.get(EMDATA_H5_URL, params=params, headers=headers, timeout=15)
    data_json = r.json()
    klines = data_json.get("data", {}).get("klines", [])
    if not klines:
        return None
    # 字段顺序: 日期,主力净流入,小单净流入,中单净流入,大单净流入,超大单净流入,收盘价,涨跌幅
    parts = klines[-1].split(",")
    if len(parts) < 8:
        return None
    latest = {
        "日期": parts[0],
        "主力净流入-净额": float(parts[1]),
        "小单净流入-净额": float(parts[2]),
        "中单净流入-净额": float(parts[3]),
        "大单净流入-净额": float(parts[4]),
        "超大单净流入-净额": float(parts[5]),
        "收盘价": float(parts[6]),
        "涨跌幅": float(parts[7]),
    }
    return latest


def fetch_spot():
    """获取最新行情作为佐证，返回 dict 或 None
    优先使用 akshare；若不可达则回退到腾讯 qt.gtimg.cn
    """
    # 1) 优先 akshare
    try:
        df = ak.stock_zh_a_spot_em()
        if df is not None and len(df) > 0:
            row = df[df["代码"] == STOCK_CODE]
            if len(row) > 0:
                return row.iloc[0].to_dict()
    except Exception as e:
        print(f"[WARN] akshare 获取行情失败，尝试腾讯接口: {e}")

    # 2) 备用接口 腾讯 qt.gtimg.cn (GBK 编码)
    try:
        r = requests.get(TENCENT_SPOT_URL, timeout=10)
        r.encoding = "gbk"
        text = r.text
        # 格式: v_sh603993="1~洛阳钼业~603993~18.68~17.99~...~0.69~3.84~...";
        if "=" not in text or "~" not in text:
            return None
        body = text.split("=", 1)[1].strip().strip(";").strip('"')
        fields = body.split("~")
        if len(fields) < 33:
            return None
        return {
            "名称": fields[1],
            "代码": fields[2],
            "最新价": fields[3],
            "涨跌幅": fields[32],
        }
    except Exception as e:
        print(f"[WARN] 腾讯行情接口失败(非致命): {e}")
        return None


def to_float(v, default=0.0):
    try:
        if v is None:
            return default
        return float(v)
    except Exception:
        return default


def fmt_amount(val):
    """金额(元) 格式化为 亿/万"""
    try:
        v = float(val)
    except Exception:
        return str(val)
    if abs(v) >= 1e8:
        return f"{v/1e8:.4f} 亿"
    elif abs(v) >= 1e4:
        return f"{v/1e4:.4f} 万"
    else:
        return f"{v:.2f} 元"


def build_card(trade_date, main_net, super_large_net, large_net, medium_net, small_net, signal, spot):
    """构造飞书交互式消息卡片"""
    # 信号颜色：买入绿色，卖出红色
    if signal == "主力买入":
        signal_color = "green"
    else:
        signal_color = "red"

    main_dir = "↑ 买入" if main_net >= 0 else "↓ 卖出"
    main_color = "green" if main_net >= 0 else "red"

    # 行情佐证信息
    spot_line = ""
    if spot:
        price = spot.get("最新价", "")
        chg = spot.get("涨跌幅", "")
        spot_line = f"\n**最新价**: {price}  **涨跌幅**: {chg}%"

    content = (
        f"**交易日期**: {trade_date}{spot_line}\n"
        f"---\n"
        f"**主力净流入**: <font color='{main_color}'>{fmt_amount(main_net)} ({main_dir})</font>\n"
        f"**超大单净流入**: {fmt_amount(super_large_net)}\n"
        f"**大单净流入**: {fmt_amount(large_net)}\n"
        f"**中单净流入**: {fmt_amount(medium_net)}\n"
        f"**小单净流入**: {fmt_amount(small_net)}\n"
        f"---\n"
        f"**主力信号结论**: <font color='{signal_color}'>{signal}</font>"
    )

    card = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": f"洛阳钼业(603993) 资金流向信号 - {trade_date}"
                }
            },
            "elements": [
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": content
                    }
                }
            ]
        }
    }
    return card


def push_feishu(card):
    """推送飞书消息，失败重试 1 次"""
    headers = {"Content-Type": "application/json"}
    last_err = None
    for attempt in range(2):
        try:
            resp = requests.post(FEISHU_WEBHOOK, headers=headers,
                                 data=json.dumps(card, ensure_ascii=False).encode("utf-8"),
                                 timeout=10)
            resp_json = resp.json()
            if resp.status_code == 200 and resp_json.get("StatusCode", 0) == 0 or resp_json.get("code", 0) == 0:
                print(f"[INFO] 飞书推送成功 (尝试 {attempt+1})")
                return True
            else:
                last_err = f"HTTP {resp.status_code}, body={resp.text}"
                print(f"[WARN] 飞书推送返回非成功 (尝试 {attempt+1}): {last_err}")
        except Exception as e:
            last_err = str(e)
            print(f"[WARN] 飞书推送异常 (尝试 {attempt+1}): {e}")
    print(f"[ERROR] 飞书推送最终失败: {last_err}")
    return False


def main():
    print(f"========== 运行开始 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} ==========")
    print(f"[INFO] 今日: {TODAY_STR}  股票: {STOCK_NAME}({STOCK_CODE})")

    # 1. 采集资金流向
    try:
        latest = fetch_fund_flow()
    except Exception as e:
        print(f"[ERROR] 采集资金流向失败: {e}")
        traceback.print_exc()
        print("[INFO] 本次运行结束(异常退出，未推送)")
        return

    if not latest:
        print("[INFO] 未获取到资金流向数据，可能是非交易日，静默跳过")
        return

    # 解析字段（AKShare 列名兼容多种命名）
    def pick(keys):
        for k in keys:
            if k in latest:
                return latest[k]
        return None

    trade_date_raw = pick(["日期", "date", "交易日"])
    # 转为字符串
    try:
        if hasattr(trade_date_raw, "strftime"):
            trade_date = trade_date_raw.strftime("%Y-%m-%d")
        else:
            trade_date = str(trade_date_raw).split(" ")[0]
    except Exception:
        trade_date = str(trade_date_raw)

    print(f"[INFO] 采集到的最新交易日: {trade_date}")

    # 2. 非交易日处理：如果最新数据日期 != 今天，说明今日无新交易数据
    if trade_date != TODAY_STR:
        print(f"[INFO] 最新交易日 {trade_date} 不等于今日 {TODAY_STR}，今日可能为非交易日，静默跳过")
        return

    main_net = to_float(pick(["主力净流入-净额", "主力净流入净额", "主力净流入"]))
    super_large_net = to_float(pick(["超大单净流入-净额", "超大单净流入净额", "超大单净流入"]))
    large_net = to_float(pick(["大单净流入-净额", "大单净流入净额", "大单净流入"]))
    medium_net = to_float(pick(["中单净流入-净额", "中单净流入净额", "中单净流入"]))
    small_net = to_float(pick(["小单净流入-净额", "小单净流入净额", "小单净流入"]))

    signal = "主力买入" if main_net >= 0 else "主力卖出"

    print(f"[INFO] 主力净流入: {fmt_amount(main_net)}  超大单: {fmt_amount(super_large_net)}  "
          f"大单: {fmt_amount(large_net)}  中单: {fmt_amount(medium_net)}  小单: {fmt_amount(small_net)}")
    print(f"[INFO] 主力信号: {signal}")

    # 3. 获取最新行情作为佐证
    spot = None
    try:
        spot = fetch_spot()
    except Exception as e:
        print(f"[WARN] 获取行情佐证失败(非致命): {e}")

    # 4. 状态对比
    prev_state = load_state()
    current_state = {
        "trade_date": trade_date,
        "main_net_inflow": main_net,
        "super_large_net_inflow": super_large_net,
        "large_net_inflow": large_net,
        "medium_net_inflow": medium_net,
        "small_net_inflow": small_net,
        "signal": signal,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    }

    if prev_state is not None:
        same_date = prev_state.get("trade_date") == trade_date
        same_main = abs(to_float(prev_state.get("main_net_inflow")) - main_net) < 1e-6
        same_super = abs(to_float(prev_state.get("super_large_net_inflow")) - super_large_net) < 1e-6
        same_large = abs(to_float(prev_state.get("large_net_inflow")) - large_net) < 1e-6
        same_signal = prev_state.get("signal") == signal

        if same_date and same_main and same_super and same_large and same_signal:
            print(f"[INFO] 与上次状态相同(交易日={trade_date}, 信号={signal})，静默跳过不推送")
            return
        else:
            print(f"[INFO] 检测到变化:")
            if not same_date:
                print(f"   - 交易日变化: {prev_state.get('trade_date')} -> {trade_date}")
            if not same_main:
                print(f"   - 主力净流入变化: {fmt_amount(prev_state.get('main_net_inflow'))} -> {fmt_amount(main_net)}")
            if not same_super:
                print(f"   - 超大单净流入变化: {fmt_amount(prev_state.get('super_large_net_inflow'))} -> {fmt_amount(super_large_net)}")
            if not same_large:
                print(f"   - 大单净流入变化: {fmt_amount(prev_state.get('large_net_inflow'))} -> {fmt_amount(large_net)}")
            if not same_signal:
                print(f"   - 信号变化: {prev_state.get('signal')} -> {signal}")
    else:
        print(f"[INFO] 无历史状态，首次运行，将推送")

    # 5. 推送飞书
    card = build_card(trade_date, main_net, super_large_net, large_net,
                      medium_net, small_net, signal, spot)
    pushed = push_feishu(card)

    # 6. 保存状态（无论推送是否成功都保存，避免重复推送；但若推送失败可考虑不保存，这里选择保存）
    if pushed:
        save_state(current_state)
        print("[INFO] 推送成功，状态已更新")
    else:
        # 推送失败不更新状态，下次仍会尝试推送
        print("[INFO] 推送失败，不更新状态，下次运行将重试")

    print(f"========== 运行结束 ==========")


if __name__ == "__main__":
    main()
