#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Handoff Orchestrator MVP —— 转人工编排层（零依赖可运行原型）

定位：不做"替代客服"，只做异常时刻的无损交接。
旁路接入，不侵入原 Agent：原系统把会话事件 POST 过来即可。

启动：python3 app.py  → http://127.0.0.1:8777
造数：python3 seed_demo.py
"""
import json
import re
import sqlite3
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

DB = "handoff.db"
PORT = 8777

# ---------------------------------------------------------------- 存储层
SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
  id TEXT PRIMARY KEY, user_id TEXT, channel TEXT, intent TEXT,
  created_at REAL, status TEXT DEFAULT 'agent', turns INTEGER DEFAULT 0,
  confidence REAL DEFAULT 0.9, transcript TEXT DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS routing_rules (
  id TEXT PRIMARY KEY, trigger_type TEXT, skill_group TEXT,
  priority INTEGER, sla_minutes INTEGER, enabled INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS handoff_packets (
  id TEXT PRIMARY KEY, session_id TEXT, trigger_type TEXT, trigger_reason TEXT,
  status TEXT DEFAULT 'pending', skill_group TEXT, priority INTEGER, sla_minutes INTEGER,
  summary TEXT, known_facts TEXT, attempted_actions TEXT, unresolved TEXT,
  suggested_next TEXT, evidence TEXT, created_at REAL, claimed_at REAL, resolved_at REAL
);
CREATE TABLE IF NOT EXISTS handoff_events (
  id TEXT PRIMARY KEY, packet_id TEXT, event_type TEXT, actor TEXT,
  payload TEXT, created_at REAL
);
CREATE TABLE IF NOT EXISTS feedback (
  id TEXT PRIMARY KEY, packet_id TEXT, trigger_correct INTEGER,
  packet_sufficient INTEGER, repeat_questions INTEGER, note TEXT, created_at REAL
);
"""

DEFAULT_RULES = [
    ("explicit_request", "通用客服组", 2, 15),
    ("low_confidence", "通用客服组", 3, 30),
    ("repeated_intent", "技术支持组", 2, 20),
    ("tool_failure", "技术支持组", 1, 15),
    ("sentiment", "投诉升级组", 0, 10),
    ("sensitive_action", "交易授权组", 1, 15),
    ("max_turns", "通用客服组", 3, 30),
]


def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    return c


def init_db():
    with db() as c:
        c.executescript(SCHEMA)
        if c.execute("SELECT COUNT(*) FROM routing_rules").fetchone()[0] == 0:
            c.executemany(
                "INSERT INTO routing_rules VALUES (?,?,?,?,?,1)",
                [(str(uuid.uuid4()),) + r for r in DEFAULT_RULES],
            )


def log_event(c, packet_id, event_type, actor="system", payload=None):
    c.execute(
        "INSERT INTO handoff_events VALUES (?,?,?,?,?,?)",
        (str(uuid.uuid4()), packet_id, event_type, actor,
         json.dumps(payload or {}, ensure_ascii=False), time.time()),
    )


def row(r):
    return dict(r) if r is not None else None


# ---------------------------------------------------------------- 触发引擎
# MVP 刻意用可解释规则，不上模型判定：误转可定位、可改、可回归测试。
SENTIMENT_WORDS = ["投诉", "举报", "律师", "12315", "差评", "太差", "垃圾", "骗", "曝光", "气死"]
# 咨询类词（如"发票"）不算敏感动作，否则误转率会飙升
SENSITIVE_WORDS = ["退款", "注销", "改绑", "提现", "赔偿", "改地址", "代付"]
EXPLICIT_WORDS = ["转人工", "人工客服", "找客服", "真人", "人工处理"]


