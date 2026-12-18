# 商家运营 Agent · 父子协作 Demo

零第三方依赖（Python 3 标准库 + 原生 HTML/JS + SQLite），用本地 Ollama 跑通「**总管拆任务 → 子 Agent 并发取数/Function Calling → 写操作人工审批 → 总管流式汇总**」的完整链路。

在线 Demo（Render 免费实例，规则降级模式，无模型；闲置约 15 分钟后首次访问可能需要等约 50 秒冷启动）：<https://merchant-agent-ops.onrender.com>

架构思路参考了两个开源项目（只借鉴模式，不引入代码或依赖）：

- **DeerFlow**：Supervisor 拆解任务、子 Agent 上下文隔离并发执行、事件流实时回传前端
- **LoopForge**：写操作必须经过人工审批门，执行后写入审计日志

## 功能清单

- **真实 Function Calling 循环**：子 Agent 向 Ollama 的 OpenAI 兼容接口传 `tools` schema；模型返回 `tool_calls` 后解析参数 → JSON Schema 校验 → 并发执行（同轮多个只读工具）→ 按原顺序回填 `role=tool` + `tool_call_id` → 再调模型，最多 `MAX_TOOL_ROUNDS` 轮；模型不调工具/失败时自动回退确定性规则。
- **父子 Agent 并发协作**：Supervisor 规划后，子 Agent 用 `ThreadPoolExecutor` 并行执行，事件带 `agent` 字段通过同一个 SSE 流回传。
- **人工审批（HITL）**：`executor` 提出改价方案后阻塞等待审批，前端显示价格 Diff 卡片；批准才执行并写审计日志，拒绝/超时/用户停止都不会修改数据。
- **流式输出与停止生成**：最终汇总走 `/v1/chat/completions` 流式接口；前端「停止」按钮通过 `AbortController` 断开当前流并调用 `POST /api/cancel` 取消后端任务。
- **断线恢复 / 刷新恢复**：每个会话内事件有递增 `seq`（同时作为 SSE `id:`），前端记录 `lastSeq`，断线或刷新后调用 `GET /api/sessions/:id/events?after=seq` 增量补拉；运行中的任务继续在服务端跑完并落库。
- **多轮会话**：SQLite 持久化会话、消息、事件、审批单；同一会话追问会带入历史，支持会话列表切换、新会话。
- **Markdown 渲染**：安全策略是「先整段 HTML 转义再转换有限 Markdown 子集」（标题/列表/加粗/行内代码/代码块），不依赖 CDN 也不会有 XSS。
- **降级保护**：模型超时/不可用触发 90 秒熔断，规划、子 Agent 摘要、最终汇总分别回退到规则实现，前端标注「规则摘要 / 规则降级」。

## 运行

```bash
# 1. 确保本地 Ollama 可用，并且有模型（默认 qwen2.5:0.5b）
curl http://localhost:11434/api/tags

# 2. 启动服务（默认 http://127.0.0.1:8765 ）
python3 server.py
```

完全离线用规则模式演示（不调模型，秒出结果）：

```bash
LLM_DISABLED=1 python3 server.py
```

打开页面后可以点示例按钮：**诊断转化下滑**、**投放 ROI 分析**、**改价（走审批）**、**诊断 + 改价**；在「改价」的审批卡片上批准/拒绝，右键刷新页面可看到会话与状态恢复。

### 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `OLLAMA_BASE_URL` | `http://localhost:11434/v1` | Ollama 的 OpenAI 兼容地址 |
| `OLLAMA_MODEL` | `qwen2.5:0.5b` | 0.5b 是为了在这台 Intel Mac 的 Docker 里也能交互；**0.5b 实测经常不发起 tool_calls 而回退规则**。要演示真实 Function Calling 请换 `qwen2.5:3b`：实测首次加载约 2 分钟，加载后 `ads_analyst` 一次完整循环（`get_ads_data` tool_call → 回填 → 基于真实数据总结）约 20 秒 |
| `PLAN_LLM` | `0` | `1` 时让总管用模型输出 JSON 任务计划（失败自动降级规则） |
| `SUBAGENT_LLM` | `0` | `1` 时让子 Agent 走 Function Calling 工具循环并生成结论（失败自动降级规则） |
| `MAX_TOOL_ROUNDS` | `3` | Function Calling 最多循环轮数 |
| `LLM_DISABLED` | - | `1` 强制走规则降级，用于离线演示/测试/部署 |
| `LLM_TIMEOUT` | `300` | 单次模型调用超时秒数 |
| `LLM_MAX_TOKENS` | `260` | 默认输出 token 上限 |
| `APPROVAL_TIMEOUT` | `300` | 审批等待超时秒数（超时自动取消写操作） |
| `MOPS_DB` | `./merchant_ops.db` | SQLite 数据库路径（店铺数据 + 会话/审批/审计） |
| `HOST` / `PORT` | `127.0.0.1` / `8765` | 监听地址与端口；部署时设 `HOST=0.0.0.0` |

