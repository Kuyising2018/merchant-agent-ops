"""商家运营 Agent：总管（Supervisor）+ 子 Agent + 人工审批门。

架构参考（不是直接依赖）：
- DeerFlow：Supervisor 拆任务 -> 子 Agent 上下文隔离并发执行 -> 事件流回传前端
- LoopForge：写操作必须经过人工审批门 + 审计日志
"""

import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed

import data

BASE_URL = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434/v1").rstrip("/")
API_KEY = os.environ.get("OLLAMA_API_KEY", "ollama")
# 默认用 0.5b 是为了在这台 Intel Mac 的 Docker 里也能流畅演示；质量优先可换 qwen2.5:3b
MODEL = os.environ.get("OLLAMA_MODEL", "qwen2.5:0.5b")
# 这台机器上 3b 模型只有约 1 token/s，所以默认先用规则做规划和取数摘要，
# 只有最终汇总走模型流式输出。硬件够强时可设 PLAN_LLM=1 / SUBAGENT_LLM=1 全部交给模型。
PLAN_LLM = os.environ.get("PLAN_LLM", "0") == "1"
SUBAGENT_LLM = os.environ.get("SUBAGENT_LLM", "0") == "1"
LLM_TIMEOUT = float(os.environ.get("LLM_TIMEOUT", "300"))
MAX_TOKENS = int(os.environ.get("LLM_MAX_TOKENS", "260"))
APPROVAL_TIMEOUT = float(os.environ.get("APPROVAL_TIMEOUT", "300"))

# LLM 不可用时的熔断截止时间（避免每个 Agent 都死等超时）
_LLM_DOWN_UNTIL = 0.0
_LLM_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# LLM 调用（Ollama OpenAI 兼容接口）
# ---------------------------------------------------------------------------

def llm_available() -> bool:
    return time.time() >= _LLM_DOWN_UNTIL


def _mark_down(seconds: float = 90.0) -> None:
    global _LLM_DOWN_UNTIL
    with _LLM_LOCK:
        _LLM_DOWN_UNTIL = max(_LLM_DOWN_UNTIL, time.time() + seconds)


def call_llm(messages, max_tokens=MAX_TOKENS, temperature=0.2):
    """调用 Ollama /v1/chat/completions，失败抛异常。"""
    payload = {
        "model": MODEL,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": False,
    }
    req = urllib.request.Request(
        BASE_URL + "/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + API_KEY,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=LLM_TIMEOUT) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        _mark_down()
        raise RuntimeError("LLM 调用失败: %s" % exc)
    msg = body["choices"][0]["message"]
    return (msg.get("content") or "").strip()


def llm_or_none(messages, max_tokens=MAX_TOKENS, temperature=0.2):
    if not llm_available():
        return None
    try:
        text = call_llm(messages, max_tokens=max_tokens, temperature=temperature)
        return text or None
    except Exception as exc:
        print("[llm] %s" % exc, file=sys.stderr)
        return None


def stream_llm(messages, max_tokens, temperature, on_delta):
    """流式调用（OpenAI 兼容 SSE），每收到一段文本回调 on_delta，失败抛异常。"""
    payload = {
        "model": MODEL,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": True,
    }
    req = urllib.request.Request(
        BASE_URL + "/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + API_KEY,
        },
    )
    chunks = []
    try:
        with urllib.request.urlopen(req, timeout=LLM_TIMEOUT) as resp:
            for raw in resp:
                line = raw.decode("utf-8", "ignore").strip()
                if not line.startswith("data:"):
                    continue
                body = line[5:].strip()
                if body == "[DONE]":
                    break
                try:
                    obj = json.loads(body)
                    delta = obj["choices"][0].get("delta", {}).get("content")
                except Exception:
                    continue
                if delta:
                    chunks.append(delta)
                    on_delta(delta)
    except Exception as exc:
        _mark_down()
        raise RuntimeError("LLM 流式调用失败: %s" % exc)
    return "".join(chunks).strip()


# ---------------------------------------------------------------------------
# 子 Agent 注册表
# ---------------------------------------------------------------------------

