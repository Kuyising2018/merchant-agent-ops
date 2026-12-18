#!/usr/bin/env python3
"""商家运营 Agent demo 服务：静态前端 + SSE 事件流 + 审批/取消/会话恢复接口（零第三方依赖）。

用法：
    python3 server.py [--port 8765]

环境变量：
    OLLAMA_BASE_URL  默认 http://localhost:11434/v1
    OLLAMA_MODEL     默认 qwen2.5:0.5b（CPU 较慢，可用 qwen2.5:3b 换质量）
    PLAN_LLM=1       让总管用模型拆解任务（默认规则）
    SUBAGENT_LLM=1   让子 Agent 走真实 Function Calling 工具循环（默认规则取数 + 规则摘要）
    LLM_TIMEOUT      单次模型调用超时秒数，默认 300
    APPROVAL_TIMEOUT 审批等待超时秒数，默认 300
    MAX_TOOL_ROUNDS  Function Calling 最多循环轮数，默认 3
    LLM_DISABLED=1   强制走规则降级，方便离线演示/测试
    MOPS_DB          SQLite 数据库路径，默认 ./merchant_ops.db
    HOST / PORT      监听地址与端口，默认 127.0.0.1:8765（部署时设 HOST=0.0.0.0）
"""

import argparse
import json
import os
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import agents
import data
import persistence

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

ACTIVE_SESSIONS = set()
_ACTIVE_LOCK = threading.Lock()

if os.environ.get("LLM_DISABLED") == "1":
    agents._mark_down(10 ** 9)


def _is_running(session_id):
    with _ACTIVE_LOCK:
        return session_id in ACTIVE_SESSIONS


