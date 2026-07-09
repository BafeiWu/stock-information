# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 资金流向信号监控脚本

功能：
1. 采集 603993 大单流向与主力买卖信号
   - 主数据源：AKShare ak.stock_individual_fund_flow（东方财富 push2his）
   - 兜底数据源：新浪 MoneyFlow 个股资金流排名 + 腾讯行情（当东方财富不可达时）
2. 与上次保存的状态对比，有变化才推送飞书机器人
3. 非交易日 / 数据无变化时静默跳过
"""

import json
import os
import sys
import datetime

import requests

try:
    import akshare as ak
except ImportError:
    print("[ERROR] 未安装 akshare，请先执行: pip install akshare")
    sys.exit(1)


# ============== 配置区 ==============
STOCK_CODE = "603993"
MARKET = "sh"
STOCK_NAME = "洛阳钼业"
SINA_SYMBOL = "sh603993"

STATE_FILE = "/workspace/luoyang_moly_state.json"

FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


# ============== 工具函数 ==============
def fmt_money(value):
    """金额格式化：元 / 万元 / 亿元"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "N/A"
    if abs(v) >= 1e8:
        return f"{v / 1e8:.2f} 亿元"
    if abs(v) >= 1e4:
        return f"{v / 1e4:.2f} 万元"
    return f"{v:.2f} 元"


def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[WARN] 读取状态文件失败: {e}，将视为无历史状态")
        return None


def save_state(state):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        print(f"[INFO] 状态已写入 {STATE_FILE}")
    except Exception as e:
        print(f"[ERROR] 写入状态文件失败: {e}")


def to_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ============== 交易日判断（腾讯行情） ==============
def check_trading_day_and_quote():
    """
    通过腾讯行情接口获取最新行情及报价时间。
    返回 (is_trading_day_today, spot_dict_or_None)
    腾讯返回字符串形如：v_sh603993="1~洛阳钼业~603993~17.19~17.53~...~20260709161448~..."
    其中第 30 字段为 yyyymmddhhmmss 的时间串。
    """
    url = f"https://qt.gtimg.cn/q={SINA_SYMBOL}"
    try:
        r = requests.get(
            url, headers={"User-Agent": UA, "Referer": "https://gu.qq.com/"},
            timeout=10,
        )
        if r.status_code != 200:
            print(f"[WARN] 腾讯行情 HTTP {r.status_code}")
            return None, None
        text = r.text.strip()
        # 解析 v_sh603993="...."
        if "=" in text:
            val = text.split("=", 1)[1].strip().strip('"')
        else:
            val = text.strip('"')
        parts = val.split("~")
        # 兜底定位时间字段：找形如 14 位数字的字段
        ts = None
        for p in parts:
            if p.isdigit() and len(p) == 14:
                ts = p
                break
        today_str = datetime.date.today().strftime("%Y-%m-%d")
        quote_date = None
        if ts:
            quote_date = f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}"
        is_today = (quote_date == today_str) if quote_date else False

        spot = None
        if len(parts) > 3:
            spot = {
                "price": to_float(parts[3]) if len(parts) > 3 else None,
                "prev_close": to_float(parts[4]) if len(parts) > 4 else None,
                "change_pct": to_float(parts[32]) if len(parts) > 32 else None,
            }
        return is_today, spot
    except Exception as e:
        print(f"[WARN] 获取腾讯行情失败: {e}")
        return None, None


# ============== 数据采集：东方财富（akshare，主数据源） ==============
def fetch_fund_flow_em():
    """
    使用 ak.stock_individual_fund_flow 获取大单流向（东方财富）。
    返回 dict 或 None。
    """
    try:
        df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
    except Exception as e:
        print(f"[WARN] ak.stock_individual_fund_flow 调用失败: {e}")
        return None

    if df is None or len(df) == 0:
        print("[WARN] 东方财富资金流向数据为空")
        return None

    # 列名兼容
    col_map = {}
    for c in df.columns:
        cl = c.lower()
        if c == "日期" or cl == "date" or cl == "trade_date":
            col_map["trade_date"] = c
        elif "主力净流入" in c and "净额" in c and "净占比" not in c:
            col_map["main_net"] = c
        elif "超大单" in c and "净额" in c:
            col_map["super_large_net"] = c
        elif "大单" in c and "超大单" not in c and "净额" in c:
            col_map["large_net"] = c
        elif "中单" in c and "净额" in c:
            col_map["medium_net"] = c
        elif "小单" in c and "净额" in c:
            col_map["small_net"] = c

    last = df.iloc[-1]

    def pick(key):
        col = col_map.get(key)
        if col is None:
            return None
        try:
            return last[col]
        except Exception:
            return None

    td_raw = pick("trade_date")
    if td_raw is None:
        print("[WARN] 东方财富数据未找到日期列")
        return None
    try:
        if hasattr(td_raw, "strftime"):
            trade_date = td_raw.strftime("%Y-%m-%d")
        else:
            ts = str(td_raw).strip()
            trade_date = f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}" if ts.isdigit() and len(ts) == 8 else ts[:10]
    except Exception:
        trade_date = str(td_raw)[:10]

    main_net = to_float(pick("main_net"))
    if main_net is None:
        print("[WARN] 东方财富主力净流入数据缺失")
        return None

    return {
        "source": "eastmoney",
        "trade_date": trade_date,
        "main_net": main_net,
        "super_large_net": to_float(pick("super_large_net")) or 0.0,
        "large_net": to_float(pick("large_net")) or 0.0,
        "medium_net": to_float(pick("medium_net")) or 0.0,
        "small_net": to_float(pick("small_net")) or 0.0,
        "main_in": None,
        "main_out": None,
        "total_net": None,
        "signal": "buy" if main_net >= 0 else "sell",
    }


