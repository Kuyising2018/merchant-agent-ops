#!/usr/bin/env python3
"""商家运营 Agent demo 服务：静态前端 + SSE 事件流 + 审批接口（零第三方依赖）。

用法：
    python3 server.py [--port 8765]

环境变量：
    OLLAMA_BASE_URL  默认 http://localhost:11434/v1
    OLLAMA_MODEL     默认 qwen2.5:0.5b（CPU 较慢，可用 qwen2.5:3b 换质量）
    PLAN_LLM=1       让总管用模型拆解任务（默认规则）
    SUBAGENT_LLM=1   让子 Agent 用模型写分析摘要（默认规则）
    LLM_TIMEOUT      单次模型调用超时秒数，默认 300
    APPROVAL_TIMEOUT 审批等待超时秒数，默认 300
    LLM_DISABLED=1   强制走规则降级，方便离线演示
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

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

if os.environ.get("LLM_DISABLED") == "1":
    agents._mark_down(10 ** 9)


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
        path = self.path.split("?", 1)[0]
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
            snap = data.snapshot()
            self._send_json(
                {
                    "products": snap["products"],
                    "audit_log": snap["audit_log"],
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
            self._send_json({"ok": ok})
            return
        if path == "/api/chat":
            self._handle_chat()
            return
        self._send_json({"error": "not found"}, 404)

    def _handle_chat(self):
        body = self._read_json()
        message = str(body.get("message") or "").strip()
        if not message:
            self._send_json({"error": "message 不能为空"}, 400)
            return

        session_id = "s_" + uuid.uuid4().hex[:8]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        write_lock = threading.Lock()
        closed = {"v": False}
        # 让 HTTP/1.1 短连接语义明确：SSE 推完即断开
        self.close_connection = True

        def emit(event):
            if closed["v"]:
                return
            payload = "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
            with write_lock:
                if closed["v"]:
                    return
                try:
                    self.wfile.write(payload.encode("utf-8"))
                    self.wfile.flush()
                except Exception:
                    closed["v"] = True

        try:
            agents.run_pipeline(message, emit, session_id)
        except Exception as exc:
            print("[pipeline] 未捕获异常: %r" % exc, file=sys.stderr)
            emit({"type": "error", "message": str(exc)})
            emit({"type": "done"})
        closed["v"] = True
        try:
            self.wfile.flush()
        except Exception:
            pass


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8765")))
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    print("商家运营 Agent demo 已启动: http://%s:%d" % (args.host, args.port))
    print("模型: %s @ %s (可用=%s)" % (agents.MODEL, agents.BASE_URL, agents.llm_available()))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
