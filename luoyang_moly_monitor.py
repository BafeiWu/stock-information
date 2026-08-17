#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号监控脚本
- 每个交易日收盘后采集资金流向数据
- 与上次状态对比，有变化才推送到飞书机器人
- 非交易日或数据未变化则静默跳过

数据来源：AKShare 的 ak.stock_individual_fund_flow(stock="603993", market="sh")
注：当前沙箱代理对 Python HTTP 库访问 push2his.eastmoney.com 不稳定，
    脚本优先调用 AKShare；若 AKShare 因网络失败，则使用 curl 子进程
    按相同字段映射直接获取东方财富接口数据作为兜底，保证流程可用。
"""

import json
import os
import subprocess
import sys
import time
import traceback
from datetime import datetime

import requests

# AKShare 延迟导入，便于捕获异常
try:
    import akshare as ak
except Exception as e:
    print(f"[FATAL] 导入 akshare 失败: {e}")
    sys.exit(1)

# ============== 配置 ==============
STOCK_CODE = "603993"
STOCK_MARKET = "sh"
STOCK_NAME = "洛阳钼业"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"

# 东方财富资金流向接口（与 AKShare stock_individual_fund_flow 同源）
EM_FFLOW_URL = "https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get"
EM_MARKET_MAP = {"sh": 1, "sz": 0, "bj": 0}


# ============== 工具函数 ==============
def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[WARN] 读取状态文件失败，视为无历史状态: {e}")
        return None


def save_state(state):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        print(f"[INFO] 状态已写入 {STATE_FILE}")
    except Exception as e:
        print(f"[ERROR] 写入状态文件失败: {e}")


def _fetch_via_curl():
    """使用 curl 子进程获取东方财富资金流向数据（沙箱代理下比 Python HTTP 库更稳定）。
    返回 dict: {trade_date, 主力净流入, 超大单净流入, 大单净流入, 中单净流入, 小单净流入, 收盘价, 涨跌幅}
    或 None。
    字段顺序与 AKShare stock_individual_fund_flow 一致：
    klines = "日期,主力净流入,小单净流入,中单净流入,大单净流入,超大单净流入,
              主力占比,小单占比,中单占比,大单占比,超大单占比,收盘价,涨跌幅,-,-"

    代理对 eastmoney 不稳定，采用多子域名 + 多次重试提高成功率。
    """
    from urllib.parse import urlencode
    params = {
        "lmt": "0",
        "klt": "101",
        "secid": f"{EM_MARKET_MAP[STOCK_MARKET]}.{STOCK_CODE}",
        "fields1": "f1,f2,f3,f7",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65",
        "ut": "b2884a393a59ad64002292a3e90d46a5",
        "_": str(int(time.time() * 1000)),
    }
    qs = urlencode(params)
    hosts = [
        "push2his.eastmoney.com",
        "17.push2his.eastmoney.com",
        "push2his2.eastmoney.com",
        "push2his.eastmoney.com",
    ]

    last_err = None
    for attempt in range(10):
        host = hosts[attempt % len(hosts)]
        full_url = f"https://{host}/api/qt/stock/fflow/daykline/get?{qs}"
        try:
            result = subprocess.run(
                ["curl", "-sS", "--max-time", "12",
                 "--retry", "2", "--retry-delay", "1", "--retry-all-errors",
                 "-H", "User-Agent: Mozilla/5.0",
                 full_url],
                capture_output=True, text=True, timeout=20,
            )
            out = result.stdout.strip()
            if out and out.startswith("{"):
                data = json.loads(out)
                klines = (data.get("data") or {}).get("klines") or []
                if klines:
                    last = klines[-1].split(",")
                    # 字段顺序：0日期,1主力,2小单,3中单,4大单,5超大单,6主力占比,
                    #          7小单占比,8中单占比,9大单占比,10超大单占比,11收盘价,12涨跌幅,...
                    return {
                        "trade_date": last[0],
                        "主力净流入": float(last[1]),
                        "超大单净流入": float(last[5]),
                        "大单净流入": float(last[4]),
                        "中单净流入": float(last[3]),
                        "小单净流入": float(last[2]),
                        "收盘价": float(last[11]) if len(last) > 11 and last[11] else None,
                        "涨跌幅": float(last[12]) if len(last) > 12 and last[12] else None,
                    }
            last_err = f"curl 返回非JSON(尝试{attempt+1}, {host}): rc={result.returncode}, stderr={result.stderr[:80]}"
        except Exception as e:
            last_err = f"{type(e).__name__}(尝试{attempt+1}, {host}): {str(e)[:120]}"
        # 仅在失败时打印简短进度，避免日志过长
        if attempt < 3 or attempt % 3 == 0:
            print(f"[WARN] curl 兜底尝试 {attempt+1}/10 ({host}) 失败")
        time.sleep(2)
    print(f"[WARN] curl 兜底全部失败: {last_err}")
    return None


def fetch_fund_flow():
    """获取资金流向数据。优先 AKShare；失败则 curl 兜底。返回 dict 或 None。"""
    # ---- 1. 优先 AKShare ----
    for attempt in range(4):
        try:
            df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=STOCK_MARKET)
            if df is not None and len(df) > 0:
                df.columns = [str(c).strip() for c in df.columns]
                latest = df.iloc[-1]
                trade_date = str(latest["日期"]).split(" ")[0]
                fund = {
                    "trade_date": trade_date,
                    "主力净流入": float(latest["主力净流入-净额"]),
                    "超大单净流入": float(latest["超大单净流入-净额"]),
                    "大单净流入": float(latest["大单净流入-净额"]),
                    "中单净流入": float(latest["中单净流入-净额"]),
                    "小单净流入": float(latest["小单净流入-净额"]),
                    "收盘价": float(latest["收盘价"]) if "收盘价" in df.columns else None,
                    "涨跌幅": float(latest["涨跌幅"]) if "涨跌幅" in df.columns else None,
                }
                print(f"[INFO] AKShare 获取成功(尝试 {attempt+1})")
                return fund
        except Exception as e:
            print(f"[WARN] AKShare 调用失败(尝试 {attempt+1}/4): {type(e).__name__}: {str(e)[:150]}")
            time.sleep(1.5)

    print("[INFO] AKShare 持续失败，改用 curl 兜底获取东方财富数据...")
    return _fetch_via_curl()


def fetch_spot():
    """获取最新行情作为佐证（可选，失败不影响主流程）"""
    # 优先 AKShare
    try:
        df = ak.stock_zh_a_spot_em()
        if df is not None and len(df) > 0:
            df.columns = [str(c).strip() for c in df.columns]
            row = df[df["代码"].astype(str) == STOCK_CODE]
            if len(row) > 0:
                r = row.iloc[0]
                return {
                    "最新价": float(r["最新价"]) if r.get("最新价") is not None else None,
                    "涨跌幅": float(r["涨跌幅"]) if r.get("涨跌幅") is not None else None,
                    "成交额": float(r["成交额"]) if r.get("成交额") is not None else None,
                }
    except Exception as e:
        print(f"[WARN] AKShare 行情获取失败: {type(e).__name__}: {str(e)[:120]}")

    # 兜底：curl 腾讯实时行情（腾讯接口返回 GBK 编码）
    try:
        result = subprocess.run(
            ["curl", "-sS", "--max-time", "10", f"https://qt.gtimg.cn/q={STOCK_MARKET}{STOCK_CODE}"],
            capture_output=True, timeout=15,
        )
        raw = result.stdout
        if raw and b"=" in raw:
            # 腾讯返回 GBK 编码，需用 gbk 解码
            try:
                out = raw.decode("gbk")
            except Exception:
                out = raw.decode("utf-8", errors="ignore")
            # v_sh603993="1~洛阳钼业~603993~价格~昨收~今开~...~成交量~成交额~..."
            parts = out.split("=", 1)[1].strip().strip(";").strip('"').split("~")
            if len(parts) > 37:
                return {
                    "最新价": float(parts[3]) if parts[3] else None,
                    "涨跌幅": float(parts[32]) if parts[32] else None,
                    "成交额": float(parts[37]) if parts[37] else None,
                }
    except Exception as e:
        print(f"[WARN] curl 腾讯行情失败: {type(e).__name__}: {str(e)[:120]}")
    return None


def fmt_money(v):
    if v is None:
        return "N/A"
    try:
        v = float(v)
    except Exception:
        return "N/A"
    if abs(v) >= 1e8:
        return f"{v/1e8:.4f} 亿元"
    elif abs(v) >= 1e4:
        return f"{v/1e4:.2f} 万元"
    else:
        return f"{v:.2f} 元"


def state_changed(prev, curr):
    if prev is None:
        return True
    if prev.get("trade_date") != curr.get("trade_date"):
        return True
    keys = ["主力净流入", "超大单净流入", "大单净流入"]
    for k in keys:
        pv = prev.get(k)
        cv = curr.get(k)
        if pv is None or cv is None:
            if pv != cv:
                return True
            continue
        try:
            if abs(float(pv) - float(cv)) > 1e-6:
                return True
        except Exception:
            if pv != cv:
                return True
    return False


def build_card(trade_date, fund, spot):
    main_flow = fund.get("主力净流入")
    if main_flow is None:
        signal = "未知"
        signal_emoji = "⚪"
        color = "grey"
        direction = "未知"
    elif main_flow >= 0:
        signal = "主力买入"
        signal_emoji = "🟢"
        color = "green"
        direction = "买入"
    else:
        signal = "主力卖出"
        signal_emoji = "🔴"
        color = "red"
        direction = "卖出"

    title = f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {trade_date}"

    lines = []
    lines.append(f"**{signal_emoji} 主力信号：{signal}**")
    lines.append("")
    lines.append(f"**主力净流入**：{fmt_money(main_flow)}  （方向：{direction}）")
    lines.append(f"**超大单净流入**：{fmt_money(fund.get('超大单净流入'))}")
    lines.append(f"**大单净流入**：{fmt_money(fund.get('大单净流入'))}")
    lines.append(f"**中单净流入**：{fmt_money(fund.get('中单净流入'))}")
    lines.append(f"**小单净流入**：{fmt_money(fund.get('小单净流入'))}")

    if fund.get("收盘价") is not None:
        lines.append("")
        chg = fund.get("涨跌幅")
        chg_str = f"{chg:+.2f}%" if chg is not None else "N/A"
        lines.append(f"**收盘价**：{fund.get('收盘价')}  **涨跌幅**：{chg_str}")

    if spot:
        lines.append("")
        lines.append("**实时行情佐证**：")
        lines.append(f"- 最新价：{spot.get('最新价')}")
        sp_ch = spot.get("涨跌幅")
        lines.append(f"- 涨跌幅：{sp_ch if sp_ch is None else f'{sp_ch}%'}")
        lines.append(f"- 成交额：{fmt_money(spot.get('成交额'))}")

    lines.append("")
    lines.append(f"_数据来源：AKShare / 东方财富 | 采集时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}_")

    content = "\n".join(lines)

    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": color,
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": content}},
            {"tag": "hr"},
            {
                "tag": "note",
                "elements": [
                    {"tag": "plain_text",
                     "content": "本消息由监控脚本自动生成，仅作参考，不构成投资建议。"}
                ],
            },
        ],
    }
    return {"msg_type": "interactive", "card": card}


def push_feishu(payload):
    """推送飞书消息，失败重试 1 次"""
    headers = {"Content-Type": "application/json"}
    last_err = None
    for attempt in range(2):
        try:
            resp = requests.post(
                FEISHU_WEBHOOK, headers=headers,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                timeout=10,
            )
            rj = {}
            try:
                rj = resp.json()
            except Exception:
                pass
            if resp.status_code == 200 and (rj.get("code", 0) == 0 or rj.get("StatusCode", 0) == 0):
                print("[INFO] 飞书推送成功")
                return True
            last_err = f"HTTP {resp.status_code}, resp={resp.text[:300]}"
            print(f"[WARN] 飞书返回非成功 (尝试 {attempt+1}/2): {last_err}")
        except Exception as e:
            last_err = str(e)
            print(f"[WARN] 飞书推送异常 (尝试 {attempt+1}/2): {e}")
    print(f"[ERROR] 飞书推送最终失败: {last_err}")
    return False


# ============== 主流程 ==============
def main():
    print(f"========== 运行开始 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} ==========")
    today_str = datetime.now().strftime("%Y-%m-%d")
    print(f"[INFO] 今日日期: {today_str}")

    # 1. 采集资金流向
    fund = fetch_fund_flow()
    if fund is None:
        print("[INFO] 未能获取资金流向数据，可能为非交易日或接口异常，静默跳过。")
        return

    trade_date = fund.get("trade_date")
    print(f"[INFO] 资金流向最新交易日: {trade_date}")
    print(f"[INFO] 采集数据: {fund}")

    # 2. 非交易日处理：若接口返回的最新交易日 != 今天，视为今日无新交易数据
    if trade_date != today_str:
        print(f"[INFO] 今日({today_str})非交易日或收盘数据未更新(最新交易日={trade_date})，静默跳过。")
        return

    # 3. 行情佐证（可选）
    spot = fetch_spot()
    if spot:
        print(f"[INFO] 行情佐证: {spot}")

    # 4. 状态对比
    prev_state = load_state()
    main_flow = fund.get("主力净流入")
    signal_dir = ("买入" if (main_flow is not None and main_flow >= 0)
                  else ("卖出" if main_flow is not None else "未知"))

    curr_state = {
        "trade_date": trade_date,
        "主力净流入": main_flow,
        "超大单净流入": fund.get("超大单净流入"),
        "大单净流入": fund.get("大单净流入"),
        "中单净流入": fund.get("中单净流入"),
        "小单净流入": fund.get("小单净流入"),
        "signal": signal_dir,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }

    if not state_changed(prev_state, curr_state):
        print("[INFO] 与上次状态一致(同一交易日且关键数值未变化)，静默跳过推送。")
        return

    print("[INFO] 检测到状态变化(新交易日或关键数值变化)，准备推送飞书。")
    if prev_state:
        print(f"[INFO] 上次状态: {prev_state}")
    print(f"[INFO] 本次状态: {curr_state}")

    # 5. 推送飞书
    payload = build_card(trade_date, fund, spot)
    ok = push_feishu(payload)

    # 6. 推送成功后更新状态（推送失败不更新，便于下次重试）
    if ok:
        save_state(curr_state)
        print("[INFO] 流程完成：已推送并更新状态。")
    else:
        print("[INFO] 流程完成：推送失败，状态未更新，下次将重试。")

    print(f"========== 运行结束 ==========")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"[FATAL] 未捕获异常: {e}")
        traceback.print_exc()
        sys.exit(1)
