# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 资金流向监控 -> 飞书机器人推送
- 交易日收盘后采集大单流向与主力买卖信号
- 与上次状态对比，有变化才推送；无变化或非交易日静默跳过
"""
import json
import os
import sys
import traceback
from datetime import datetime

import requests

try:
    import akshare as ak
except Exception as e:
    print(f"[FATAL] akshare 导入失败: {e}")
    sys.exit(2)

# ---------------- 配置 ----------------
STOCK_CODE = "603993"
MARKET = "sh"
STOCK_NAME = "洛阳钼业"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"
TIMEZONE = "Asia/Shanghai"
RETRIES = 1  # 飞书推送失败重试次数


def fmt_amount(val):
    """金额格式化为「亿元/万元/元」易读字符串"""
    try:
        v = float(val)
    except (TypeError, ValueError):
        return str(val)
    sign = "-" if v < 0 else ""
    a = abs(v)
    if a >= 1e8:
        return f"{sign}{a/1e8:.2f} 亿元"
    if a >= 1e4:
        return f"{sign}{a/1e4:.2f} 万元"
    return f"{sign}{a:.2f} 元"


def today_str():
    """返回当前 Asia/Shanghai 日期 YYYY-MM-DD"""
    # 不依赖 tzdata, 优先用系统时间
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(TIMEZONE)).strftime("%Y-%m-%d")
    except Exception:
        return datetime.now().strftime("%Y-%m-%d")


def _record_from_latest(latest):
    """将一行资金流向数据(AKShare 列名结构)标准化为 record dict"""
    def num(k):
        try:
            return float(latest.get(k, 0) or 0)
        except (TypeError, ValueError):
            return 0.0
    return {
        "日期": str(latest.get("日期", "")).strip(),
        "收盘价": num("收盘价"),
        "涨跌幅": num("涨跌幅"),
        "主力净流入": num("主力净流入-净额"),
        "主力净流入占比": num("主力净流入-净占比"),
        "超大单净流入": num("超大单净流入-净额"),
        "超大单净流入占比": num("超大单净流入-净占比"),
        "大单净流入": num("大单净流入-净额"),
        "大单净流入占比": num("大单净流入-净占比"),
        "中单净流入": num("中单净流入-净额"),
        "中单净流入占比": num("中单净流入-净占比"),
        "小单净流入": num("小单净流入-净额"),
        "小单净流入占比": num("小单净流入-净占比"),
    }


def _fetch_via_curl(max_attempts=8, sleep_sec=3):
    """备用通道：通过 curl 子进程直接请求 AKShare 同源的东方财富资金流向接口。
    本沙箱代理对 Python requests/urllib 访问 eastmoney 极不稳定(连续断连)；
    且 https://push2his 经代理会被 TLS 后断连。实测 http://push2delay 主机可达，
    返回当日资金流向数据(字段与 AKShare stock_individual_fund_flow 完全一致)。
    字段映射严格对齐 akshare/stock/stock_fund_em.py 源码。"""
    import subprocess
    import time
    market_map = {"sh": 1, "sz": 0, "bj": 0}
    secid = f"{market_map[MARKET]}.{STOCK_CODE}"
    query = (
        "lmt=0&klt=101&secid=" + secid +
        "&fields1=f1,f2,f3,f7"
        "&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65"
        "&ut=b2884a393a59ad64002292a3e90d46a5"
    )
    # 候选通道：实测 http push2delay 可达；https push2his 为备选(网络正常时可用)
    urls = [
        f"http://push2delay.eastmoney.com/api/qt/stock/fflow/daykline/get?{query}",
        f"https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get?{query}&_={int(time.time()*1000)}",
    ]
    ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/81.0.4044.138 Safari/537.36")
    last_err = None
    for i in range(max_attempts):
        url = urls[i % len(urls)]
        try:
            proc = subprocess.run(
                ["curl", "-s", "-m", "15", "-A", ua, "--compressed", url],
                capture_output=True, text=True, timeout=25,
            )
            body = proc.stdout or ""
            if not body or '"klines"' not in body:
                last_err = f"curl 空响应(host={url.split('//')[1].split('/')[0]})"
                print(f"[WARN] curl 备用失败 (attempt={i+1}): {last_err}")
            else:
                data = json.loads(body)
                klines = data.get("data", {}).get("klines", [])
                if not klines:
                    last_err = "klines 为空"
                    print(f"[WARN] curl 备用失败 (attempt={i+1}): {last_err}")
                else:
                    host = url.split("//")[1].split("/")[0]
                    print(f"[INFO] curl 备用采集成功 (attempt={i+1}, host={host}, rows={len(klines)})")
                    # 字段顺序与 AKShare stock_fund_em.py 一致
                    rows = [item.split(",") for item in klines]
                    latest = rows[-1]
                    cols = ["日期", "主力净流入-净额", "小单净流入-净额", "中单净流入-净额",
                            "大单净流入-净额", "超大单净流入-净额", "主力净流入-净占比",
                            "小单净流入-净占比", "中单净流入-净占比", "大单净流入-净占比",
                            "超大单净流入-净占比", "收盘价", "涨跌幅", "-", "-"]
                    latest_map = dict(zip(cols, latest))
                    return _record_from_latest(latest_map)
        except Exception as e:
            last_err = str(e)
            print(f"[WARN] curl 备用异常 (attempt={i+1}): {last_err[:160]}")
        time.sleep(sleep_sec)
    raise RuntimeError(f"curl 备用采集连续 {max_attempts} 次失败: {last_err}")


def collect_fund_flow(max_attempts=3, sleep_sec=4):
    """采集资金流向数据，返回最新一行 record dict。
    主通道: AKShare(stock_individual_fund_flow)；失败回退 curl 直取同源接口。"""
    import time
    # 1) 主通道：AKShare
    last_err = None
    for i in range(max_attempts):
        try:
            df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
            if df is None or len(df) == 0:
                last_err = "返回空数据"
                print(f"[WARN] AKShare 返回空 (attempt={i+1})")
            else:
                print(f"[INFO] AKShare 采集成功 (attempt={i+1}, rows={len(df)})")
                return _record_from_latest(df.iloc[-1].to_dict())
        except Exception as e:
            last_err = str(e)
            print(f"[WARN] AKShare 采集失败 (attempt={i+1}): {last_err[:160]}")
        time.sleep(sleep_sec)
    print("[INFO] AKShare 主通道失败，切换 curl 备用通道")

    # 2) 备用通道：curl 直取同源东方财富接口
    return _fetch_via_curl()


def signal_direction(main_inflow):
    """根据主力净流入方向判断买卖信号"""
    return "买入" if main_inflow > 0 else ("卖出" if main_inflow < 0 else "持平")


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
        print(f"[INFO] 状态已写入 {STATE_FILE}")
    except Exception as e:
        print(f"[ERROR] 写入状态文件失败: {e}")


def build_card(record, direction):
    """构建飞书交互式消息卡片"""
    is_buy = direction == "买入"
    header_template = "green" if is_buy else ("red" if direction == "卖出" else "grey")
    arrow = "▲ 主力买入" if is_buy else ("▼ 主力卖出" if direction == "卖出" else "— 持平")

    def line(label, value, pct=None):
        s = f"**{label}**：{fmt_amount(value)}"
        if pct is not None:
            s += f"  (占比 {pct:.2f}%)"
        return s

    content_lines = [
        f"**交易日期**：{record['日期']}",
        f"**收盘价**：{record['收盘价']:.2f} 元   **涨跌幅**：{record['涨跌幅']:.2f}%",
        "",
        line("主力净流入", record["主力净流入"], record["主力净流入占比"]),
        line("超大单净流入", record["超大单净流入"], record["超大单净流入占比"]),
        line("大单净流入", record["大单净流入"], record["大单净流入占比"]),
        line("中单净流入", record["中单净流入"], record["中单净流入占比"]),
        line("小单净流入", record["小单净流入"], record["小单净流入占比"]),
        "",
        f"**主力信号结论**：{arrow}",
    ]
    content = "\n".join(content_lines)

    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {record['日期']}"},
            "template": header_template,
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": content}},
            {"tag": "hr"},
            {"tag": "note",
             "elements": [{"tag": "plain_text",
                           "content": f"数据来源：AKShare stock_individual_fund_flow | 推送时间 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"}]},
        ],
    }
    return {"msg_type": "interactive", "card": card}


def push_feishu(card):
    """推送飞书消息，失败重试 1 次"""
    headers = {"Content-Type": "application/json"}
    last_err = None
    for attempt in range(RETRIES + 1):
        try:
            resp = requests.post(FEISHU_WEBHOOK, headers=headers, data=json.dumps(card), timeout=15)
            resp.raise_for_status()
            try:
                body = resp.json()
            except Exception:
                body = resp.text
            # 飞书成功返回 {"code":0,...} 或 {"StatusCode":0,...} 或 {"Extra":null,"StatusCode":0}
            code = None
            if isinstance(body, dict):
                code = body.get("code", body.get("StatusCode"))
            if code in (0, "0", None):
                print(f"[INFO] 飞书推送成功 (attempt={attempt+1})")
                return True, body
            last_err = f"飞书返回非0状态: {body}"
            print(f"[WARN] {last_err} (attempt={attempt+1})")
        except Exception as e:
            last_err = f"请求异常: {e}"
            print(f"[WARN] {last_err} (attempt={attempt+1})")
    return False, last_err


def main():
    print(f"==== 洛阳钼业({STOCK_CODE}) 资金流向监控启动 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} ====")

    # 1. 采集资金流向
    try:
        record = collect_fund_flow()
    except Exception as e:
        print(f"[ERROR] 采集资金流向失败: {e}")
        traceback.print_exc()
        print("[RESULT] 采集异常，本次跳过，不推送不更新状态")
        return

    if not record:
        print("[RESULT] 未采集到任何资金流向数据，静默跳过")
        return

    trade_date = record["日期"]
    today = today_str()
    print(f"[INFO] 采集最新交易日: {trade_date}, 今日(Asia/Shanghai): {today}")

    # 2. 非交易日处理：若最新数据日期 != 今日，视为非交易日，静默跳过
    if trade_date != today:
        print(f"[RESULT] 当日({today})非交易日或暂无收盘新数据(最新:{trade_date})，静默跳过")
        return

    # 3. 计算信号
    main_inflow = record["主力净流入"]
    direction = signal_direction(main_inflow)

    # 4. 状态对比
    prev = load_state()
    key_fields = {
        "交易日": trade_date,
        "主力净流入": main_inflow,
        "超大单净流入": record["超大单净流入"],
        "大单净流入": record["大单净流入"],
        "信号方向": direction,
    }
    print(f"[INFO] 本次关键状态: {key_fields}")
    if prev:
        prev_keys = {
            "交易日": prev.get("交易日"),
            "主力净流入": prev.get("主力净流入"),
            "超大单净流入": prev.get("超大单净流入"),
            "大单净流入": prev.get("大单净流入"),
            "信号方向": prev.get("信号方向"),
        }
        print(f"[INFO] 上次关键状态: {prev_keys}")
        same_day = prev.get("交易日") == trade_date
        same_vals = (
            prev.get("主力净流入") == main_inflow
            and prev.get("超大单净流入") == record["超大单净流入"]
            and prev.get("大单净流入") == record["大单净流入"]
            and prev.get("信号方向") == direction
        )
        if same_day and same_vals:
            print("[RESULT] 同一交易日且关键数值未变化，静默跳过不推送")
            return
        print(f"[INFO] 检测到变化 (同日={same_day}, 数值变化={not same_vals})，准备推送")
    else:
        print("[INFO] 无历史状态，视为首次推送")

    # 5. 推送飞书
    card = build_card(record, direction)
    ok, info = push_feishu(card)
    if not ok:
        print(f"[RESULT] 飞书推送失败: {info}")
        return

    # 6. 推送成功后更新状态
    state = {
        "交易日": trade_date,
        "主力净流入": main_inflow,
        "超大单净流入": record["超大单净流入"],
        "大单净流入": record["大单净流入"],
        "中单净流入": record["中单净流入"],
        "小单净流入": record["小单净流入"],
        "信号方向": direction,
        "收盘价": record["收盘价"],
        "涨跌幅": record["涨跌幅"],
        "推送时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    save_state(state)

    print("[RESULT] 推送完成")
    print(f"  - 交易日: {trade_date}")
    print(f"  - 主力净流入: {fmt_amount(main_inflow)} ({record['主力净流入占比']:.2f}%)")
    print(f"  - 超大单净流入: {fmt_amount(record['超大单净流入'])}")
    print(f"  - 大单净流入: {fmt_amount(record['大单净流入'])}")
    print(f"  - 中单净流入: {fmt_amount(record['中单净流入'])}")
    print(f"  - 小单净流入: {fmt_amount(record['小单净流入'])}")
    print(f"  - 信号方向: 主力{direction}")


if __name__ == "__main__":
    main()