AGENTS = {
    "data_analyst": {
        "title": "数据诊断 Agent",
        "desc": "分析店铺流量、订单、转化率、GMV 趋势，定位异常发生的时间点和幅度",
        "tools": ["get_store_metrics", "get_products"],
        "default_instruction": "诊断近 7 天转化率下滑的原因和幅度",
    },
    "product_optimizer": {
        "title": "商品优化 Agent",
        "desc": "分析商品价格、库存、评分与买家评价，给出商品页与选品优化建议",
        "tools": ["get_products", "get_reviews"],
        "default_instruction": "结合库存与差评，给出商品优化建议",
    },
    "ads_analyst": {
        "title": "投放分析 Agent",
        "desc": "分析各渠道投放花费与 ROI，给出预算调整建议",
        "tools": ["get_ads_data"],
        "default_instruction": "评估近 7 天各投放渠道 ROI，给出预算调整建议",
    },
    "executor": {
        "title": "执行 Agent（需人工审批）",
        "desc": "执行改价等写操作，但必须先提出方案、经人工审批后才能生效",
        "tools": ["change_price"],
        "default_instruction": "执行用户要求的改价操作",
    },
}

TOOL_FUNCS = {
    "get_store_metrics": data.get_store_metrics,
    "get_products": data.get_products,
    "get_reviews": data.get_reviews,
    "get_ads_data": data.get_ads_data,
    "change_price": data.change_price,
}

EXEC_KEYWORDS = ["降价", "调价", "改价", "调到", "改成", "降到", "涨价", "执行", "发券"]
DATA_KEYWORDS = ["转化", "流量", "gmv", "GMV", "订单", "数据", "诊断", "下滑", "销量", "客单"]
PRODUCT_KEYWORDS = ["商品", "评价", "差评", "标题", "详情页", "库存", "主图", "选品", "好评"]
ADS_KEYWORDS = ["投放", "广告", "roi", "ROI", "渠道", "推广", "预算", "投流"]


def _short(obj, limit=700) -> str:
    text = json.dumps(obj, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit] + "…"


# ---------------------------------------------------------------------------
# 1. 总管：拆解任务
# ---------------------------------------------------------------------------

def _rule_plan(message: str) -> list:
    tasks = []
    has_data = any(k in message for k in DATA_KEYWORDS)
    has_product = any(k in message for k in PRODUCT_KEYWORDS)
    has_ads = any(k in message for k in ADS_KEYWORDS)
    if has_data:
        tasks.append({"agent": "data_analyst", "instruction": AGENTS["data_analyst"]["default_instruction"]})
    # 只说“转化下滑/诊断”时通常也需要看商品和评价，一并派给商品优化 Agent
    if has_product or (has_data and not has_ads):
        tasks.append({"agent": "product_optimizer", "instruction": AGENTS["product_optimizer"]["default_instruction"]})
    if has_ads:
        tasks.append({"agent": "ads_analyst", "instruction": AGENTS["ads_analyst"]["default_instruction"]})
    if not tasks:
        for key in ("data_analyst", "product_optimizer", "ads_analyst"):
            tasks.append({"agent": key, "instruction": AGENTS[key]["default_instruction"]})
    if any(k in message for k in EXEC_KEYWORDS):
        tasks.append({"agent": "executor", "instruction": message})
    return tasks


def make_plan(message: str, emit) -> list:
    """优先让总管 LLM 输出 JSON 计划；失败/格式不对时降级为规则计划。"""
    fallback = _rule_plan(message)
    if not PLAN_LLM or not llm_available():
        return fallback
    agent_lines = "\n".join(
        "- %s：%s" % (k, v["desc"]) for k, v in AGENTS.items()
    )
    prompt = (
        "你是商家运营总管。根据用户问题，从下列子 Agent 中挑选需要执行的，"
        "并给每个子 Agent 一句具体的中文任务说明。\n"
        "可用子 Agent：\n%s\n\n"
        "只输出 JSON 数组，不要输出其它文字，格式："
        '[{"agent":"data_analyst","instruction":"..."}]\n'
        "用户问题：%s" % (agent_lines, message)
    )
    text = llm_or_none(
        [
            {"role": "system", "content": "你只输出合法 JSON，不要 Markdown 代码块。"},
            {"role": "user", "content": prompt},
        ],
        max_tokens=300,
        temperature=0.1,
    )
    if not text:
        return fallback
    try:
        m = re.search(r"\[.*\]", text, re.S)
        items = json.loads(m.group(0)) if m else []
        tasks = []
        seen = set()
        for it in items:
            key = it.get("agent") if isinstance(it, dict) else None
            if key in AGENTS and key not in seen:
                tasks.append(
                    {"agent": key, "instruction": str(it.get("instruction") or AGENTS[key]["default_instruction"])}
                )
                seen.add(key)
        if tasks:
            # 安全兜底：用户明确要求改价/执行时，必须有 executor
            if any(k in message for k in EXEC_KEYWORDS) and "executor" not in seen:
                tasks.append({"agent": "executor", "instruction": message})
            return tasks
    except Exception as exc:
        print("[plan] 解析失败，使用规则计划: %s" % exc, file=sys.stderr)
    return fallback