# ============== 数据采集：新浪（兜底数据源） ==============
def fetch_fund_flow_sina():
    """
    新浪 MoneyFlow 个股资金流排名接口获取 603993 当日资金流向。
    接口：https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/MoneyFlow.ssl_bkzj_ssggzj
    字段说明：
      r0_in/r0_out/r0_net  -> 主力(超大单+大单) 买/卖/净
      inamount/outamount/netamount -> 总 买/卖/净
    返回 dict 或 None。
    """
    base = (
        "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
        "MoneyFlow.ssl_bkzj_ssggzj"
    )
    headers = {"User-Agent": UA, "Referer": "https://vip.stock.finance.sina.com.cn/"}

    # 取主力净额降序前 1000；若未命中再取升序前 1000（覆盖大额流出情形）
    for asc in ("0", "1"):
        params = {"page": "1", "num": "1000", "sort": "netamount", "asc": asc, "fenlei": "1"}
        try:
            r = requests.get(base, params=params, headers=headers, timeout=15)
        except Exception as e:
            print(f"[WARN] 新浪资金流向请求失败(asc={asc}): {e}")
            continue
        if r.status_code != 200:
            print(f"[WARN] 新浪 HTTP {r.status_code}")
            continue
        try:
            data = r.json()
        except Exception as e:
            print(f"[WARN] 新浪返回 JSON 解析失败: {e}")
            continue
        if not isinstance(data, list):
            print(f"[WARN] 新浪返回非列表: {str(data)[:200]}")
            continue
        for item in data:
            if item.get("symbol") == SINA_SYMBOL:
                main_net = to_float(item.get("r0_net")) or 0.0
                main_in = to_float(item.get("r0_in")) or 0.0
                main_out = to_float(item.get("r0_out")) or 0.0
                total_net = to_float(item.get("netamount")) or 0.0
                total_in = to_float(item.get("inamount")) or 0.0
                total_out = to_float(item.get("outamount")) or 0.0
                retail_net = total_net - main_net  # 散户(中单+小单)净流入
                today_str = datetime.date.today().strftime("%Y-%m-%d")
                return {
                    "source": "sina",
                    "trade_date": today_str,
                    "main_net": main_net,
                    # 新浪不单独提供超大单/大单/中单/小单，统一置 0 并在消息中说明
                    "super_large_net": 0.0,
                    "large_net": 0.0,
                    "medium_net": 0.0,
                    "small_net": 0.0,
                    "main_in": main_in,
                    "main_out": main_out,
                    "total_net": total_net,
                    "total_in": total_in,
                    "total_out": total_out,
                    "retail_net": retail_net,
                    "signal": "buy" if main_net >= 0 else "sell",
                }
        print(f"[INFO] 新浪 asc={asc} 前1000未命中 603993，继续")
    print("[WARN] 新浪资金流向未找到 603993")
    return None


# ============== 状态对比 ==============
def has_change(new_state, old_state):
    if old_state is None:
        print("[INFO] 无历史状态，视为有变化")
        return True
    if new_state["trade_date"] != old_state.get("trade_date"):
        print(f"[INFO] 交易日变化 {old_state.get('trade_date')} -> {new_state['trade_date']}，视为有变化")
        return True
    # 同一交易日：比较主力净流入、信号方向；超大单/大单仅在 eastmoney 源下比较
    for f in ["main_net", "signal"]:
        nv = new_state.get(f)
        ov = old_state.get(f)
        if isinstance(nv, float) and isinstance(ov, (int, float)):
            if abs(nv - float(ov)) > 1e-6:
                print(f"[INFO] 字段 {f} 变化: {ov} -> {nv}")
                return True
        elif nv != ov:
            print(f"[INFO] 字段 {f} 变化: {ov} -> {nv}")
            return True
    # 当数据源为 eastmoney 时，额外比较超大单/大单
    if new_state.get("source") == "eastmoney" and old_state.get("source") == "eastmoney":
        for f in ["super_large_net", "large_net"]:
            nv = new_state.get(f)
            ov = old_state.get(f)
            if isinstance(nv, float) and isinstance(ov, (int, float)):
                if abs(nv - float(ov)) > 1e-6:
                    print(f"[INFO] 字段 {f} 变化: {ov} -> {nv}")
                    return True
    print("[INFO] 同一交易日且关键数值未变化，静默跳过")
    return False


