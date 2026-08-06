#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 资金流向信号监控 -> 飞书机器人推送

流程:
1. 交易日收盘后采集大单/主力资金流向数据。
2. 与本地状态文件对比, 仅在"新交易日"或"关键数值发生变化"时推送到飞书。
3. 非交易日 / 未收盘 / 同一交易日且数值未变化 -> 静默跳过, 不推送, 不更新状态。

数据源策略 (优先级):
  - 主: AKShare ak.stock_individual_fund_flow(stock="603993", market="sh")  -> 东方财富
        (通过 curl_cffi 模拟浏览器指纹, 绕过部分网络环境对 requests 的 TLS 拦截)
  - 备: 新浪财经 MoneyFlow.ssi_ssfx_flzjtj  -> 提供当日 特大单/大单/中单/散单 四档净流入
        当东方财富 push2 接口被网络代理阻断时自动回退。
  - 行情/交易日确认: 腾讯 qt.gtimg.cn 实时报价 (含日期+时间戳, 用于判定交易日与是否收盘)。

档位映射 (新浪 -> 东方财富口径, 主力=超大单+大单):
  超大单净流入 = 特大单(r0_in - r0_out)
  大单净流入   = 大单  (r1_in - r1_out)
  中单净流入   = 中单  (r2_in - r2_out)
  小单净流入   = 散单  (r3_in - r3_out)
  主力净流入   = 超大单净 + 大单净