# ---------------------------------------------------------------------------
# 2. 子 Agent 执行
# ---------------------------------------------------------------------------

def _call_tool(agent_key: str, tool: str, emit, args=None):
    args = args or {}
    emit({"type": "tool_call", "agent": agent_key, "tool": tool, "args": args})
    result = TOOL_FUNCS[tool](**args)
    emit({"type": "tool_result", "agent": agent_key, "tool": tool, "result": _short(result, 500)})
    return result


def _fallback_summary(agent_key: str, collected: dict) -> str:
    if agent_key == "data_analyst":
        m = collected["get_store_metrics"]["metrics_7d"]
        first = sum(x["conversion"] for x in m[:3]) / 3
        last = sum(x["conversion"] for x in m[-3:]) / 3
        drop = (first - last) / first * 100
        orders_first = sum(x["orders"] for x in m[:3])
        orders_last = sum(x["orders"] for x in m[-3:])
        return (
            "1. 近 3 天平均转化率 %.2f%%，较前 3 天 %.2f%% 下降 %.1f%%。\n"
            "2. 日均订单由 %d 单降至 %d 单，流量基本持平，问题出在转化而非引流。\n"
            "3. 主推爆款「冷萃乌龙茶」库存仅剩 12 件，详情页提示缺货会影响下单。"
            % (last, first, drop, round(orders_first / 3), round(orders_last / 3))
        )
    if agent_key == "product_optimizer":
        return (
            "1. 「冷萃乌龙茶」库存仅 12 件且是主推，需优先补货，避免断货继续拖累转化。\n"
            "2. 「蜜桃乌龙茶」评分仅 3.9，差评集中在偏甜和包装破损，需改配方描述并加固包装。\n"
            "3. 「桂花乌龙礼盒」标题未突出送礼场景，建议补充「送礼/长辈礼盒」关键词。"
        )
    if agent_key == "ads_analyst":
        ads = collected["get_ads_data"]["ads"]
        worst = min(ads, key=lambda a: a["roi"])
        best = max(ads, key=lambda a: a["roi"])
        return (
            "1. %s ROI 最低（%.2f），建议下调预算 30%% 左右。\n"
            "2. %s ROI 最高（%.2f），可把省下的预算优先倾斜过去。\n"
            "3. 调整后建议观察 3 天转化率与 ROI 再决定是否继续放量。"
            % (worst["channel"], worst["roi"], best["channel"], best["roi"])
        )
    return "（无降级摘要）"


def _analysis_prompt(user_message: str, instruction: str, collected: dict) -> str:
    return (
        "用户问题：%s\n你的任务：%s\n\n可用数据（JSON）：\n%s\n\n"
        "请基于以上数据用中文输出 2-4 条编号结论/建议，简洁直接，"
        "禁止编造数据中没有的数字，不要输出 Markdown 标题。"
        % (user_message, instruction, json.dumps(collected, ensure_ascii=False))
    )


def _run_analysis(agent_key: str, task: dict, emit, emit_lock, original_message: str):
    title = AGENTS[agent_key]["title"]
    emit({"type": "agent_start", "agent": agent_key, "title": title, "instruction": task["instruction"]})
    collected = {}
    # demo 里数据工具是确定性的：先工具体系取数，再交给 LLM 分析（降低小模型的不稳定）
    for tool in AGENTS[agent_key]["tools"]:
        collected[tool] = _call_tool(agent_key, tool, emit)

    summary = None
    if SUBAGENT_LLM and llm_available():
        emit({"type": "agent_thinking", "agent": agent_key, "text": "正在基于数据生成结论…"})
        summary = llm_or_none(
            [
                {"role": "system", "content": "你是%s，%s。回答简洁，分点输出，只依据提供的数据。" % (title, AGENTS[agent_key]["desc"])},
                {"role": "user", "content": _analysis_prompt(original_message, task["instruction"], collected)},
            ],
            max_tokens=350,
        )
    degraded = summary is None
    if degraded:
        summary = _fallback_summary(agent_key, collected)
    result = {
        "agent": agent_key,
        "title": title,
        "instruction": task["instruction"],
        "summary": summary,
        "degraded": degraded,
    }
    emit({"type": "agent_done", "agent": agent_key, "title": title, "summary": summary, "degraded": degraded})
    return result


