#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 资金流向信号采集 + 飞书推送

数据源链路：
  - 主源(用户指定)：ak.stock_individual_fund_flow(stock="603993", market="sh")
        → 底层走 push2his.eastmoney.com（部分沙箱网络环境会被拦截，自动降级）
  - 备用源(代理可达)：datapc.eastmoney.com/emdatacenter/CapitalFlow/GetBZT
        → 返回当日 主力/超大单/大单/中单/小单 净流入(元) + 净占比(基点)
        → 字段映射已用 GetZXT 收盘累计值交叉验证：f137=主力, f140=超大单, f143=大单, f146=中单, f149=小单
  - 行情/交易日期：Sina hq.sinajs.cn（备用 Tencent qt.gtimg.cn）

行为：
  - 非交易日或当日无新交易数据 → 静默跳过，不推送、不更新状态
  - 同一交易日且关键数值未变化 → 静默跳过
  - 新交易日或关键数值变化 → 推送飞书交互卡片 + 更新状态
  - 飞书推送失败重试 1 次；网络/接口异常 try/except 捕获不崩溃
"""

import os
import sys
import json
import datetime
import traceback
import requests

STOCK_CODE = "603993"
STOCK_NAME = "洛阳钼业"
MARKET = "sh"
SINA_SECID = f"sh{STOCK_CODE}"

STATE_FILE = "/workspace/luoyang_moly_state.json"
FEISHU_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


def log(msg):
    print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def fmt_amt(yuan):
    """元 -> 亿/万 友好字符串"""
    try:
        yuan = float(yuan)
    except (TypeError, ValueError):
        return str(yuan)
    sign = "+" if yuan >= 0 else "-"
    a = abs(yuan)
    if a >= 1e8:
        return f"{sign}{a / 1e8:.2f}亿"
    if a >= 1e4:
        return f"{sign}{a / 1e4:.2f}万"
    return f"{sign}{a:.0f}元"


# -------------------- 行情与交易日期 --------------------
def get_quote_sina():
    """Sina 实时行情；返回 name/date/time/price/prevclose/chg 等"""
    url = f"https://hq.sinajs.cn/list={SINA_SECID}"
    r = requests.get(url, headers={"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"},
                     timeout=15)
    r.encoding = "gbk"
    # 形如：var hq_str_sh603993="洛阳钼业,18.800,18.990,...,2026-08-25,15:09:40,...";
    body = r.text.split('="', 1)[1].rstrip('";\r\n')
    s = body.split(",")
    name = s[0]
    price = float(s[3]) if s[3] else 0.0
    prevclose = float(s[2]) if s[2] else 0.0
    chg = (price / prevclose - 1) * 100 if prevclose else 0.0
    return dict(
        name=name, date=s[30], time=s[31],
        price=price, prevclose=prevclose,
        open=float(s[1]) if s[1] else 0.0,
        high=float(s[4]) if s[4] else 0.0,
        low=float(s[5]) if s[5] else 0.0,
        chg=chg,
    )


def get_quote_tencent():
    """Tencent 备用行情；解析 v_sh603993="...~20260825150939~..." 取日期/价格"""
    url = "https://qt.gtimg.cn/q=sh603993"
    r = requests.get(url, headers={"User-Agent": UA}, timeout=15)
    txt = r.text
    # v_sh603993="1~洛阳钼业~603993~当前价~昨收~...~yyyymmddhhmmss~涨跌幅~..."
    body = txt.split('="', 1)[1].rstrip('";\r\n')
    f = body.split("~")
    price = float(f[3]) if f[3] else 0.0
    prevclose = float(f[4]) if f[4] else 0.0
    chg = float(f[32]) if len(f) > 32 and f[32] else (price / prevclose - 1) * 100 if prevclose else 0.0
    dt = f[30] if len(f) > 30 else ""  # 20260825150939
    date = f"{dt[0:4]}-{dt[4:6]}-{dt[6:8]}" if len(dt) >= 8 else ""
    return dict(name=f[1], date=date, price=price, prevclose=prevclose, chg=chg, time="")


def get_quote():
    """优先 Sina，失败则 Tencent"""
    try:
        return get_quote_sina(), "sina"
    except Exception as e:
        log(f"Sina 行情失败({type(e).__name__}: {str(e)[:80]})，尝试 Tencent")
        return get_quote_tencent(), "tencent"


# -------------------- 资金流向 --------------------
def get_fund_flow_akshare():
    """主源(用户指定)：ak.stock_individual_fund_flow。返回当日资金流向 dict"""
    import akshare as ak
    df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
    df = df.sort_values("日期")
    row = df.iloc[-1]

    def g(col):
        v = row.get(col)
        try:
            return float(v)
        except (TypeError, ValueError):
            return 0.0

    return dict(
        trade_date=str(row["日期"])[:10],
        main=g("主力净流入-净额"), super=g("超大单净流入-净额"),
        large=g("大单净流入-净额"), medium=g("中单净流入-净额"), small=g("小单净流入-净额"),
        main_pct=g("主力净流入-净占比"), super_pct=g("超大单净流入-净占比"),
        large_pct=g("大单净流入-净占比"), medium_pct=g("中单净流入-净占比"),
        small_pct=g("小单净流入-净占比"),
    )


def get_fund_flow_datapc():
    """备用源(代理可达)：datapc.eastmoney.com GetBZT。返回当日资金流向 dict

    字段映射(已用 GetZXT 收盘累计值交叉验证，且满足 主力=超大单+大单)：
        f137=主力净流入  f140=超大单  f143=大单  f146=中单  f149=小单   (单位：元)
        f193=主力净占比 f194=超大单  f195=大单  f196=中单  f197=小单   (单位：基点，/100=>%)
    """
    url = f"https://datapc.eastmoney.com/emdatacenter/CapitalFlow/GetBZT?id={STOCK_CODE}"
    r = requests.get(url, headers={
        "User-Agent": UA,
        "Referer": f"https://datapc.eastmoney.com/emdatacenter/CapitalFlow/index?code={STOCK_CODE}",
    }, timeout=15)
    obj = r.json()

    def f(key):
        v = obj.get(key)
        if v is None or v == "":
            return 0.0
        try:
            return float(v)
        except (TypeError, ValueError):
            return 0.0

    main = f("f137"); sup = f("f140"); lar = f("f143"); med = f("f146"); sm = f("f149")
    # 数据完整性自检：主力 ≈ 超大单+大单，中单+小单 ≈ -主力
    tol = max(abs(main) * 0.02, 1e4)
    if abs(main - (sup + lar)) > tol or abs((med + sm) - (-main)) > tol:
        log(f"⚠️ 资金流向字段自检偏差较大(可能接口字段调整)：main={main} super={sup} large={lar} "
            f"med={med} small={sm}")
    return dict(
        main=main, super=sup, large=lar, medium=med, small=sm,
        main_pct=f("f193"), super_pct=f("f194"), large_pct=f("f195"),
        medium_pct=f("f196"), small_pct=f("f197"),
    )


# -------------------- 飞书推送 --------------------
def push_feishu(quote, ff, source_tag):
    main = ff["main"]
    is_buy = main >= 0
    signal = "主力买入" if is_buy else "主力卖出"
    # 颜色区分：买入绿色 / 卖出红色（通过卡片头部 template）
    template = "green" if is_buy else "red"
    title = f"{STOCK_NAME}({STOCK_CODE}) 资金流向信号 - {quote['date']}"

    def pct_str(pct):
        return f"（净占比 {pct / 100:+.2f}%）" if pct else ""

    market_md = "\n".join([
        f"**交易日期**：{quote['date']}　｜　数据源：{source_tag}",
        f"**最新价**：{quote['price']:.2f} 元　｜　涨跌幅：{quote['chg']:+.2f}%",
    ])
    flows_md = "\n".join([
        f"**主力净流入**：{fmt_amt(main)} 元{pct_str(ff.get('main_pct', 0))}",
        f"**超大单净流入**：{fmt_amt(ff['super'])} 元{pct_str(ff.get('super_pct', 0))}",
        f"**大单净流入**：{fmt_amt(ff['large'])} 元{pct_str(ff.get('large_pct', 0))}",
        f"**中单净流入**：{fmt_amt(ff['medium'])} 元{pct_str(ff.get('medium_pct', 0))}",
        f"**小单净流入**：{fmt_amt(ff['small'])} 元{pct_str(ff.get('small_pct', 0))}",
    ])
    conclusion_md = f"**主力信号结论：{signal}**（主力净流入 {fmt_amt(main)} 元）"

    card = {
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": template,
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": market_md}},
            {"tag": "hr"},
            {"tag": "div", "text": {"tag": "lark_md", "content": flows_md}},
            {"tag": "hr"},
            {"tag": "div", "text": {"tag": "lark_md", "content": conclusion_md}},
        ],
    }
    payload = {"msg_type": "interactive", "card": card}

    for attempt in (1, 2):
        try:
            r = requests.post(FEISHU_WEBHOOK, json=payload, timeout=15)
            d = r.json()
            ok = (r.status_code == 200 and d.get("StatusCode", d.get("code")) == 0)
            if ok:
                log(f"飞书推送成功（第{attempt}次）")
                return True
            log(f"飞书推送返回异常(第{attempt}次)：{d}")
        except Exception as e:
            log(f"飞书推送第{attempt}次失败：{type(e).__name__}: {str(e)[:120]}")
    return False


# -------------------- 状态 --------------------
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as fp:
            return json.load(fp)
    except FileNotFoundError:
        return {}
    except Exception:
        return {}


def save_state(st):
    with open(STATE_FILE, "w", encoding="utf-8") as fp:
        json.dump(st, fp, ensure_ascii=False, indent=2)


def _round(x):
    try:
        return round(float(x))
    except (TypeError, ValueError):
        return x


def main():
    log("=== 洛阳钼业(603993) 资金流向采集开始 ===")
    today = datetime.date.today().isoformat()

    # 1) 行情与交易日期
    try:
        quote, quote_src = get_quote()
    except Exception as e:
        log(f"行情获取异常：{type(e).__name__}: {str(e)[:120]}")
        print("RESULT:SKIP 行情获取异常")
        return
    td = quote.get("date", "")
    log(f"今日:{today}｜行情源:{quote_src}｜行情交易日:{td}｜价格:{quote['price']}｜涨跌:{quote['chg']:+.2f}%")

    # 非交易日 / 当日无新交易数据（周末/节假日，行情日期 < 今日）→ 静默跳过
    if td != today:
        log(f"非交易日或当日无新交易数据（行情日期 {td} != 今日 {today}），静默跳过")
        print("RESULT:SKIP 非交易日/无新数据")
        return

    # 2) 资金流向（主源 akshare → 备用源 datapc）
    ff = None
    source_tag = ""
    try:
        ff = get_fund_flow_akshare()
        source_tag = "akshare(push2his)"
        log("资金流向来源：akshare 主源")
    except Exception as e:
        log(f"akshare 主源失败({type(e).__name__}: {str(e)[:120]})，降级至 datapc 备用源")
        try:
            ff = get_fund_flow_datapc()
            source_tag = "datapc备用源"
            log("资金流向来源：datapc 备用源")
        except Exception as e2:
            log(f"备用源也失败：{type(e2).__name__}: {str(e2)[:120]}")
            print("RESULT:SKIP 资金流向获取异常")
            return
    ff.setdefault("trade_date", td)

    cur_signal = "买入" if ff["main"] >= 0 else "卖出"
    cur = dict(
        main=_round(ff["main"]), super=_round(ff["super"]), large=_round(ff["large"]),
        medium=_round(ff["medium"]), small=_round(ff["small"]), signal=cur_signal,
    )

    # 3) 状态对比
    st = load_state()
    same_day = st.get("trade_date") == td
    unchanged = all(st.get(k) == cur[k] for k in cur)
    if same_day and unchanged:
        log(f"同一交易日 {td} 且关键数值未变化，静默跳过推送")
        print("RESULT:SKIP 同日无变化")
        return

    log(f"状态变化判定：same_day={same_day} unchanged={unchanged} → 触发推送")
    log(f"本次：主力净流入{fmt_amt(ff['main'])} 元（{cur_signal}信号）｜"
        f"超大单{fmt_amt(ff['super'])}｜大单{fmt_amt(ff['large'])}｜"
        f"中单{fmt_amt(ff['medium'])}｜小单{fmt_amt(ff['small'])}")

    # 4) 推送飞书
    ok = push_feishu(quote, ff, source_tag)
    if ok:
        new_state = dict(
            trade_date=td, name=STOCK_NAME, code=STOCK_CODE,
            **cur,
            main_pct=ff.get("main_pct"), super_pct=ff.get("super_pct"),
            large_pct=ff.get("large_pct"), medium_pct=ff.get("medium_pct"),
            small_pct=ff.get("small_pct"),
            source=source_tag,
            updated_at=datetime.datetime.now().isoformat(),
        )
        save_state(new_state)
        log(f"状态已写入 {STATE_FILE}")
        print(f"RESULT:PUSHED {td} 主力净流入{fmt_amt(ff['main'])}元 {cur_signal}信号 (源:{source_tag})")
    else:
        print("RESULT:SKIP 飞书推送失败")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"未捕获异常：{type(e).__name__}: {e}\n{traceback.format_exc()}")
        print("RESULT:ERROR 未捕获异常")
        sys.exit(1)
