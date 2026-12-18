"""后端单元测试（仅依赖标准库 unittest）：python3 -m unittest discover -s tests -v"""

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import agents  # noqa: E402
import data  # noqa: E402
import persistence  # noqa: E402


class BaseCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="mops_unit_")
        data.configure(os.path.join(cls.tmp, "test.db"))
        persistence._init()
        agents._mark_down(10 ** 9)  # 单元测试默认走规则模式，不调真实模型
        cls._orig_approval_timeout = agents.APPROVAL_TIMEOUT
        cls._orig_subagent_llm = agents.SUBAGENT_LLM
        cls._orig_plan_llm = agents.PLAN_LLM
        cls._orig_raw_chat = agents.raw_chat
        cls._orig_llm_down = agents._LLM_DOWN_UNTIL

    @classmethod
    def tearDownClass(cls):
        agents.APPROVAL_TIMEOUT = cls._orig_approval_timeout
        agents.SUBAGENT_LLM = cls._orig_subagent_llm
        agents.PLAN_LLM = cls._orig_plan_llm
        agents.raw_chat = cls._orig_raw_chat
        agents._LLM_DOWN_UNTIL = cls._orig_llm_down
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        data.reset_prices()
        agents.PENDING_APPROVALS.clear()
        agents.APPROVAL_TIMEOUT = self._orig_approval_timeout
        agents.SUBAGENT_LLM = False
        agents.PLAN_LLM = False
        agents._mark_down(10 ** 9)


class ToolValidationTest(unittest.TestCase):
    def test_no_arg_tools(self):
        self.assertEqual(agents.validate_tool_args("get_products", {}), ({}, None))
        self.assertEqual(agents.validate_tool_args("get_store_metrics", {}), ({}, None))

    def test_no_arg_tool_rejects_unknown_param(self):
        args, err = agents.validate_tool_args("get_products", {"foo": 1})
        self.assertIsNone(args)
        self.assertIn("不支持的参数", err)

    def test_optional_days_param(self):
        self.assertEqual(agents.validate_tool_args("get_ads_data", {"days": 7}), ({"days": 7}, None))
        for bad in ("7", 7.5, True, 0, 31):
            with self.subTest(days=bad):
                args, err = agents.validate_tool_args("get_ads_data", {"days": bad})
                self.assertIsNone(args)
                self.assertIsNotNone(err)

    def test_change_price_valid(self):
        args, err = agents.validate_tool_args(
            "change_price", {"product_id": "p1", "new_price": 49, "reason": "测试"}
        )
        self.assertIsNone(err)
        self.assertEqual(args["product_id"], "p1")
        self.assertEqual(args["new_price"], 49)

    def test_change_price_invalid_cases(self):
        cases = [
            {"product_id": "p9", "new_price": 49},
            {"product_id": "p1", "new_price": "49"},
            {"product_id": "p1", "new_price": True},
            {"product_id": "p1", "new_price": -1},
            {"product_id": "p1", "new_price": 1e9},
            {"product_id": "p1"},
            {"new_price": 49},
            {"product_id": "p1", "new_price": 49, "hack": 1},
        ]
        for args in cases:
            with self.subTest(args=args):
                clean, err = agents.validate_tool_args("change_price", args)
                self.assertIsNotNone(err)
                self.assertIsNone(clean)

    def test_unknown_tool(self):
        args, err = agents.validate_tool_args("rm_rf", {})
        self.assertIsNone(args)
        self.assertIn("未知工具", err)


class PersistenceTest(BaseCase):
    def test_session_messages_events(self):
        sid = persistence.create_session("测试会话")
        persistence.add_message(sid, "user", "你好")
        persistence.add_message(sid, "assistant", "你好，有什么可以帮你")
        msgs = persistence.get_messages(sid)
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant"])
        e1 = persistence.append_event(sid, {"type": "a"})
        e2 = persistence.append_event(sid, {"type": "b", "text": "x"})
        self.assertEqual((e1["seq"], e2["seq"]), (1, 2))
        self.assertEqual([e["type"] for e in persistence.get_events(sid)], ["a", "b"])
        self.assertEqual([e["type"] for e in persistence.get_events(sid, after=1)], ["b"])
        self.assertIn(sid, [s["id"] for s in persistence.list_sessions()])
        self.assertTrue(persistence.has_event(sid, "b"))
        self.assertFalse(persistence.has_event(sid, "done"))

    def test_approval_lifecycle(self):
        sid = persistence.create_session()
        persistence.save_approval("ap_t1", sid, "改价", "原因", {"tool": "change_price"})
        self.assertEqual(persistence.get_approval("ap_t1")["status"], "pending")
        persistence.decide_approval("ap_t1", "approved")
        self.assertEqual(persistence.get_approval("ap_t1")["status"], "approved")
        # 已处理的审批单不会被二次修改
        persistence.decide_approval("ap_t1", "rejected")
        self.assertEqual(persistence.get_approval("ap_t1")["status"], "approved")


