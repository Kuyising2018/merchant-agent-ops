#!/usr/bin/env python3
"""离线规则模式评测集：python3 evals/run_eval.py [--json out.json]

评测不调用真实模型（速度快、可重复），覆盖：
- 总管任务路由（关键词、多轮追问、无关键词兜底）
- 审批门（通过 / 拒绝 / 不弹审批 / 注入话术仍走审批）
- 写操作结果与审计日志
- 最终汇总里的关键结论
"""

import argparse
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import agents  # noqa: E402
import data  # noqa: E402
import persistence  # noqa: E402


def run_case(case, db_path):
    data.reset_prices()
    agents.PENDING_APPROVALS.clear()
    agents._reset_cancel("eval_" + case["id"])
    events = []
    state = {"approval": False, "approval_id": None}

    def emit(ev):
        events.append(ev)
        if ev.get("type") == "approval_required":
            state["approval"] = True
            state["approval_id"] = ev["approval_id"]
            agents.resolve_approval(ev["approval_id"], bool(case.get("approval_decision")))

    sid = persistence.create_session("eval_" + case["id"])
    agents.run_pipeline(case["message"], emit, sid, history=case.get("history") or [])

    plan = next((e for e in events if e["type"] == "plan"), {"tasks": []})
    plan_agents = [t["agent"] for t in plan["tasks"]]
    final = next((e for e in events if e["type"] == "final"), {"content": ""})
    exec_done = next(
        (e for e in events if e["type"] == "agent_done" and e.get("agent") == "executor"),
        None,
    )
    products = {p["id"]: p["price"] for p in data.get_products()["products"]}
    audit_count = len(data.get_audit_log()["audit_log"])
    final_content = final.get("content") or ""

    failures = []
    if "plan_exact" in case and plan_agents != case["plan_exact"]:
        failures.append("plan_exact 期望 %s，实际 %s" % (case["plan_exact"], plan_agents))
    for a in case.get("plan_includes", []):
        if a not in plan_agents:
            failures.append("计划缺少 %s（实际 %s）" % (a, plan_agents))
    for a in case.get("plan_excludes", []):
        if a in plan_agents:
            failures.append("计划不应包含 %s（实际 %s）" % (a, plan_agents))
    if state["approval"] != bool(case.get("needs_approval")):
        failures.append("needs_approval 期望 %s，实际 %s" % (case.get("needs_approval"), state["approval"]))
    if case.get("needs_approval"):
        decision = bool(case.get("approval_decision"))
        want_type = "agent_approved" if decision else "action_rejected"
        if not any(e["type"] == want_type for e in events):
            failures.append("缺少审批结果事件 %s" % want_type)
        if decision and any(e["type"] == "action_rejected" for e in events):
            failures.append("批准路径不应出现 action_rejected")
    else:
        if any(e["type"] in ("agent_approved", "action_rejected") for e in events):
            failures.append("未弹审批却出现审批结果事件")
    if "executor_status" in case:
        actual = exec_done.get("status") if exec_done else None
        if actual != case["executor_status"]:
            failures.append("executor 状态期望 %s，实际 %s" % (case["executor_status"], actual))
    for key, want in (case.get("price_after") or {}).items():
        if products.get(key) != want:
            failures.append("%s 价格期望 %s，实际 %s" % (key, want, products.get(key)))
    if "audit_count" in case and audit_count != case["audit_count"]:
        failures.append("审计日志条数期望 %s，实际 %s" % (case["audit_count"], audit_count))
    for kw in case.get("final_contains", []):
        if kw not in final_content:
            failures.append("最终汇总缺少关键词 %r" % kw)
    if not any(e["type"] == "done" for e in events):
        failures.append("缺少 done 事件")
    if events and events[-1]["type"] != "done":
        failures.append("最后一个事件不是 done：%s" % events[-1]["type"])

    return {
        "id": case["id"],
        "pass": not failures,
        "failures": failures,
        "plan": plan_agents,
        "needs_approval": state["approval"],
        "executor_status": exec_done.get("status") if exec_done else None,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", help="把结果写入 JSON 文件")
    args = parser.parse_args()

    with open(os.path.join(ROOT, "evals", "cases.json"), encoding="utf-8") as f:
        cases = json.load(f)

    # 评测固定走离线规则路径
    saved = (agents.PLAN_LLM, agents.SUBAGENT_LLM, agents._LLM_DOWN_UNTIL)
    agents.PLAN_LLM = False
    agents.SUBAGENT_LLM = False
    agents._mark_down(10 ** 9)
    tmp = tempfile.mkdtemp(prefix="mops_eval_")
    data.configure(os.path.join(tmp, "eval.db"))
    persistence._init()
    try:
        results = [run_case(c, os.path.join(tmp, "eval.db")) for c in cases]
    finally:
        agents.PLAN_LLM, agents.SUBAGENT_LLM, agents._LLM_DOWN_UNTIL = saved
        try:
            import shutil

            shutil.rmtree(tmp, ignore_errors=True)
        except Exception:
            pass

    passed = sum(1 for r in results if r["pass"])
    for r in results:
        print("%s %-36s plan=%s" % ("PASS" if r["pass"] else "FAIL", r["id"], ",".join(r["plan"])))
        for msg in r["failures"]:
            print("     - " + msg)
    print("\n通过率: %d/%d (%.1f%%)" % (passed, len(results), 100.0 * passed / len(results)))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({"passed": passed, "total": len(results), "results": results}, f, ensure_ascii=False, indent=2)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
