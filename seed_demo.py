#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灌 5 个典型异常场景，验证触发→打包→路由→认领→反馈闭环。需先启动 app.py。"""
import json
import urllib.request

BASE = "http://127.0.0.1:8777"


def post(path, body):
    req = urllib.request.Request(BASE + path, json.dumps(body, ensure_ascii=False).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req) as r:
        return json.loads(r.read())


def get(path):
    with urllib.request.urlopen(BASE + path) as r:
        return json.loads(r.read())


CASES = [
    ("投诉升级", "u_1001", "im", "订单未送达", [
        {"role": "user", "content": "我的订单到哪了", "intent": "查物流", "facts": ["订单号 SO-88231", "收货地 上海浦东"],
         "action": "query_logistics", "action_result": "物流显示已签收", "ref": "logistics:SO-88231"},
        {"role": "agent", "content": "您的订单显示已签收", "intent": "查物流"},
        {"role": "user", "content": "我没收到，你们这太差了，再不解决我就投诉到12315",
         "intent": "查物流", "facts": ["用户否认签收"]},
    ]),
    ("显式转人工", "u_1002", "web", "发票开具", [
        {"role": "user", "content": "怎么开发票", "intent": "开票咨询", "facts": ["企业抬头：某某科技有限公司"]},
        {"role": "agent", "content": "可在订单页自助申请", "intent": "开票咨询"},
        {"role": "user", "content": "找不到入口，转人工吧", "intent": "开票咨询"},
    ]),
    ("工具失败", "u_1003", "app", "会员续费", [
        {"role": "user", "content": "帮我续费会员", "intent": "续费", "facts": ["会员等级 Pro"]},
        {"role": "user", "content": "扣款好像失败了", "intent": "续费", "tool_failure": True,
         "tool_error": "payment_gateway timeout 504", "ref": "payment:tx_9912"},
    ]),
    ("低置信度", "u_1004", "web", "功能咨询", [
        {"role": "user", "content": "那个批量导出的东西能不能按标签拆", "intent": "功能咨询",
         "confidence": 0.42, "facts": ["版本 3.2"]},
    ]),
    ("敏感操作", "u_1005", "im", "退款", [
        {"role": "user", "content": "这笔我要退款，金额不对", "intent": "退款",
         "facts": ["订单号 SO-77120", "实付 899 元"], "ref": "order:SO-77120",
         "needs_authorization": True},
    ]),
    ("反复追问", "u_1006", "web", "导出失败", [
        {"role": "user", "content": "导出按钮点了没反应", "intent": "导出失败"},
        {"role": "agent", "content": "请检查浏览器设置", "intent": "导出失败"},
        {"role": "user", "content": "还是不行，导出没反应", "intent": "导出失败"},
        {"role": "agent", "content": "建议清缓存重试", "intent": "导出失败"},
        {"role": "user", "content": "清了缓存导出还是没反应", "intent": "导出失败"},
    ]),
    ("超轮次", "u_1007", "im", "配置咨询", [
        {"role": "user", "content": "第%d个配置问题" % i, "intent": "配置点%d" % i} for i in range(1, 13)
    ]),
]


def main():
    for name, uid, channel, intent, msgs in CASES:
        sid = post("/api/sessions", {"user_id": uid, "channel": channel, "intent": intent})["session_id"]
        out = None
        for m in msgs:
            out = post("/api/sessions/%s/messages" % sid, m)
            if out.get("handoff"):
                break
        print("[%s] %s → %s / %s / P%s" % (
            name, "触发" if out.get("handoff") else "未触发",
            out.get("trigger", "-"), out.get("skill_group", "-"), out.get("priority", "-")))
        if out.get("handoff"):
            pid = out["packet_id"]
            post("/api/handoffs/%s/claim" % pid, {"agent": "agent_demo"})
            post("/api/handoffs/%s/resolve" % pid, {
                "agent": "agent_demo", "trigger_correct": 1, "packet_sufficient": 1,
                "repeat_questions": 0, "resolution": "人工闭环"},)
            d = get("/api/handoffs/" + pid)["packet"]
            print("   摘要: %s" % d["summary"][:90])
            print("   已确认事实: %s" % ", ".join(d["known_facts"]))
    print("\n指标:", json.dumps(get("/api/metrics"), ensure_ascii=False, indent=2))
    print("\n打开工作台: %s" % BASE)


if __name__ == "__main__":
    main()