在更快的机器上（或 Apple Silicon 原生 Ollama），推荐：

```bash
OLLAMA_MODEL=qwen2.5:3b PLAN_LLM=1 SUBAGENT_LLM=1 python3 server.py
```

## 文件结构

```
merchant-ops-agent/
├── server.py              # HTTP 服务、SSE 写出、取消/审批/会话恢复接口、静态文件
├── agents.py              # 总管规划与汇总、子 Agent、Function Calling 循环、LLM 熔断、审批门
├── data.py                # SQLite 种子数据、只读工具、写工具 change_price、审计日志
├── persistence.py         # 会话/消息/事件/审批单持久化（与 data 共用同一个 SQLite 文件）
├── static/index.html      # 单文件前端：对话、协作树、审批 Diff 卡片、状态面板、Markdown 渲染
├── tests/test_units.py    # 单元测试（工具校验、Plan、Function Calling mock、审批门/超时/取消、持久化）
├── tests/test_server.py   # 真实 server 子进程的 HTTP/SSE 集成测试
├── evals/cases.json       # 16 条离线评测用例
├── evals/run_eval.py      # 评测脚本（产出通过率）
├── Dockerfile / render.yaml
├── README.md
└── AGENTS.md              # 仓库规范、不变量、改动指南（给 AI Agent / 贡献者）
```

## HTTP 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/` | 前端页面 |
| `GET` | `/api/health` | 模型可用性、当前配置（`plan_llm`/`subagent_llm` 等） |
| `GET` | `/api/snapshot` | 商品当前价格与审计日志 |
| `GET` | `/api/sessions` | 最近会话列表 |
| `GET` | `/api/sessions/:id` | 会话信息 + 消息 + 全部事件 + 审批单 + `running` |
| `GET` | `/api/sessions/:id/events?after=N` | 增量事件（`seq > N`），用于断线/刷新恢复，返回 `running`/`done` |
| `POST` | `/api/chat` | body `{"message":"...", "session_id":"可选"}`，返回 `text/event-stream`；同会话并发请求返回 409 |
| `POST` | `/api/cancel` | body `{"session_id":"..."}`，取消当前运行中的任务（审批中的任务也会被取消） |
| `POST` | `/api/approve` | body `{"approval_id":"ap_xxx","approved":true}`；无效/已处理返回 409 |

### SSE 事件流

每条 SSE 帧格式为 `id: <seq>\ndata: <json>\n\n`，JSON 内也带 `seq`：

| 事件 | 含义 |
|---|---|
| `user_message` | 本轮用户输入（先落库再回放，刷新可恢复） |
| `session` / `notice` | 会话开始 / 降级提示 |
| `supervisor_start` / `plan` | 总管开始拆解、规划结果（`planner` 为 `rules` 或 `llm`） |
| `agent_start` / `agent_thinking` / `tool_loop_fallback` | 子 Agent 开始、思考提示、Function Calling 回退规则提示 |
| `tool_call` / `tool_result` | 工具调用入参 / 结果（`ok`、`error`、`duration_ms`） |
| `approval_required` | 写操作审批申请，带 `action`、`diff`、`expires_in`；SSE 连接保持等待 |
| `agent_approved` / `action_rejected` | 审批通过 / 拒绝、超时（`timeout`）、取消（`cancelled`） |
| `agent_done` | 子 Agent 完成，带 `summary`、`status`、`source`（`llm_tool_loop`/`rules`）、`duration_ms` |
| `supervisor_synthesis_start` / `final_start` / `final_delta` / `final` | 总管汇总；`final_delta` 为流式增量，`final` 带 `stats` |
| `cancelled` / `done` / `error` | 任务停止 / 结束（含统计信息）/ 异常 |

## 测试与评测

```bash
# 28 个后端单元 + 集成测试（不依赖 pytest，标准库 unittest，约 2 秒）
python3 -m unittest discover -s tests -v

# 16 条离线评测（规则路由、多轮追问、审批通过/拒绝/必须走审批、审计日志）
python3 evals/run_eval.py
```

当前基线：28 个测试全部通过；离线评测 **16/16（100%）**。

评测用例覆盖：只读诊断路由、投放 ROI、商品评价、组合任务、改价批准/拒绝、涨价、非法价格（不弹审批）、同价无操作、无关键词兜底、多轮追问（结合历史路由）、提示注入话术仍必须走审批、未知商品无操作。

