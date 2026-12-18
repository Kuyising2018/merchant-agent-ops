"""商家运营 Agent：总管（Supervisor）+ 子 Agent + 人工审批门 + 工具调用循环。

架构参考（只借鉴模式，不直接依赖）：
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
import persistence

BASE_URL = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434/v1").rstrip("/")
API_KEY = os.environ.get("OLLAMA_API_KEY", "ollama")
# 默认用 0.5b 是为了在这台 Intel Mac 的 Docker 里也能交互演示；质量优先可换 qwen2.5:3b
MODEL = os.environ.get("OLLAMA_MODEL", "qwen2.5:0.5b")
# 这台机器上 CPU 推理很慢，所以默认先用规则做规划/取数摘要，只有最终汇总走模型流式输出。
# 硬件够强时设 PLAN_LLM=1 / SUBAGENT_LLM=1 全部交给模型（子 Agent 走真实 Function Calling 循环）。
PLAN_LLM = os.environ.get("PLAN_LLM", "0") == "1"
SUBAGENT_LLM = os.environ.get("SUBAGENT_LLM", "0") == "1"
LLM_TIMEOUT = float(os.environ.get("LLM_TIMEOUT", "300"))
MAX_TOKENS = int(os.environ.get("LLM_MAX_TOKENS", "260"))
APPROVAL_TIMEOUT = float(os.environ.get("APPROVAL_TIMEOUT", "300"))
MAX_TOOL_ROUNDS = int(os.environ.get("MAX_TOOL_ROUNDS", "3"))

# LLM 不可用时的熔断截止时间（避免每个 Agent 都死等超时）
_LLM_DOWN_UNTIL = 0.0
_LLM_LOCK = threading.Lock()


class Cancelled(Exception):
    """当前会话被用户停止。"""


# ---------------------------------------------------------------------------
# 会话取消
# ---------------------------------------------------------------------------

_CANCEL_EVENTS = {}
_CANCEL_LOCK = threading.Lock()


def _cancel_event(session_id):
    with _CANCEL_LOCK:
        ev = _CANCEL_EVENTS.get(session_id)
        if ev is None:
            ev = threading.Event()
            _CANCEL_EVENTS[session_id] = ev
        return ev


def request_cancel(session_id):
    """请求停止某会话的当前运行（前端「停止生成」调用）。"""
    with _CANCEL_LOCK:
        ev = _CANCEL_EVENTS.get(session_id)
        if ev is not None:
            ev.set()
    # 同时取消该会话还在等待中的审批，避免线程悬挂
    for item in list(PENDING_APPROVALS.values()):
        if item.get("session_id") == session_id:
            item["cancelled"] = True
            item["event"].set()


def _is_cancelled(session_id):
    with _CANCEL_LOCK:
        ev = _CANCEL_EVENTS.get(session_id)
        return bool(ev and ev.is_set())


def _reset_cancel(session_id):
    with _CANCEL_LOCK:
        _CANCEL_EVENTS[session_id] = threading.Event()


# ---------------------------------------------------------------------------
# 运行统计
# ---------------------------------------------------------------------------

class RunStats:
    def __init__(self):
        self.t0 = time.time()
        self.llm_calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.tool_calls = 0

    def add_usage(self, usage):
        if not isinstance(usage, dict):
            return
        self.prompt_tokens += int(usage.get("prompt_tokens") or 0)
        self.completion_tokens += int(usage.get("completion_tokens") or 0)

    def as_dict(self):
        return {
            "llm_calls": self.llm_calls,
            "tool_calls": self.tool_calls,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "duration_ms": int((time.time() - self.t0) * 1000),
        }


class RunContext:
    def __init__(self, session_id, message, history, emit):
        self.session_id = session_id
        self.message = message
        self.history = history or []
        self.emit = emit
        self.stats = RunStats()
        self.emit_lock = threading.Lock()

    def safe_emit(self, event):
        with self.emit_lock:
            self.emit(event)


# ---------------------------------------------------------------------------
# LLM 调用（Ollama OpenAI 兼容接口）
# ---------------------------------------------------------------------------

def llm_available():
    return time.time() >= _LLM_DOWN_UNTIL


def _mark_down(seconds=90.0):
    global _LLM_DOWN_UNTIL
    with _LLM_LOCK:
        _LLM_DOWN_UNTIL = max(_LLM_DOWN_UNTIL, time.time() + seconds)


def _headers():
    return {
        "Content-Type": "application/json",
        "Authorization": "Bearer " + API_KEY,
    }


def raw_chat(messages, stats=None, tools=None, max_tokens=None, temperature=0.2):
    """调用 Ollama /v1/chat/completions，返回 (message_dict, usage_dict)。失败抛 RuntimeError。"""
    payload = {
        "model": MODEL,
        "messages": messages,
        "max_tokens": max_tokens or MAX_TOKENS,
        "temperature": temperature,
        "stream": False,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    req = urllib.request.Request(
        BASE_URL + "/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=_headers(),
    )
    try:
        with urllib.request.urlopen(req, timeout=LLM_TIMEOUT) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        _mark_down()
        raise RuntimeError("LLM 调用失败: %s" % exc)
    if stats is not None:
        stats.llm_calls += 1
        stats.add_usage(body.get("usage"))
    msg = body["choices"][0]["message"]
    return msg, (body.get("usage") or {})


def llm_text(messages, stats=None, max_tokens=None, temperature=0.2):
    """纯文本调用；失败/熔断返回 None。"""
    if not llm_available():
        return None
    try:
        msg, _ = raw_chat(messages, stats=stats, max_tokens=max_tokens, temperature=temperature)
        return (msg.get("content") or "").strip() or None
    except Exception as exc:
        print("[llm] %s" % exc, file=sys.stderr)
        return None


def llm_or_none(messages, max_tokens=None, temperature=0.2, stats=None):
    return llm_text(messages, stats=stats, max_tokens=max_tokens, temperature=temperature)


def stream_llm(messages, max_tokens, temperature, on_delta, stats=None):
    """流式调用（OpenAI 兼容 SSE），每收到一段文本回调 on_delta，失败抛 RuntimeError。"""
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
        headers=_headers(),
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
                except Exception:
                    continue
                if stats is not None and obj.get("usage"):
                    stats.add_usage(obj.get("usage"))
                try:
                    delta = obj["choices"][0].get("delta", {}).get("content")
                except Exception:
                    delta = None
                if delta:
                    chunks.append(delta)
                    on_delta(delta)
    except Cancelled:
        raise  # 用户主动停止不是模型故障，不能触发熔断
    except Exception as exc:
        _mark_down()
        raise RuntimeError("LLM 流式调用失败: %s" % exc)
    if stats is not None:
        stats.llm_calls += 1
    return "".join(chunks).strip()


# ---------------------------------------------------------------------------
# 子 Agent 注册表与工具 Schema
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

_OPT_DAYS = {
    "type": "integer",
    "minimum": 1,
    "maximum": 30,
    "description": "可选：最近 N 天，默认 7（演示数据固定为近 7 天）",
}

TOOL_SCHEMAS = {
    "get_store_metrics": {
        "type": "function",
        "function": {
            "name": "get_store_metrics",
            "description": "获取店铺近 7 天核心指标：访客数、订单数、转化率(%)、GMV(元)",
            "parameters": {"type": "object", "properties": {"days": _OPT_DAYS}, "required": []},
        },
    },
    "get_products": {
        "type": "function",
        "function": {
            "name": "get_products",
            "description": "获取商品列表：价格、库存、评分、7 天销量、备注",
            "parameters": {"type": "object", "properties": {"days": _OPT_DAYS}, "required": []},
        },
    },
    "get_reviews": {
        "type": "function",
        "function": {
            "name": "get_reviews",
            "description": "获取近期买家评价（商品名、星级 1-5、内容）",
            "parameters": {"type": "object", "properties": {"days": _OPT_DAYS}, "required": []},
        },
    },
    "get_ads_data": {
        "type": "function",
        "function": {
            "name": "get_ads_data",
            "description": "获取各投放渠道近 7 天花费、成交与 ROI",
            "parameters": {"type": "object", "properties": {"days": _OPT_DAYS}, "required": []},
        },
    },
    "change_price": {
        "type": "function",
        "function": {
            "name": "change_price",
            "description": "修改商品价格（写操作，必须经过人工审批）",
            "parameters": {
                "type": "object",
                "properties": {
                    "product_id": {"type": "string", "enum": ["p1", "p2", "p3"]},
                    "new_price": {"type": "number", "minimum": 0.01, "maximum": 100000},
                    "reason": {"type": "string"},
                },
                "required": ["product_id", "new_price"],
            },
        },
    },
}


# ---------------------------------------------------------------------------
# 工具参数校验与执行
# ---------------------------------------------------------------------------

def validate_tool_args(tool, args):
    """返回 (clean_args, error)。error 非空表示参数非法。"""
    if tool not in TOOL_SCHEMAS:
        return None, "未知工具: %s" % tool
    if not isinstance(args, dict):
        return None, "参数必须是 JSON 对象"
    schema = TOOL_SCHEMAS[tool]["function"]["parameters"]
    props = schema.get("properties", {})
    required = schema.get("required", [])
    unknown = [k for k in args if k not in props]
    if unknown:
        return None, "不支持的参数: %s" % ", ".join(sorted(unknown))
    missing = [k for k in required if k not in args]
    if missing:
        return None, "缺少必填参数: %s" % ", ".join(missing)
    clean = {}
    for key, value in args.items():
        spec = props[key]
        typ = spec.get("type")
        if typ == "string":
            if not isinstance(value, str):
                return None, "参数 %s 必须是字符串" % key
            if "enum" in spec and value not in spec["enum"]:
                return None, "参数 %s 只能取 %s" % (key, "/".join(spec["enum"]))
        elif typ in ("number", "integer"):
            if isinstance(value, bool):
                return None, "参数 %s 必须是数字" % key
            if typ == "integer" and not isinstance(value, int):
                return None, "参数 %s 必须是整数" % key
            if typ == "number" and not isinstance(value, (int, float)):
                return None, "参数 %s 必须是数字" % key
            if "minimum" in spec and value < spec["minimum"]:
                return None, "参数 %s 不能小于 %s" % (key, spec["minimum"])
            if "maximum" in spec and value > spec["maximum"]:
                return None, "参数 %s 不能大于 %s" % (key, spec["maximum"])
        clean[key] = value
    return clean, None


def _short(obj, limit=500):
    text = json.dumps(obj, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit] + "…"


def _parse_tool_arguments(raw_arguments):
    """模型返回的 arguments 可能是 JSON 字符串，也可能是 dict（不同后端行为不同）。"""
    if isinstance(raw_arguments, dict):
        return raw_arguments, None
    if raw_arguments in (None, ""):
        return {}, None
    try:
        parsed = json.loads(raw_arguments)
    except Exception as exc:
        return None, "arguments 不是合法 JSON: %s" % exc
    if not isinstance(parsed, dict):
        return None, "arguments 必须是 JSON 对象"
    return parsed, None


def execute_tool(ctx, agent_key, tool, args=(), session_id=None):
    """执行一个工具并 emit tool_call / tool_result（带耗时）。"""
    args = dict(args or {})
    ctx.safe_emit({"type": "tool_call", "agent": agent_key, "tool": tool, "args": args})
    t0 = time.time()
    try:
        fn = TOOL_FUNCS[tool]
        if tool == "change_price":
            result = fn(session_id=session_id or ctx.session_id, **args)
        else:
            result = fn(**args)
        error = None
    except data.ActionError as exc:
        result = {"ok": False, "error": str(exc)}
        error = str(exc)
    except Exception as exc:
        result = {"error": str(exc)}
        error = str(exc)
    ctx.stats.tool_calls += 1
    duration_ms = int((time.time() - t0) * 1000)
    ctx.safe_emit(
        {
            "type": "tool_result",
            "agent": agent_key,
            "tool": tool,
            "result": _short(result, 600),
            "ok": error is None and result.get("ok", True) is not False,
            "error": error,
            "duration_ms": duration_ms,
        }
    )
    return result


# ---------------------------------------------------------------------------
# 1. 总管：拆解任务
# ---------------------------------------------------------------------------

EXEC_KEYWORDS = ["降价", "调价", "改价", "调到", "改成", "降到", "涨价", "执行", "发券"]
DATA_KEYWORDS = ["转化", "流量", "gmv", "GMV", "订单", "数据", "诊断", "下滑", "销量", "客单"]
PRODUCT_KEYWORDS = ["商品", "评价", "差评", "标题", "详情页", "库存", "主图", "选品", "好评"]
ADS_KEYWORDS = ["投放", "广告", "roi", "ROI", "渠道", "推广", "预算", "投流"]


def _rule_plan(message, history=None):
    text = message
    # 多轮追问（如「那投放呢」）缺关键词时，把上一轮用户问题拼进来辅助路由
    if history:
        for m in reversed(history):
            if m.get("role") == "user":
                if not any(k in text for k in DATA_KEYWORDS + PRODUCT_KEYWORDS + ADS_KEYWORDS + EXEC_KEYWORDS):
                    text = m.get("content", "") + " " + text
                break
    tasks = []
    has_data = any(k in text for k in DATA_KEYWORDS)
    has_product = any(k in text for k in PRODUCT_KEYWORDS)
    has_ads = any(k in text for k in ADS_KEYWORDS)
    if has_data:
        tasks.append({"agent": "data_analyst", "instruction": AGENTS["data_analyst"]["default_instruction"]})
    # 只说“转化下滑/诊断”时通常也需要看商品和评价，一并派给商品优化 Agent
    if has_product or (has_data and not has_ads):
        tasks.append({"agent": "product_optimizer", "instruction": AGENTS["product_optimizer"]["default_instruction"]})
    if has_ads:
        tasks.append({"agent": "ads_analyst", "instruction": AGENTS["ads_analyst"]["default_instruction"]})
    if not (has_data or has_product or has_ads):
        for key in ("data_analyst", "product_optimizer", "ads_analyst"):
            tasks.append({"agent": key, "instruction": AGENTS[key]["default_instruction"]})
    if any(k in message for k in EXEC_KEYWORDS):
        tasks.append({"agent": "executor", "instruction": message})
    return tasks


def _history_text(history, max_turns=2, limit=150):
    if not history:
        return ""
    lines = []
    for m in history[-(max_turns * 2):]:
        role = "用户" if m.get("role") == "user" else "助手"
        content = (m.get("content") or "").replace("\n", " ")
        lines.append("%s：%s" % (role, content[:limit]))
    return "\n".join(lines)


def make_plan(message, ctx):
    """优先让总管 LLM 输出 JSON 计划；失败/格式不对/未开启时降级为规则计划。"""
    fallback = _rule_plan(message, ctx.history)
    if not PLAN_LLM or not llm_available():
        return fallback, "rules"
    agent_lines = "\n".join("- %s：%s" % (k, v["desc"]) for k, v in AGENTS.items())
    hist = _history_text(ctx.history)
    prompt = (
        "你是商家运营总管。根据用户问题，从下列子 Agent 中挑选需要执行的，并给每个子 Agent 一句具体的中文任务说明。\n"
        "可用子 Agent：\n%s\n\n%s\n"
        "只输出 JSON 数组，不要输出其它文字，格式：[{\"agent\":\"data_analyst\",\"instruction\":\"...\"}]\n"
        "用户问题：%s"
        % (agent_lines, ("最近对话：\n" + hist + "\n") if hist else "", message)
    )
    text = llm_text(
        [
            {"role": "system", "content": "你只输出合法 JSON，不要 Markdown 代码块。"},
            {"role": "user", "content": prompt},
        ],
        stats=ctx.stats,
        max_tokens=300,
        temperature=0.1,
    )
    if not text:
        return fallback, "rules"
    try:
        m = re.search(r"\[.*\]", text, re.S)
        items = json.loads(m.group(0)) if m else []
        tasks, seen = [], set()
        for it in items:
            key = it.get("agent") if isinstance(it, dict) else None
            if key in AGENTS and key not in seen:
                tasks.append({"agent": key, "instruction": str(it.get("instruction") or AGENTS[key]["default_instruction"])})
                seen.add(key)
        if tasks:
            # 安全兜底：用户明确要求改价/执行时，必须有 executor
            if any(k in message for k in EXEC_KEYWORDS) and "executor" not in seen:
                tasks.append({"agent": "executor", "instruction": message})
            return tasks, "llm"
    except Exception as exc:
        print("[plan] 解析失败，使用规则计划: %s" % exc, file=sys.stderr)
    return fallback, "rules"


# ---------------------------------------------------------------------------
# 2. 子 Agent 执行
# ---------------------------------------------------------------------------

def _fallback_summary(agent_key, collected):
    if agent_key == "data_analyst":
        metrics = collected.get("get_store_metrics", {}).get("metrics_7d", [])
        if len(metrics) < 6:
            return "指标数据不足，无法计算趋势。"
        first = sum(x["conversion"] for x in metrics[:3]) / 3
        last = sum(x["conversion"] for x in metrics[-3:]) / 3
        drop = (first - last) / first * 100 if first else 0
        orders_first = sum(x["orders"] for x in metrics[:3])
        orders_last = sum(x["orders"] for x in metrics[-3:])
        return (
            "1. 近 3 天平均转化率 %.2f%%，较前 3 天 %.2f%% 下降 %.1f%%。\n"
            "2. 日均订单由 %d 单降至 %d 单，流量基本持平，问题出在转化而非引流。\n"
            "3. 主推爆款「冷萃乌龙茶」库存仅剩 12 件，详情页提示缺货会影响下单。"
            % (last, first, drop, round(orders_first / 3), round(orders_last / 3))
        )
    if agent_key == "product_optimizer":
        products = collected.get("get_products", {}).get("products", [])
        reviews = collected.get("get_reviews", {}).get("reviews", [])
        hero = next((p for p in products if p.get("is_hero")), None)
        low = min(products, key=lambda p: p.get("rating", 5)) if products else None
        lines = []
        if hero:
            lines.append("1. 「%s」是主推爆款但库存仅 %d 件，需优先补货，避免断货继续拖累转化。" % (hero["name"], hero["stock"]))
        if low:
            bad = [r for r in reviews if r.get("product") == low["name"] and r.get("rating", 5) <= 2]
            lines.append(
                "2. 「%s」评分仅 %.1f，差评为「%s」，需对应优化配方描述与加固包装。"
                % (low["name"], low["rating"], (bad[0]["content"] if bad else "见评价数据"))
            )
        lines.append("3. 「桂花乌龙礼盒」标题未突出送礼场景，建议补充「送礼/长辈礼盒」关键词。")
        return "\n".join(lines)
    if agent_key == "ads_analyst":
        ads = collected.get("get_ads_data", {}).get("ads", [])
        if not ads:
            return "暂无投放数据。"
        worst = min(ads, key=lambda a: a["roi"])
        best = max(ads, key=lambda a: a["roi"])
        return (
            "1. %s ROI 最低（%.2f），建议下调预算 30%% 左右。\n"
            "2. %s ROI 最高（%.2f），可把省下的预算优先倾斜过去。\n"
            "3. 调整后建议观察 3 天转化率与 ROI 再决定是否继续放量。"
            % (worst["channel"], worst["roi"], best["channel"], best["roi"])
        )
    return "（无规则摘要）"


def _run_tool_loop(agent_key, task, ctx, title):
    """真实 Function Calling 循环：模型输出 tool_calls -> 校验参数 -> 执行 -> 回填 tool_call_id -> 再调模型。

    返回 (summary, collected) 或 None（模型不配合/不可用，交由规则兜底）。
    """
    allowed = AGENTS[agent_key]["tools"]
    schemas = [TOOL_SCHEMAS[t] for t in allowed]
    messages = [
        {
            "role": "system",
            "content": (
                "你是%s，%s。你必须先调用提供的工具获取数据，禁止向用户反问或要求补充信息；"
                "拿到工具结果后，再用中文输出 2-4 条编号结论，只依据工具返回的数据。"
                % (title, AGENTS[agent_key]["desc"])
            ),
        },
        {"role": "user", "content": "用户问题：%s\n你的任务：%s" % (ctx.message, task["instruction"])},
    ]
    collected = {}
    used = 0
    for _round in range(MAX_TOOL_ROUNDS):
        if _is_cancelled(ctx.session_id):
            raise Cancelled()
        msg, _usage = raw_chat(messages, stats=ctx.stats, tools=schemas, max_tokens=300, temperature=0.1)
        tcs = msg.get("tool_calls") or []
        content = (msg.get("content") or "").strip()
        if not tcs:
            # 只有拿到过至少一次成功的工具结果，才信任模型基于结果的总结；否则交回规则兜底
            if collected and content:
                return content, collected
            return None
        messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": tcs})
        # 1) 先逐个解析并校验参数；非法调用直接构造错误结果回填给模型
        prepared = []
        for tc in tcs:
            fn = tc.get("function") or {}
            name = fn.get("name") or ""
            tool_call_id = tc.get("id") or ("call_" + uuid.uuid4().hex[:8])
            raw_args, err = _parse_tool_arguments(fn.get("arguments"))
            if err is None and name not in allowed:
                err = "工具 %s 不在本 Agent 的可用列表中" % name
            id_item = {"id": tool_call_id, "name": name, "valid": False, "result": None}
            if err is None:
                clean_args, err = validate_tool_args(name, raw_args)
                if err is None:
                    id_item["valid"] = True
                    id_item["args"] = clean_args
            if err is not None:
                id_item["result"] = {"error": err}
                ctx.safe_emit(
                    {
                        "type": "tool_call",
                        "agent": agent_key,
                        "tool": name or "unknown",
                        "args": raw_args if isinstance(raw_args, dict) else {},
                    }
                )
                ctx.safe_emit(
                    {
                        "type": "tool_result",
                        "agent": agent_key,
                        "tool": name or "unknown",
                        "result": json.dumps({"error": err}, ensure_ascii=False),
                        "ok": False,
                        "error": err,
                        "duration_ms": 0,
                    }
                )
            prepared.append(id_item)

        # 2) 同一轮里的多个只读工具并发执行（上限 4），结果再按 tool_calls 顺序回填
        valid_items = [it for it in prepared if it["valid"]]
        if len(valid_items) > 1:
            with ThreadPoolExecutor(max_workers=min(4, len(valid_items))) as ex:
                futs = {
                    ex.submit(execute_tool, ctx, agent_key, it["name"], it["args"]): it
                    for it in valid_items
                }
                for fut in as_completed(futs):
                    item = futs[fut]
                    try:
                        item["result"] = fut.result()
                    except Exception as exc:  # execute_tool 内部一般已兜底，这里再防一层
                        item["result"] = {"error": str(exc)}
        else:
            for it in valid_items:
                it["result"] = execute_tool(ctx, agent_key, it["name"], it["args"])

        # 3) 按原始顺序写回 role=tool 消息（必须携带 tool_call_id）
        for it in prepared:
            result = it["result"] if it["result"] is not None else {"error": "工具执行无返回"}
            if it["valid"] and result.get("ok", True) is not False and "error" not in result:
                collected[it["name"]] = result
            used += 1
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": it["id"],
                    "content": json.dumps(result, ensure_ascii=False),
                }
            )
    if _is_cancelled(ctx.session_id):
        raise Cancelled()
    # 达到最大轮数仍未收敛：强制要一次总结，不再给工具
    messages.append({"role": "user", "content": "请基于已获取的工具结果直接给出简短结论，不要再调用工具。"})
    msg, _usage = raw_chat(messages, stats=ctx.stats, max_tokens=300, temperature=0.1)
    content = (msg.get("content") or "").strip()
    if collected and content:
        return content, collected
    return None


def _run_analysis(agent_key, task, ctx):
    title = AGENTS[agent_key]["title"]
    t0 = time.time()
    ctx.safe_emit({"type": "agent_start", "agent": agent_key, "title": title, "instruction": task["instruction"]})
    if _is_cancelled(ctx.session_id):
        raise Cancelled()

    summary = None
    collected = {}
    source = "rules"
    llm_output = None
    if SUBAGENT_LLM and llm_available():
        ctx.safe_emit({"type": "agent_thinking", "agent": agent_key, "text": "模型正在决定调用哪些工具…"})
        try:
            llm_output = _run_tool_loop(agent_key, task, ctx, title)
        except Cancelled:
            raise
        except Exception as exc:
            print("[tool_loop] %s 失败，回退规则: %s" % (agent_key, exc), file=sys.stderr)
            llm_output = None
        if llm_output is None:
            ctx.safe_emit({"type": "tool_loop_fallback", "agent": agent_key, "text": "模型未按要求发起工具调用，已回退规则取数与摘要"})

    if llm_output is not None:
        summary, collected = llm_output
        source = "llm_tool_loop"
        # 模型可能只调了部分工具，补齐本 Agent 其余必需数据供总管汇总（不发工具事件也可，保持简单直接补）
        for tool in AGENTS[agent_key]["tools"]:
            if tool not in collected:
                try:
                    collected[tool] = TOOL_FUNCS[tool]()
                except Exception:
                    pass
    else:
        # 确定性规则路径：先依次取数（emit tool_call / tool_result），再用规则摘要
        for tool in AGENTS[agent_key]["tools"]:
            if _is_cancelled(ctx.session_id):
                raise Cancelled()
            collected[tool] = execute_tool(ctx, agent_key, tool, {})
        summary = _fallback_summary(agent_key, collected)
        source = "rules"
    degraded_flag = source != "llm_tool_loop"
    result = {
        "agent": agent_key,
        "title": title,
        "instruction": task["instruction"],
        "summary": summary,
        "degraded": degraded_flag,
        "source": source,
    }
    ctx.safe_emit(
        {
            "type": "agent_done",
            "agent": agent_key,
            "title": title,
            "summary": summary,
            "degraded": degraded_flag,
            "source": source,
            "status": "done",
            "duration_ms": int((time.time() - t0) * 1000),
        }
    )
    return result


# ---------------------------------------------------------------------------
# 3. 执行 Agent + 人工审批门
# ---------------------------------------------------------------------------

PENDING_APPROVALS = {}  # approval_id -> {"event": Event, "approved": bool, "cancelled": bool, "session_id": str, "action": dict}


def resolve_approval(approval_id, approved):
    item = PENDING_APPROVALS.get(approval_id)
    if not item:
        return False
    if item["event"].is_set():
        return False
    item["approved"] = bool(approved)
    item["event"].set()
    try:
        persistence.decide_approval(approval_id, "approved" if approved else "rejected")
    except Exception as exc:
        print("[approval] 更新审批单失败: %s" % exc, file=sys.stderr)
    return True


def _parse_price_action(message):
    """从自然语言里解析改价意图：商品名 + 目标价。"""
    m = re.search(
        r"(冷萃乌龙茶|桂花乌龙礼盒|蜜桃乌龙茶)[^。；;\n]{0,12}?(?:降价|涨价|调价|改价|调到|改成|改到|降到|降为|涨到|涨价到|提到|提价到|调高到|定价|设为)\s*(?:到|为)?\s*(\d+(?:\.\d+)?)\s*元?",
        message,
    )
    if m:
        name, price = m.group(1), float(m.group(2))
        for p in data.get_products()["products"]:
            if p["name"] == name:
                reason = "用户指令：%s" % message.strip()[:120]
                return {
                    "tool": "change_price",
                    "args": {"product_id": p["id"], "new_price": price, "reason": reason},
                    "product_name": p["name"],
                    "old_price": p["price"],
                }
    return None


def _action_for_display(action, product):
    return {
        "tool": action["tool"],
        "args": action["args"],
        "product_name": product["name"] if product else action["args"].get("product_id"),
        "old_price": product["price"] if product else None,
        "new_price": action["args"].get("new_price"),
    }


def _run_executor_impl(task, ctx):
    agent_key = "executor"
    title = AGENTS[agent_key]["title"]
    t0 = time.time()
    ctx.safe_emit({"type": "agent_start", "agent": agent_key, "title": title, "instruction": task["instruction"]})

    action = _parse_price_action(ctx.message) or _parse_price_action(task.get("instruction", ""))
    # 模型只负责在规则解析不到时做意图抽取；真正的参数校验与执行仍走确定性代码 + 审批门
    if action is None and llm_available():
        ctx.safe_emit({"type": "agent_thinking", "agent": agent_key, "text": "正在用模型解析写操作意图…"})
        text = llm_text(
            [
                {"role": "system", "content": "你只输出合法 JSON，不要 Markdown 代码块。"},
                {
                    "role": "user",
                    "content": (
                        "从用户指令中提取改价操作，输出 JSON："
                        '{"product_id":"p1|p2|p3","new_price":数字,"reason":"简短原因"}；'
                        "没有明确改价意图则输出 {}。商品：p1 冷萃乌龙茶(59元)、p2 桂花乌龙礼盒(129元)、p3 蜜桃乌龙茶(49元)。\n指令："
                        + ctx.message
                    ),
                },
            ],
            stats=ctx.stats,
            max_tokens=120,
            temperature=0.0,
        )
        if text:
            try:
                obj = json.loads(re.search(r"\{.*\}", text, re.S).group(0))
                if obj.get("product_id") in ("p1", "p2", "p3") and isinstance(obj.get("new_price"), (int, float)):
                    args = {
                        "product_id": obj["product_id"],
                        "new_price": float(obj["new_price"]),
                        "reason": str(obj.get("reason") or "模型解析")[:120],
                    }
                    clean, err = validate_tool_args("change_price", args)
                    if err is None:
                        product = next((p for p in data.get_products()["products"] if p["id"] == clean["product_id"]), None)
                        action = {
                            "tool": "change_price",
                            "args": clean,
                            "product_name": product["name"],
                            "old_price": product["price"],
                        }
            except Exception:
                pass

    if action is None:
        summary = "未识别到明确的写操作（例如「把冷萃乌龙茶降价到 49 元」），本次未执行任何修改。"
        ctx.safe_emit({"type": "agent_done", "agent": agent_key, "title": title, "summary": summary, "status": "noop", "degraded": False, "source": "rules", "duration_ms": int((time.time() - t0) * 1000)})
        return {"agent": agent_key, "title": title, "summary": summary, "degraded": False}

    # 参数校验（在执行前，也在审批前）：非法参数直接拒绝，不弹审批
    clean_args, err = validate_tool_args(action["tool"], action["args"])
    if err is not None:
        summary = "改价参数校验失败：%s，未提交审批。" % err
        ctx.safe_emit({"type": "agent_done", "agent": agent_key, "title": title, "summary": summary, "status": "error", "degraded": False, "source": "rules", "duration_ms": int((time.time() - t0) * 1000)})
        return {"agent": agent_key, "title": title, "summary": summary, "degraded": False}
    action["args"] = clean_args

    product = next((p for p in data.get_products()["products"] if p["id"] == clean_args["product_id"]), None)
    if product is None:
        summary = "商品不存在：%s，未提交审批。" % clean_args["product_id"]
        ctx.safe_emit({"type": "agent_done", "agent": agent_key, "title": title, "summary": summary, "status": "error", "degraded": False, "source": "rules", "duration_ms": int((time.time() - t0) * 1000)})
        return {"agent": agent_key, "title": title, "summary": summary, "degraded": False}
    old_price = product["price"]
    if old_price == clean_args["new_price"]:
        summary = "「%s」当前已是 %s 元，无需调整，未提交审批。" % (product["name"], old_price)
        ctx.safe_emit({"type": "agent_done", "agent": agent_key, "title": title, "summary": summary, "status": "noop", "degraded": False, "source": "rules", "duration_ms": int((time.time() - t0) * 1000)})
        return {"agent": agent_key, "title": title, "summary": summary, "degraded": False}

    approval_id = "ap_" + uuid.uuid4().hex[:10]
    event = threading.Event()
    item = {"event": event, "approved": False, "cancelled": False, "session_id": ctx.session_id, "action": action}
    PENDING_APPROVALS[approval_id] = item
    summary_line = "申请将「%s」价格由 %s 元调整为 %g 元" % (product["name"], old_price, clean_args["new_price"])
    explain = "批准后才会真正调用写工具并写入审计日志；拒绝/超时/停止均不会修改数据。"
    try:
        persistence.save_approval(approval_id, ctx.session_id, summary_line, clean_args.get("reason", ""), action)
    except Exception as exc:
        print("[approval] 保存审批单失败: %s" % exc, file=sys.stderr)

    ctx.safe_emit(
        {
            "type": "approval_required",
            "approval_id": approval_id,
            "agent": agent_key,
            "session_id": ctx.session_id,
            "action": action,
            "diff": {"product_name": product["name"], "old_price": old_price, "new_price": clean_args["new_price"]},
            "summary": summary_line,
            "reason": clean_args.get("reason", ""),
            "explain": explain,
            "expires_in": int(APPROVAL_TIMEOUT),
        }
    )

    deadline = time.time() + APPROVAL_TIMEOUT
    while not event.wait(0.2):
        if item["cancelled"] or _is_cancelled(ctx.session_id):
            item["cancelled"] = True
            break
        if time.time() >= deadline:
            break
    PENDING_APPROVALS.pop(approval_id, None)
    duration_ms = lambda: int((time.time() - t0) * 1000)  # noqa: E731

    if item["cancelled"]:
        try:
            persistence.decide_approval(approval_id, "cancelled")
        except Exception:
            pass
        ctx.safe_emit({"type": "action_rejected", "approval_id": approval_id, "reason": "cancelled"})
        summary = "任务已停止，审批取消，未做任何修改。"
        ctx.safe_emit({"type": "agent_done", "agent": agent_key, "title": title, "summary": summary, "status": "cancelled", "approval_id": approval_id, "degraded": False, "source": "rules", "duration_ms": duration_ms()})
        return {"agent": agent_key, "title": title, "summary": summary, "degraded": False}

    if not event.is_set():
        try:
            persistence.decide_approval(approval_id, "timeout")
        except Exception:
            pass
        summary = "审批超时（%d 秒内未确认），已自动取消该操作，未做任何修改。" % int(APPROVAL_TIMEOUT)
        ctx.safe_emit({"type": "action_rejected", "approval_id": approval_id, "reason": "timeout"})
        ctx.safe_emit({"type": "agent_done", "agent": agent_key, "title": title, "summary": summary, "status": "timeout", "approval_id": approval_id, "degraded": False, "source": "rules", "duration_ms": duration_ms()})
        return {"agent": agent_key, "title": title, "summary": summary, "degraded": False}

    if not item["approved"]:
        summary = "人工已拒绝该改价申请，未做任何修改。"
        ctx.safe_emit({"type": "action_rejected", "approval_id": approval_id, "reason": "human_rejected"})
        ctx.safe_emit({"type": "agent_done", "agent": agent_key, "title": title, "summary": summary, "status": "rejected", "approval_id": approval_id, "degraded": False, "source": "rules", "duration_ms": duration_ms()})
        return {"agent": agent_key, "title": title, "summary": summary, "degraded": False}

    ctx.safe_emit({"type": "agent_approved", "approval_id": approval_id, "agent": agent_key})
    result = execute_tool(ctx, agent_key, action["tool"], clean_args)
    if result.get("ok"):
        changed = result["changed"]
        summary = "已按审批执行：将「%s」价格由 %s 元调整为 %g 元，并写入审计日志。" % (
            changed["product_name"],
            changed["old_price"],
            changed["new_price"],
        )
        status = "done"
    else:
        summary = "执行失败：%s" % result.get("error", "未知错误")
        status = "error"
    ctx.safe_emit({"type": "agent_done", "agent": agent_key, "title": title, "summary": summary, "status": status, "approval_id": approval_id, "degraded": False, "source": "rules", "duration_ms": duration_ms()})
    return {"agent": agent_key, "title": title, "summary": summary, "degraded": False}


def run_subagent(task, ctx):
    if _is_cancelled(ctx.session_id):
        raise Cancelled()
    key = task["agent"]
    if key == "executor":
        return _run_executor_impl(task, ctx)
    return _run_analysis(key, task, ctx)


# ---------------------------------------------------------------------------
# 4. 总管：汇总（流式）
# ---------------------------------------------------------------------------

def synthesize(message, results, ctx):
    if not results:
        ctx.safe_emit({"type": "final", "content": "没有可汇总的子任务结果。", "degraded": True, "stats": ctx.stats.as_dict()})
        return "没有可汇总的子任务结果。"
    lines = ["【%s】\n%s" % (r["title"], r["summary"]) for r in results]
    joined = "\n\n".join(lines)
    hist = _history_text(ctx.history)
    summary = None
    if llm_available():
        ctx.safe_emit({"type": "final_start"})

        def on_delta(delta):
            if _is_cancelled(ctx.session_id):
                raise Cancelled()
            ctx.safe_emit({"type": "final_delta", "text": delta})

        try:
            summary = stream_llm(
                [
                    {
                        "role": "system",
                        "content": "你是商家运营总管。根据子 Agent 的结论，直接用中文输出最终运营建议：第一行一句话核心结论，然后列出 3 条按优先级排序的行动建议。不要复述子 Agent 原文，不要编造数据，总字数不超过 180 字。",
                    },
                    {
                        "role": "user",
                        "content": ("最近对话：\n%s\n\n" % hist if hist else "")
                        + "用户问题：%s\n\n子 Agent 结论：\n%s" % (message, joined),
                    },
                ],
                max_tokens=MAX_TOKENS,
                temperature=0.2,
                on_delta=on_delta,
                stats=ctx.stats,
            )
        except Cancelled:
            raise
        except Exception as exc:
            print("[synthesize] %s" % exc, file=sys.stderr)
            summary = None
        if summary:
            summary = summary.strip() or None
    if _is_cancelled(ctx.session_id):
        raise Cancelled()
    degraded = not summary
    if degraded:
        summary = "【综合建议（规则汇总：LLM 暂不可用）】\n\n" + joined
    ctx.safe_emit({"type": "final", "content": summary, "degraded": degraded, "stats": ctx.stats.as_dict()})
    return summary


# ---------------------------------------------------------------------------
# 5. 总管编排入口
# ---------------------------------------------------------------------------

def run_pipeline(message, emit, session_id, history=None):
    """运行一次完整的父子 Agent 协作。所有事件都经 emit 发出（由 server 负责落库 + SSE）。"""
    _reset_cancel(session_id)
    ctx = RunContext(session_id, message, history or [], emit)
    try:
        ctx.safe_emit({"type": "session", "session_id": session_id})
        ctx.safe_emit({"type": "supervisor_start", "text": "运营总管正在理解问题并拆解任务…"})
        if not llm_available():
            ctx.safe_emit({"type": "notice", "text": "本地模型暂时不可用，本次使用规则规划 + 规则摘要降级运行。"})
        plan, plan_source = make_plan(message, ctx)
        if _is_cancelled(session_id):
            raise Cancelled()
        ctx.safe_emit(
            {
                "type": "plan",
                "planner": plan_source,
                "tasks": [
                    {"agent": t["agent"], "title": AGENTS[t["agent"]]["title"], "instruction": t["instruction"]}
                    for t in plan
                ],
            }
        )

        results = {}
        order = [t["agent"] for t in plan]
        with ThreadPoolExecutor(max_workers=max(1, min(4, len(plan)))) as ex:
            futs = {ex.submit(run_subagent, t, ctx): t["agent"] for t in plan}
            for fut in as_completed(futs):
                agent = futs[fut]
                try:
                    results[agent] = fut.result()
                except Cancelled:
                    pass
                except Exception as exc:
                    title = AGENTS[agent]["title"]
                    summary = "子任务执行失败：%s" % exc
                    ctx.safe_emit({"type": "agent_done", "agent": agent, "title": title, "summary": summary, "status": "error", "degraded": True, "source": "rules"})
                    results[agent] = {"agent": agent, "title": title, "summary": summary, "degraded": True}

        if _is_cancelled(session_id):
            raise Cancelled()

        ordered = [results[a] for a in order if a in results]
        ctx.safe_emit({"type": "supervisor_synthesis_start", "text": "运营总管正在汇总各子 Agent 的结论…"})
        synthesize(message, ordered, ctx)
        ctx.safe_emit({"type": "done", "cancelled": False, "stats": ctx.stats.as_dict()})
    except Cancelled:
        ctx.safe_emit({"type": "cancelled", "text": "已停止本次生成"})
        ctx.safe_emit({"type": "done", "cancelled": True, "stats": ctx.stats.as_dict()})
    except Exception as exc:
        print("[pipeline] 未捕获异常: %r" % exc, file=sys.stderr)
        ctx.safe_emit({"type": "error", "message": str(exc)})
        ctx.safe_emit({"type": "done", "cancelled": False, "stats": ctx.stats.as_dict()})