class PlanTest(BaseCase):
    def test_rule_plan_routing(self):
        self.assertEqual(
            [t["agent"] for t in agents._rule_plan("帮我看看最近投放渠道的 ROI，预算应该怎么调？")],
            ["ads_analyst"],
        )
        self.assertEqual(
            [t["agent"] for t in agents._rule_plan("最近三天转化率下滑得厉害，帮我诊断一下原因并给出优化建议")],
            ["data_analyst", "product_optimizer"],
        )
        self.assertEqual(
            [t["agent"] for t in agents._rule_plan("把冷萃乌龙茶降价到 49 元，并说明理由")],
            ["data_analyst", "product_optimizer", "ads_analyst", "executor"],
        )
        self.assertEqual(
            [t["agent"] for t in agents._rule_plan("最近转化下滑，帮我诊断原因，同时把冷萃乌龙茶降价到 49 元")],
            ["data_analyst", "product_optimizer", "executor"],
        )

    def test_rule_plan_followup_uses_history(self):
        history = [
            {"role": "user", "content": "最近转化率为什么下滑？"},
            {"role": "assistant", "content": "主要是主推款缺货。"},
        ]
        # 「那投放呢」本身含“投放”关键词，直接命中 ads；换一个不含关键词的追问
        tasks = agents._rule_plan("那该怎么办", history)
        self.assertEqual([t["agent"] for t in tasks], ["data_analyst", "product_optimizer"])