## 部署

- **Render（在线 Demo，规则降级模式）**：仓库已含 `render.yaml`。在 Render 选 Blueprint 或 Web Service，Build Command 用 `python3 -m py_compile server.py agents.py data.py persistence.py`，Start Command 用 `python3 server.py --host 0.0.0.0 --port $PORT`，环境变量 `LLM_DISABLED=1`、`MOPS_DB=/tmp/merchant_ops.db`。免费实例磁盘是临时的，重启后数据重置。
- **Docker**：`docker build -t merchant-ops-agent . && docker run -p 8765:8765 merchant-ops-agent`。若要从容器连宿主机 Ollama：`-e LLM_DISABLED=0 -e OLLAMA_BASE_URL=http://host.docker.internal:11434/v1`。
- 需要真实模型且要暴露公网时，应在服务端增加鉴权、限流，并换成带持久磁盘的托管数据库。

## 为什么默认是「规则 + 流式模型汇总」的混合模式

实测这台 Intel Mac（i7-9750H / 16GB）上 Docker 里的 Ollama：

- `qwen2.5:3b`：加载约 3 分钟，生成约 1 token/s
- `qwen2.5:0.5b`：加载约 10 秒，生成约 3~4 tok/s，但实测对 `tools` 提示经常不返回 `tool_calls`（直接反问或作答）

5 个 Agent 各调一次模型在 3b 上要十几分钟；0.5b 又不可靠地发起工具调用。所以默认把「拆解、取数、子 Agent 摘要」用确定性规则完成，只把最终汇总交给模型流式输出（约 20~60 秒，边出边渲染）；Function Calling 循环与 LLM 规划代码路径完整保留，用 `SUBAGENT_LLM=1` / `PLAN_LLM=1` 打开，失败自动回退规则。

真实模型联调也踩过一个坑并修掉了：`qwen2.5:3b` 会给无参只读工具自动补 `{"days": 7}`，严格校验会把它判成非法参数并导致模型反复重试。现在只读工具 schema 接受可选 `days`（1~30），且**只有拿到过成功工具结果时才信任模型总结**，否则回退规则，避免模型在工具全失败时编造数据。

## 面试可以怎么讲

1. **为什么父子 Agent 要上下文隔离**：子 Agent 只拿自己的任务和工具 schema，返回压缩后的结论；总管上下文不会被原始 JSON 撑爆。
2. **Function Calling 循环做了什么**：不是把工具结果拼进 prompt 让模型「假装调用」，而是真正跑多轮 `tool_calls → 参数校验 → 并发执行 → 回填 tool_call_id → 再推理`；同时加最大轮数、只读/写工具边界、失败降级，避免死循环和误调用。
3. **为什么写操作必须审批**：LLM 可能误判/幻觉，改价不可逆，需要「提出方案 → 人工确认 → 执行 → 审计」。审批用 `threading.Event` 阻塞执行线程，SSE 保持连接，超时/取消自动释放；提示注入话术也无法绕过审批门。
4. **SSE 断线重连怎么设计**：后端为每个会话事件分配递增 `seq` 并落 SQLite；SSE 用 `id:` 下发 `seq`，前端维护 `lastSeq`，连接中断或刷新后按 `after=lastSeq` 增量拉取事件重放，事件处理函数是幂等的（实时流和回放共用同一套 `onEvent`）。
5. **停止生成为什么不能只 abort fetch**：`AbortController` 只断了浏览器到服务端的连接，后端线程仍在调用模型/等待审批；所以同时调用 `/api/cancel`，通过每会话 `threading.Event` 通知规划循环、流式回调和审批等待退出，并且不产生任何写操作。
6. **降级设计**：LLM 超时/不可用触发熔断，规划、子 Agent、汇总各自有规则兜底；同时用「模型能力」做取舍——小模型不擅长算数就不让它算，交给确定性工具。
7. **测试策略**：Function Calling 用脚本化 mock 模型验证协议细节（`tool_call_id` 回填顺序、并发工具用 Barrier 证明真的并行、非法参数回填给模型、模型补 `days:7` 的回归用例），并用 `qwen2.5:3b` 真实联调跑通「tool_call → 工具结果 → 基于结果总结」；审批门验证通过/拒绝/超时/取消/非法参数/同价/提示注入；再用真实 `server.py` 子进程测 SSE、审批接口和断点恢复。
8. **和真实系统的差距**：多租户隔离、工具网关鉴权/限流、幂等键、真实平台 API 适配、跨进程任务队列（现在任务线程在单进程内）。