def evaluate_trigger(session, message, extra):
    """返回 (trigger_type, reason)；无异常返回 (None, '')。按严重度从高到低短路。"""
    text = message.get("content", "")
    transcript = json.loads(session["transcript"])

    if any(w in text for w in SENTIMENT_WORDS):
        return "sentiment", "命中情绪/投诉关键词，需人工介入降级安抚"
    if any(w in text for w in EXPLICIT_WORDS):
        return "explicit_request", "用户显式要求转人工"
    if extra.get("tool_failure"):
        return "tool_failure", "工具调用失败：%s" % extra.get("tool_error", "未知错误")
    if any(w in text for w in SENSITIVE_WORDS) and extra.get("needs_authorization", False):
        return "sensitive_action", "涉及需人工授权的资金/账号类操作"
    conf = message.get("confidence", session["confidence"])
    if conf < 0.6:
        return "low_confidence", "模型置信度 %.2f 低于阈值 0.60" % conf
    user_turns_all = [t for t in transcript if t.get("role") == "user"]
    recent = user_turns_all[-3:]
    if len(recent) >= 3 and len({t.get("intent", "") for t in recent}) == 1 and recent[0].get("intent"):
        return "repeated_intent", "同一意图连续追问 3 次未收敛"
    if session["turns"] >= 12:
        return "max_turns", "会话轮次达 %d，超出自助阈值" % session["turns"]
    return None, ""


# ---------------------------------------------------------------- 上下文包
# 核心资产：给坐席的是"结构化交接包"，不是聊天记录原文。
# LLM 摘要留钩子，MVP 用确定性模板保证字段不丢、可测、可解释。
def build_packet(c, session, trigger_type, reason):
    transcript = json.loads(session["transcript"])
    facts, actions, evidence = [], [], []

    for t in transcript:
        if t.get("facts"):
            facts.extend(t["facts"] if isinstance(t["facts"], list) else [t["facts"]])
        if t.get("action"):
            actions.append({"action": t["action"], "result": t.get("action_result", "未知")})
        if t.get("ref"):
            evidence.append(t["ref"])
    facts = list(dict.fromkeys([f for f in facts if f]))
    actions = actions[-6:]

    user_turns = [t["content"] for t in transcript if t.get("role") == "user"]
    last_ask = user_turns[-1] if user_turns else ""

    summary = (
        "用户 %s 通过 %s 咨询「%s」，共 %d 轮。AI 已尝试自助处理但触发 %s：%s。"
        "最后一次用户诉求：%s" % (
            session["user_id"], session["channel"], session["intent"] or "未识别",
            session["turns"], trigger_type, reason, last_ask[:80])
    )
    unresolved = "用户诉求「%s」未在自助链路中得到闭环；触发原因：%s" % (last_ask[:80], reason)

    suggest = {
        "sentiment": "先安抚情绪，不要再复述规则；直接给出处理方案与时限",
        "explicit_request": "直接接续最后一问，禁止让用户重述问题",
        "tool_failure": "核对工具失败原因，必要时手工执行该动作",
        "sensitive_action": "核验身份后走人工授权流程",
        "low_confidence": "基于已确认事实做澄清，只问缺失的那一项",
        "repeated_intent": "跳过已尝试动作，换路径处理",
        "max_turns": "直接给结论或升级二线",
    }.get(trigger_type, "接续上下文闭环处理")

    rule = c.execute("SELECT * FROM routing_rules WHERE trigger_type=? AND enabled=1",
                     (trigger_type,)).fetchone()
    return {
        "session_id": session["id"], "trigger_type": trigger_type, "trigger_reason": reason,
        "skill_group": rule["skill_group"] if rule else "通用客服组",
        "priority": rule["priority"] if rule else 2,
        "sla_minutes": rule["sla_minutes"] if rule else 30,
        "summary": summary,
        "known_facts": facts,
        "attempted_actions": actions,
        "unresolved": unresolved,
        "suggested_next": suggest,
        "evidence": list(dict.fromkeys(evidence))[:8],
    }


