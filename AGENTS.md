# AGENTS.md

本文件面向在本仓库中工作的 AI 编码 Agent 与人类贡献者。改动前先读完本文件。

## 项目一句话

商家运营 Agent 的父子协作 Demo：Supervisor 拆任务 → 子 Agent 并发取数分析 → 写操作人工审批 → Supervisor 流式汇总。用本地 Ollama 跑模型，零第三方依赖。

## 运行与自检

```bash
# 启动（默认 http://127.0.0.1:8765）
python3 server.py --port 8765

# 不调模型、规则降级，秒出结果（测试/离线演示用）
LLM_DISABLED=1 python3 server.py

# 语法检查
python3 -m py_compile server.py agents.py data.py

# 健康检查 / 当前店铺状态
curl -s http://127.0.0.1:8765/api/health
curl -s http://127.0.0.1:8765/api/snapshot
```

`LLM_DISABLED=1` 时只有**审批链路**会阻塞等待人工确认（默认最多 300 秒），写自动化测试时记得在收到 `approval_required` 后调用 `agents.resolve_approval(approval_id, True/False)`，或把 `APPROVAL_TIMEOUT` 调小。

## 文件职责

| 文件 | 职责 | 不要放什么 |
|---|---|---|
| `server.py` | HTTP 路由、SSE 帧写出、审批接口、静态文件 | 不要放业务编排 / 提示词 |
| `agents.py` | 总管规划与汇总、子 Agent 执行、LLM 调用与熔断、审批门 | 不要放 HTTP / `wfile` 相关代码 |
| `data.py` | 内存态模拟数据、只读工具、写工具 `change_price`、审计日志 | 不要让 LLM 直接改 `STATE` |
| `static/index.html` | 单文件前端：对话、协作树、审批卡片、状态面板（原生 JS，无构建） | 不要引入 npm / CDN 依赖 |
| `README.md` | 面向使用者的说明、事件流表、面试讲法 | — |

## 环境变量（改配置时同步更新 `server.py` 顶部 docstring 和 `README.md`）

| 变量 | 默认 | 说明 |
|---|---|---|
| `OLLAMA_BASE_URL` | `http://localhost:11434/v1` | Ollama OpenAI 兼容地址 |
| `OLLAMA_MODEL` | `qwen2.5:0.5b` | 本机 Docker 里 3b 只有约 1 token/s，默认用 0.5b |
| `PLAN_LLM` | `0` | `1` 让总管用模型输出 JSON 计划 |
| `SUBAGENT_LLM` | `0` | `1` 让子 Agent 用模型写摘要 |
| `LLM_DISABLED` | - | `1` 强制规则降级 |
| `LLM_TIMEOUT` / `LLM_MAX_TOKENS` | `300` / `260` | 单次模型调用超时与默认输出上限 |
| `APPROVAL_TIMEOUT` | `300` | 审批等待秒数，超时自动取消写操作 |
| `PORT` | `8765` | 服务端口 |

## 必须守住的不变量

1. **写操作必须过审批门**：`executor` 不能直接调用 `change_price`；只能先 emit `approval_required`，等 `threading.Event` 被 `resolve_approval` 唤醒且 `approved=True` 后才可调用写工具，并写审计日志。拒绝 / 超时一律不得修改 `data.STATE`。
2. **SSE 事件契约**：事件类型（`session`、`supervisor_start`、`plan`、`agent_start`、`agent_thinking`、`tool_call`、`tool_result`、`approval_required`、`agent_approved`、`action_rejected`、`agent_done`、`supervisor_synthesis_start`、`final_start`、`final_delta`、`final`、`notice`、`done`、`error`）是前后端约定。新增/改名必须同时改 `agents.py`、`static/index.html` 的 `onEvent` 和 `README.md`。
3. **并发安全**：子 Agent 在线程池里并发执行。`server.py` 的 `emit` 已加写锁；`data.STATE` 的写操作必须持有 `data.LOCK`。新增共享状态必须显式加锁。
4. **LLM 失败必须降级不崩溃**：所有 LLM 调用走 `llm_or_none` / `stream_llm` 并在外层兜底；失败会触发 `_mark_down()` 熔断（90 秒内不再尝试）。规则兜底文案在 `_fallback_summary` 和 `_rule_plan`。
5. **Python 3.9 + 标准库**：本机是 Python 3.9.6。不要用 `X | Y` 类型注解、`match` 语句、`tomllib` 等 3.10+ 特性；不要引入 pip 依赖，除非同时更新本文件、README 并说明理由。

## 改动指南

- **加一个子 Agent**：在 `agents.py` 的 `AGENTS` 加条目（含 `title/desc/tools/default_instruction`）→ 在 `TOOL_FUNCS` 注册工具 → `_rule_plan` 加路由关键词 → `_fallback_summary` 加规则摘要 → `data.py` 加数据/工具 → README 事件与文件说明。
- **加一个写操作**：在 `data.py` 加函数并写审计日志 → 在 `agents.py` 的 `AGENTS["executor"]` 与 `_run_executor_impl` 中解析意图、走 `approval_required` 审批门，不得绕过。
- **改前端**：保持 `static/index.html` 单文件、中文界面、无外部资源；改完用 `node --check` 校验内联脚本，并在浏览器实测。
- **改提示词**：汇总提示词在 `synthesize()`，子 Agent 提示词在 `_analysis_prompt()`。0.5b 小模型容易复述原文，这是已知现象，不要为它堆砌复杂格式要求。

## 已知坑

- 审批阻塞的是执行 Agent 的线程（`event.wait`），SSE 连接保持打开直到审批返回或超时；不要改成轮询。
- `_LLM_DOWN_UNTIL` 是模块级全局变量；`LLM_DISABLED=1` 只在 `server.py` 启动路径里触发 `agents._mark_down()`，直接 `import agents` 的脚本不会自动禁用 LLM，需要 `import server` 或手动置位。
- 数据是内存态，重启即重置；没有持久化、鉴权、多租户隔离——这些是真实上线才需要补的，本 demo 故意不做。
- 测试终止残留进程：后台服务用 `nohup python3 server.py > /tmp/merchant-ops-agent.log 2>&1 &` 启动，端口 8765 被占用时先确认是不是本项目的旧进程。
- Ollama 首次加载模型很慢（3b 约 3 分钟），超时先看 `docker logs reactive_resume-ollama-1`。

## 完成定义（DoD）

- 改完 `python3 -m py_compile server.py agents.py data.py` 通过；
- `LLM_DISABLED=1` 下能跑通：正常任务、审批通过、审批拒绝（或超时）三条路径；
- 若改了前端，浏览器无 console error，审批卡片状态能正确落到「已批准并执行完成 ✓」/「已拒绝，未做任何修改」；
- README / 本文件与实际行为保持一致。