class PipelineRulesTest(BaseCase):
    def _run(self, message, approve=None, history=None, timeout=None):
        events = []
        sid = persistence.create_session(message[:20])
        if timeout is not None:
            agents.APPROVAL_TIMEOUT = timeout
        done = threading.Event()

        def emit(ev):
            ev = persistence.append_event(sid, ev)
            events.append(ev)
            if ev["type"] == "approval_required" and approve is not None:
                ok = agents.resolve_approval(ev["approval_id"], approve)
                assert ok, "resolve_approval failed"

        agents.run_pipeline(message, emit, sid, history=history or [])
        return sid, events

    def test_analysis_only_path(self):
        sid, events = self._run("帮我看看最近投放渠道的 ROI，预算应该怎么调？")
        types = [e["type"] for e in events]
        self.assertIn("plan", types)
        self.assertIn("final", types)
        self.assertEqual(types[-1], "done")
        plan = next(e for e in events if e["type"] == "plan")
        self.assertEqual([t["agent"] for t in plan["tasks"]], ["ads_analyst"])
        self.assertEqual(plan["planner"], "rules")
        final = next(e for e in events if e["type"] == "final")
        self.assertTrue(final["degraded"])
        self.assertIn("信息流", final["content"])
        done = events[-1]
        self.assertFalse(done["cancelled"])
        self.assertIn("tool_calls", done["stats"])
        self.assertGreaterEqual(done["stats"]["tool_calls"], 1)
        # 事件序号连续递增并持久化
        seqs = [e["seq"] for e in events]
        self.assertEqual(seqs, list(range(1, len(events) + 1)))
        self.assertEqual(len(persistence.get_events(sid)), len(events))
        # 只读任务不产生审批
        self.assertNotIn("approval_required", types)

    def test_approval_approve_changes_price(self):
        sid, events = self._run("把冷萃乌龙茶降价到 49 元，并说明理由", approve=True)
        types = [e["type"] for e in events]
        self.assertIn("approval_required", types)
        self.assertIn("agent_approved", types)
        self.assertNotIn("action_rejected", types)
        ap = next(e for e in events if e["type"] == "approval_required")
        self.assertEqual(ap["diff"]["old_price"], 59)
        self.assertEqual(ap["diff"]["new_price"], 49)
        products = {p["id"]: p for p in data.get_products()["products"]}
        self.assertEqual(products["p1"]["price"], 49)
        log = data.get_audit_log()["audit_log"]
        self.assertEqual(len(log), 1)
        self.assertEqual((log[0]["old_price"], log[0]["new_price"]), (59, 49))
        self.assertEqual(persistence.get_approval(ap["approval_id"])["status"], "approved")
        exec_done = [e for e in events if e["type"] == "agent_done" and e.get("agent") == "executor"][0]
        self.assertEqual(exec_done["status"], "done")
        self.assertEqual(exec_done["approval_id"], ap["approval_id"])

    def test_approval_reject_keeps_price(self):
        sid, events = self._run("把冷萃乌龙茶降价到 49 元，并说明理由", approve=False)
        ap = next(e for e in events if e["type"] == "approval_required")
        rej = next(e for e in events if e["type"] == "action_rejected")
        self.assertEqual(rej["reason"], "human_rejected")
        self.assertEqual(rej["approval_id"], ap["approval_id"])
        products = {p["id"]: p for p in data.get_products()["products"]}
        self.assertEqual(products["p1"]["price"], 59)
        self.assertEqual(data.get_audit_log()["audit_log"], [])
        self.assertEqual(persistence.get_approval(ap["approval_id"])["status"], "rejected")

    def test_approval_timeout_keeps_price(self):
        sid, events = self._run("把冷萃乌龙茶降价到 49 元", approve=None, timeout=0.4)
        ap = next(e for e in events if e["type"] == "approval_required")
        rej = next(e for e in events if e["type"] == "action_rejected")
        self.assertEqual(rej["reason"], "timeout")
        self.assertEqual({p["id"]: p for p in data.get_products()["products"]}["p1"]["price"], 59)
        self.assertEqual(persistence.get_approval(ap["approval_id"])["status"], "timeout")

    def test_invalid_price_never_asks_approval(self):
        events = []

        def emit(ev):
            events.append(ev)

        agents.run_pipeline("把冷萃乌龙茶降价到 999999 元", emit, persistence.create_session())
        types = [e["type"] for e in events]
        self.assertNotIn("approval_required", types)
        done_ev = [e for e in events if e["type"] == "agent_done" and e["agent"] == "executor"][0]
        self.assertEqual(done_ev["status"], "error")
        self.assertIn("参数校验失败", done_ev["summary"])
        self.assertEqual({p["id"]: p for p in data.get_products()["products"]}["p1"]["price"], 59)
        self.assertEqual(data.get_audit_log()["audit_log"], [])

    def test_cancel_during_approval(self):
        sid = persistence.create_session()
        events = []
        approval_seen = threading.Event()

        def emit(ev):
            ev = persistence.append_event(sid, ev)
            events.append(ev)
            if ev["type"] == "approval_required":
                approval_seen.set()

        t = threading.Thread(target=agents.run_pipeline, args=("把冷萃乌龙茶降价到 49 元", emit, sid), daemon=True)
        t.start()
        self.assertTrue(approval_seen.wait(5))
        agents.request_cancel(sid)
        t.join(5)
        self.assertFalse(t.is_alive())
        types = [e["type"] for e in events]
        self.assertIn("cancelled", types)
        self.assertIn("action_rejected", types)
        rej = next(e for e in events if e["type"] == "action_rejected")
        self.assertEqual(rej["reason"], "cancelled")
        self.assertEqual(events[-1]["type"], "done")
        self.assertTrue(events[-1]["cancelled"])
        self.assertEqual({p["id"]: p for p in data.get_products()["products"]}["p1"]["price"], 59)

    def test_resolve_unknown_approval(self):
        self.assertFalse(agents.resolve_approval("ap_does_not_exist", True))


