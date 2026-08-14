# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向 & 主力买卖信号监控
- 交易日收盘后采集资金流向（主力/超大单/大单/中单/小单净流入）
- 与上次状态对比，有变化才推送到飞书机器人
- 非交易日 / 无变化则静默跳过

数据源策略（自动降级）：
  1) 主：AKShare ak.stock_individual_fund_flow(stock="603993", market="sh")
        —— 东方财富 push2his，提供标准五级资金流 + 历史交易日
  2) 备：新浪 money.finance.sina.com.cn MoneyFlow.ssi_ssfx_flzjtj (个股分类资金统计)
        —— 当东方财富不可达时启用，提供 r0=超大单/r1=大单/r2=中单/r3=小单 实时资金流，
           配合 hq.sinajs.cn 取交易日与最新价。主力净流入 = 超大单+大单 (与东方财富口径一致)
"""
import json
import os
import datetime
import traceback

import requests

# ---------------- 配置 ----------------
STOCK_CODE = "603993"
STOCK_MARKET = "sh"
STOCK_NAME = "洛阳钼业"
SINA_SYMBOL = "sh603993"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"
TAG = "[洛阳钼业监控]"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


def log(msg):
    print(f"{TAG} {msg}", flush=True)


# ---------------- 状态读写 ----------------
def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log(f"读取状态文件失败(视为无状态): {e}")
        return None


def save_state(state):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        log(f"状态已写入 {STATE_FILE}")
    except Exception as e:
        log(f"写入状态文件失败: {e}")


# ---------------- 工具 ----------------
def to_float(v):
    if v is None:
        return None
    try:
        return float(v)
    except Exception:
        return None


def fmt_money(v):
    """金额(元) -> 亿元/万元"""
    if v is None:
        return "N/A"
    sign = "-" if v < 0 else ""
    a = abs(v)
    if a >= 1e8:
        return f"{sign}{a/1e8:.4f} 亿元"
    if a >= 1e4:
        return f"{sign}{a/1e4:.2f} 万元"
    return f"{sign}{a:.2f} 元"


def is_weekend():
    return datetime.date.today().weekday() >= 5  # 5=周六 6=周日


# ---------------- 数据采集：主 AKShare(东方财富) ----------------
def fetch_via_akshare():
    """返回 record dict 或 None。record 统一字段：
    trade_date, main_net, xl_net, l_net, m_net, s_net, close, pct, signal, source"""
    import akshare as ak
    df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=STOCK_MARKET)
    if df is None or len(df) == 0:
        return None
    cols = list(df.columns)

    def find(keywords):
        for c in cols:
            if all(k in str(c) for k in keywords):
                return c
        return None

    c_date = find(["日期"])
    c_main = find(["主力", "净额"])
    c_xl = find(["超大单", "净额"])
    c_l = find(["大单", "净额"])
    c_m = find(["中单", "净额"])
    c_s = find(["小单", "净额"])
    c_close = find(["收盘"])
    c_pct = find(["涨跌幅"])

    latest = df.iloc[-1]
    trade_date = str(latest[c_date]) if c_date else None
    if trade_date:
        try:
            trade_date = datetime.datetime.strptime(trade_date[:10], "%Y-%m-%d").strftime("%Y-%m-%d")
        except Exception:
            pass

    main_net = to_float(latest[c_main]) if c_main else None
    record = {
        "trade_date": trade_date,
        "main_net": main_net,
        "xl_net": to_float(latest[c_xl]) if c_xl else None,
        "l_net": to_float(latest[c_l]) if c_l else None,
        "m_net": to_float(latest[c_m]) if c_m else None,
        "s_net": to_float(latest[c_s]) if c_s else None,
        "close": to_float(latest[c_close]) if c_close else None,
        "pct": to_float(latest[c_pct]) if c_pct else None,
        "source": "AKShare-东方财富",
    }
    record["signal"] = "买入" if (record["main_net"] or 0) > 0 else "卖出"
    return record


# ---------------- 数据采集：备 新浪 ----------------
def _sina_hq():
    """新浪行情: 返回 dict(name,price,prevclose,pct,trade_date) 或 None"""
    try:
        r = requests.get(f"https://hq.sinajs.cn/list={SINA_SYMBOL}",
                         headers={"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"},
                         timeout=12)
        r.encoding = "gbk"
        line = r.text
        if "=" not in line:
            return None
        body = line.split('="', 1)[1].rstrip('";\n ')
        if not body:
            return None
        f = body.split(",")
        # 0名称 1今开 2昨收 3现价 4最高 5最低 ... 30日期 31时间
        if len(f) < 32:
            return None
        price = to_float(f[3])
        prev = to_float(f[2])
        pct = round((price - prev) / prev * 100, 4) if (price and prev) else None
        return {
            "name": f[0],
            "price": price,
            "prevclose": prev,
            "pct": pct,
            "trade_date": f[30],
            "time": f[31] if len(f) > 31 else "",
        }
    except Exception as e:
        log(f"新浪行情获取失败: {e}")
        return None


def fetch_via_sina():
    """新浪资金流(个股分类资金统计) + 行情。r0=超大单 r1=大单 r2=中单 r3=小单；
    主力净流入 = 超大单+大单 (与东方财富口径一致)"""
    hq = _sina_hq()
    if not hq:
        return None
    # 资金流明细
    url = ("https://money.finance.sina.com.cn/quotes_service/api/"
           "jsonp_v2.php/cb/MoneyFlow.ssi_ssfx_flzjtj")
    r = requests.get(url, headers={"User-Agent": UA,
                                   "Referer": "https://vip.stock.finance.sina.com.cn/moneyflow/"},
                     params={"daima": SINA_SYMBOL}, timeout=12)
    # 解析 jsonp: cb({...})
    text = r.text
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end < 0:
        return None
    data = json.loads(text[start:end + 1])

    def net(key_in, key_out):
        a = to_float(data.get(key_in))
        b = to_float(data.get(key_out))
        if a is None or b is None:
            return None
        return a - b

    xl_net = net("r0_in", "r0_out")  # 超大单
    l_net = net("r1_in", "r1_out")   # 大单
    m_net = net("r2_in", "r2_out")   # 中单
    s_net = net("r3_in", "r3_out")   # 小单
    # 主力净流入 = 超大单 + 大单
    parts = [v for v in (xl_net, l_net) if v is not None]
    main_net = sum(parts) if parts else None

    record = {
        "trade_date": hq["trade_date"],
        "main_net": main_net,
        "xl_net": xl_net,
        "l_net": l_net,
        "m_net": m_net,
        "s_net": s_net,
        "close": hq["price"],
        "pct": hq["pct"],
        "source": "新浪财经(东方财富不可达降级)",
    }
    record["signal"] = "买入" if (record["main_net"] or 0) > 0 else "卖出"
    return record


def fetch_record():
    """主备降级采集，返回 record 或 None"""
    # 主：AKShare 东方财富
    try:
        rec = fetch_via_akshare()
        if rec:
            log(f"AKShare(东方财富)采集成功: {rec['trade_date']} 主力净流入={rec['main_net']}")
            return rec
        log("AKShare(东方财富)返回空")
    except Exception as e:
        log(f"AKShare(东方财富)采集异常，尝试新浪降级: {type(e).__name__}: {str(e)[:160]}")
    # 备：新浪
    try:
        rec = fetch_via_sina()
        if rec:
            log(f"新浪采集成功: {rec['trade_date']} 主力净流入={rec['main_net']}")
            return rec
        log("新浪采集返回空")
    except Exception as e:
        log(f"新浪采集异常: {type(e).__name__}: {str(e)[:200]}")
        traceback.print_exc()
    return None


# ---------------- 变化判断 ----------------
def has_change(new_state, old_state):
    if old_state is None:
        return True  # 首次运行
    keys = ["trade_date", "main_net", "xl_net", "l_net", "m_net", "s_net", "signal"]
    for k in keys:
        nv, ov = new_state.get(k), old_state.get(k)
        if isinstance(nv, (int, float)) and isinstance(ov, (int, float)):
            if abs(nv - ov) > 1e-2:
                return True
        elif nv != ov:
            return True
    return False


# ---------------- 飞书卡片 ----------------
def build_card(record):
    signal = record.get("signal", "未知")
    main_net = record.get("main_net")
    if signal == "买入":
        emoji, color, conclusion = "🟢", "green", "主力买入"
    elif signal == "卖出":
        emoji, color, conclusion = "🔴", "red", "主力卖出"
    else:
        emoji, color, conclusion = "⚪", "grey", "信号不明"

    trade_date = record.get("trade_date", "未知日期")
    src = record.get("source", "")

    lines = [
        f"**主力净流入：** {fmt_money(main_net)}  {emoji} **{signal}信号**",
        "",
        "**分项资金流向：**",
        f"- 超大单净流入：{fmt_money(record.get('xl_net'))}",
        f"- 大单净流入：{fmt_money(record.get('l_net'))}",
        f"- 中单净流入：{fmt_money(record.get('m_net'))}",
        f"- 小单净流入：{fmt_money(record.get('s_net'))}",
    ]
    if record.get("close") is not None:
        lines.append(f"- 收盘价：{record['close']}")
    if record.get("pct") is not None:
        lines.append(f"- 涨跌幅：{record['pct']}%")
    lines += ["", f"**主力信号结论：{emoji} {conclusion}**"]

    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text",
                      "content": f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {trade_date}"},
            "template": color,
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}},
            {"tag": "hr"},
            {"tag": "note", "elements": [{"tag": "plain_text",
                "content": f"数据来源：{src} | 采集时间：{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"}]},
        ],
    }
    return {"msg_type": "interactive", "card": card}


def push_feishu(payload, retry=1):
    last_err = None
    for attempt in range(retry + 1):
        try:
            resp = requests.post(FEISHU_WEBHOOK, json=payload, timeout=15,
                                 headers={"Content-Type": "application/json"})
            rj = resp.json()
            if resp.status_code == 200 and rj.get("code", 0) == 0:
                log("飞书推送成功")
                return True
            last_err = f"HTTP {resp.status_code} | {rj}"
            log(f"飞书推送失败(第{attempt+1}次): {last_err}")
        except Exception as e:
            last_err = str(e)
            log(f"飞书推送异常(第{attempt+1}次): {e}")
    log(f"飞书推送最终失败: {last_err}")
    return False


# ---------------- 主流程 ----------------
def main():
    log(f"开始运行，当前时间: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

    if is_weekend():
        log("今日为周末(非交易日)，静默跳过")
        print("RESULT: SKIP (周末非交易日)")
        return

    record = fetch_record()
    if record is None:
        log("所有数据源均不可用，静默跳过")
        print("RESULT: SKIP (数据源不可用)")
        return

    trade_date = record.get("trade_date")
    today_str = datetime.date.today().strftime("%Y-%m-%d")
    # 非交易日：接口最新交易日不是今天 -> 节假日，静默跳过
    if trade_date and trade_date != today_str:
        log(f"接口最新交易日为 {trade_date}，非今日({today_str})，可能为节假日，静默跳过")
        print(f"RESULT: SKIP (今日无新交易数据，最新交易日={trade_date})")
        return

    log(f"交易日 {trade_date} 数据: 主力净流入={fmt_money(record.get('main_net'))} "
        f"信号={record.get('signal')} 来源={record.get('source')}")

    old_state = load_state()
    if not has_change(record, old_state):
        log(f"与上次状态一致(同一交易日 {trade_date} 且关键数值未变化)，静默跳过")
        print("RESULT: SKIP (无变化)")
        return

    log("检测到变化（或首次运行），准备推送飞书")
    ok = push_feishu(build_card(record), retry=1)
    if ok:
        save_state(record)
        print(f"RESULT: PUSHED (交易日={trade_date}, 主力信号={record.get('signal')}, "
              f"主力净流入={fmt_money(record.get('main_net'))}, 来源={record.get('source')})")
    else:
        print("RESULT: PUSH_FAILED (飞书推送失败，状态未更新)")


if __name__ == "__main__":
    main()
