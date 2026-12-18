"""HTTP/SSE 集成测试：启动真实 server.py 子进程（规则降级模式 + 临时 SQLite）。

python3 -m unittest discover -s tests -v
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class ServerIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="mops_int_")
        cls.port = _free_port()
        cls.base = "http://127.0.0.1:%d" % cls.port
        env = dict(os.environ)
        env.update(
            {
                "MOPS_DB": os.path.join(cls.tmp, "int.db"),
                "LLM_DISABLED": "1",
                "APPROVAL_TIMEOUT": "20",
                "PORT": str(cls.port),
            }
        )
        cls.log = open(os.path.join(cls.tmp, "server.log"), "w")
        cls.proc = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "server.py"), "--port", str(cls.port)],
            cwd=ROOT,
            env=env,
            stdout=cls.log,
            stderr=subprocess.STDOUT,
        )
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                urllib.request.urlopen(cls.base + "/api/health", timeout=1).read()
                break
            except Exception:
                time.sleep(0.15)
        else:
            raise RuntimeError("server did not start: " + cls._log_tail())

    @classmethod
    def _log_tail(cls):
        try:
            with open(os.path.join(cls.tmp, "server.log"), encoding="utf-8") as f:
                return f.read()[-800:]
        except Exception:
            return ""

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(timeout=5)
        except Exception:
            cls.proc.kill()
        cls.log.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        # 每个用例重置店铺价格和审计日志，保持用例顺序无关
        import sqlite3

        conn = sqlite3.connect(os.path.join(self.tmp, "int.db"), timeout=10)
        try:
            conn.execute("UPDATE products SET price=59 WHERE id='p1'")
            conn.execute("UPDATE products SET price=129 WHERE id='p2'")
            conn.execute("UPDATE products SET price=49 WHERE id='p3'")
            conn.execute("DELETE FROM audit_log")
            conn.commit()
        finally:
            conn.close()

    # ---------- helpers ----------

    def _json(self, method, path, body=None, timeout=10):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            self.base + path, data=data, method=method, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def _stream_chat(self, message, session_id=None, on_event=None):
        """POST /api/chat 并按 SSE 帧解析事件，返回 (session_id, events)。"""
        body = {"message": message}
        if session_id:
            body["session_id"] = session_id
        req = urllib.request.Request(
            self.base + "/api/chat",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        events = []
        sid = session_id
        with urllib.request.urlopen(req, timeout=30) as resp:
            etype = None
            data_buf = None
            while True:
                line = resp.readline()
                if not line:
                    break
                line = line.decode("utf-8").rstrip("\r\n")
                if line.startswith("id:"):
                    etype = line[3:].strip()
                elif line.startswith("data:"):
                    data_buf = line[5:].strip()
                elif line == "" and data_buf is not None:
                    ev = json.loads(data_buf)
                    if etype is not None:
                        self.assertEqual(str(ev.get("seq")), etype, "SSE id 应等于事件 seq")
                    events.append(ev)
                    if ev.get("type") == "session":
                        sid = ev.get("session_id")
                    if on_event:
                        on_event(ev)
                    etype = None
                    data_buf = None
        return sid, events

    # ---------- tests ----------

    def test_health_and_static(self):
        status, health = self._json("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertFalse(health["llm_available"])
        with urllib.request.urlopen(self.base + "/", timeout=5) as r:
            html = r.read().decode("utf-8")
        self.assertIn("商家运营 Agent", html)
        self.assertIn("renderMarkdown", html)

    def test_analysis_flow(self):
        sid, events = self._stream_chat("最近转化下滑，帮我诊断原因")
        self.assertTrue(sid)
        types = [e["type"] for e in events]
        self.assertEqual(types[0], "user_message")
        self.assertIn("plan", types)
        self.assertIn("final", types)
        self.assertEqual(types[-1], "done")
        plan = next(e for e in events if e["type"] == "plan")
        self.assertEqual([t["agent"] for t in plan["tasks"]], ["data_analyst", "product_optimizer"])
        self.assertNotIn("approval_required", types)
        self.assertEqual(events[-1]["stats"]["llm_calls"], 0)

    def test_approve_flow_and_history_resume(self):
        result = {}
        events = []

        def on_event(ev):
            events.append(ev)
            if ev["type"] == "approval_required":
                result["approval_id"] = ev["approval_id"]

        # 先挂在后台读流不行，approve 需要在流未结束时调用：把 approve 放进 on_event 里同步请求
        def approve_on_event(ev):
            events.append(ev)
            if ev["type"] == "approval_required":
                result["approval_id"] = ev["approval_id"]
                _, resp = self._json("POST", "/api/approve", {"approval_id": ev["approval_id"], "approved": True})
                result["approve_ok"] = resp.get("ok")

        sid, events = self._stream_chat("把冷萃乌龙茶降价到 49 元，并说明理由", on_event=approve_on_event)
        self.assertTrue(result.get("approve_ok"))
        types = [e["type"] for e in events]
        self.assertIn("agent_approved", types)
        self.assertIn("final", types)
        self.assertEqual(types[-1], "done")
        self.assertFalse(events[-1]["cancelled"])

        # 价格与审计日志已持久化
        _, snap = self._json("GET", "/api/snapshot")
        self.assertEqual({p["id"]: p for p in snap["products"]}["p1"]["price"], 49)
        self.assertEqual(len(snap["audit_log"]), 1)
        self.assertEqual(snap["audit_log"][0]["session_id"], sid)

        # 会话历史与事件可恢复
        _, sess = self._json("GET", "/api/sessions/" + sid)
        self.assertEqual(len(sess["messages"]), 2)
        self.assertEqual(sess["messages"][0]["role"], "user")
        self.assertEqual(sess["messages"][1]["role"], "assistant")
        self.assertEqual([e["seq"] for e in sess["events"]], [e["seq"] for e in events])
        self.assertEqual(sess["approvals"][0]["status"], "approved")
        self.assertFalse(sess["running"])

        # 断点续传：after=最后 3 个之前
        cut = events[-4]["seq"]
        _, inc = self._json("GET", "/api/sessions/%s/events?after=%d" % (sid, cut))
        self.assertEqual([e["seq"] for e in inc["events"]], [e["seq"] for e in events if e["seq"] > cut])
        self.assertTrue(inc["done"])
        self.assertFalse(inc["running"])

        # 多轮：同一 session 继续追问，历史会带入汇总
        sid2, events2 = self._stream_chat("那投放呢", session_id=sid)
        self.assertEqual(sid2, sid)
        plan2 = next(e for e in events2 if e["type"] == "plan")
        self.assertEqual([t["agent"] for t in plan2["tasks"]], ["ads_analyst"])
        _, sess2 = self._json("GET", "/api/sessions/" + sid)
        self.assertEqual(len(sess2["messages"]), 4)
        self.assertEqual(sess2["messages"][2]["content"], "那投放呢")

    def test_cancel_during_approval(self):
        seen = {}
        stop = {}

        def on_event(ev):
            if ev["type"] == "approval_required":
                seen["approval_id"] = ev["approval_id"]
                # 在流未结束时同步发取消请求（server 是多线程的）
                _, resp = self._json("POST", "/api/cancel", {"session_id": ev["session_id"]})
                stop["ok"] = resp.get("ok")

        sid, events = self._stream_chat("把蜜桃乌龙茶降价到 39 元", on_event=on_event)
        self.assertTrue(stop.get("ok"))
        types = [e["type"] for e in events]
        self.assertIn("cancelled", types)
        self.assertTrue(events[-1]["cancelled"])
        _, snap = self._json("GET", "/api/snapshot")
        self.assertEqual({p["id"]: p for p in snap["products"]}["p3"]["price"], 49)
        self.assertEqual(snap["audit_log"], [])
        _, sess = self._json("GET", "/api/sessions/" + sid)
        self.assertEqual(sess["approvals"][0]["status"], "cancelled")

    def test_approve_invalid_and_errors(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self._json("POST", "/api/approve", {"approval_id": "ap_nope", "approved": True})
        self.assertEqual(cm.exception.code, 409)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self._json("POST", "/api/chat", {"message": ""})
        self.assertEqual(cm.exception.code, 400)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self._json("POST", "/api/chat", {"message": "你好", "session_id": "s_missing"})
        self.assertEqual(cm.exception.code, 404)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self._json("GET", "/api/sessions/s_missing")
        self.assertEqual(cm.exception.code, 404)

    def test_sessions_listed(self):
        sid, _ = self._stream_chat("帮我看看最近投放渠道的 ROI")
        _, data = self._json("GET", "/api/sessions")
        ids = [s["id"] for s in data["sessions"]]
        self.assertIn(sid, ids)


if __name__ == "__main__":
    unittest.main(verbosity=2)
