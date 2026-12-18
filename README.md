# 商家运营 Agent · 父子协作 Demo

零第三方依赖（Python 3 标准库 + 原生 HTML/JS），用本地 Ollama 跑通「**总管拆任务 → 子 Agent 并发取数分析 → 人工审批写操作 → 总管汇总**」的完整链路。

架构思路参考了两个项目（只借鉴模式，不引入它们的代码或依赖）：

- **DeerFlow**：Supervisor 拆解任务、子 Agent 上下文隔离并发执行、SSE 事件流实时回传前端
- **LoopForge**：写操作必须经过人工审批门，执行后写入审计日志

## 运行

```bash
# 1. 确保本地 Ollama 可用，并且有模型（本项目默认 qwen2.5:0.5b）
curl http://localhost:11434/api/tags

# 2. 启动服务（默认 http://127.0.0.1:8765 ）
cd merchant-ops-agent
python3 server.py
```

也可以完全离线用规则模式演示（不调模型，秒出结果）：

```bash
LLM_DISABLED=1 python3 server.py
```

### 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `OLLAMA_BASE_URL` | `http://localhost:11434/v1` | Ollama 的 OpenAI 兼容地址 |
| `OLLAMA_MODEL` | `qwen2.5:0.5b` | 0.5b 是为了在这台 Intel Mac 的 Docker 里也能交互；质量优先可换 `qwen2.5:3b`（约 1 token/s，并需几分钟加载） |
| `PLAN_LLM` | `0` | `1` 时让总管用模型输出 JSON 任务计划（失败自动降级规则） |
| `SUBAGENT_LLM` | `0` | `1` 时让每个子 Agent 用模型写分析摘要（失败自动降级规则） |
| `LLM_DISABLED` | - | `1` 强制走规则降级，用于离线演示/测试 |
| `LLM_TIMEOUT` | `300` | 单次模型调用超时 |
| `APPROVAL_TIMEOUT` | `300` | 审批等待超时（超时自动取消写操作） |
| `PORT` | `8765` | 服务端口 |

在更快的机器上（或 Apple Silicon 原生 Ollama），推荐：

```bash
OLLAMA_MODEL=qwen2.5:3b PLAN_LLM=1 SUBAGENT_LLM=1 python3 server.py
```

## 使用

打开 `http://127.0.0.1:8765`：

- 左侧对话，右侧实时显示协作树（总管 → 子 Agent → 工具调用 → 摘要）
- 示例按钮：
  - **诊断转化下滑**：总管派给数据诊断 + 商品优化两个子 Agent，并发取数，总管流式汇总
  - **投放 ROI 分析**：只派投放分析子 Agent
  - **改价（走审批）**：执行 Agent 只能提出申请，弹出审批卡片，点「批准执行」才会真正改价并写审计日志
  - **诊断 + 改价**：一次任务同时包含只读分析 + 需要审批的写操作

## 文件结构

```
merchant-ops-agent/
├── server.py           # HTTP 服务：静态页 + POST /api/chat (SSE) + POST /api/approve
├── agents.py           # 总管（拆解/汇总）、子 Agent、LLM 客户端、审批门
├── data.py             # 模拟商家数据 + 只读工具 + 写工具（change_price）
├── static/index.html   # 前端：对话 + 协作树 + 审批卡片（原生 JS）
└── README.md
```

## 关键事件流（`POST /api/chat` 返回 SSE）

| 事件 | 含义 |
|---|---|
| `session` / `supervisor_start` / `plan` | 会话开始、总管拆解出的子任务 |
| `agent_start` | 某个子 Agent 开始执行 |
| `tool_call` / `tool_result` | 子 Agent 调用数据工具的入参与结果 |
| `agent_thinking` | 子 Agent 正在调用模型写结论（开启 `SUBAGENT_LLM` 时） |
| `agent_done` | 子 Agent 完成，带摘要和状态 |
| `approval_required` | 执行 Agent 提出写操作申请，SSE 连接保持等待 |
| `agent_approved` / `action_rejected` | 人工审批结果（批准 / 拒绝 / 超时） |
| `supervisor_synthesis_start` / `final_start` / `final_delta` / `final` | 总管汇总，其中 `final_delta` 是模型流式输出的增量 |
| `done` / `error` | 结束或异常 |

审批接口：`POST /api/approve`，body：`{"approval_id":"ap_xxx","approved":true}`

其他接口：
- `GET /api/health`：模型可用性、当前配置
- `GET /api/snapshot`：商品当前价格与审计日志

## 为什么默认是「规则 + 流式模型汇总」的混合模式

实测这台 Intel Mac（i7-9750H / 16GB）上 Docker 里的 Ollama：

- `qwen2.5:3b`：加载约 3 分钟，生成约 1 token/s
- `qwen2.5:0.5b`：加载约 10 秒，生成约 3~4 token/s

5 个 Agent 各调用一次模型在 3b 上要十几分钟，所以默认把「拆解、取数、子 Agent 摘要」用确定性规则完成，只把最终汇总交给模型流式输出（约 20~60 秒，边出边渲染）。规划与子 Agent 摘要的 LLM 代码路径仍然保留，用环境变量即可打开。

## 面试可以怎么讲

1. **为什么父子 Agent 要上下文隔离**：子 Agent 只拿到自己的任务和数据工具，返回压缩后的结论；总管上下文不会被原始 JSON 撑爆。
2. **为什么并发**：三个分析 Agent 互不依赖，用 `ThreadPoolExecutor` 并发；前端靠同一个 SSE 流按 `agent` 字段组装各自的卡片。
3. **为什么写操作必须审批**：LLM 可能误判/幻觉，改价、发券是不可逆业务动作，需要「提出方案 → 人工确认 → 执行 → 审计」。审批用 `threading.Event` 阻塞当前执行线程，SSE 连接保持不断开，超时自动取消。
4. **降级设计**：LLM 超时/不可用会熔断（`_LLM_DOWN_UNTIL`），规划、子 Agent 摘要、最终汇总各自有规则兜底，前端标注「规则摘要/规则降级」。
5. **小模型的工程取舍**：模型只负责它擅长的语言汇总；取数与计算交给确定性工具，避免小模型算错转化率、编造数字。
6. **和真实系统的差距**：多租户隔离、工具网关鉴权/限流、幂等键、定时巡检、持久化（现在是内存态）、真实平台 API 适配。