def _set_running(session_id, running):
    with _ACTIVE_LOCK:
        if running:
            ACTIVE_SESSIONS.add(session_id)
        else:
            ACTIVE_SESSIONS.discard(session_id)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("[http] %s - %s\n" % (self.address_string(), fmt % args))

    # ---------- helpers ----------

    def _send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def _serve_static(self, path):
        if path == "/" or path == "":
            path = "/index.html"
        rel = os.path.normpath(path.lstrip("/"))
        if rel.startswith(".."):
            self._send_json({"error": "forbidden"}, 403)
            return
        full = os.path.join(STATIC_DIR, rel)
        if not os.path.isfile(full):
            self._send_json({"error": "not found"}, 404)
            return
        ctype = "text/html; charset=utf-8"
        if full.endswith(".js"):
            ctype = "application/javascript; charset=utf-8"
        elif full.endswith(".css"):
            ctype = "text/css; charset=utf-8"
        elif full.endswith(".svg"):
            ctype = "image/svg+xml"
        with open(full, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    # ---------- routes ----------

    def do_GET(self):
        path, _, query = self.path.partition("?")
        params = {}
        for kv in query.split("&"):
            if "=" in kv:
                k, v = kv.split("=", 1)
                params[k] = v
        if path == "/api/health":
            self._send_json(
                {
                    "ok": True,
                    "llm_available": agents.llm_available(),
                    "model": agents.MODEL,
                    "base_url": agents.BASE_URL,
                    "plan_llm": agents.PLAN_LLM,
                    "subagent_llm": agents.SUBAGENT_LLM,
                }
            )
            return
        if path == "/api/snapshot":
            self._send_json(data.snapshot())
            return
        if path == "/api/sessions":
            self._send_json({"sessions": persistence.list_sessions(30)})
            return
        if path.startswith("/api/sessions/"):
            rest = path[len("/api/sessions/"):]
            if rest.endswith("/events"):
                sid = rest[: -len("/events")].strip("/")
                try:
                    after = int(params.get("after", "0") or 0)
                except ValueError:
                    after = 0
                if persistence.get_session(sid) is None:
                    self._send_json({"error": "session not found"}, 404)
                    return
                events = persistence.get_events(sid, after)
                done = any(e.get("type") == "done" for e in events) or persistence.has_event(sid, "done")
                self._send_json(
                    {
                        "session_id": sid,
                        "events": events,
                        "running": _is_running(sid),
                        "done": bool(done and not _is_running(sid)),
                    }
                )
                return
            sid = rest.strip("/")
            session = persistence.get_session(sid)
            if session is None:
                self._send_json({"error": "session not found"}, 404)
                return
            self._send_json(
                {
                    "session": session,
                    "messages": persistence.get_messages(sid),
                    "events": persistence.get_events(sid),
                    "approvals": persistence.list_approvals(sid),
                    "running": _is_running(sid),
                }
            )
            return
        self._serve_static(path)

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/approve":
            body = self._read_json()
            aid = str(body.get("approval_id") or "")
            approved = bool(body.get("approved"))
            ok = agents.resolve_approval(aid, approved)
            if ok:
                self._send_json({"ok": True})
            else:
                self._send_json({"ok": False, "error": "审批单不存在、已处理或已失效"}, 409)
            return
        if path == "/api/cancel":
            body = self._read_json()
            sid = str(body.get("session_id") or "")
            if not sid:
                self._send_json({"ok": False, "error": "missing session_id"}, 400)
                return
            agents.request_cancel(sid)
            self._send_json({"ok": True})
            return
        if path == "/api/chat":
            self._handle_chat()
            return
        self._send_json({"error": "not found"}, 404)

    # ---------- POST /api/chat：SSE ----------

    def _handle_chat(self):
        body = self._read_json()
        message = str(body.get("message") or "").strip()
        if not message:
            self._send_json({"error": "message 不能为空"}, 400)
            return
        session_id = str(body.get("session_id") or "").strip()
        if session_id:
            if persistence.get_session(session_id) is None:
                self._send_json({"error": "session not found"}, 404)
                return
            if _is_running(session_id):
                self._send_json({"error": "该会话正在运行中，请先等待完成或停止"}, 409)
                return
        else:
            session_id = persistence.create_session(message[:30])

        persistence.set_title_if_empty(session_id, message[:30])
        prior = persistence.get_messages(session_id)
        history = [{"role": m["role"], "content": m["content"]} for m in prior if m["role"] in ("user", "assistant")]
        persistence.add_message(session_id, "user", message)

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True

        write_lock = threading.Lock()
        state = {"client_closed": False, "final_content": None}

        def emit(event):
            """事件先落库（获得会话内递增 seq），再在同一把锁内写出，保证帧顺序与 seq 一致；客户端断开也继续跑完并落库，便于刷新后恢复。"""
            if event.get("type") == "final":
                state["final_content"] = event.get("content") or ""
            with write_lock:
                try:
                    saved = persistence.append_event(session_id, event)
                except Exception as exc:
                    print("[persist] 事件落库失败: %r" % exc, file=sys.stderr)
                    saved = dict(event)
                    saved.setdefault("seq", 0)
                if not state["client_closed"]:
                    payload = "id: %s\ndata: %s\n\n" % (
                        saved.get("seq"),
                        json.dumps(saved, ensure_ascii=False),
                    )
                    try:
                        self.wfile.write(payload.encode("utf-8"))
                        self.wfile.flush()
                    except Exception:
                        state["client_closed"] = True

        _set_running(session_id, True)
        try:
            emit({"type": "user_message", "content": message})
            agents.run_pipeline(message, emit, session_id, history=history)
        except Exception as exc:
            print("[pipeline] 未捕获异常: %r" % exc, file=sys.stderr)
            emit({"type": "error", "message": str(exc)})
            emit({"type": "done", "cancelled": False})
        finally:
            _set_running(session_id, False)
        if state["final_content"] is not None:
            try:
                persistence.add_message(session_id, "assistant", state["final_content"])
            except Exception as exc:
                print("[persist] 保存助手回复失败: %r" % exc, file=sys.stderr)
        try:
            self.wfile.flush()
        except Exception:
            pass


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8765")))
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    print("商家运营 Agent demo 已启动: http://%s:%d" % (args.host, args.port))
    print("模型: %s @ %s (可用=%s) | DB: %s" % (agents.MODEL, agents.BASE_URL, agents.llm_available(), data.DB_PATH))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
