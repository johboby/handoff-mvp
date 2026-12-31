# Handoff Orchestrator MVP

**在线阅读**：[GitHub](https://github.com/johboby/handoff-mvp) ｜ [Gitee](https://gitee.com/deepcy/handoff-mvp) ｜ [GitCode](https://gitcode.com/a313136031/handoff-mvp)
**详细文档**：[docs/index.md](docs/index.md)

![GitHub](https://img.shields.io/badge/GitHub-johboby-181717?logo=github) ![Gitee](https://img.shields.io/badge/Gitee-deepcy-C71D23?logo=gitee) ![GitCode](https://img.shields.io/badge/GitCode-a313136031-0096FF) ![License](https://img.shields.io/badge/License-MIT-green)


转人工编排层原型。**不做"替代客服"，只做异常时刻的无损交接。**

零第三方依赖，Python 3 标准库（`http.server` + `sqlite3`）实现。

## 运行

```bash
python3 app.py          # 启动 → http://127.0.0.1:8777
python3 seed_demo.py    # 另开终端，灌 7 个典型异常场景并跑通闭环
```

打开 `http://127.0.0.1:8777` 即为坐席工作台：左侧待办队列（按优先级 / SLA 排序），右侧交接包详情，可认领、办结并回写反馈。

`seed_demo.py` 覆盖 7 类触发规则各自命中：`sentiment` / `explicit_request` / `tool_failure` / `sensitive_action` / `low_confidence` / `repeated_intent` / `max_turns`。

## 文件

| 文件 | 说明 |
|---|---|
| `app.py` | 服务主程序：存储层、触发引擎、交接包生成、路由、业务接口、坐席工作台单页 |
| `seed_demo.py` | 演示数据与闭环验证脚本 |
| `handoff.db` | 运行时自动生成的 SQLite 库（可删后重跑） |

## 设计要点

- **旁路接入**：原 Agent 每轮把消息事件 POST 过来即可，不侵入主链路。
- **规则优先**：触发判定用可解释规则并配置化存表，误转可定位、可改、可回归。
- **交接包而非聊天记录**：`known_facts` / `attempted_actions` / `unresolved` / `suggested_next` 等结构化字段，原始 transcript 折叠在页面最底部。
- **反馈飞轮**：办结时回写 `trigger_correct` / `packet_sufficient` / `repeat_questions`，用于迭代规则库与包 schema。
- **不用自动化率当指标**：`/api/metrics` 只看重复提问率、触发准确率、包完整率、处理时长。

## 接口

```
POST /api/sessions
POST /api/sessions/{id}/messages      # 返回是否触发交接
GET  /api/handoffs                    # 待办队列
GET  /api/handoffs/{id}               # 交接包 + 流转事件 + 原始会话
POST /api/handoffs/{id}/claim
POST /api/handoffs/{id}/resolve      # 办结 + 反馈回写
GET  /api/metrics
```

完整立题、指标口径与两周排期见同级目录的 `MVP规格_转人工编排.md`。

## 相关项目

- [decision-ledger-mvp](https://github.com/johboby/decision-ledger-mvp) — 规则版本化 + 例外申请流 + 可回放决策卡
- [cognitive-retention-mvp](https://github.com/johboby/cognitive-retention-mvp) — 延迟给答案 + 主动回忆的抗依赖学习脚手架
- [publisher-skeleton](https://github.com/johboby/publisher-skeleton) — 本地、有审批、可恢复的半自动多平台发布工作台

## 联系与交流

- **公众号**：揽月界（企业介绍与产品动态）
- **邮箱**：samhoclub@163.com
- **微信**：cy321one
- **博客**：https://johboby.github.io/lanyuejie-blog/
- **问题反馈**：提交 [Issues](https://github.com/johboby/handoff-mvp/issues)，或通过邮箱/微信联系
