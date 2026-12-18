"""会话 / 消息 / 事件 / 审批持久化（SQLite，与 data.py 共用同一个库文件）。"""

import datetime
import json
import threading
import uuid

import data

_WRITE_LOCK = threading.Lock()


def _now():
    return datetime.datetime.now().isoformat(timespec="seconds")


def _conn():
    conn = data._conn()
    return conn


def _init():
    conn = _conn()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, id);
            CREATE TABLE IF NOT EXISTS events (
                session_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (session_id, seq)
            );
            CREATE TABLE IF NOT EXISTS approvals (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                status TEXT NOT NULL,
                summary TEXT,
                reason TEXT,
                payload TEXT,
                created_at TEXT NOT NULL,
                decided_at TEXT
            );
            """
        )
        conn.commit()
    finally:
        conn.close()


# data.configure() 可能切换库路径（测试），所以每次用之前确保 schema 存在
def _ensure():
    _init()


def create_session(title=""):
    sid = "s_" + uuid.uuid4().hex[:8]
    ensure_session(sid, title)
    return sid


def ensure_session(session_id, title=""):
    _ensure()
    conn = _conn()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO sessions(id,title,created_at) VALUES (?,?,?)",
            (session_id, title[:60], _now()),
        )
        conn.commit()
    finally:
        conn.close()


def set_title_if_empty(session_id, title):
    if not title:
        return
    _ensure()
    conn = _conn()
    try:
        conn.execute(
            "UPDATE sessions SET title=? WHERE id=? AND (title IS NULL OR title='')",
            (title[:60], session_id),
        )
        conn.commit()
    finally:
        conn.close()


def list_sessions(limit=20):
    _ensure()
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT s.id, s.title, s.created_at,"
            " (SELECT COUNT(*) FROM messages m WHERE m.session_id=s.id) AS message_count"
            " FROM sessions s ORDER BY s.created_at DESC, s.rowid DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_session(session_id):
    _ensure()
    conn = _conn()
    try:
        row = conn.execute("SELECT id,title,created_at FROM sessions WHERE id=?", (session_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def add_message(session_id, role, content):
    ensure_session(session_id)
    conn = _conn()
    try:
        conn.execute(
            "INSERT INTO messages(session_id,role,content,created_at) VALUES (?,?,?,?)",
            (session_id, role, content, _now()),
        )
        conn.commit()
    finally:
        conn.close()


def get_messages(session_id, limit=None):
    _ensure()
    conn = _conn()
    try:
        if limit:
            rows = conn.execute(
                "SELECT role,content,created_at FROM ("
                " SELECT id,role,content,created_at FROM messages WHERE session_id=? ORDER BY id DESC LIMIT ?"
                ") ORDER BY id ASC",
                (session_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT role,content,created_at FROM messages WHERE session_id=? ORDER BY id",
                (session_id,),
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def append_event(session_id, payload):
    """为事件分配会话内递增 seq，写入 payload 后落库，返回带 seq 的 payload。"""
    _ensure()
    with _WRITE_LOCK:
        conn = _conn()
        try:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq),0)+1 FROM events WHERE session_id=?", (session_id,)
            ).fetchone()
            seq = int(row[0])
            payload = dict(payload)
            payload["seq"] = seq
            conn.execute(
                "INSERT INTO events(session_id,seq,payload,created_at) VALUES (?,?,?,?)",
                (session_id, seq, json.dumps(payload, ensure_ascii=False), _now()),
            )
            conn.commit()
            return payload
        finally:
            conn.close()


def get_events(session_id, after=0):
    _ensure()
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT payload FROM events WHERE session_id=? AND seq>? ORDER BY seq", (session_id, after)
        ).fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        try:
            out.append(json.loads(r["payload"]))
        except Exception:
            pass
    return out


def last_seq(session_id):
    _ensure()
    conn = _conn()
    try:
        row = conn.execute("SELECT COALESCE(MAX(seq),0) FROM events WHERE session_id=?", (session_id,)).fetchone()
        return int(row[0])
    finally:
        conn.close()


def has_event(session_id, event_type):
    for e in get_events(session_id):
        if e.get("type") == event_type:
            return True
    return False


# ---------- 审批单 ----------

def save_approval(approval_id, session_id, summary, reason, action):
    _ensure()
    conn = _conn()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO approvals(id,session_id,status,summary,reason,payload,created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (
                approval_id,
                session_id,
                "pending",
                summary,
                reason,
                json.dumps(action, ensure_ascii=False),
                _now(),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def decide_approval(approval_id, status):
    _ensure()
    conn = _conn()
    try:
        conn.execute(
            "UPDATE approvals SET status=?, decided_at=? WHERE id=? AND status='pending'",
            (status, _now(), approval_id),
        )
        conn.commit()
    finally:
        conn.close()


def get_approval(approval_id):
    _ensure()
    conn = _conn()
    try:
        row = conn.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def list_approvals(session_id):
    _ensure()
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT id,session_id,status,summary,reason,created_at,decided_at FROM approvals"
            " WHERE session_id=? ORDER BY created_at",
            (session_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


_init()
