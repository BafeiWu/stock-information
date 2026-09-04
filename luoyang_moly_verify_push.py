# -*- coding: utf-8 -*-
"""
一次性验证：飞书推送通道 + 交互式卡片格式。
使用 2026-09-04 通过 ak.stock_individual_fund_flow 实际抓取到的真实数据，
复用生产脚本 luoyang_moly_monitor 的格式化/信号/推送函数，向飞书发送一张
"【推送验证】" 标记的卡片，确认端到端可用。不写状态文件。
"""

import luoyang_moly_monitor as m

# 会话开始时通过 ak.stock_individual_fund_flow 实际抓取到的 2026-09-04 真实数据
REAL = {
    "交易日": "2026-09-04",
    "主力净流入": -283454784.0,
    "超大单净流入": -203259984.0,
    "大单净流入": -80194800.0,
    "中单净流入": 45308656.0,
    "小单净流入": 238146096.0,
    "主力净占比": -11.11,
    "收盘价": 18.48,
    "涨跌幅": -0.70,
}

signal_text, color = m.build_signal(REAL["主力净流入"])
arrow = "↑ 买入" if REAL["主力净流入"] > 0 else "↓ 卖出"

content_md = (
    f"**交易日期**: {REAL['交易日']}\n"
    f"**收盘价**: {REAL['收盘价']} | **涨跌幅**: {REAL['涨跌幅']}%\n"
    "----\n"
    f"**主力净流入**: {m.fmt_amount(REAL['主力净流入'])} ({REAL['主力净占比']}%)  **{arrow}**\n"
    f"**超大单净流入**: {m.fmt_amount(REAL['超大单净流入'])}\n"
    f"**大单净流入**: {m.fmt_amount(REAL['大单净流入'])}\n"
    f"**中单净流入**: {m.fmt_amount(REAL['中单净流入'])}\n"
    f"**小单净流入**: {m.fmt_amount(REAL['小单净流入'])}\n"
    "----\n"
    f"**主力信号结论**: {signal_text}"
)

card = {
    "msg_type": "interactive",
    "card": {
        "header": {
            "title": {
                "tag": "plain_text",
                "content": f"【推送验证】洛阳钼业(603993) 资金流向信号 - {REAL['交易日']}"
            },
            "template": color
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": content_md}},
            {"tag": "hr"},
            {"tag": "note", "elements": [{"tag": "plain_text",
                "content": "本消息为推送通道与卡片格式的一次性验证(真实数据)，非生产自动推送，不写状态文件"}]}
        ]
    }
}

print("构建卡片完成，准备推送...")
print("信号:", signal_text, "| 颜色模板:", color)
print("卡片JSON长度:", len(__import__("json").dumps(card, ensure_ascii=False)))

ok, info = m.send_feishu(card, retry=1)
print("推送结果:", "成功" if ok else "失败")
print("返回:", info[:300])