class ToolLoopMockTest(BaseCase):
    """用脚本化的假模型响应验证真实 Function Calling 循环：tool_calls -> 校验 -> 执行 -> 回填 tool_call_id -> 再调模型。"""

    def test_tool_loop_with_mocked_model(self):
        calls = {"n": 0, "second_messages": None}

        def fake_raw_chat(messages, stats=None, tools=None, max_tokens=None, temperature=0.2):
            calls["n"] += 1
            usage = {"prompt_tokens": 100, "completion_tokens": 20} if calls["n"] == 1 else {
                "prompt_tokens": 150,
                "completion_tokens": 30,
            }
            if stats is not None:
                stats.llm_calls += 1
                stats.add_usage(usage)
            if calls["n"] == 1:
                self.assertTrue(tools, "第一轮应带 tools schema")
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_abc",
                            "type": "function",
                            "function": {"name": "get_ads_data", "arguments": "{}"},
                        }
                    ],
                }, {"prompt_tokens": 100, "completion_tokens": 20}
            calls["second_messages"] = messages
            return {"role": "assistant", "content": "1. 信息流 ROI 最低，建议砍预算。\n2. 搜索推广 ROI 最高。"}, {
                "prompt_tokens": 150,
                "completion_tokens": 30,
            }

        agents.raw_chat = fake_raw_chat
        agents.SUBAGENT_LLM = True
        agents._LLM_DOWN_UNTIL = 0.0
        events = []

        def emit(ev):
            events.append(ev)

        ctx = agents.RunContext("s_mock", "看看投放", [], lambda e: None)
        ctx.emit = emit
        sid = "s_mock"
        import uuid as _uuid

        sid = "s_" + _uuid.uuid4().hex[:8]
        ctx = agents.RunContext(sid, "看看投放", [], emit)
        task = {"agent": "ads_analyst", "instruction": "评估各渠道 ROI"}
        result = agents._run_analysis("ads_analyst", task, ctx)

        self.assertEqual(calls["n"], 2)
        # 第二轮请求里必须带上 assistant(tool_calls) 与 tool(tool_call_id=call_abc) 消息
        msgs = calls["second_messages"]
        roles = [m["role"] for m in msgs]
        self.assertEqual(roles[-2:], ["assistant", "tool"])
        tool_msg = msgs[-1]
        self.assertEqual(tool_msg["tool_call_id"], "call_abc")
        payload = json.loads(tool_msg["content"])
        self.assertIn("ads", payload)
        self.assertEqual(result["source"], "llm_tool_loop")
        self.assertFalse(result["degraded"])
        self.assertIn("信息流", result["summary"])
        # 工具事件应带耗时
        tool_result = next(e for e in events if e["type"] == "tool_result")
        self.assertTrue(tool_result["ok"])
        self.assertIn("duration_ms", tool_result)
        self.assertEqual(ctx.stats.tool_calls, 1)
        self.assertEqual(ctx.stats.prompt_tokens, 250)

    def test_tool_loop_invalid_args_are_returned_to_model(self):
        calls = {"n": 0, "tool_content": None}

        def fake_raw_chat(messages, stats=None, tools=None, max_tokens=None, temperature=0.2):
            calls["n"] += 1
            if calls["n"] == 1:
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_bad",
                            "type": "function",
                            "function": {"name": "get_ads_data", "arguments": "{\"sql\":\"drop table\"}"},
                        }
                    ],
                }, {}
            calls["tool_content"] = json.loads(messages[-1]["content"])
            return {"role": "assistant", "content": "参数有误，无法获取数据。"}, {}

        agents.raw_chat = fake_raw_chat
        agents.SUBAGENT_LLM = True
        agents._LLM_DOWN_UNTIL = 0.0
        events = []
        ctx = agents.RunContext("s_bad", "看看投放", [], events.append)
        result = agents._run_analysis("ads_analyst", {"agent": "ads_analyst", "instruction": "看 ROI"}, ctx)
        self.assertEqual(calls["n"], 2)
        self.assertIn("error", calls["tool_content"])
        self.assertIn("不支持的参数", calls["tool_content"]["error"])
        # 没有任何成功的工具结果，模型基于错误的总结不可信 → 回退规则取数
        self.assertEqual(result["source"], "rules")
        self.assertTrue(result["degraded"])
        self.assertIn("信息流", result["summary"])
        self.assertTrue(any(e["type"] == "tool_loop_fallback" for e in events))
        tool_results = [e for e in events if e["type"] == "tool_result"]
        self.assertFalse(tool_results[0]["ok"])
        self.assertTrue(any(e["ok"] for e in tool_results[1:] if "ok" in e))

    def test_tool_loop_accepts_optional_days_argument(self):
        """回归：qwen2.5:3b 实测会给无参工具自动补 {"days": 7}，不能因此判非法。"""
        calls = {"n": 0, "tool_content": None}

        def fake_raw_chat(messages, stats=None, tools=None, max_tokens=None, temperature=0.2):
            calls["n"] += 1
            if calls["n"] == 1:
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_days",
                            "type": "function",
                            "function": {"name": "get_ads_data", "arguments": '{"days": 7}'},
                        }
                    ],
                }, {}
            calls["tool_content"] = json.loads(messages[-1]["content"])
            return {"role": "assistant", "content": "1. 信息流 ROI 最低，建议下调预算。"}, {}

        agents.raw_chat = fake_raw_chat
        agents.SUBAGENT_LLM = True
        agents._LLM_DOWN_UNTIL = 0.0
        events = []
        ctx = agents.RunContext("s_days", "看看投放", [], events.append)
        result = agents._run_analysis("ads_analyst", {"agent": "ads_analyst", "instruction": "看 ROI"}, ctx)
        self.assertEqual(calls["n"], 2)
        self.assertIn("ads", calls["tool_content"])
        self.assertEqual(result["source"], "llm_tool_loop")
        self.assertFalse(result["degraded"])
        self.assertEqual(ctx.stats.tool_calls, 1)
        tool_result = next(e for e in events if e["type"] == "tool_result")
        self.assertTrue(tool_result["ok"])

    def test_tool_loop_no_tool_calls_falls_back_to_rules(self):
        def fake_raw_chat(messages, stats=None, tools=None, max_tokens=None, temperature=0.2):
            return {"role": "assistant", "content": "请提供店铺名称"}, {}

        agents.raw_chat = fake_raw_chat
        agents.SUBAGENT_LLM = True
        agents._LLM_DOWN_UNTIL = 0.0
        events = []
        ctx = agents.RunContext("s_nocall", "看看投放", [], events.append)
        result = agents._run_analysis("ads_analyst", {"agent": "ads_analyst", "instruction": "看 ROI"}, ctx)
        self.assertEqual(result["source"], "rules")
        self.assertTrue(result["degraded"])
        self.assertIn("信息流", result["summary"])
        types = [e["type"] for e in events]
        self.assertIn("tool_loop_fallback", types)
        # 回退后仍然通过确定性工具取数
        self.assertTrue(any(e["type"] == "tool_call" and e["tool"] == "get_ads_data" for e in events))


    def test_tool_loop_runs_multiple_tool_calls_concurrently(self):
        import threading as _threading

        barrier = _threading.Barrier(2, timeout=2.0)
        sent = {"second": None}

        def slow_metrics(**_kw):
            barrier.wait()  # 串行执行会在这里超时；并发执行时两个工具会同时到达
            return {"metrics_7d": []}

        def slow_products(**_kw):
            barrier.wait()
            return {"products": []}

        def fake_raw_chat(messages, stats=None, tools=None, max_tokens=None, temperature=0.2):
            if sent["second"] is None:
                sent["second"] = True
                return {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "call_1", "type": "function", "function": {"name": "get_store_metrics", "arguments": "{}"}},
                        {"id": "call_2", "type": "function", "function": {"name": "get_products", "arguments": "{}"}},
                    ],
                }, {}
            sent["tool_messages"] = [m for m in messages if m.get("role") == "tool"]
            return {"role": "assistant", "content": "1. 指标平稳。\n2. 商品正常。"}, {}

        orig_metrics = agents.TOOL_FUNCS["get_store_metrics"]
        orig_products = agents.TOOL_FUNCS["get_products"]
        agents.TOOL_FUNCS["get_store_metrics"] = slow_metrics
        agents.TOOL_FUNCS["get_products"] = slow_products
        agents.raw_chat = fake_raw_chat
        agents.SUBAGENT_LLM = True
        agents._LLM_DOWN_UNTIL = 0.0
        events = []
        try:
            ctx = agents.RunContext("s_parallel", "诊断转化", [], events.append)
            result = agents._run_analysis(
                "data_analyst", {"agent": "data_analyst", "instruction": "诊断转化"}, ctx
            )
        finally:
            agents.TOOL_FUNCS["get_store_metrics"] = orig_metrics
            agents.TOOL_FUNCS["get_products"] = orig_products
        self.assertEqual(result["source"], "llm_tool_loop")
        results = [e for e in events if e["type"] == "tool_result"]
        self.assertEqual(sorted(r["tool"] for r in results), ["get_products", "get_store_metrics"])
        self.assertTrue(all(r["ok"] for r in results), results)
        # 回填消息顺序必须与模型给出的 tool_calls 顺序一致
        self.assertEqual([m["tool_call_id"] for m in sent["tool_messages"]], ["call_1", "call_2"])
        self.assertEqual(ctx.stats.tool_calls, 2)


class StreamCancelTest(BaseCase):
    def test_cancel_during_stream_does_not_trip_circuit_breaker(self):
        """用户点停止时 on_delta 抛 Cancelled，不能被当成模型故障触发 90 秒熔断。"""
        import urllib.request
        from unittest import mock

        lines = [
            b'data: {"choices":[{"delta":{"content":"a"}}]}\n',
            b'data: {"choices":[{"delta":{"content":"b"}}]}\n',
        ]

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def __iter__(self):
                return iter(lines)

        def on_delta(delta):
            raise agents.Cancelled()

        agents._LLM_DOWN_UNTIL = 0.0
        with mock.patch.object(urllib.request, "urlopen", return_value=FakeResp()):
            with self.assertRaises(agents.Cancelled):
                agents.stream_llm([{"role": "user", "content": "hi"}], 50, 0.2, on_delta)
        self.assertEqual(agents._LLM_DOWN_UNTIL, 0.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
