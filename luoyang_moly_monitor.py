#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
洛阳钼业(603993) 大单流向与主力买卖信号监控
- 采集资金流向数据（主力/超大单/大单/中单/小单净流入）
- 与上次状态对比，有变化才推送飞书
- 非交易日（无当日新数据）或关键数值无变化则静默跳过

数据来源（按优先级）：
1) AKShare: ak.stock_individual_fund_flow(stock="603993", market="sh")  —— 东方财富
2) 兜底：腾讯财经资金流向接口 proxy.finance.qq.com/cgi/cgi-bin/fundflow/hsfundtab
   （当 AKShare 接口因网络/代理不可达时使用，字段含义一致，保证流程可用）
行情佐证：新浪 hq.sinajs.cn 实时行情
"""

import json
import os
import re
import sys
import datetime

import requests

try:
    from zoneinfo import ZoneInfo
except Exception:  # 兜底
    ZoneInfo = None

# 确保 akshare 可用
try:
    import akshare as ak
except ImportError:
    import subprocess
    subprocess.check_call([sys.executable, '-m', 'pip', 'install', 'akshare', '-q'])
    import akshare as ak

STATE_FILE = '/workspace/luoyang_moly_state.json'
WEBHOOK_URL = 'https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4'
STOCK_CODE = '603993'
MARKET = 'sh'
TODAY_TZ = ZoneInfo('Asia/Shanghai') if ZoneInfo else None


def now_sh():
    if TODAY_TZ:
        return datetime.datetime.now(TODAY_TZ)
    return datetime.datetime.now()


def today_str_sh():
    return now_sh().strftime('%Y-%m-%d')


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            return None
    return None


def save_state(state):
    with open(STATE_FILE, 'w', encoding='utf-8') as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def to_float(v, default=0.0):
    try:
        return float(v)
    except Exception:
        return default


def fmt_money(v):
    """格式化金额：元 -> 万元/亿元，带正负号"""
    v = to_float(v)
    sign = '-' if v < 0 else '+'
    av = abs(v)
    if av >= 1e8:
        return f"{sign}{av/1e8:.2f} 亿元"
    elif av >= 1e4:
        return f"{sign}{av/1e4:.2f} 万元"
    else:
        return f"{sign}{av:.2f} 元"


# ----------------------- 数据采集 -----------------------

def fetch_via_akshare():
    """主：AKShare 东方财富个股资金流向"""
    try:
        df = ak.stock_individual_fund_flow(stock=STOCK_CODE, market=MARKET)
        if df is None or df.empty:
            return None
        latest = df.iloc[-1].to_dict()
        d = latest.get('日期', '')
        if hasattr(d, 'strftime'):
            date_str = d.strftime('%Y-%m-%d')
        else:
            date_str = str(d)
        rec = {
            'source': 'AKShare(东方财富)',
            '交易日': date_str,
            '收盘价': latest.get('收盘价', ''),
            '涨跌幅': latest.get('涨跌幅', ''),
            '主力净流入': to_float(latest.get('主力净流入-净额')),
            '主力净占比': latest.get('主力净流入-净占比', ''),
            '超大单净流入': to_float(latest.get('超大单净流入-净额')),
            '大单净流入': to_float(latest.get('大单净流入-净额')),
            '中单净流入': to_float(latest.get('中单净流入-净额')),
            '小单净流入': to_float(latest.get('小单净流入-净额')),
            'note': '',
        }
        return rec
    except Exception as e:
        print(f"[主源] AKShare 采集失败：{type(e).__name__}: {str(e)[:160]}")
        return None


def fetch_via_tencent():
    """兜底：腾讯财经资金流向接口（字段含义与东方财富一致）"""
    try:
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                          '(KHTML, like Gecko) Chrome/120.0 Safari/537.36',
            'Referer': f'https://gu.qq.com/{MARKET}{STOCK_CODE}/funds',
        }
        url = f'https://proxy.finance.qq.com/cgi/cgi-bin/fundflow/hsfundtab?code={MARKET}{STOCK_CODE}'
        r = requests.get(url, headers=headers, timeout=15)
        data = r.json()
        if data.get('code') != 0:
            return None
        d = data.get('data') or {}
        tf = d.get('todayFundFlow') or {}
        hf = d.get('historyFundFlow') or {}
        klines = hf.get('oneDayKlineList') or []
        if not klines or not tf:
            return None
        last = klines[-1]
        date_str = last.get('date', '')
        price = last.get('price', '')
        # 涨跌幅：用最后两日收盘价计算
        pct = ''
        if len(klines) >= 2:
            try:
                p_prev = to_float(klines[-2].get('price'))
                p_now = to_float(klines[-1].get('price'))
                if p_prev:
                    pct = round((p_now - p_prev) / p_prev * 100, 2)
            except Exception:
                pass
        main_net = to_float(tf.get('mainNetIn'))
        main_in = to_float(tf.get('mainIn'))
        main_out = to_float(tf.get('mainOut'))
        retail_in = to_float(tf.get('retailIn'))
        retail_out = to_float(tf.get('retailOut'))
        total_amount = main_in + main_out + retail_in + retail_out
        main_pct = round(main_net / total_amount * 100, 2) if total_amount else ''
        summ = tf.get('summary') or {}
        note = summ.get('s0', '')
        rec = {
            'source': '腾讯财经(兜底)',
            '交易日': date_str,
            '收盘价': price,
            '涨跌幅': pct,
            '主力净流入': main_net,
            '主力净占比': main_pct,
            '超大单净流入': to_float(tf.get('superFlow')),
            '大单净流入': to_float(tf.get('bigFlow')),
            '中单净流入': to_float(tf.get('normalFlow')),
            '小单净流入': to_float(tf.get('smallFlow')),
            'note': note,
        }
        return rec
    except Exception as e:
        print(f"[兜底] 腾讯接口采集失败：{type(e).__name__}: {str(e)[:160]}")
        return None


def fetch_fund_flow():
    """采集资金流向，主源失败则用兜底源"""
    rec = fetch_via_akshare()
    if rec is None:
        print("[提示] 主源 AKShare 不可用，尝试兜底数据源（腾讯财经）...")
        rec = fetch_via_tencent()
    return rec


def fetch_spot_sina():
    """新浪实时行情佐证，失败返回 None"""
    try:
        headers = {'Referer': 'https://finance.sina.com.cn/',
                   'User-Agent': 'Mozilla/5.0'}
        r = requests.get(f'https://hq.sinajs.cn/list={MARKET}{STOCK_CODE}',
                         headers=headers, timeout=10)
        r.encoding = 'gbk'
        m = re.search(r'"([^"]*)"', r.text)
        if not m:
            return None
        f = m.group(1).split(',')
        if len(f) < 4:
            return None
        cur = to_float(f[3])
        prev = to_float(f[2])
        pct = round((cur - prev) / prev * 100, 2) if prev else ''
        return {'最新价': f[3], '涨跌幅': pct, 'date': f[30] if len(f) > 30 else ''}
    except Exception:
        return None


# ----------------------- 飞书推送 -----------------------

def send_feishu(card, retry=True):
    """推送飞书消息卡片，失败重试 1 次"""
    payload = {"msg_type": "interactive", "card": card}
    try:
        r = requests.post(WEBHOOK_URL, json=payload, timeout=10)
        if r.status_code == 200:
            try:
                data = r.json()
                if data.get('StatusCode', 0) == 0 or data.get('code', 0) == 0:
                    return True
            except Exception:
                return True
        return False
    except Exception:
        if retry:
            return send_feishu(card, retry=False)
        return False


def build_card(rec, spot):
    date_str = rec.get('交易日', '')
    main_net = to_float(rec.get('主力净流入'))
    super_net = to_float(rec.get('超大单净流入'))
    large_net = to_float(rec.get('大单净流入'))
    medium_net = to_float(rec.get('中单净流入'))
    small_net = to_float(rec.get('小单净流入'))
    main_pct = rec.get('主力净占比', '')
    close = rec.get('收盘价', '')
    chg = rec.get('涨跌幅', '')

    signal = '买入' if main_net >= 0 else '卖出'
    template = 'green' if signal == '买入' else 'red'

    # 行情佐证行
    if spot and spot.get('最新价') not in (None, ''):
        spot_line = f"\n**最新行情**：价格 {spot.get('最新价')}   涨跌幅 {spot.get('涨跌幅')}%"
    elif close != '':
        spot_line = f"\n**收盘价**：{close}   涨跌幅 {chg}%"
    else:
        spot_line = ""

    pct_str = f"（净占比 {main_pct}%）" if main_pct != '' else ""

    content = (
        f"**交易日期**：{date_str}{spot_line}\n"
        f"---\n"
        f"**主力净流入**：{fmt_money(main_net)} {pct_str}\n"
        f"**超大单净流入**：{fmt_money(super_net)}\n"
        f"**大单净流入**：{fmt_money(large_net)}\n"
        f"**中单净流入**：{fmt_money(medium_net)}\n"
        f"**小单净流入**：{fmt_money(small_net)}\n"
        f"---\n"
        f"**主力信号结论：主力{signal}**"
    )
    elements = [{"tag": "div", "text": {"tag": "lark_md", "content": content}}]

    if rec.get('note'):
        elements.append({"tag": "note",
                         "elements": [{"tag": "plain_text",
                                       "content": rec['note']}]})

    run_note = f"数据来源：{rec.get('source','')} ｜ 推送时间：{now_sh().strftime('%Y-%m-%d %H:%M:%S')}"
    elements.append({"tag": "note",
                     "elements": [{"tag": "plain_text", "content": run_note}]})

    card = {
        "header": {
            "title": {"tag": "plain_text",
                      "content": f"洛阳钼业(603993) 资金流向信号 - {date_str}"},
            "template": template
        },
        "elements": elements
    }
    return card, signal


# ----------------------- 主流程 -----------------------

def main():
    print(f"[{now_sh().strftime('%Y-%m-%d %H:%M:%S')}] 开始采集洛阳钼业(603993)资金流向...")

    # 1. 采集资金流向（主源 + 兜底）
    try:
        rec = fetch_fund_flow()
    except Exception as e:
        print(f"采集资金流向异常：{type(e).__name__}: {e}")
        return

    if rec is None:
        print("所有数据源均不可用，可能为非交易日或网络异常，静默跳过。")
        return

    date_str = str(rec.get('交易日', ''))
    today = today_str_sh()

    # 2. 非交易日判断：最新数据日期不是今天，则静默跳过
    if date_str != today:
        print(f"最新交易数据日期为 {date_str}，非今日({today})，可能为非交易日或盘前，静默跳过。")
        return

    # 3. 行情佐证
    try:
        spot = fetch_spot_sina()
    except Exception:
        spot = None

    main_net = to_float(rec.get('主力净流入'))
    super_net = to_float(rec.get('超大单净流入'))
    large_net = to_float(rec.get('大单净流入'))
    signal = '买入' if main_net >= 0 else '卖出'

    cur_state = {
        '交易日': date_str,
        '主力净流入': main_net,
        '超大单净流入': super_net,
        '大单净流入': large_net,
        '信号方向': signal,
        '数据来源': rec.get('source', ''),
    }

    # 4. 状态对比（核心：有变化才推送）
    prev_state = load_state()
    if prev_state is not None:
        same_day = prev_state.get('交易日') == date_str
        same_main = abs(to_float(prev_state.get('主力净流入')) - main_net) < 1e-6
        same_super = abs(to_float(prev_state.get('超大单净流入')) - super_net) < 1e-6
        same_large = abs(to_float(prev_state.get('大单净流入')) - large_net) < 1e-6
        same_signal = prev_state.get('信号方向') == signal
        if same_day and same_main and same_super and same_large and same_signal:
            print(f"同一交易日 {date_str} 且关键数值未变化，静默跳过，不推送。")
            return

    # 5. 构建卡片并推送飞书
    card, sig = build_card(rec, spot)
    ok = send_feishu(card)

    if ok:
        print(f"✅ 推送成功：{date_str} 主力{sig}（来源 {rec.get('source','')}）")
        print(f"   主力净流入 {fmt_money(main_net)}，超大单 {fmt_money(super_net)}，"
              f"大单 {fmt_money(large_net)}，中单 {fmt_money(rec.get('中单净流入'))}，"
              f"小单 {fmt_money(rec.get('小单净流入'))}")
        save_state(cur_state)
        print("   状态已写入 /workspace/luoyang_moly_state.json")
    else:
        print("❌ 飞书推送失败（含重试），未更新状态。")


if __name__ == '__main__':
    main()
