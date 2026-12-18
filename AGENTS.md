# AGENTS.md

本文件面向在本仓库中工作的 AI 编码 Agent 与人类贡献者。改动前先读完本文件。

## 项目一句话

商家运营 Agent 的父子协作 Demo：Supervisor 拆任务 → 子 Agent 并发取数/Function Calling → 写操作人工审批 → Supervisor 流式汇总。零第三方依赖（Python 3 标准库 + SQLite + 原生 JS），模型走本地 Ollama 的 OpenAI 兼容接口。

## 运行与自检

```bash
# 启动（默认 http://127.0.0.1:8765）
python3 server.py --port 8765

# 不调模型、规则降级，秒出结果（测试/离线演示用）
LLM_DISABLED=1 python3 server.py

# 语法检查
python3 -m py_compile server.py agents.py data.py persistence.py

# 后端测试（29 个，unittest，不依赖 pytest/网络）
python3 -m unittest discover -s tests -v

# 离线评测集（16 条）
python3 evals/run_eval.py

# 健康检查 / 当前店铺状态 / 会话
curl -s http://127.0.0.1:8765/api/health
curl -s http://127.0.0.1:8765/api/snapshot
curl -s http://127.0.0.1:8765/api/sessions
```

`LLM_DISABLED=1` 时只有**审批链路**会阻塞等待人工确认（默认最多 300 秒），写自动化测试时记得在收到 `approval_required` 后调用 `agents.resolve_approval(approval_id, True/False)`，或把 `APPROVAL_TIMEOUT` 调小。

## 文件职责

| 文件 | 职责 | 不要放什么 |
|---|---|---|
| `server.py` | HTTP 路由、SSE 帧写出（`id: seq` + `data:`）、取消/审批/会话接口、静态文件 | 不要放业务编排 / 提示词 |
| `agents.py` | 总管规划与汇总、子 Agent 执行、Function Calling 循环、LLM 调用与熔断、审批门 | 不要放 HTTP / `wfile` 相关代码 |
| `data.py` | SQLite 种子数据、只读工具、写工具 `change_price`、审计日志 | 不要让 LLM 直接改数据库价格 |
| `persistence.py` | 会话、消息、事件（递增 seq）、审批单的 SQLite 持久化 | 不要放业务判断 |
| `static/index.html` | 单文件前端：对话、协作树、工具耗时、审批 Diff 卡片、Markdown 渲染、停止/恢复 | 不要引入 npm / CDN 依赖 |
| `tests/` | `test_units.py`（mock 模型/审批门/持久化）与 `test_server.py`（真实子进程 HTTP/SSE） | 不要在测试里依赖真实 LLM |
| `evals/` | 离线评测用例与脚本 | 不要把通过率写死 |
| `render.yaml` / `Dockerfile` | 部署配置，默认规则降级模式 | — |

## 环境变量（改配置时同步更新 `server.py` 顶部 docstring 和 `README.md`）

| 变量 | 默认 | 说明 |
|---|---|---|
| `OLLAMA_BASE_URL` | `http://localhost:11434/v1` | Ollama OpenAI 兼容地址 |
| `OLLAMA_MODEL` | `qwen2.5:0.5b` | 本机 Docker 里 3b 只有约 1 token/s；0.5b 常不发起 tool_calls |
| `PLAN_LLM` | `0` | `1` 让总管用模型输出 JSON 计划 |
| `SUBAGENT_LLM` | `0` | `1` 让子 Agent 走真实 Function Calling 工具循环 |
| `MAX_TOOL_ROUNDS` | `3` | 工具循环最大轮数，超轮后强制总结 |
| `LLM_DISABLED` | - | `1` 强制规则降级 |
| `LLM_TIMEOUT` / `LLM_MAX_TOKENS` | `300` / `260` | 单次模型调用超时与默认输出上限 |
| `APPROVAL_TIMEOUT` | `300` | 审批等待秒数，超时自动取消写操作 |
| `MOPS_DB` | `./merchant_ops.db` | SQLite 路径（店铺数据 + 会话/审批/审计共用） |
| `HOST` / `PORT` | `127.0.0.1` / `8765` | 监听地址与端口，部署用 `HOST=0.0.0.0` |

## 必须守住的不变量