# ---------------------------------------------------------------------------
# 3. 执行 Agent + 人工审批门
# ---------------------------------------------------------------------------

PENDING_APPROVALS = {}  # approval_id -> {"event": Event, "approved": bool, "action": dict}


def resolve_approval(approval_id: str, approved: bool) -> bool:
    item = PENDING_APPROVALS.get(approval_id)
    if not item:
        return False
    item["approved"] = bool(approved)
    item["event"].set()
    return True


def _parse_price_action(message: str):
    """从自然语言里解析改价意图：商品名 + 目标价。"""
    m = re.search(
        r"(冷萃乌龙茶|桂花乌龙礼盒|蜜桃乌龙茶)[^。；;\n]{0,12}?(?:降价|调价|改价|调到|改成|改到|降到|降为|定价|设为)\s*(?:到|为)?\s*(\d+(?:\.\d+)?)\s*元?",
        message,
    )
    if m:
        name, price = m.group(1), float(m.group(2))
        products = data.get_products()["products"]
        for p in products:
            if p["name"] == name:
                reason = "用户指令：%s" % message.strip()[:120]
                return {"tool": "change_price", "args": {"product_id": p["id"], "new_price": price, "reason": reason}}
    return None


def _run_executor_impl(task: dict, emit, emit_lock, original_message: str):
    """执行 Agent 的完整实现（审批 -> 执行/拒绝 -> 审计）。"""
    agent_key = "executor"
    title = AGENTS[agent_key]["title"]
    emit({"type": "agent_start", "agent": agent_key, "title": title, "instruction": task["instruction"]})

    action = _parse_price_action(original_message) or _parse_price_action(task.get("instruction", ""))
    if action is None and llm_available():
        emit({"type": "agent_thinking", "agent": agent_key, "text": "正在用模型解析写操作意图…"})
        text = llm_or_none(
            [
                {"role": "system", "content": "你只输出合法 JSON，不要 Markdown 代码块。"},
                {
                    "role": "user",
                    "content": (
                        "从用户指令中提取改价操作，输出 JSON："
                        '{"product_id":"p1|p2|p3","new_price":数字,"reason":"简短原因"}；'
                        "没有明确改价意图则输出 {}。商品：p1 冷萃乌龙茶(59元)、p2 桂花乌龙礼盒(129元)、p3 蜜桃乌龙茶(49元)。\n指令："
                        + original_message
                    ),
                },
            ],
            max_tokens=120,
            temperature=0.0,
        )
        if text:
            try:
                obj = json.loads(re.search(r"\{.*\}", text, re.S).group(0))
                if obj.get("product_id") in ("p1", "p2", "p3") and isinstance(obj.get("new_price"), (int, float)):
                    action = {
                        "tool": "change_price",
                        "args": {
                            "product_id": obj["product_id"],
                            "new_price": float(obj["new_price"]),
                            "reason": str(obj.get("reason") or "模型解析")[:120],
                        },
                    }
            except Exception:
                pass

    if action is None:
        summary = "未识别到明确的写操作（例如「把冷萃乌龙茶降价到 49 元」），本次未执行任何修改。"
        emit({"type": "agent_done", "agent": agent_key, "title": title, "summary": summary, "status": "noop", "degraded": False})
        return {"agent": agent_key, "title": title, "summary": summary, "degraded": False}

    approval_id = "ap_" + uuid.uuid4().hex[:10]
    event = threading.Event()
    item = {"event": event, "approved": False, "action": action}
    PENDING_APPROVALS[approval_id] = item
    args = action["args"]
    product = next((p for p in data.get_products()["products"] if p["id"] == args["product_id"]), None)
    old_price = product["price"] if product else "?"
    emit(
        {
            "type": "approval_required",
            "approval_id": approval_id,
            "agent": agent_key,
            "action": action,
            "summary": "申请将「%s」价格由 %s 元调整为 %g 元"
            % (product["name"] if product else args["product_id"], old_price, args["new_price"]),
            "reason": args.get("reason", ""),
        }
    )

    finished = event.wait(timeout=APPROVAL_TIMEOUT)
    approved = bool(item["approved"]) and finished
    PENDING_APPROVALS.pop(approval_id, None)

    if not finished:
        summary = "审批超时（%d 秒内未确认），已自动取消该操作，未做任何修改。" % int(APPROVAL_TIMEOUT)
        emit({"type": "action_rejected", "approval_id": approval_id, "reason": "timeout"})
        emit({"type": "agent_done", "agent": agent_key, "title": title, "summary": summary, "status": "timeout", "degraded": False})
        return {"agent": agent_key, "title": title, "summary": summary, "degraded": False}

    if not approved:
        summary = "人工已拒绝该改价申请，未做任何修改。"
        emit({"type": "action_rejected", "approval_id": approval_id, "reason": "human_rejected"})
        emit({"type": "agent_done", "agent": agent_key, "title": title, "summary": summary, "status": "rejected", "degraded": False})
        return {"agent": agent_key, "title": title, "summary": summary, "degraded": False}

    emit({"type": "agent_approved", "approval_id": approval_id, "agent": agent_key})
    result = _call_tool(agent_key, action["tool"], emit, args)
    if result.get("ok"):
        changed = result["changed"]
        summary = "已按审批执行：将「%s」价格由 %s 元调整为 %g 元，并写入审计日志。" % (
            changed["product_name"],
            changed["old_price"],
            changed["new_price"],
        )
    else:
        summary = "执行失败：%s" % result.get("error", "未知错误")
    emit({"type": "agent_done", "agent": agent_key, "title": title, "summary": summary, "status": "done", "degraded": False})
    return {"agent": agent_key, "title": title, "summary": summary, "degraded": False}


