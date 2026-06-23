"""快速测试飞书机器人 Webhook 是否可用"""
import json
import urllib.request

WEBHOOK_URL = "https://open.feishu.cn/open-apis/bot/v2/hook/2122c649-4529-4ab4-8e9c-24eb437dd9e4"

payload = {
    "msg_type": "interactive",
    "card": {
        "header": {
            "title": {"tag": "plain_text", "content": "洛阳钼业(603993) 资金流向信号 - 测试推送"},
            "template": "green"
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": "**这是一条测试消息**\n用于验证飞书机器人 Webhook 是否配置正确。"}},
            {"tag": "div", "text": {"tag": "lark_md", "content": "主力净流入：+1.23 亿元 🟢 主力买入\n超大单净流入：+0.85 亿元\n大单净流入：+0.38 亿元\n中单净流入：-0.42 亿元\n小单净流入：-0.81 亿元"}},
            {"tag": "hr"},
            {"tag": "div", "text": {"tag": "lark_md", "content": "**信号结论：主力买入**"}}
        ]
    }
}

req = urllib.request.Request(
    WEBHOOK_URL,
    data=json.dumps(payload).encode("utf-8"),
    headers={"Content-Type": "application/json"},
    method="POST",
)

try:
    with urllib.request.urlopen(req, timeout=10) as resp:
        body = resp.read().decode("utf-8")
        print(f"HTTP {resp.status}")
        print(f"Response: {body}")
        result = json.loads(body)
        if result.get("code", 0) == 0 or result.get("StatusCode", 0) == 0:
            print("\n✅ 推送成功！请到飞书群查看消息。")
        else:
            print(f"\n❌ 推送失败：{body}")
except Exception as e:
    print(f"❌ 请求异常：{e}")