def create_packet(c, p):
    pid = str(uuid.uuid4())
    c.execute(
        """INSERT INTO handoff_packets
        (id,session_id,trigger_type,trigger_reason,status,skill_group,priority,sla_minutes,
         summary,known_facts,attempted_actions,unresolved,suggested_next,evidence,created_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (pid, p["session_id"], p["trigger_type"], p["trigger_reason"], "pending",
         p["skill_group"], p["priority"], p["sla_minutes"], p["summary"],
         json.dumps(p["known_facts"], ensure_ascii=False),
         json.dumps(p["attempted_actions"], ensure_ascii=False),
         p["unresolved"], p["suggested_next"],
         json.dumps(p["evidence"], ensure_ascii=False), time.time()),
    )
    c.execute("UPDATE sessions SET status='handoff' WHERE id=?", (p["session_id"],))
    log_event(c, pid, "triggered", payload={"rule": p["trigger_type"], "reason": p["trigger_reason"]})
    log_event(c, pid, "routed", payload={"group": p["skill_group"], "priority": p["priority"],
                                        "sla_minutes": p["sla_minutes"]})
    return pid


# ---------------------------------------------------------------- 业务接口
def api_create_session(body):
    sid = body.get("id") or str(uuid.uuid4())
    with db() as c:
        c.execute(
            "INSERT OR REPLACE INTO sessions (id,user_id,channel,intent,created_at,status,turns,confidence,transcript) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (sid, body.get("user_id", "anonymous"), body.get("channel", "web"),
             body.get("intent", ""), time.time(), "agent", 0,
             body.get("confidence", 0.9), "[]"),
        )
    return {"session_id": sid}


def api_message(sid, body):
    """原 Agent 每轮把消息旁路推过来；命中规则即生成交接包并挂起会话。"""
    with db() as c:
        s = row(c.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone())
        if not s:
            return {"error": "session not found"}, 404
        if s["status"] != "agent":
            return {"error": "session already handed off", "status": s["status"]}, 409

        msg = {
            "role": body.get("role", "user"), "content": body.get("content", ""),
            "intent": body.get("intent", s["intent"]), "facts": body.get("facts"),
            "action": body.get("action"), "action_result": body.get("action_result"),
            "ref": body.get("ref"), "confidence": body.get("confidence", s["confidence"]),
        }
        transcript = json.loads(s["transcript"])
        transcript.append(msg)
        c.execute(
            "UPDATE sessions SET transcript=?, turns=?, confidence=? WHERE id=?",
            (json.dumps(transcript, ensure_ascii=False), s["turns"] + 1,
             msg["confidence"], sid),
        )
        s = row(c.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone())

        trigger, reason = evaluate_trigger(s, msg, body)
        if trigger:
            p = build_packet(c, s, trigger, reason)
            pid = create_packet(c, p)
            return {"handoff": True, "packet_id": pid, "trigger": trigger,
                    "reason": reason, "skill_group": p["skill_group"],
                    "priority": p["priority"], "sla_minutes": p["sla_minutes"]}, 200
        return {"handoff": False, "turns": s["turns"]}, 200


def serialize(p, full=False):
    d = dict(p)
    d["elapsed_s"] = round(time.time() - d["created_at"])
    d["sla_left_s"] = max(0, d["sla_minutes"] * 60 - d["elapsed_s"])
    if full:
        for k in ("known_facts", "attempted_actions", "evidence"):
            d[k] = json.loads(d[k] or "[]")
    else:
        for k in ("known_facts", "attempted_actions", "evidence"):
            d.pop(k, None)
    return d


def api_queue():
    with db() as c:
        rs = c.execute(
            "SELECT * FROM handoff_packets WHERE status IN ('pending','claimed') "
            "ORDER BY priority ASC, created_at ASC").fetchall()
        return {"queue": [serialize(r) for r in rs]}


def api_detail(pid):
    with db() as c:
        p = row(c.execute("SELECT * FROM handoff_packets WHERE id=?", (pid,)).fetchone())
        if not p:
            return {"error": "packet not found"}
        evs = [dict(e) for e in c.execute(
            "SELECT event_type,actor,payload,created_at FROM handoff_events "
            "WHERE packet_id=? ORDER BY created_at", (pid,)).fetchall()]
        for e in evs:
            e["payload"] = json.loads(e["payload"])
        s = row(c.execute("SELECT * FROM sessions WHERE id=?", (p["session_id"],)).fetchone())
        return {"packet": serialize(p, full=True), "events": evs,
                "transcript": json.loads(s["transcript"]) if s else []}


def api_claim(pid, body):
    with db() as c:
        p = row(c.execute("SELECT * FROM handoff_packets WHERE id=?", (pid,)).fetchone())
        if not p:
            return {"error": "packet not found"}, 404
        c.execute("UPDATE handoff_packets SET status='claimed', claimed_at=? WHERE id=?",
                  (time.time(), pid))
        log_event(c, pid, "claimed", actor=body.get("agent", "agent_01"))
    return {"ok": True}


def api_resolve(pid, body):
    """办结 + 反馈回写：这两个字段是规则与摘要迭代的唯一数据飞轮。"""
    with db() as c:
        p = row(c.execute("SELECT * FROM handoff_packets WHERE id=?", (pid,)).fetchone())
        if not p:
            return {"error": "packet not found"}, 404
        c.execute("UPDATE handoff_packets SET status='resolved', resolved_at=? WHERE id=?",
                  (time.time(), pid))
        c.execute("UPDATE sessions SET status='closed' WHERE id=?", (p["session_id"],))
        c.execute("INSERT INTO feedback VALUES (?,?,?,?,?,?,?)",
                  (str(uuid.uuid4()), pid, int(body.get("trigger_correct", 1)),
                   int(body.get("packet_sufficient", 1)), int(body.get("repeat_questions", 0)),
                   body.get("note", ""), time.time()))
        log_event(c, pid, "resolved", actor=body.get("agent", "agent_01"),
                  payload={"resolution": body.get("resolution", "")})
    return {"ok": True}


def api_metrics():
    """刻意不把"自动化率/替代率"列为成功指标。"""
    with db() as c:
        total = c.execute("SELECT COUNT(*) FROM handoff_packets").fetchone()[0]
        fb = [dict(r) for r in c.execute("SELECT * FROM feedback").fetchall()]
        times = [r[0] - r[1] for r in c.execute(
            "SELECT resolved_at, claimed_at FROM handoff_packets "
            "WHERE resolved_at IS NOT NULL AND claimed_at IS NOT NULL").fetchall()]
        by_trigger = [dict(r) for r in c.execute(
            "SELECT trigger_type, COUNT(*) n FROM handoff_packets GROUP BY trigger_type "
            "ORDER BY n DESC").fetchall()]
        by_group = [dict(r) for r in c.execute(
            "SELECT skill_group, COUNT(*) n FROM handoff_packets GROUP BY skill_group").fetchall()]
    n = len(fb) or 1
    return {
        "handoff_count": total,
        "feedback_count": len(fb),
        "repeat_question_rate": round(sum(f["repeat_questions"] for f in fb) / n, 3),
        "trigger_precision": round(sum(f["trigger_correct"] for f in fb) / n, 3),
        "packet_sufficiency": round(sum(f["packet_sufficient"] for f in fb) / n, 3),
        "avg_handle_s": round(sum(times) / len(times), 1) if times else None,
        "by_trigger": by_trigger, "by_group": by_group,
        "note": "不以自动化率/替代率作为成功指标",
    }


# ---------------------------------------------------------------- 坐席工作台
HTML = r"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>转人工编排 · 坐席工作台</title>
<style>
*{box-sizing:border-box}body{margin:0;font:14px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif;background:#f5f6f8;color:#1c2026}
header{background:#111827;color:#fff;padding:14px 24px;display:flex;align-items:center;gap:14px}
header h1{font-size:16px;margin:0;font-weight:600}header span{font-size:12px;color:#9ca3af}
.wrap{display:grid;grid-template-columns:360px 1fr;gap:16px;padding:16px 24px;height:calc(100vh - 52px)}
.panel{background:#fff;border:1px solid #e5e7eb;border-radius:10px;overflow:auto;padding:16px}
.panel h2{font-size:13px;color:#6b7280;margin:0 0 12px;font-weight:600;letter-spacing:.5px}
.card{border:1px solid #e5e7eb;border-left:3px solid #9ca3af;border-radius:8px;padding:12px;margin-bottom:10px;cursor:pointer}
.card:hover{border-color:#2563eb;background:#f8faff}.card.sel{border-color:#2563eb;background:#eff6ff}
.card.p0{border-left-color:#dc2626}.card.p1{border-left-color:#ea580c}.card.p2{border-left-color:#d97706}.card.p3{border-left-color:#6b7280}
.tag{display:inline-block;font-size:11px;padding:1px 7px;border-radius:4px;background:#f3f4f6;color:#4b5563;margin-right:6px}
.tag.red{background:#fee2e2;color:#b91c1c}.tag.blue{background:#dbeafe;color:#1d4ed8}
.meta{font-size:12px;color:#6b7280;margin-top:6px}.title{font-weight:600;font-size:13px;margin:6px 0}
.sec{margin-bottom:18px}.sec h3{font-size:13px;margin:0 0 8px;padding-bottom:6px;border-bottom:1px solid #f0f1f3}
.kv{display:grid;grid-template-columns:110px 1fr;gap:6px;font-size:13px;margin-bottom:6px}
.kv b{color:#6b7280;font-weight:400}
.box{background:#f9fafb;border:1px solid #eef0f2;border-radius:6px;padding:10px;font-size:13px}
ul{margin:4px 0;padding-left:20px;font-size:13px}li{margin:3px 0}
button{border:0;border-radius:6px;padding:8px 16px;font-size:13px;cursor:pointer;margin-right:8px}
.pri{background:#2563eb;color:#fff}.sec_b{background:#f3f4f6;color:#374151}
.chk{font-size:13px;margin-right:16px}input[type=number]{width:52px;padding:3px 6px;border:1px solid #d1d5db;border-radius:4px}
.empty{color:#9ca3af;font-size:13px;padding:30px 0;text-align:center}
pre{background:#f9fafb;border:1px solid #eef0f2;border-radius:6px;padding:10px;font-size:12px;overflow:auto;max-height:200px}
.mbar{display:flex;gap:18px;font-size:12px;color:#9ca3af;margin-left:auto}.mbar b{color:#fff;font-size:13px}
</style></head><body>
<header><h1>转人工编排 · 坐席工作台</h1><span>Handoff Orchestrator MVP</span>
<div class="mbar" id="mbar"></div></header>
<div class="wrap">
  <div class="panel"><h2>待办队列（按优先级 / SLA）</h2><div id="queue"></div>
    <h2 style="margin-top:20px">验收指标</h2><pre id="metrics"></pre></div>
  <div class="panel" id="detail"><div class="empty">从左侧选择一条交接单</div></div>
</div>
<script>
let sel=null, cache={};
async function J(u,o){const r=await fetch(u,o);return r.json()}
const P=['P0 紧急','P1 高','P2 中','P3 低'];
async function load(){
  const q=await J('/api/handoffs'); cache={}; q.queue.forEach(p=>cache[p.id]=p);
  document.getElementById('queue').innerHTML=q.queue.length?q.queue.map(p=>
   `<div class="card p${p.priority} ${sel===p.id?'sel':''}" onclick="pick('${p.id}')">
     <span class="tag ${p.priority<=1?'red':'blue'}">${P[p.priority]}</span>
     <span class="tag">${p.skill_group}</span>
     <span class="tag">${p.trigger_type}</span>
     <div class="title">${esc(p.unresolved.slice(0,60))}</div>
     <div class="meta">${p.status==='claimed'?'已认领':'待认领'} · SLA 剩余 ${Math.floor(p.sla_left_s/60)}分 · 会话 ${p.session_id.slice(0,8)}</div>
   </div>`).join(''):'<div class="empty">队列为空</div>';
  const m=await J('/api/metrics');
  document.getElementById('mbar').innerHTML=
    `交接单 <b>${m.handoff_count}</b> 重复提问率 <b>${m.repeat_question_rate}</b> 触发准确率 <b>${m.trigger_precision}</b> 包完整率 <b>${m.packet_sufficiency}</b>`;
  document.getElementById('metrics').textContent=JSON.stringify(m,null,2);
}
function esc(s){return (s||'').replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]))}
async function pick(id){sel=id;await load();const d=await J('/api/handoffs/'+id);
 const p=d.packet, c=p.status;
 const li=a=>a.length?'<ul>'+a.map(x=>`<li>${esc(typeof x==='string'?x:JSON.stringify(x))}</li>`).join('')+'</ul>':'<div class="box">无</div>';
 document.getElementById('detail').innerHTML=`
  <div class="sec"><h3>交接单 ${esc(p.id.slice(0,8))} · ${P[p.priority]} · ${esc(p.skill_group)}</h3>
   <div class="kv"><b>触发规则</b><span>${esc(p.trigger_type)}</span></div>
   <div class="kv"><b>触发原因</b><span>${esc(p.trigger_reason)}</span></div>
   <div class="kv"><b>SLA</b><span>${p.sla_minutes} 分钟，剩余 ${Math.floor(p.sla_left_s/60)} 分</span></div>
   <div class="kv"><b>状态</b><span>${esc(p.status)}</span></div></div>
  <div class="sec"><h3>一句话摘要</h3><div class="box">${esc(p.summary)}</div></div>
  <div class="sec"><h3>已确认事实（不用再问）</h3>${li(p.known_facts)}</div>
  <div class="sec"><h3>AI 已尝试动作（别重复）</h3>${li(p.attempted_actions)}</div>
  <div class="sec"><h3>未解决点</h3><div class="box">${esc(p.unresolved)}</div></div>
  <div class="sec"><h3>建议下一步</h3><div class="box">${esc(p.suggested_next)}</div></div>
  <div class="sec"><h3>证据 / 关联单据</h3>${li(p.evidence)}</div>
  <div class="sec"><h3>流转事件</h3>${li(d.events.map(e=>e.event_type+' · '+e.actor))}</div>
  <div class="sec"><h3>原始会话（折叠，默认不看）</h3><pre>${esc(JSON.stringify(d.transcript,null,2))}</pre></div>
  <div class="sec">
   ${c==='pending'?`<button class="pri" onclick="claim()">认领并载入上下文</button>`:''}
   ${c!=='resolved'?`<button class="pri" onclick="resolve()">办结并回写反馈</button>`:'<div class="box">已办结</div>'}
   <div style="margin-top:12px">
    <label class="chk"><input type="checkbox" id="tc" checked> 触发准确</label>
    <label class="chk"><input type="checkbox" id="ps" checked> 上下文包够用</label>
    <label class="chk">重复提问 <input type="number" id="rq" value="0" min="0"></label>
   </div></div>`;
}
async function claim(){await J('/api/handoffs/'+sel+'/claim',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});pick(sel)}
async function resolve(){await J('/api/handoffs/'+sel+'/resolve',{method:'POST',headers:{'Content-Type':'application/json'},
 body:JSON.stringify({trigger_correct:document.getElementById('tc').checked?1:0,
 packet_sufficient:document.getElementById('ps').checked?1:0,
 repeat_questions:+document.getElementById('rq').value})});load();pick(sel)}
load();setInterval(load,15000);
</script></body></html>"""


# ---------------------------------------------------------------- HTTP 层
class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def body(self):
        n = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        p = urlparse(self.path).path
        if p == "/":
            b = HTML.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif p == "/api/handoffs":
            self.send(api_queue())
        elif p == "/api/metrics":
            self.send(api_metrics())
        elif p.startswith("/api/handoffs/"):
            self.send(api_detail(p.split("/")[-1]))
        else:
            self.send({"error": "not found"}, 404)

    def do_POST(self):
        p = urlparse(self.path).path
        b = self.body()
        parts = p.strip("/").split("/")
        if p == "/api/sessions":
            self.send(api_create_session(b))
        elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "messages":
            r, c = api_message(parts[2], b)
            self.send(r, c)
        elif len(parts) == 4 and parts[:2] == ["api", "handoffs"]:
            fn = {"claim": api_claim, "resolve": api_resolve}.get(parts[3])
            if fn:
                self.send(fn(parts[2], b))
            else:
                self.send({"error": "not found"}, 404)
        else:
            self.send({"error": "not found"}, 404)


if __name__ == "__main__":
    init_db()
    print("Handoff Orchestrator MVP → http://127.0.0.1:%d" % PORT)
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