def run_subagent(task: dict, emit, emit_lock, original_message: str):
    key = task["agent"]
    if key == "executor":
        return _run_executor_impl(task, emit, emit_lock, original_message)
    return _run_analysis(key, task, emit, emit_lock, original_message)


# ---------------------------------------------------------------------------
# 4. 总管：汇总
# ---------------------------------------------------------------------------

def synthesize(message: str, results: list, emit) -> str:
    if not results:
        return "没有可汇总的子任务结果。"
    lines = []
    for r in results:
        lines.append("【%s】\n%s" % (r["title"], r["summary"]))
    joined = "\n\n".join(lines)
    summary = None
    if llm_available():
        emit({"type": "final_start"})
        try:
            summary = stream_llm(
                [
                    {
                        "role": "system",
                        "content": "你是商家运营总管。根据子 Agent 的结论，直接用中文输出最终运营建议：第一行一句话核心结论，然后列出 3 条按优先级排序的行动建议。不要复述子 Agent 原文，不要编造数据，总字数不超过 180 字。",
                    },
                    {"role": "user", "content": "用户问题：%s\n\n子 Agent 结论：\n%s" % (message, joined)},
                ],
                max_tokens=260,
                temperature=0.2,
                on_delta=lambda d: emit({"type": "final_delta", "text": d}),
            )
        except Exception as exc:
            print("[synthesize] %s" % exc, file=sys.stderr)
            summary = None
        if not summary:
            summary = None
    degraded = not summary
    if degraded:
        summary = "【综合建议（规则汇总：LLM 暂不可用）】\n\n" + joined
    emit({"type": "final", "content": summary, "degraded": degraded})
    return summary


# ---------------------------------------------------------------------------
# 5. 总管编排入口
# ---------------------------------------------------------------------------

def run_pipeline(message: str, emit, session_id: str):
    emit({"type": "session", "session_id": session_id})
    emit({"type": "supervisor_start", "text": "运营总管正在理解问题并拆解任务…"})
    if not llm_available():
        emit({"type": "notice", "text": "本地模型暂时不可用，本次使用规则规划 + 规则摘要降级运行。"})
    plan = make_plan(message, emit)
    emit(
        {
            "type": "plan",
            "tasks": [
                {"agent": t["agent"], "title": AGENTS[t["agent"]]["title"], "instruction": t["instruction"]}
                for t in plan
            ],
        }
    )

    emit_lock = threading.Lock()
    results = {}
    order = [t["agent"] for t in plan]
    with ThreadPoolExecutor(max_workers=max(1, min(4, len(plan)))) as ex:
        futs = {ex.submit(run_subagent, t, emit, emit_lock, message): t["agent"] for t in plan}
        for fut in as_completed(futs):
            agent = futs[fut]
            try:
                results[agent] = fut.result()
            except Exception as exc:
                title = AGENTS[agent]["title"]
                summary = "子任务执行失败：%s" % exc
                emit({"type": "agent_done", "agent": agent, "title": title, "summary": summary, "status": "error", "degraded": True})
                results[agent] = {"agent": agent, "title": title, "summary": summary, "degraded": True}

    ordered = [results[a] for a in order if a in results]
    emit({"type": "supervisor_synthesis_start", "text": "运营总管正在汇总各子 Agent 的结论…"})
    synthesize(message, ordered, emit)
    emit({"type": "done"})