"""

import datetime
import json
import time

import requests

try:
    import akshare as ak
except Exception:  # akshare 未安装时也能跑(走新浪回退)
    ak = None

# ===================== 配置 =====================
STOCK_CODE = "603993"
MARKET = "sh"
TENCENT_SYMBOL = "sh603993"
SINA_SYMBOL = "sh603993"
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"
TZ_SH = datetime.timezone(datetime.timedelta(hours=8))  # Asia/Shanghai
MARKET_CLOSE_HHMM = "1500"  # 沪市收盘 15:00, 早于此时视为未收盘

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


# ===================== 工具函数 =====================
def now_sh():
    return datetime.datetime.now(TZ_SH)


def today_sh_str(fmt="%Y%m%d"):
    return now_sh().strftime(fmt)


def http_get(url, params=None, headers=None, timeout=20, tries=3):
    """双策略 GET: 先 requests, 失败再用 curl_cffi 模拟浏览器指纹重试。"""
    headers = headers or {"User-Agent": UA}
    last_err = None
    for _ in range(tries):
        try:
            r = requests.get(url, params=params, headers=headers, timeout=timeout)
            if r.status_code == 200 and r.text:
                return r
        except Exception as e:
            last_err = e
        try:
            from curl_cffi import requests as cf
            r = cf.get(url, params=params, headers=headers, impersonate="chrome", timeout=timeout)
            if r.status_code == 200 and r.text:
                return r
        except Exception as e:
            last_err = e
        time.sleep(1.0)
    raise last_err if last_err else RuntimeError("http_get failed: " + url)


def fmt_wan(yuan):
    """元 -> 万元, 带正负号与千分位, 保留2位小数。"""
    wan = yuan / 1e4
    return "%s%s 万元" % ("+" if wan >= 0 else "-", format(abs(wan), ",.2f"))


def fmt_yi(yuan):
    """元 -> 亿元, 带正负号, 保留4位小数。"""
    yi = yuan / 1e8
    return "%s%.4f 亿元" % ("+" if yi >= 0 else "-", abs(yi))


# ===================== 腾讯行情: 确认交易日 + 收盘 =====================
def fetch_tencent_quote():
    r = http_get("https://qt.gtimg.cn/q=" + TENCENT_SYMBOL,
                 headers={"User-Agent": UA, "Referer": "https://gu.qq.com/"}, timeout=12, tries=4)
    txt = r.text.strip()
    parts = txt.split('"')
    if len(parts) < 2:
        return None
    return parts[1].split("~")


def parse_tencent(fields):
    if not fields:
        return None
    idx = None
    for i, f in enumerate(fields):
        if len(f) == 14 and f.isdigit():  # YYYYMMDDHHMMSS
            idx = i
            break
    if idx is None:
        return None
    try:
        return {
            "name": fields[1] if len(fields) > 1 else "",
            "date": fields[idx][:8],          # YYYYMMDD
            "time": fields[idx][8:12],        # HHMM
            "close": float(fields[3]) if len(fields) > 3 and fields[3] else 0.0,
            "prevclose": float(fields[4]) if len(fields) > 4 and fields[4] else 0.0,
            "pct": float(fields[idx + 2]) if len(fields) > idx + 2 and fields[idx + 2] else 0.0,
        }
    except (ValueError, IndexError):
        return None


# ===================== 东方财富 (AKShare, 主源) =====================
def try_eastmoney_akshare():
    """尝试 ak.stock_individual_fund_flow。对 eastmoney 请求用 curl_cffi 模拟浏览器。
    返回最新一行 dict (含 date), 失败返回 None。"""
    if ak is None:
        return None
    import requests as _req
    orig_get = _req.get

    def patched(url, params=None, headers=None, **kw):
        if "eastmoney.com" in url:
            try:
                from curl_cffi import requests as cf
                return cf.get(url, params=params, headers=headers, impersonate="chrome", timeout=20)
            except Exception:
                pass
        return orig_get(url, params=params, headers=headers, **kw)

    _req.get = patched
    try:
        df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
    finally:
        _req.get = orig_get

    if df is None or len(df) == 0:
        return None
    last = df.iloc[-1]
    d = last["日期"]
    dstr = d.strftime("%Y-%m-%d") if hasattr(d, "strftime") else str(d)[:10]
    return {
        "date": dstr,
        "close": float(last["收盘价"]),
        "pct_chg": float(last["涨跌幅"]),                 # 东方财富已是百分数
        "main_net": float(last["主力净流入-净额"]),
        "superlarge_net": float(last["超大单净流入-净额"]),
        "large_net": float(last["大单净流入-净额"]),
        "medium_net": float(last["中单净流入-净额"]),
        "small_net": float(last["小单净流入-净额"]),
    }


# ===================== 新浪财经 (回退源) =====================
def fetch_sina_realtime():
    r = http_get(
        "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/MoneyFlow.ssi_ssfx_flzjtj",
        params={"format": "json", "daima": SINA_SYMBOL},
        headers={"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"},
        timeout=15, tries=4,
    )
    return r.json()


def build_from_sina(sina):
    def net(k_in, k_out):
        return float(sina.get(k_in, 0) or 0) - float(sina.get(k_out, 0) or 0)

    superlarge = net("r0_in", "r0_out")   # 特大单 -> 超大单
    large = net("r1_in", "r1_out")        # 大单
    medium = net("r2_in", "r2_out")       # 中单
    small = net("r3_in", "r3_out")        # 散单 -> 小单
    main = superlarge + large             # 主力 = 超大单 + 大单
    close = float(sina.get("trade", 0) or 0)
    pct = float(sina.get("changeratio", 0) or 0) * 100   # 新浪是小数, 转百分数
    return {
        "close": close, "pct_chg": pct,
        "main_net": main, "superlarge_net": superlarge, "large_net": large,
        "medium_net": medium, "small_net": small,
    }


def signal_of(main_net):
    if main_net > 0:
        return "买入"
    if main_net < 0:
        return "卖出"
    return "中性"


# ===================== 状态文件 =====================
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def save_state(data):
    state = {
        "trading_date": data["trading_date"],
        "main_net": data["main_net"],
        "superlarge_net": data["superlarge_net"],
        "large_net": data["large_net"],
        "medium_net": data["medium_net"],
        "small_net": data["small_net"],
        "signal": data["signal"],
        "close": data["close"],
        "pct_chg": data["pct_chg"],
        "source": data["source"],
        "updated_at": now_sh().strftime("%Y-%m-%d %H:%M:%S"),
    }
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def values_unchanged(prev, cur):
    """关键数值对比: 主力/超大单/大单净流入(四舍五入到元) + 信号方向。"""
    for k in ("main_net", "superlarge_net", "large_net"):
        if int(round(float(prev.get(k, 0)))) != int(round(float(cur.get(k, 0)))):
            return False
    return prev.get("signal") == cur.get("signal")


# ===================== 飞书推送 =====================
def build_card(data):
    main_net = data["main_net"]
    is_buy = main_net > 0
    is_sell = main_net < 0
    signal = data["signal"]

    header_color = "green" if is_buy else ("red" if is_sell else "grey")
    main_color = "green" if is_buy else "red"
    emoji = "🟢" if is_buy else ("🔴" if is_sell else "⚪")
    conclusion = "主力买入" if is_buy else ("主力卖出" if is_sell else "主力中性")
    main_dir = "为正" if is_buy else ("为负" if is_sell else "为零")

    title = "洛阳钼业(603993) 资金流向信号 - %s" % data["trading_date"]
    pct_str = "%+.2f%%" % data["pct_chg"]

    elements = [
        {"tag": "div", "text": {"tag": "lark_md",
            "content": "**收盘价**: %.2f 元　　**涨跌幅**: %s" % (data["close"], pct_str)}},
        {"tag": "div", "text": {"tag": "lark_md",
            "content": "**主力净流入**: <font color='%s'>%s</font> (%s)　%s 主力%s"
                       % (main_color, fmt_wan(main_net), fmt_yi(main_net), emoji, signal)}},
        {"tag": "hr"},
        {"tag": "div", "fields": [
            {"is_short": True, "text": {"tag": "lark_md", "content": "**超大单净流入**\n%s" % fmt_wan(data["superlarge_net"])}},
            {"is_short": True, "text": {"tag": "lark_md", "content": "**大单净流入**\n%s" % fmt_wan(data["large_net"])}},
            {"is_short": True, "text": {"tag": "lark_md", "content": "**中单净流入**\n%s" % fmt_wan(data["medium_net"])}},
            {"is_short": True, "text": {"tag": "lark_md", "content": "**小单净流入**\n%s" % fmt_wan(data["small_net"])}},
        ]},
        {"tag": "hr"},
        {"tag": "div", "text": {"tag": "lark_md",
            "content": "**主力信号结论**: %s %s （主力净流入%s）" % (emoji, conclusion, main_dir)}},
        {"tag": "note", "elements": [{"tag": "plain_text",
            "content": "数据来源: %s | 推送时间: %s"
                       % (data["source"], now_sh().strftime("%Y-%m-%d %H:%M:%S"))}]},
    ]
    return {"msg_type": "interactive",
            "card": {"header": {"title": {"tag": "plain_text", "content": title}, "template": header_color},
                     "elements": elements}}


def send_feishu(card):
    """POST 飞书 webhook, 失败重试 1 次。"""
    for attempt in (1, 2):
        try:
            r = requests.post(FEISHU_WEBHOOK, json=card, timeout=15)
            body = {}
            try:
                body = r.json()
            except Exception:
                pass
            # 飞书成功: {"code":0,...} 或 {"StatusCode":0,...}
            if r.status_code == 200 and (body.get("code", 1) == 0 or body.get("StatusCode", 1) == 0):
                return True, body
            print("  飞书推送第 %d 次失败: HTTP=%s body=%s" % (attempt, r.status_code, str(body)[:200]))
        except Exception as e:
            print("  飞书推送第 %d 次异常: %s" % (attempt, e))
        if attempt == 1:
            time.sleep(2)
    return False, None


# ===================== 主流程 =====================
def main():
    today = today_sh_str("%Y%m%d")
    today_iso = today_sh_str("%Y-%m-%d")
    print("[%s] 开始监控 洛阳钼业(603993) ..." % now_sh().strftime("%Y-%m-%d %H:%M:%S"))

    # 1) 腾讯行情: 确认交易日 + 是否收盘
    quote = None
    try:
        quote = parse_tencent(fetch_tencent_quote())
    except Exception as e:
        print("  行情接口(腾讯)异常: %s" % e)

    if not quote:
        print("结果: 无法获取行情确认交易日, 静默跳过。")
        return
    if quote["date"] != today:
        print("结果: 非交易日或当日无新数据 (行情日期 %s != 今日 %s), 静默跳过。"
              % (quote["date"], today))
        return
    if quote["time"] < MARKET_CLOSE_HHMM:
        print("结果: 市场尚未收盘 (行情时间 %s:%s), 静默跳过。"
              % (quote["time"][:2], quote["time"][2:]))
        return

    # 2) 采集资金流向: 东方财富(AKShare) 为主, 新浪为备
    data = None
    source = ""
    if ak is not None:
        try:
            em = try_eastmoney_akshare()
            if em and em["date"] == today_iso:
                data = em
                data["signal"] = signal_of(data["main_net"])
                source = "AKShare-东方财富(ak.stock_individual_fund_flow)"
                print("  数据源: 东方财富 AKShare (当日数据已就绪)")
        except Exception as e:
            print("  东方财富接口异常(将回退新浪): %s" % e)

    if data is None:
        try:
            sina = fetch_sina_realtime()
            data = build_from_sina(sina)
            data["signal"] = signal_of(data["main_net"])
            source = "新浪财经(MoneyFlow.ssi_ssfx_flzjtj) [东方财富push2被代理阻断,自动回退]"
            print("  数据源: 新浪财经(回退)")
        except Exception as e:
            print("结果: 资金流向数据获取失败(东方财富+新浪均失败): %s, 跳过。" % e)
            return

    data["trading_date"] = today_iso
    data["source"] = source

    # 3) 与上次状态对比
    prev = load_state()
    if prev and prev.get("trading_date") == data["trading_date"] and values_unchanged(prev, data):
        print("结果: 同一交易日 %s 且关键数值未变化, 静默跳过, 不推送。" % data["trading_date"])
        return

    changed_reason = "新交易日数据" if (not prev or prev.get("trading_date") != data["trading_date"]) else "关键数值发生变化"

    # 4) 推送飞书
    card = build_card(data)
    ok, _body = send_feishu(card)
    if ok:
        save_state(data)
        print("结果: 已推送(%s)。交易日=%s 收盘=%.2f 涨跌=%+.2f%% 主力%s 主力净流入=%s (%s)"
              % (changed_reason, data["trading_date"], data["close"], data["pct_chg"],
                 data["signal"], fmt_wan(data["main_net"]), fmt_yi(data["main_net"])))
        print("  超大单=%s | 大单=%s | 中单=%s | 小单=%s"
              % (fmt_wan(data["superlarge_net"]), fmt_wan(data["large_net"]),
                 fmt_wan(data["medium_net"]), fmt_wan(data["small_net"])))
    else:
        print("结果: 飞书推送失败(已重试), 未更新状态文件。")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("运行异常(已捕获, 不崩溃): %s" % e)