1. **写操作必须过审批门**：`executor` 不能直接调用 `change_price`，也不接入分析 Agent 的 Function Calling 工具循环；只能先 emit `approval_required`，等 `threading.Event` 被 `resolve_approval` 唤醒且 `approved=True` 后才可调用写工具并写审计日志。拒绝 / 超时 / 取消一律不得修改商品价格。即使模型/用户话术说「不用审批」也不能绕过。
2. **SSE 事件契约**：事件类型（`user_message`、`session`、`notice`、`supervisor_start`、`plan`、`agent_start`、`agent_thinking`、`tool_loop_fallback`、`tool_call`、`tool_result`、`approval_required`、`agent_approved`、`action_rejected`、`agent_done`、`supervisor_synthesis_start`、`final_start`、`final_delta`、`final`、`cancelled`、`done`、`error`）是前后端约定，每个事件落库时还会被 `persistence.append_event` 加上会话内递增 `seq` 并作为 SSE `id:` 下发。新增/改名必须同时改 `agents.py`、`static/index.html` 的 `onEvent` 和 `README.md`。
3. **事件处理必须幂等**：前端的 `onEvent` 同时用于实时流和断线/刷新后的回放，`processEvent` 通过 `seq <= lastSeq` 去重；不要写依赖「只触发一次」的副作用。
4. **并发安全**：子 Agent 在线程池里并发执行；同一轮多个 tool_calls 也并发执行。`server.py` 的 `emit` 已加写锁；`persistence.append_event` 用模块级 `_WRITE_LOCK` 保证 seq 连续；SQLite 连接每次独立创建。新增共享状态必须显式加锁。
5. **Function Calling 协议细节**：回填 `role=tool` 消息必须带对应 `tool_call_id` 且顺序与 `tool_calls` 一致；工具参数必须先经 `validate_tool_args` 校验；不在 `AGENTS[agent]["tools"]` 白名单内的工具直接拒绝；模型首轮不调用工具、出错、或**没有任何一次成功工具结果**时要回退规则并 emit `tool_loop_fallback`（不能信任模型在无数据时的总结）。只读工具的 schema 保留可选 `days` 参数（1~30），因为 `qwen2.5:3b` 会给无参工具自动补 `{"days": 7}`。
6. **LLM 失败必须降级不崩溃**：所有 LLM 调用走 `llm_or_none` / `stream_llm` / `raw_chat` 并在外层兜底；失败会触发 `_mark_down()` 熔断（90 秒内不再尝试）。规则兜底文案在 `_fallback_summary` 和 `_rule_plan`。
7. **Python 3.9 + 标准库**：本机是 Python 3.9.6。不要用 `X | Y` 类型注解、`match` 语句、`tomllib` 等 3.10+ 特性；不要引入 pip 依赖，除非同时更新本文件、README 并说明理由。
8. **前端安全**：Markdown 渲染必须保持「先转义 HTML 再做有限 Markdown 转换」，禁止直接 `innerHTML = 模型原文` 或引入 `marked` 后不消毒。

## 改动指南

- **加一个子 Agent**：在 `agents.py` 的 `AGENTS` 加条目（含 `title/desc/tools/default_instruction`）→ 在 `TOOL_FUNCS` 与 `TOOL_SCHEMAS` 注册工具 → `_rule_plan` 加路由关键词 → `_fallback_summary` 加规则摘要 → `data.py` 加数据/工具 → 在 `evals/cases.json` 补用例 → README 同步。
- **加一个写操作**：在 `data.py` 加函数并写审计日志 → 在 `agents.py` 的 `AGENTS["executor"]` 与 `_run_executor_impl` 中解析意图、校验参数、走 `approval_required` 审批门，不得绕过；前端审批卡片若字段不同需同步渲染。
- **加一个事件**：确定是否带 `agent`/`approval_id`/`seq` → `agents.py` emit → `static/index.html` 的 `onEvent` 处理（注意回放幂等）→ README 事件表。
- **改前端**：保持 `static/index.html` 单文件、中文界面、无外部资源；改完用 `node --check` 校验内联脚本（提取 `<script>` 内容），并尽量在浏览器实测停止生成、刷新恢复、审批通过/拒绝。
- **改数据库 schema**：同时改 `data.py` / `persistence.py` 的 `CREATE TABLE IF NOT EXISTS`，并考虑已有 `merchant_ops.db` 的兼容；测试使用临时库路径 `data.configure(tmp)`。
- **改审批/取消**：确保 `/api/cancel` 同时取消 PENDING_APPROVALS 中该会话的等待项；取消后 emit `action_rejected(reason=cancelled)`、`cancelled`、`done(cancelled=True)`。

## 已知坑

- 审批阻塞的是执行 Agent 的线程（`event.wait`），SSE 连接保持打开直到审批返回或超时；不要改成轮询。
- `_LLM_DOWN_UNTIL` 是模块级全局变量；单元测试里通过 `agents._mark_down(10**9)` 禁用真实模型，`setUp/tearDown` 注意恢复。`LLM_DISABLED=1` 只在 `server.py` 启动路径里触发 `agents._mark_down()`，直接 `import agents` 的脚本不会自动禁用 LLM。
- `data.configure(db_path)` 会切换全局 `DB_PATH` 并初始化 schema；`persistence` 每次操作前都会 `_init()` 确保表存在。
- 0.5b 小模型对 tools 提示不稳定，经常不返回 `tool_calls` 而走 `tool_loop_fallback`；`qwen2.5:3b` 实测可发起 tool_call 并基于工具结果总结（加载后单轮循环约 20 秒）。日常协议测试用 mock 模型避免依赖真实 LLM。
- 前端 `onEvent("done")` 会刷新会话/状态；如果改了事件字段，记得回放路径（`loadSession` / `resumeLoop`）也能正确处理。
- 测试终止残留进程：后台服务用 `nohup python3 server.py > /tmp/merchant-ops-agent.log 2>&1 &` 启动，端口 8765 被占用时先确认是不是本项目的旧进程。
- Ollama 首次加载模型很慢（3b 约 3 分钟），超时先看 `docker logs reactive_resume-ollama-1`。
- Render 免费实例磁盘是临时的，`MOPS_DB=/tmp/merchant_ops.db` 重启即重置；这只是在线 Demo，不是多租户生产方案。

## 完成定义（DoD）

- 改完 `python3 -m py_compile server.py agents.py data.py persistence.py` 通过；
- `python3 -m unittest discover -s tests` 全部通过（含 Function Calling mock、审批通过/拒绝/超时/取消、SSE 集成）；
- `python3 evals/run_eval.py` 全部通过；
- 若改了前端：内联 JS `node --check` 通过；浏览器无 console error；审批卡片状态能落到「已批准并执行完成 ✓」/「已拒绝，未做任何修改」；刷新能恢复会话；停止按钮能取消运行中的任务；
- README / 本文件与实际行为保持一致。
