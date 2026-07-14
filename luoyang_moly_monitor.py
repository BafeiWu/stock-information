#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号监控

每个交易日收盘后：
1. 采集当日资金流向（主力 / 超大单 / 大单 / 中单 / 小单）
2. 与上次保存的状态对比
3. 有变化 -> 推送飞书机器人；无变化或非交易日 -> 静默跳过

数据来源（优先级）：
    1) AKShare  ak.stock_individual_fund_flow(stock="603993", market="sh")
       （东方财富 push2his 接口，提供完整的超大单/大单/中单/小单拆分）
    2) 新浪财经实时资金流向排行 + 腾讯行情（取交易日期/收盘价佐证）
       —— 当 AKShare 接口因网络不可达时启用，提供主力/中单/小单，主力=超大单+大单合并
"""

import os
import sys
import json
import time
import datetime
import traceback

import requests

# ============================ 配置 ============================
STOCK_CODE = "603993"
STOCK_NAME = "洛阳钼业"
MARKET = "sh"                                     # 上海主板
STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

# 自动探测代理（沙箱环境会设置 HTTPS_PROXY；普通环境为 None）
_proxy = (os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY")
          or os.environ.get("https_proxy") or os.environ.get("http_proxy"))
PROXIES = {"http": _proxy, "https": _proxy} if _proxy else None

# 东财富资金流向接口的主机变体（代理环境下部分主机可能不稳定，逐个尝试）
EM_HOST_VARIANTS = [
    "https://push2his.eastmoney.com",
    "http://push2his.eastmoney.com",
    "https://push2.eastmoney.com",
]


# ============================ 工具函数 ============================
def today_str():
    return datetime.date.today().strftime("%Y-%m-%d")


def fmt_amount(v):
    """把金额（元）格式化为亿元/万元。"""
    if v is None:
        return "—"
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "—"
    if abs(v) >= 1e8:
        return f"{v / 1e8:+.2f} 亿元"
    if abs(v) >= 1e4:
        return f"{v / 1e4:+.2f} 万元"
    return f"{v:+.2f} 元"


def http_get(url, params=None, headers=None, timeout=15):
    return requests.get(url, params=params, headers=headers,
                        proxies=PROXIES, timeout=timeout)


# ============================ 数据采集：AKShare 主路径 ============================
def fetch_via_akshare():
    """
    使用 AKShare 的 stock_individual_fund_flow 获取个股资金流向历史，
    取最近一个交易日。返回归一化 dict，失败返回 None。

    由于部分网络环境下东方财富 push2his 主机访问不稳定，这里对 requests.get
    做临时补丁：对 eastmoney 资金流向 URL 依次尝试多个主机变体。
    """
    try:
        import akshare as ak
    except Exception as e:
        print(f"[akshare] 导入失败: {e}")
        return None

    orig_get = requests.get
    last_err = None

    def make_patched(primary_host):
        def _patched(url, *args, **kwargs):
            # 仅改写东方财富资金流向 / clist 请求
            if "eastmoney.com" in url and ("/api/qt/stock/fflow/" in url
                                           or "/api/qt/clist/" in url):
                path = url[url.find("/api/qt/"):]
                kwargs.pop("proxies", None)
                if PROXIES:
                    kwargs["proxies"] = PROXIES
                kwargs.setdefault("timeout", 15)
                # 先用主变体，再依次回退其它变体
                ordered = [primary_host] + [h for h in EM_HOST_VARIANTS
                                            if h != primary_host]
                err = None
                for h in ordered:
                    try:
                        r = orig_get(h + path, *args, **kwargs)
                        if r.status_code == 200:
                            try:
                                r.json()
                                return r
                            except Exception:
                                pass
                    except Exception as e:
                        err = e
                raise err if err else RuntimeError("eastmoney 全部主机变体失败")
            return orig_get(url, *args, **kwargs)
        return _patched

    for host in EM_HOST_VARIANTS:
        requests.get = make_patched(host)
        try:
            df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
            if df is None or len(df) == 0:
                continue
            last = df.iloc[-1]
            info = {
                "trade_date": str(last["日期"]),
                "main_net": float(last["主力净流入-净额"]),
                "super_large_net": float(last["超大单净流入-净额"]),
                "large_net": float(last["大单净流入-净额"]),
                "medium_net": float(last["中单净流入-净额"]),
                "small_net": float(last["小单净流入-净额"]),
                "close": float(last["收盘价"]),
                "pct_chg": float(last["涨跌幅"]),
                "source": "akshare",
            }
            print(f"[akshare] 成功 host={host} trade_date={info['trade_date']}")
            return info
        except Exception as e:
            last_err = e
            print(f"[akshare] host={host} 失败: {type(e).__name__}: {str(e)[:120]}")
        finally:
            requests.get = orig_get

    print(f"[akshare] 所有主机变体均失败: {last_err}")
    return None


# ============================ 数据采集：新浪 + 腾讯 备用路径 ============================
def fetch_via_sina():
    """
    新浪实时资金流向排行（MoneyFlow.ssl_bkzj_ssggzj）获取 603993 当日资金流向：
        r0_net  = 主力净流入（超大单 + 大单）
        r3_net  = 中单净流入
        netamount = 总净额  -> 小单净流入 = netamount - r0_net - r3_net
    再用腾讯行情(qt.gtimg.cn)取交易日期与收盘价作佐证。
    """
    sym = f"sh{STOCK_CODE}"
    headers = {"User-Agent": UA, "Referer": "https://vip.stock.finance.sina.com.cn/"}

    found = None
    for page in range(1, 8):
        try:
            r = http_get(
                "https://vip.stock.finance.sina.com.cn/quotes_service/api/"
                "json_v2.php/MoneyFlow.ssl_bkzj_ssggzj",
                params={"page": str(page), "num": "100",
                        "sort": "netamount", "asc": "0", "fenlei": "0"},
                headers=headers, timeout=15)
            data = r.json()
            if not data:
                break
            for d in data:
                if d.get("symbol") == sym:
                    found = d
                    break
            if found:
                break
        except Exception as e:
            print(f"[sina] 排行第{page}页获取失败: {type(e).__name__}: {str(e)[:100]}")
            break

    if not found:
        print("[sina] 未在资金流向排行中找到 603993")
        return None

    main_net = float(found["r0_net"])          # 主力净流入（超大单+大单）
    medium_net = float(found["r3_net"])        # 中单净流入
    total_net = float(found["netamount"])      # 总净额
    small_net = total_net - main_net - medium_net  # 小单净流入（推算）
    close = float(found.get("trade") or 0)
    pct_chg = float(found.get("changeratio") or 0) * 100

    # 腾讯行情：取交易日期 + 收盘价/涨跌幅佐证
    trade_date = None
    try:
        rq = http_get(f"https://qt.gtimg.cn/q={sym}",
                      headers={"User-Agent": UA}, timeout=10)
        txt = rq.text
        if "=" in txt:
            parts = txt.split("=", 1)[1].strip().strip('"').split("~")
            if len(parts) > 32:
                dts = parts[30]              # 20260714161453
                if len(dts) >= 8:
                    trade_date = f"{dts[:4]}-{dts[4:6]}-{dts[6:8]}"
                if parts[3]:
                    close = float(parts[3])   # 当前/收盘价
                if parts[32]:
                    pct_chg = float(parts[32])  # 涨跌幅(%)
    except Exception as e:
        print(f"[tencent] 行情获取失败: {type(e).__name__}: {str(e)[:100]}")

    if not trade_date:
        trade_date = today_str()

    info = {
        "trade_date": trade_date,
        "main_net": main_net,
        "super_large_net": None,             # 新浪排行不拆分超大单/大单
        "large_net": None,
        "medium_net": medium_net,
        "small_net": small_net,
        "close": close,
        "pct_chg": pct_chg,
        "source": "sina",
    }
    print(f"[sina] 成功 trade_date={info['trade_date']} "
          f"main_net={fmt_amount(main_net)} medium_net={fmt_amount(medium_net)} "
          f"small_net={fmt_amount(small_net)}")
    return info


# ============================ 状态对比 ============================
def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[state] 读取状态失败: {e}")
        return None


def save_state(info):
    state = {
        "trade_date": info["trade_date"],
        "main_net": info["main_net"],
        "super_large_net": info.get("super_large_net"),
        "large_net": info.get("large_net"),
        "medium_net": info.get("medium_net"),
        "small_net": info.get("small_net"),
        "signal": info["signal"],
        "source": info["source"],
        "updated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[state] 写入状态失败: {e}")


def has_changed(new, old):
    """同一交易日且关键数值未变化 -> False；否则 True。"""
    if not old:
        return True
    if new["trade_date"] != old.get("trade_date"):
        return True
    # 信号方向
    if new.get("signal") != old.get("signal"):
        return True
    # 主力净流入（必有）
    try:
        if abs(float(new["main_net"]) - float(old.get("main_net", 0))) > 1.0:
            return True
    except (TypeError, ValueError):
        return True
    # 超大单 / 大单（仅当两侧均有时才比较，避免数据源切换导致的误判）
    for k in ("super_large_net", "large_net"):
        nv, ov = new.get(k), old.get(k)
        if nv is None or ov is None:
            continue
        try:
            if abs(float(nv) - float(ov)) > 1.0:
                return True
        except (TypeError, ValueError):
            return True
    return False


# ============================ 飞书推送 ============================
def build_card(info):
    signal = info["signal"]
    is_buy = signal == "买入"
    color = "green" if is_buy else "red"          # 买入绿色 / 卖出红色
    direction = "主力买入" if is_buy else "主力卖出"
    arrow = "↑" if is_buy else "↓"

    lines = []
    lines.append(f"**交易日期**：{info['trade_date']}")
    lines.append(f"**收盘价**：{info['close']:.2f} 元"
                 f"（涨跌幅 {info['pct_chg']:+.2f}%）")
    lines.append("")
    lines.append(f"**主力净流入**：{fmt_amount(info['main_net'])}  {arrow}  **{direction}**")

    if info.get("super_large_net") is not None:
        lines.append(f"超大单净流入：{fmt_amount(info['super_large_net'])}")
    else:
        lines.append("超大单净流入：—（含于主力，新浪数据源未拆分）")
    if info.get("large_net") is not None:
        lines.append(f"大单净流入：{fmt_amount(info['large_net'])}")
    else:
        lines.append("大单净流入：—（含于主力，新浪数据源未拆分）")
    lines.append(f"中单净流入：{fmt_amount(info['medium_net'])}")
    lines.append(f"小单净流入：{fmt_amount(info['small_net'])}")
    lines.append("")
    lines.append(f"**主力信号结论：{direction}**")
    src_txt = ("AKShare · 东方财富" if info["source"] == "akshare"
               else "新浪财经 · 实时排行 + 腾讯行情")
    lines.append(f"数据来源：{src_txt}")

    title = f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {info['trade_date']}"
    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": color,
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}},
            {"tag": "hr"},
            {"tag": "note", "elements": [
                {"tag": "plain_text",
                 "content": "本信号由资金流向自动监控脚本生成，仅供参考，不构成投资建议。"}
            ]},
        ],
    }
    return {"msg_type": "interactive", "card": card}


def push_feishu(info):
    """推送飞书消息卡片，失败重试 1 次（共 2 次）。返回 (ok, resp)。"""
    payload = build_card(info)
    headers = {"Content-Type": "application/json"}
    last_resp = None
    for attempt in range(2):
        try:
            r = requests.post(FEISHU_WEBHOOK, json=payload, headers=headers,
                              proxies=PROXIES, timeout=15)
            try:
                rj = r.json()
            except Exception:
                rj = {"raw": r.text[:200]}
            last_resp = rj
            # 飞书成功响应：{"code":0,"msg":"success"} 或 {"StatusCode":0,...}
            ok = (r.status_code == 200 and
                  (rj.get("code") == 0 or rj.get("StatusCode") == 0
                   or str(rj.get("msg", "")).lower() == "success"))
            if ok:
                return True, rj
            print(f"[feishu] 第{attempt + 1}次推送未成功: "
                  f"HTTP {r.status_code} resp={rj}")
        except Exception as e:
            last_resp = f"{type(e).__name__}: {e}"
            print(f"[feishu] 第{attempt + 1}次推送异常: {last_resp}")
        if attempt == 0:
            time.sleep(2)
    return False, last_resp


# ============================ 主流程 ============================
def main():
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"=== {STOCK_NAME}({STOCK_CODE}) 资金流向监控  运行时间 {now} ===")

    # 1. 采集数据：优先 AKShare，失败则用新浪备用源
    info = fetch_via_akshare()
    if info is None:
        print("[main] AKShare 路径失败，启用新浪备用数据源")
        info = fetch_via_sina()
    if info is None:
        print("[main] 所有数据源均失败，本次退出（不推送、不更新状态）")
        return

    # 2. 判断主力买卖信号：主力净流入为正=买入，为负=卖出
    info["signal"] = "买入" if info["main_net"] >= 0 else "卖出"
    print(f"[main] 采集成功: trade_date={info['trade_date']} source={info['source']} "
          f"main_net={fmt_amount(info['main_net'])} signal={info['signal']}")

    # 3. 非交易日处理：若最新交易日早于今日，说明当日无新交易数据，静默跳过
    today = today_str()
    if info["trade_date"] < today:
        print(f"[main] 最新交易日 {info['trade_date']} 早于今日 {today}，"
              f"判定为非交易日（周末/节假日），静默跳过")
        return

    # 4. 状态对比：同一交易日且关键数值未变化 -> 静默跳过
    old = load_state()
    if not has_changed(info, old):
        print(f"[main] 与上次状态一致（交易日 {info['trade_date']} 关键数值未变化），"
              f"静默跳过")
        return

    # 5. 有变化 -> 推送飞书
    change_reason = ("首次运行" if not old
                     else f"新交易日 {info['trade_date']}"
                     if info["trade_date"] != old.get("trade_date")
                     else "关键数值发生变化")
    print(f"[main] 检测到变化（{change_reason}），推送到飞书...")
    ok, resp = push_feishu(info)

    # 6. 推送成功后写入状态；失败则不更新，下次运行重试
    if ok:
        print(f"[main] 飞书推送成功: {resp}")
        save_state(info)
        print(f"[main] 状态已写入 {STATE_FILE}")
    else:
        print(f"[main] 飞书推送最终失败，本次不更新状态: {resp}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"[fatal] 未捕获异常: {type(e).__name__}: {e}")
        traceback.print_exc()
        sys.exit(1)
