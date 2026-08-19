#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 资金流向监控脚本

- 交易日收盘后采集大单流向与主力买卖信号
- 与上次状态对比，有变化才推送到飞书机器人
- 非交易日或无变化则静默跳过
"""

import json
import os
import sys
import time
import traceback
from datetime import datetime

import requests

# ---- 网络层重试封装（沙盒代理间歇性失败时自动重试） ----
# 沙盒代理对 HTTPS 间歇性断连，需要双层重试：
#   1) urllib3 连接池级 Retry（带指数退避）
#   2) HTTPAdapter.send 外层重试（兜底 ProxyError/ConnectionError）
import requests.adapters
from urllib3.util.retry import Retry

_RETRY_STRATEGY = Retry(
    total=3,
    backoff_factor=0.4,
    status_forcelist=[500, 502, 503, 504],
    allowed_methods=["GET", "POST"],
    raise_on_status=False,
)

# 全局默认 Session，挂载带 Retry 的 Adapter
_DEFAULT_SESSION = requests.Session()
_DEFAULT_SESSION.mount("https://", requests.adapters.HTTPAdapter(max_retries=_RETRY_STRATEGY))
_DEFAULT_SESSION.mount("http://", requests.adapters.HTTPAdapter(max_retries=_RETRY_STRATEGY))
_DEFAULT_SESSION.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
})

# 让 requests.get / requests.post 默认走带重试的 session
_orig_get = requests.get
_orig_post = requests.post


def _patched_get(url, **kwargs):
    kwargs.setdefault("timeout", 30)
    return _DEFAULT_SESSION.get(url, **kwargs)


def _patched_post(url, **kwargs):
    kwargs.setdefault("timeout", 30)
    return _DEFAULT_SESSION.post(url, **kwargs)


requests.get = _patched_get
requests.post = _patched_post

# 外层兜底重试（覆盖 urllib3 内部不重试的瞬时错误）
_ORIG_SESSION_SEND = requests.adapters.HTTPAdapter.send


def _retrying_send(self, request, **kwargs):
    last_exc = None
    for attempt in range(8):
        try:
            return _ORIG_SESSION_SEND(self, request, **kwargs)
        except (requests.exceptions.ProxyError,
                requests.exceptions.ConnectionError,
                requests.exceptions.ChunkedEncodingError) as e:
            last_exc = e
            # 退避，最长 ~ 4s
            time.sleep(min(0.4 * (2 ** attempt), 4.0))
    raise last_exc


requests.adapters.HTTPAdapter.send = _retrying_send


# ---- curl 子进程抓取（沙盒代理对 requests HTTPS 不稳定，curl 可靠） ----
import shutil
import subprocess
import urllib.parse

_HAS_CURL = shutil.which("curl") is not None


def curl_get_json(url, params=None, headers=None, timeout=30):
    """用 curl 通过沙盒代理抓取 JSON，返回 dict 或 None。"""
    if not _HAS_CURL:
        raise RuntimeError("curl not available")
    full_url = url
    if params:
        # 逗号在 query 中可直传，东方财富接口要求未编码的逗号
        query = "&".join(
            f"{k}={urllib.parse.quote(str(v), safe=',')}" for k, v in params.items()
        )
        full_url = f"{url}?{query}"
    cmd = [
        "curl", "-sS", "--silent", "--show-error",
        "--max-time", str(timeout),
        "-X", "GET",
        full_url,
    ]
    if headers:
        for k, v in headers.items():
            cmd.extend(["-H", f"{k}: {v}"])
    # 沙盒代理对 eastmoney 成功率约 20-30%，需多重重试
    last_err = None
    for attempt in range(15):
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout + 5,
            )
            if proc.returncode == 0 and proc.stdout:
                try:
                    return json.loads(proc.stdout)
                except json.JSONDecodeError as e:
                    last_err = f"JSON 解析失败: {e}; stdout={proc.stdout[:200]}"
            else:
                last_err = f"curl rc={proc.returncode} stderr={proc.stderr[:200]}"
        except subprocess.TimeoutExpired:
            last_err = "curl 超时"
        # 指数退避 + 抖动
        import random
        time.sleep(0.5 + min(2 ** attempt, 8) * 0.3 + random.random() * 0.4)
    raise RuntimeError(f"curl 抓取失败: {last_err}; URL={full_url}")


def curl_post_json(url, payload, headers=None, timeout=30):
    """用 curl 通过沙盒代理发送 JSON POST。"""
    if not _HAS_CURL:
        raise RuntimeError("curl not available")
    body = json.dumps(payload, ensure_ascii=False)
    cmd = [
        "curl", "-sS", "--silent", "--show-error",
        "--max-time", str(timeout),
        "-X", "POST",
        "-H", "Content-Type: application/json",
        "-d", body,
        url,
    ]
    if headers:
        for k, v in headers.items():
            cmd.extend(["-H", f"{k}: {v}"])
    last_err = None
    for attempt in range(5):
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout + 5
            )
            if proc.returncode == 0:
                try:
                    return json.loads(proc.stdout)
                except json.JSONDecodeError:
                    # 飞书有时返回非 JSON，直接返回原文
                    return {"_raw": proc.stdout}
            else:
                last_err = f"curl rc={proc.returncode} stderr={proc.stderr[:200]}"
        except subprocess.TimeoutExpired:
            last_err = "curl 超时"
        time.sleep(0.5 * (attempt + 1))
    raise RuntimeError(f"curl POST 失败: {last_err}")

# 飞书 Webhook 配置
FEISHU_WEBHOOK = (
    "https://open.feishu.cn/open-apis/bot/v2/hook/"
    "2122c649-4529-4ab4-8e9c-24eb437dd9e4"
)

# 状态文件路径
STATE_FILE = "/workspace/luoyang_moly_state.json"

# 股票配置
STOCK_CODE = "603993"
STOCK_MARKET = "sh"
STOCK_NAME = "洛阳钼业"


def safe_float(value, default=0.0):
    """安全转换为 float，无法转换时返回默认值。"""
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def fmt_amount(yuan):
    """把金额格式化为带单位的字符串（亿元/万元/元）。"""
    if yuan is None:
        return "0 元"
    yuan = float(yuan)
    if abs(yuan) >= 1e8:
        return f"{yuan / 1e8:.4f} 亿元"
    if abs(yuan) >= 1e4:
        return f"{yuan / 1e4:.4f} 万元"
    return f"{yuan:.2f} 元"


def load_state():
    """读取上次保存的状态，不存在则返回空字典。"""
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[WARN] 读取状态文件失败: {e}，按空状态处理")
        return {}


def save_state(state):
    """保存本次状态。"""
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[ERROR] 保存状态文件失败: {e}")


def fetch_fund_flow():
    """
    使用 curl 直接请求东方财富资金流向接口（与 AKShare 同源），
    返回最新一行 dict 或 None。
    采用 curl 是因为沙盒代理对 requests HTTPS 间歇性失败。
    """
    market_map = {"sh": 1, "sz": 0, "bj": 0}
    url = "https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get"
    params = {
        "lmt": "0",
        "klt": "101",
        "secid": f"{market_map[STOCK_MARKET]}.{STOCK_CODE}",
        "fields1": "f1,f2,f3,f7",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65",
        "ut": "b2884a393a59ad64002292a3e90d46a5",
        "_": str(int(time.time() * 1000)),
    }
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        "Referer": "https://data.eastmoney.com/",
    }
    data = curl_get_json(url, params=params, headers=headers, timeout=20)
    if not data or not data.get("data") or not data["data"].get("klines"):
        return None
    klines = data["data"]["klines"]
    last = klines[-1].split(",")
    # 与 AKShare stock_individual_fund_flow 的列名保持一致
    columns = [
        "日期",
        "主力净流入-净额",
        "小单净流入-净额",
        "中单净流入-净额",
        "大单净流入-净额",
        "超大单净流入-净额",
        "主力净流入-净占比",
        "小单净流入-净占比",
        "中单净流入-净占比",
        "大单净流入-净占比",
        "超大单净流入-净占比",
        "收盘价",
        "涨跌幅",
        "-",
        "-",
    ]
    if len(last) < len(columns):
        # 兼容字段数不足的情况
        columns = columns[: len(last)]
    return dict(zip(columns, last))


def fetch_spot_em():
    """
    获取最新行情作为佐证（用 curl 调用东方财富单股行情接口），
    返回 dict 或 None。失败时静默跳过。
    """
    try:
        market_map = {"sh": 1, "sz": 0, "bj": 0}
        url = "https://push2.eastmoney.com/api/qt/stock/get"
        params = {
            "secid": f"{market_map[STOCK_MARKET]}.{STOCK_CODE}",
            # f43=最新价, f170=涨跌幅
            "fields": "f43,f170,f57,f58",
            "ut": "fa5fd1943c7b386f172d6893dbfba10b",
            "_": str(int(time.time() * 1000)),
        }
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
            "Referer": "https://quote.eastmoney.com/",
        }
        data = curl_get_json(url, params=params, headers=headers, timeout=15)
        if not data or not data.get("data"):
            return None
        d = data["data"]
        # 东方财富接口中价格字段为整数（需除以 100），涨跌幅也需除以 100
        price = d.get("f43")
        chg = d.get("f170")
        return {
            "最新价": (price / 100.0) if isinstance(price, (int, float)) else price,
            "涨跌幅": (chg / 100.0) if isinstance(chg, (int, float)) else chg,
            "代码": d.get("f57"),
            "名称": d.get("f58"),
        }
    except Exception as e:
        print(f"[WARN] 获取最新行情失败: {e}")
        return None


def build_state_from_row(row):
    """从资金流向 DataFrame 一行提取我们需要对比的状态字段。"""
    main_net = safe_float(row.get("主力净流入-净额"))
    super_large_net = safe_float(row.get("超大单净流入-净额"))
    large_net = safe_float(row.get("大单净流入-净额"))
    mid_net = safe_float(row.get("中单净流入-净额"))
    small_net = safe_float(row.get("小单净流入-净额"))
    trade_date = str(row.get("日期")).strip()

    signal = "买入" if main_net >= 0 else "卖出"

    return {
        "trade_date": trade_date,
        "main_net": main_net,
        "super_large_net": super_large_net,
        "large_net": large_net,
        "mid_net": mid_net,
        "small_net": small_net,
        "signal": signal,
    }


def state_changed(prev, curr):
    """判断状态是否发生关键变化。"""
    if not prev:
        return True
    # 不同交易日 = 有变化
    if prev.get("trade_date") != curr.get("trade_date"):
        return True
    # 关键数值有差异 = 有变化（容许极小浮点误差）
    eps = 1e-6
    keys = ["main_net", "super_large_net", "large_net", "mid_net", "small_net", "signal"]
    for k in keys:
        if k == "signal":
            if prev.get(k) != curr.get(k):
                return True
        else:
            if abs(safe_float(prev.get(k)) - safe_float(curr.get(k))) > eps:
                return True
    return False


def send_feishu_card(card):
    """发送飞书交互式消息卡片，失败重试 1 次。"""
    payload = {"msg_type": "interactive", "card": card}
    last_err = None
    for attempt in range(2):
        try:
            body = curl_post_json(
                FEISHU_WEBHOOK,
                payload,
                headers={"Content-Type": "application/json"},
                timeout=15,
            )
            if not body:
                last_err = "空响应"
            elif body.get("StatusCode", -1) == 0 or body.get("code", -1) == 0:
                return True, None
            elif "_raw" in body:
                # 非标准 JSON 响应，但 HTTP 成功
                return True, None
            else:
                msg = body.get("msg") or body.get("StatusMessage") or str(body)
                last_err = f"飞书返回非成功: {msg}"
        except Exception as e:
            last_err = f"请求异常: {e}"
        if attempt == 0 and last_err:
            print(f"[WARN] 第 1 次推送失败: {last_err}，准备重试 1 次")
    return False, last_err


def build_card(state, spot):
    """构建飞书交互式消息卡片。"""
    signal = state.get("signal", "未知")
    main_net = state.get("main_net", 0.0)
    # 买入用绿色，卖出用红色
    if signal == "买入":
        color = "green"
        signal_text = "主力买入"
    else:
        color = "red"
        signal_text = "主力卖出"

    title_date = state.get("trade_date", "")
    title = f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {title_date}"

    def fmt_line(name, val):
        v = safe_float(val)
        sign = "↑" if v >= 0 else "↓"
        return f"**{name}**: {sign}{fmt_amount(abs(v) if False else v)}"

    md_lines = [
        f"**交易日**: {title_date}",
        f"**主力净流入**: {fmt_amount(main_net)}  →  **{signal_text}**",
        fmt_line("超大单净流入", state.get("super_large_net")),
        fmt_line("大单净流入", state.get("large_net")),
        fmt_line("中单净流入", state.get("mid_net")),
        fmt_line("小单净流入", state.get("small_net")),
    ]

    # 加入最新行情佐证
    if spot:
        try:
            price = spot.get("最新价")
            chg = spot.get("涨跌幅")
            md_lines.append("")
            md_lines.append(
                f"**最新行情**: 价格 {price}  涨跌幅 {chg}%"
            )
        except Exception:
            pass

    md_lines.append("")
    md_lines.append(f"**结论**: {signal_text}（主力净流入{'为正' if main_net >= 0 else '为负'}）")

    card = {
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": color,
        },
        "elements": [
            {
                "tag": "div",
                "text": {"tag": "lark_md", "content": "\n".join(md_lines)},
            }
        ],
    }
    return card


def main():
    print(f"[INFO] 开始运行 洛阳钼业资金流向监控，时间: {datetime.now()}")
    # 1. 采集数据
    try:
        row = fetch_fund_flow()
    except Exception as e:
        print(f"[ERROR] 获取资金流向数据失败: {e}")
        traceback.print_exc()
        return

    if row is None:
        print("[INFO] 未获取到任何资金流向数据（可能非交易日或接口异常），静默跳过")
        return

    # 2. 提取状态
    curr = build_state_from_row(row)
    if not curr.get("trade_date") or curr.get("trade_date") in ("nan", "None", "NaT"):
        print("[INFO] 数据日期无效（可能非交易日），静默跳过")
        return

    # 判断当日是否有有效交易数据（主力净流入为 0 且小单也为 0 视为非交易日）
    main_net = curr.get("main_net", 0.0)
    super_large_net = curr.get("super_large_net", 0.0)
    large_net = curr.get("large_net", 0.0)
    mid_net = curr.get("mid_net", 0.0)
    small_net = curr.get("small_net", 0.0)

    # 全为 0 视为无交易数据
    all_zero = (
        abs(main_net) < 1e-6
        and abs(super_large_net) < 1e-6
        and abs(large_net) < 1e-6
        and abs(mid_net) < 1e-6
        and abs(small_net) < 1e-6
    )
    if all_zero:
        print(f"[INFO] 当日({curr.get('trade_date')})所有资金流向均为 0，视为非交易日，静默跳过")
        return

    # 3. 读取上次状态
    prev = load_state()
    print(f"[INFO] 上次状态: {prev}")
    print(f"[INFO] 本次状态: {curr}")

    # 4. 判断是否变化
    if not state_changed(prev, curr):
        print(
            f"[INFO] 同一交易日({curr.get('trade_date')})且关键数值未变化，静默跳过"
        )
        return

    # 5. 获取行情佐证
    spot = fetch_spot_em()

    # 6. 构建卡片并推送
    card = build_card(curr, spot)
    ok, err = send_feishu_card(card)
    if ok:
        print("[INFO] 飞书推送成功")
        # 7. 推送成功后保存状态
        save_state(curr)
        print("[INFO] 已更新状态文件")
        print(f"[INFO] 推送摘要: 交易日={curr.get('trade_date')} 主力净流入={fmt_amount(main_net)} 信号={curr.get('signal')}")
    else:
        print(f"[ERROR] 飞书推送最终失败: {err}")
        print("[INFO] 不更新状态文件，下次运行会重试推送")


if __name__ == "__main__":
    main()