# ============== 飞书推送 ==============
def build_card(data, spot):
    trade_date = data["trade_date"]
    signal = data["signal"]
    main_net = data["main_net"]
    source = data.get("source", "unknown")

    if signal == "buy":
        signal_text, signal_color = "主力买入", "green"
    else:
        signal_text, signal_color = "主力卖出", "red"

    main_dir = "净流入" if main_net >= 0 else "净流出"

    lines = []
    lines.append(f"**{STOCK_NAME}({STOCK_CODE})**  交易日：{trade_date}")
    if spot and spot.get("price"):
        cp = spot.get("change_pct")
        cp_str = f"{cp}%" if cp is not None else "N/A"
        lines.append(f"最新价：{spot['price']} 元  涨跌幅：{cp_str}")
    lines.append("---")

    if source == "eastmoney":
        lines.append(f"**主力净流入**：{fmt_money(main_net)}（{main_dir}）")
        lines.append(f"超大单净流入：{fmt_money(data['super_large_net'])}")
        lines.append(f"大单净流入：{fmt_money(data['large_net'])}")
        lines.append(f"中单净流入：{fmt_money(data['medium_net'])}")
        lines.append(f"小单净流入：{fmt_money(data['small_net'])}")
    else:
        # 新浪源：主力=超大单+大单合并，散户=中单+小单合并
        lines.append(f"**主力净流入**(超大单+大单)：{fmt_money(main_net)}（{main_dir}）")
        lines.append(f"主力流入：{fmt_money(data.get('main_in'))}  主力流出：{fmt_money(data.get('main_out'))}")
        lines.append(f"散户净流入(中单+小单)：{fmt_money(data.get('retail_net'))}")
        lines.append(f"总净流入：{fmt_money(data.get('total_net'))}")
        lines.append(f"_注：东方财富接口当前不可达，采用新浪数据源，超大单/大单未单独拆分_")

    lines.append("---")
    lines.append(f"**主力信号结论**：<font color='{signal_color}'>{signal_text}</font>")
    lines.append(f"_数据源：{source}_")

    content = "\n".join(lines)
    card = {
        "header": {
            "title": {
                "tag": "plain_text",
                "content": f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {trade_date}",
            },
            "template": signal_color,
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": content}},
        ],
    }
    return {"msg_type": "interactive", "card": card}


def push_feishu(payload, retry=1):
    for attempt in range(retry + 1):
        try:
            resp = requests.post(
                FEISHU_WEBHOOK,
                headers={"Content-Type": "application/json"},
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                timeout=10,
            )
            if resp.status_code == 200:
                rj = resp.json()
                if rj.get("code", 0) == 0 or rj.get("StatusCode", 0) == 0:
                    print(f"[INFO] 飞书推送成功: {rj}")
                    return True
                print(f"[WARN] 飞书返回非0: {rj}")
            else:
                print(f"[WARN] 飞书 HTTP {resp.status_code}: {resp.text}")
        except Exception as e:
            print(f"[ERROR] 飞书推送异常(第{attempt+1}次): {e}")
        if attempt < retry:
            print("[INFO] 重试一次...")
    return False


# ============== 主流程 ==============
def main():
    print(f"===== 洛阳钼业资金流向监控 开始 {datetime.datetime.now()} =====")

    # 1. 交易日判断（腾讯行情）
    is_today, spot = check_trading_day_and_quote()
    today_str = datetime.date.today().strftime("%Y-%m-%d")
    if is_today is False:
        print(f"[INFO] 最新行情日期非今日({today_str})，疑似非交易日，静默跳过")
        print("[RESULT] 本次运行：跳过（非交易日/当日无新交易数据）")
        return
    if is_today is None:
        print("[WARN] 无法确认交易日，继续尝试采集资金流向")

    # 2. 采集资金流向：先东方财富(akshare)，失败则新浪兜底
    data = fetch_fund_flow_em()
    if data is None:
        print("[INFO] 东方财富数据源不可用，切换新浪兜底数据源")
        data = fetch_fund_flow_sina()

    if data is None:
        print("[RESULT] 本次运行：跳过（资金流向采集失败）")
        return

    # 3. 交易日二次校验（东方财富返回的 trade_date 可能滞后）
    if data["trade_date"] != today_str and data.get("source") == "eastmoney":
        print(f"[INFO] 东方财富最新交易日={data['trade_date']}，今日={today_str}，静默跳过")
        print("[RESULT] 本次运行：跳过（非交易日/当日数据尚未更新）")
        return

    # 4. 状态对比
    old_state = load_state()
    if not has_change(data, old_state):
        print("[RESULT] 本次运行：跳过（同交易日且关键数值未变化）")
        return

    # 5. 推送飞书
    payload = build_card(data, spot)
    ok = push_feishu(payload, retry=1)

    if ok:
        save_state(data)
        print(
            f"[RESULT] 本次运行：已推送 | 源={data.get('source')} 交易日={data['trade_date']} "
            f"主力净流入={fmt_money(data['main_net'])} 信号={data['signal']}"
        )
    else:
        print("[RESULT] 本次运行：推送失败，不更新状态文件")

    print(f"===== 结束 {datetime.datetime.now()} =====")


if __name__ == "__main__":
    main()
