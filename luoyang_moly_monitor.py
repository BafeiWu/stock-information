#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号监控
- 交易日收盘后采集资金流向数据（主源 AKShare + 备选东财直连 API）
- 与上次状态对比，有变化才推送飞书
- 非交易日或无变化则静默跳过
"""
import os
import json
import datetime
import socket
import ssl
import traceback

import requests

# AKShare 可能比较耗时，单独导入并包裹异常
try:
    import akshare as ak
except Exception as e:
    print(f"[FATAL] 导入 akshare 失败: {e}")
    raise

# ============ 配置 ============
STOCK_CODE = "603993"
STOCK_MARKET = "sh"
STOCK_NAME = "洛阳钼业"
STATE_FILE = "/workspace/luoyang_moly_state.json"
WEBHOOK_URL = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"

# 东财资金流向直连 API（备选源）
EM_FFLOW_URL = "https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get"
EM_SECID = "1.603993"  # 1=沪市
EM_UT = "b2884a393a59ad64002292a3e90d46a5"

# 新浪行情（行情佐证降级源）
SINA_HQ_URL = "https://hq.sinajs.cn/list=sh603993"

# 数值对比的容差（元），低于该值视为未变化
EPSILON = 1.0


def is_weekend(d: datetime.date) -> bool:
    return d.weekday() >= 5


def fmt_money(yuan):
    if yuan is None:
        return "—"
    try:
        yuan = float(yuan)
    except Exception:
        return "—"
    sign = "-" if yuan < 0 else ""
    v = abs(yuan)
    if v >= 1e8:
        return f"{sign}{v / 1e8:.4f} 亿元"
    if v >= 1e4:
        return f"{sign}{v / 1e4:.2f} 万元"
    return f"{sign}{v:.2f} 元"


def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"[WARN] 读取状态文件失败，将视为无状态: {e}")
    return {}


def save_state(state: dict) -> None:
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[ERROR] 写入状态文件失败: {e}")


def to_float(v):
    try:
        if v is None or v == "":
            return None
        return float(v)
    except Exception:
        return None


# ============ 数据采集：资金流向 ============
def _parse_em_klines(klines: list) -> dict | None:
    """解析东财 klines 字符串列表为最近一日 dict。字段顺序与 ak.stock_individual_fund_flow 一致。"""
    if not klines:
        return None
    last = klines[-1].split(",")
    # f51..f65: 日期,主力净额,小单净额,中单净额,大单净额,超大单净额,主力净占比,小单净占比,中单净占比,大单净占比,超大单净占比,收盘价,涨跌幅,-,-
    if len(last) < 13:
        return None
    return {
        "日期": last[0],
        "主力净流入-净额": last[1],
        "小单净流入-净额": last[2],
        "中单净流入-净额": last[3],
        "大单净流入-净额": last[4],
        "超大单净流入-净额": last[5],
        "主力净流入-净占比": last[6],
        "小单净流入-净占比": last[7],
        "中单净流入-净占比": last[8],
        "大单净流入-净占比": last[9],
        "超大单净流入-净占比": last[10],
        "收盘价": last[11],
        "涨跌幅": last[12],
    }


def fetch_fund_flow_via_em_direct() -> dict | None:
    """备选源：直接 HTTP 请求东财 push2his 资金流向日K API。"""
    try:
        params = {
            "lmt": "0",
            "klt": "101",
            "secid": EM_SECID,
            "fields1": "f1,f2,f3,f7",
            "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65",
            "ut": EM_UT,
            "_": str(int(datetime.datetime.now().timestamp() * 1000)),
        }
        r = requests.get(
            EM_FFLOW_URL,
            params=params,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/81.0.4044.138 Safari/537.36",
            },
            timeout=15,
        )
        if r.status_code != 200:
            print(f"[WARN] 东财直连 HTTP {r.status_code}: {r.text[:200]}")
            return None
        data = r.json()
        klines = (data.get("data") or {}).get("klines") or []
        return _parse_em_klines(klines)
    except Exception as e:
        print(f"[WARN] 东财直连备选源失败: {e}")
        return None


def fetch_fund_flow() -> dict | None:
    """获取个股资金流向，返回当日最新一条数据 dict。主源失败则尝试备选源。"""
    # 主源：AKShare
    try:
        df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=STOCK_MARKET)
        if df is None or len(df) == 0:
            print("[WARN] AKShare 资金流向返回空数据")
        else:
            latest = df.iloc[-1].to_dict()
            trade_date = latest.get("日期")
            if hasattr(trade_date, "strftime"):
                trade_date = trade_date.strftime("%Y%m%d")
            elif trade_date is not None:
                trade_date = str(trade_date).replace("-", "").replace("/", "")
            latest["日期"] = trade_date
            print("[INFO] 主源 AKShare 获取成功")
            return latest
    except Exception as e:
        print(f"[WARN] 主源 AKShare 获取失败: {e}")

    # 备选源：东财直连 API
    print("[INFO] 尝试备选源：东财 push2his 直连 API ...")
    result = fetch_fund_flow_via_em_direct()
    if result is not None:
        print("[INFO] 备选源东财直连获取成功")
        return result

    # 网络诊断
    _diag_network()
    return None


def _diag_network() -> None:
    """网络可达性诊断，帮助定位采集失败原因。"""
    print("[DIAG] 开始网络诊断 ...")
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    print(f"[DIAG] 代理: {proxy}")
    # 东财 push2his 域名 + IP 双测
    for host in ["push2his.eastmoney.com", "push2.eastmoney.com"]:
        try:
            ip = socket.gethostbyname(host)
            print(f"[DIAG] {host} -> IP {ip}")
        except Exception as e:
            print(f"[DIAG] {host} DNS 失败: {e}")
            continue
        # 走代理域名直连
        try:
            r = requests.get(
                f"https://{host}/",
                timeout=8,
                headers={"User-Agent": "Mozilla/5.0"},
            )
            print(f"[DIAG] {host} 代理域名访问: HTTP {r.status_code}, len={len(r.text)}")
        except Exception as e:
            print(f"[DIAG] {host} 代理域名访问失败: {type(e).__name__}: {str(e)[:120]}")
        # 走代理 IP CONNECT + TLS SNI=域名
        try:
            s = socket.create_connection(("127.0.0.1", 18080), timeout=8)
            s.sendall(f"CONNECT {ip}:443 HTTP/1.1\r\nHost: {ip}:443\r\n\r\n".encode())
            resp = b""
            while b"\r\n\r\n" not in resp:
                c = s.recv(4096)
                if not c:
                    break
                resp += c
            ok = b"200" in resp[:32]
            if ok:
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                ss = ctx.wrap_socket(s, server_hostname=host)
                ss.sendall(
                    f"GET /api/qt/stock/fflow/daykline/get?secid={EM_SECID}&klt=101&lmt=0"
                    f"&fields1=f1,f2,f3,f7&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65"
                    f"&ut={EM_UT} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode()
                )
                data = b""
                ss.settimeout(6)
                try:
                    while True:
                        c = ss.recv(8192)
                        if not c:
                            break
                        data += c
                except Exception:
                    pass
                print(f"[DIAG] {host} IP-CONNECT+TLS: CONNECT=200, 响应字节={len(data)}")
            else:
                print(f"[DIAG] {host} IP-CONNECT: 代理拒绝 CONNECT, resp={resp[:80]}")
        except Exception as e:
            print(f"[DIAG] {host} IP-CONNECT 失败: {type(e).__name__}: {str(e)[:120]}")


# ============ 数据采集：行情佐证 ============
def fetch_spot() -> dict | None:
    """获取最新行情作为佐证（主源 AKShare，失败降级新浪）。"""
    # 主源：AKShare 东财实时行情
    try:
        df = ak.stock_zh_a_spot_em()
        if df is not None and len(df) > 0:
            row = df[df["代码"].astype(str) == STOCK_CODE]
            if len(row) > 0:
                return row.iloc[0].to_dict()
    except Exception as e:
        print(f"[WARN] AKShare 行情佐证失败(尝试降级新浪): {e}")

    # 降级：新浪 hq.sinajs.cn
    try:
        r = requests.get(
            SINA_HQ_URL,
            headers={
                "User-Agent": "Mozilla/5.0",
                "Referer": "https://finance.sina.com.cn/",
            },
            timeout=10,
        )
        r.encoding = "gbk"
        txt = r.text
        # var hq_str_sh603993="名称,今开,昨收,最新价,最高,最低,买1,卖1,成交量(股),成交额,...";
        import re

        m = re.search(r'"([^"]+)"', txt)
        if not m:
            return None
        parts = m.group(1).split(",")
        if len(parts) < 10:
            return None
        name = parts[0]
        latest = float(parts[1]) if parts[1] else 0.0
        pre_close = float(parts[2]) if parts[2] else 0.0
        price = float(parts[3]) if parts[3] else 0.0
        high = float(parts[4]) if parts[4] else 0.0
        low = float(parts[5]) if parts[5] else 0.0
        vol = float(parts[8]) if parts[8] else 0.0
        amount = float(parts[9]) if parts[9] else 0.0
        pct = (price - pre_close) / pre_close * 100 if pre_close else 0.0
        return {
            "名称": name,
            "最新价": price,
            "涨跌幅": pct,
            "今开": latest,
            "昨收": pre_close,
            "最高": high,
            "最低": low,
            "成交量": vol,
            "成交额": amount,
            "_source": "sina",
        }
    except Exception as e:
        print(f"[WARN] 新浪行情降级失败: {e}")
        return None


# ============ 飞书卡片 ============
def build_card(trade_date: str, fund: dict, spot: dict | None) -> dict:
    main_net = to_float(fund.get("主力净流入-净额"))
    huge_net = to_float(fund.get("超大单净流入-净额"))
    big_net = to_float(fund.get("大单净流入-净额"))
    mid_net = to_float(fund.get("中单净流入-净额"))
    small_net = to_float(fund.get("小单净流入-净额"))
    pct = to_float(fund.get("涨跌幅"))
    close = to_float(fund.get("收盘价"))

    signal = "主力买入" if (main_net is not None and main_net > 0) else "主力卖出"
    color_tag = "success" if (main_net is not None and main_net > 0) else "danger"

    spot_line = ""
    if spot:
        spot_price = to_float(spot.get("最新价"))
        spot_pct = to_float(spot.get("涨跌幅"))
        if spot_price is not None:
            src = spot.get("_source", "ak")
            spot_line = f"\n**最新行情**: {spot_price}"
            if spot_pct is not None:
                spot_line += f" (涨跌幅 {spot_pct:+.2f}%, 源={src})"

    if trade_date and len(trade_date) == 8:
        date_str = f"{trade_date[:4]}-{trade_date[4:6]}-{trade_date[6:8]}"
    else:
        date_str = str(trade_date)
    title = f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {date_str}"

    md_lines = [f"**交易日期**: {date_str}"]
    if close is not None:
        md_lines.append(f"**收盘价**: {close}")
    if pct is not None:
        md_lines.append(f"**当日涨跌幅**: {pct:+.2f}%")
    if spot_line:
        md_lines.append(spot_line.strip())
    md_lines.append("")
    md_lines.append(f"**主力净流入**: {fmt_money(main_net)} → **{signal}**")
    md_lines.append(f"**超大单净流入**: {fmt_money(huge_net)}")
    md_lines.append(f"**大单净流入**: {fmt_money(big_net)}")
    md_lines.append(f"**中单净流入**: {fmt_money(mid_net)}")
    md_lines.append(f"**小单净流入**: {fmt_money(small_net)}")
    md_lines.append("")
    md_lines.append(f"**主力信号结论**: {signal}")
    content = "\n".join(md_lines)

    card = {
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": color_tag,
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": content}},
            {
                "tag": "note",
                "elements": [
                    {
                        "tag": "plain_text",
                        "content": "数据来源: AKShare (东方财富资金流向)；本信号仅供参考，不构成投资建议。",
                    }
                ],
            },
        ],
    }
    return {"msg_type": "interactive", "card": card}


def send_feishu(payload: dict) -> bool:
    """发送飞书消息，失败重试1次"""
    last_err = None
    for attempt in range(2):
        try:
            resp = requests.post(
                WEBHOOK_URL,
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=10,
            )
            if resp.status_code == 200:
                body = resp.json() if resp.text else {}
                code = body.get("code", body.get("StatusCode", None))
                if code in (0, 0.0, "0") or body.get("msg") == "success" or body.get("StatusCode") == 0:
                    return True
                if code is None:
                    return True
                last_err = f"飞书返回非0: {body}"
            else:
                last_err = f"HTTP {resp.status_code}: {resp.text[:200]}"
        except Exception as e:
            last_err = f"请求异常: {e}"
        print(f"[WARN] 飞书推送第{attempt+1}次失败: {last_err}")
    print(f"[ERROR] 飞书推送最终失败: {last_err}")
    return False


def state_changed(prev: dict, cur: dict) -> tuple:
    prev_date = prev.get("trade_date")
    cur_date = cur.get("trade_date")
    if prev_date is None:
        return True, "首次运行，无历史状态"
    if prev_date != cur_date:
        return True, f"新交易日数据 (上次={prev_date}, 本次={cur_date})"
    keys = [
        ("main_net", "主力净流入"),
        ("huge_net", "超大单净流入"),
        ("big_net", "大单净流入"),
        ("signal", "信号方向"),
    ]
    for k, name in keys:
        pv = prev.get(k)
        cv = cur.get(k)
        if pv != cv:
            if isinstance(pv, (int, float)) and isinstance(cv, (int, float)):
                if abs(float(pv) - float(cv)) <= EPSILON:
                    continue
            return True, f"{name} 发生变化 (上次={pv}, 本次={cv})"
    return False, "同一交易日且关键数值未变化"


def main():
    today = datetime.date.today()
    print(f"===== {STOCK_NAME}({STOCK_CODE}) 资金流向监控脚本启动 =====")
    print(f"本机日期: {today} ({['周一','周二','周三','周四','周五','周六','周日'][today.weekday()]})")

    # 1. 获取资金流向数据
    fund = fetch_fund_flow()
    if fund is None:
        print("[RESULT] 采集资金流向数据失败（详见上方诊断），静默退出：不推送、不更新状态")
        return

    trade_date = fund.get("日期")
    if not trade_date:
        print("[RESULT] 资金流向缺少日期字段，静默退出")
        return

    # 2. 非交易日判断
    today_str = today.strftime("%Y%m%d")
    is_today_trade = (trade_date == today_str)
    if not is_today_trade:
        try:
            td = datetime.datetime.strptime(trade_date, "%Y%m%d").date()
            delta = (today - td).days
        except Exception:
            td = None
            delta = None
        if is_weekend(today):
            last_friday = today - datetime.timedelta(days=(today.weekday() - 4) if today.weekday() >= 4 else -(3 - today.weekday()))
            if td and td <= last_friday:
                print(f"[RESULT] 今日为周末，最近交易日({trade_date})数据已采集过，静默跳过")
                return
        if delta is not None and delta > 3:
            print(f"[RESULT] 最近交易日数据({trade_date})距今{delta}天，疑似节假日或数据延迟，静默跳过")
            return

    # 3. 关键状态字段
    main_net = to_float(fund.get("主力净流入-净额"))
    huge_net = to_float(fund.get("超大单净流入-净额"))
    big_net = to_float(fund.get("大单净流入-净额"))
    mid_net = to_float(fund.get("中单净流入-净额"))
    small_net = to_float(fund.get("小单净流入-净额"))
    signal = "buy" if (main_net is not None and main_net > 0) else "sell"

    cur_state = {
        "trade_date": trade_date,
        "main_net": main_net,
        "huge_net": huge_net,
        "big_net": big_net,
        "mid_net": mid_net,
        "small_net": small_net,
        "signal": signal,
        "updated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }

    # 4. 状态对比
    prev_state = load_state()
    changed, reason = state_changed(prev_state, cur_state)

    print(f"[INFO] 本次采集: trade_date={trade_date}, main_net={main_net}, signal={signal}")
    print(f"[INFO] 上次状态: {prev_state}")
    print(f"[INFO] 对比结果: changed={changed}, reason={reason}")

    if not changed:
        print(f"[RESULT] {reason}，静默跳过推送（不更新状态文件）")
        return

    # 5. 行情佐证
    spot = fetch_spot()

    # 6. 推送飞书
    card_payload = build_card(trade_date, fund, spot)
    ok = send_feishu(card_payload)

    if ok:
        save_state(cur_state)
        print(f"[RESULT] 推送成功 ✓ | 原因: {reason}")
        sig_cn = "主力买入" if signal == "buy" else "主力卖出"
        print(f"[RESULT] 推送内容: 主力净流入={fmt_money(main_net)} 信号={sig_cn}")
        print(f"[RESULT] 超大单={fmt_money(huge_net)} 大单={fmt_money(big_net)} 中单={fmt_money(mid_net)} 小单={fmt_money(small_net)}")
    else:
        print(f"[RESULT] 推送失败 ✗（重试1次仍失败），不更新状态文件")

    print("===== 脚本结束 =====")


if __name__ == "__main__":
    main()
