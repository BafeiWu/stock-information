# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号监控
- 每个交易日收盘后采集资金流向数据
- 与上次状态对比，有变化才推送飞书
- 非交易日或无变化则静默跳过
"""
import json
import os
import sys
import traceback
from datetime import datetime

import requests

# 沙箱代理对标准 requests 的 CONNECT 处理存在兼容性问题（ProxyError），
# 但 curl_cffi（impersonate=chrome）可通过同一代理正常访问。
# 因此在导入 akshare 前，用 curl_cffi 替换 requests.get / requests.post，
# 使 akshare 内部的 requests.get 调用也能走通代理。
try:
    from curl_cffi import requests as _creq

    _ORIG_REQUESTS_GET = requests.get
    _ORIG_REQUESTS_POST = requests.post

    class _RespCompat:
        """轻量包装，确保返回对象兼容 requests 接口（status_code/text/json/headers/content）。"""

        def __init__(self, r):
            self._r = r
            self.status_code = r.status_code
            self.text = r.text
            self.content = r.content
            self.headers = r.headers
            self.url = r.url
            self.encoding = r.encoding

        def json(self, *a, **k):
            return self._r.json(*a, **k)

        def close(self):
            try:
                self._r.close()
            except Exception:
                pass

    def _patched_get(url, params=None, headers=None, timeout=None, **kwargs):
        # 透传未知参数，忽略 verify 等不兼容项
        kwargs.pop("verify", None)
        kwargs.pop("stream", None)
        r = _creq.get(
            url,
            params=params,
            headers=headers,
            timeout=timeout if timeout else 20,
            impersonate="chrome",
            **{k: v for k, v in kwargs.items() if k in ("allow_redirects",)},
        )
        return _RespCompat(r)

    def _patched_post(url, json=None, headers=None, timeout=None, **kwargs):
        kwargs.pop("verify", None)
        kwargs.pop("stream", None)
        r = _creq.post(
            url,
            json=json,
            headers=headers,
            timeout=timeout if timeout else 20,
            impersonate="chrome",
            **{k: v for k, v in kwargs.items() if k in ("allow_redirects",)},
        )
        return _RespCompat(r)

    requests.get = _patched_get
    requests.post = _patched_post
    print("[INFO] 已用 curl_cffi 替换 requests.get / requests.post（绕过代理兼容问题）")
except Exception as e:
    print(f"[WARN] curl_cffi 替换失败，将使用原生 requests: {e}")

# AKShare 在导入时即可能抛错，单独 try
try:
    import akshare as ak
except Exception as e:
    print(f"[ERROR] AKShare 导入失败: {e}")
    traceback.print_exc()
    sys.exit(1)

# ======================== 配置 ========================
STOCK_CODE = "603993"
STOCK_MARKET = "sh"
STOCK_NAME = "洛阳钼业"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"
HTTP_TIMEOUT = 15

# 关键字段（用于判断是否变化）
KEY_FIELDS = ["trade_date", "main_net", "super_large_net", "large_net", "signal"]


# ======================== 工具函数 ========================
def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[WARN] 读取状态文件失败，将以空状态处理: {e}")
        return None


def save_state(state):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[ERROR] 写入状态文件失败: {e}")


def fmt_money(val):
    """金额（元）格式化为带单位的可读字符串"""
    try:
        v = float(val)
    except (TypeError, ValueError):
        return "N/A"
    if abs(v) >= 1e8:
        return f"{v / 1e8:.4f} 亿元"
    if abs(v) >= 1e4:
        return f"{v / 1e4:.4f} 万元"
    return f"{v:.2f} 元"


def fetch_fund_flow(retries=3, delay=5):
    """获取个股资金流向（东财接口），返回最新一行 dict。
    带重试：东财接口偶发连接中断，重试可提升成功率。
    """
    last_err = None
    for attempt in range(retries):
        try:
            df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=STOCK_MARKET)
            if df is None or len(df) == 0:
                return None
            # 取最新一行
            latest = df.iloc[-1].to_dict()
            return latest
        except Exception as e:
            last_err = e
            print(f"[WARN] 资金流向采集第 {attempt + 1}/{retries} 次失败: {e}")
            if attempt < retries - 1:
                import time as _t

                _t.sleep(delay)
    raise last_err if last_err else RuntimeError("采集资金流向失败（未知原因）")


def fetch_spot():
    """获取最新行情作为佐证"""
    try:
        df = ak.stock_zh_a_spot_em()
        if df is None or len(df) == 0:
            return None
        row = df[df["代码"] == STOCK_CODE]
        if len(row) == 0:
            return None
        return row.iloc[0].to_dict()
    except Exception as e:
        print(f"[WARN] 行情接口异常（忽略，仅佐证）: {e}")
        return None


def build_state_from_row(row):
    """从资金流向数据行构建状态对象"""
    # ak.stock_individual_fund_flow 列名约定（不同版本可能略有差异，做兼容）
    # 常见列：日期、收盘价、涨跌幅、主力净流入-净额/净占比、超大单净流入-净额/净占比、
    #         大单净流入-净额/净占比、中单净流入-净额/净占比、小单净流入-净额/净占比
    def pick(candidates, default=None):
        for c in candidates:
            if c in row:
                return row[c]
        return default

    trade_date_raw = pick(["日期", "date", "交易日"], "")
    trade_date = str(trade_date_raw).split(" ")[0] if trade_date_raw != "" else ""

    main_net = pick(["主力净流入-净额", "主力净流入", "main_net"], 0)
    super_large_net = pick(["超大单净流入-净额", "超大单净流入", "super_large_net"], 0)
    large_net = pick(["大单净流入-净额", "大单净流入", "large_net"], 0)
    mid_net = pick(["中单净流入-净额", "中单净流入", "mid_net"], 0)
    small_net = pick(["小单净流入-净额", "小单净流入", "small_net"], 0)

    try:
        main_net_f = float(main_net)
    except (TypeError, ValueError):
        main_net_f = 0.0

    signal = "buy" if main_net_f > 0 else ("sell" if main_net_f < 0 else "neutral")

    return {
        "trade_date": trade_date,
        "main_net": float(main_net) if main_net is not None else 0.0,
        "super_large_net": float(super_large_net) if super_large_net is not None else 0.0,
        "large_net": float(large_net) if large_net is not None else 0.0,
        "mid_net": float(mid_net) if mid_net is not None else 0.0,
        "small_net": float(small_net) if small_net is not None else 0.0,
        "signal": signal,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def is_trading_day_today(latest_trade_date):
    """简单判断：若数据最新交易日等于今天的日期，则视为有当日交易数据。
    更严格的市场节假日判断依赖交易日历，这里通过对比今日日期即可覆盖大部分场景。
    非交易日（周末/节假日）akshare 通常返回的"最新"行仍为上一个交易日。
    """
    today = datetime.now().strftime("%Y-%m-%d")
    if not latest_trade_date:
        return False
    # 仅当最新交易日 == 今天才认定为当日有新数据
    return latest_trade_date == today


def state_changed(prev, curr):
    """对比关键状态字段"""
    if prev is None:
        return True
    for k in KEY_FIELDS:
        if prev.get(k) != curr.get(k):
            return True
    return False


# ======================== 飞书推送 ========================
def build_card(curr, spot=None):
    signal = curr.get("signal", "neutral")
    if signal == "buy":
        signal_text = "主力买入"
        theme = "green"
        main_color = "green"
    elif signal == "sell":
        signal_text = "主力卖出"
        theme = "red"
        main_color = "red"
    else:
        signal_text = "主力持平"
        theme = "blue"
        main_color = "blue"

    color_tag = {
        "green": "**<font color='green'>买入</font>**",
        "red": "**<font color='red'>卖出</font>**",
        "blue": "**<font color='blue'>持平</font>**",
    }[main_color]

    trade_date = curr.get("trade_date", "N/A")
    title = f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {trade_date}"

    lines = [
        f"**交易日期**：{trade_date}",
        f"**主力净流入**：{fmt_money(curr.get('main_net'))}  方向：{color_tag}",
        f"**超大单净流入**：{fmt_money(curr.get('super_large_net'))}",
        f"**大单净流入**：{fmt_money(curr.get('large_net'))}",
        f"**中单净流入**：{fmt_money(curr.get('mid_net'))}",
        f"**小单净流入**：{fmt_money(curr.get('small_net'))}",
        f"**主力信号结论**：{signal_text}",
    ]

    if spot:
        price = spot.get("最新价")
        pct = spot.get("涨跌幅")
        lines.append(f"**最新价**：{price}  涨跌幅：{pct}%")

    content = "\n".join(lines)

    card = {
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": theme,
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": content}},
            {"tag": "hr"},
            {
                "tag": "note",
                "elements": [
                    {
                        "tag": "plain_text",
                        "content": f"数据来源：AKShare | 更新时间：{curr.get('updated_at','')}",
                    }
                ],
            },
        ],
    }
    return {"msg_type": "interactive", "card": card}


def push_feishu(payload, retry=1):
    """推送飞书消息，失败重试 1 次"""
    last_err = None
    for attempt in range(retry + 1):
        try:
            resp = requests.post(
                FEISHU_WEBHOOK,
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=HTTP_TIMEOUT,
            )
            if resp.status_code == 200:
                try:
                    data = resp.json()
                except Exception:
                    data = {}
                if data.get("code", 0) == 0 or data.get("StatusCode", 0) == 0:
                    return True, None
                return False, f"飞书返回非0: {data}"
            return False, f"HTTP {resp.status_code}: {resp.text[:200]}"
        except Exception as e:
            last_err = str(e)
            print(f"[WARN] 飞书推送第 {attempt + 1} 次失败: {e}")
    return False, last_err


# ======================== 主流程 ========================
def main():
    print(f"==== 洛阳钼业资金流向监控 启动 {datetime.now()} ====")

    # 1. 采集数据
    try:
        row = fetch_fund_flow()
    except Exception as e:
        print(f"[ERROR] 采集资金流向失败: {e}")
        traceback.print_exc()
        print("本次运行结束（采集异常，未推送，未更新状态）")
        return

    if not row:
        print("未获取到资金流向数据，本次运行结束（未推送，未更新状态）")
        return

    print(f"最新数据行: {row}")

    curr = build_state_from_row(row)
    print(f"解析后状态: {curr}")

    # 2. 非交易日判断：若数据最新交易日不是今天，视为非交易日，静默跳过
    if not is_trading_day_today(curr.get("trade_date", "")):
        print(
            f"非交易日或当日尚无新交易数据（最新交易日={curr.get('trade_date')}，今日={datetime.now().strftime('%Y-%m-%d')}），静默跳过。"
        )
        return

    # 3. 状态对比
    prev = load_state()
    if not state_changed(prev, curr):
        print("与上次状态一致（同一交易日且关键数值未变化），静默跳过，不推送。")
        return

    print("检测到状态变化（或首次运行），准备推送飞书...")
    print(f"上次状态: {prev}")
    print(f"本次状态: {curr}")

    # 4. 行情佐证（可选，失败不影响推送）
    spot = fetch_spot()

    # 5. 构建消息卡片并推送（失败重试 1 次）
    payload = build_card(curr, spot)
    ok, err = push_feishu(payload, retry=1)
    if ok:
        print("[OK] 飞书推送成功")
        # 6. 推送成功后才更新状态文件
        save_state(curr)
        print("状态已写入: " + STATE_FILE)
    else:
        print(f"[FAIL] 飞书推送失败（已重试）: {err}")
        # 推送失败不更新状态，下次仍会重试
        return

    # 7. 简要输出本次运行结果
    print("\n==== 本次运行结果 ====")
    print(f"交易日期: {curr.get('trade_date')}")
    print(f"主力净流入: {fmt_money(curr.get('main_net'))}  信号: {curr.get('signal')}")
    print(f"超大单: {fmt_money(curr.get('super_large_net'))}  大单: {fmt_money(curr.get('large_net'))}")
    print(f"中单: {fmt_money(curr.get('mid_net'))}  小单: {fmt_money(curr.get('small_net'))}")
    print("推送结果: 成功")


if __name__ == "__main__":
    main()
