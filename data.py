"""模拟商家后台数据 + 只读/写工具（SQLite 持久化）。

真实项目里这里会换成电商平台、ERP、广告后台的 API 网关；
demo 里用 SQLite 存一份种子数据，方便观察 Agent 的读写边界与持久化。
"""

import copy
import datetime
import os
import sqlite3

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("MOPS_DB", os.path.join(_BASE_DIR, "merchant_ops.db"))

_lock_conn = None  # 保留给外部显式加锁（测试里可用事务），日常函数各自开连接


def configure(db_path=None):
    """切换数据库路径并确保 schema/种子数据存在（测试用）。"""
    global DB_PATH
    if db_path:
        DB_PATH = db_path
    _init_db()


def _now():
    return datetime.datetime.now().isoformat(timespec="seconds")


def _conn():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


STORE = {"name": "山野茶铺旗舰店", "category": "茶叶/冲饮"}

SEED_METRICS = [
    {"day": "12-12", "visitors": 3820, "orders": 148, "conversion": 3.87, "gmv": 9860},
    {"day": "12-13", "visitors": 3640, "orders": 136, "conversion": 3.74, "gmv": 9020},
    {"day": "12-14", "visitors": 3580, "orders": 132, "conversion": 3.69, "gmv": 8710},
    {"day": "12-15", "visitors": 3700, "orders": 104, "conversion": 2.81, "gmv": 6890},
    {"day": "12-16", "visitors": 3510, "orders": 91, "conversion": 2.59, "gmv": 6020},
    {"day": "12-17", "visitors": 3430, "orders": 82, "conversion": 2.39, "gmv": 5410},
    {"day": "12-18", "visitors": 3360, "orders": 79, "conversion": 2.35, "gmv": 5230},
]

SEED_PRODUCTS = [
    {
        "id": "p1",
        "name": "冷萃乌龙茶",
        "price": 59,
        "stock": 12,
        "status": "在售",
        "views_7d": 8600,
        "sales_7d": 312,
        "rating": 4.6,
        "is_hero": 1,
        "note": "主推爆款，近 3 天库存告急，多次显示仅剩个位数",
    },
    {
        "id": "p2",
        "name": "桂花乌龙礼盒",
        "price": 129,
        "stock": 340,
        "status": "在售",
        "views_7d": 2100,
        "sales_7d": 46,
        "rating": 4.5,
        "is_hero": 0,
        "note": "利润款，标题未突出送礼场景",
    },
    {
        "id": "p3",
        "name": "蜜桃乌龙茶",
        "price": 49,
        "stock": 520,
        "status": "在售",
        "views_7d": 3200,
        "sales_7d": 98,
        "rating": 3.9,
        "is_hero": 0,
        "note": "差评集中在偏甜和包装破损",
    },
]

SEED_REVIEWS = [
    ("蜜桃乌龙茶", 2, "太甜了，香精味有点重"),
    ("蜜桃乌龙茶", 1, "外箱破损，茶包撒了一半"),
    ("冷萃乌龙茶", 2, "想回购结果显示没货了，等了好几天"),
    ("冷萃乌龙茶", 5, "口感清爽，希望多备点货"),
    ("桂花乌龙礼盒", 4, "送礼挺体面，就是详情页看不出适不适合送长辈"),
    ("蜜桃乌龙茶", 2, "物流慢，口味偏甜"),
]

SEED_ADS = [
    {"channel": "搜索推广", "spend_7d": 1500, "gmv_7d": 3600, "roi": 2.40},
    {"channel": "直播投流", "spend_7d": 2200, "gmv_7d": 2860, "roi": 1.30},
    {"channel": "信息流", "spend_7d": 1800, "gmv_7d": 1440, "roi": 0.80},
]


def _init_db():
    conn = _conn()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS store_metrics (
                day TEXT PRIMARY KEY,
                visitors INTEGER, orders INTEGER, conversion REAL, gmv REAL
            );
            CREATE TABLE IF NOT EXISTS products (
                id TEXT PRIMARY KEY,
                name TEXT, price REAL, stock INTEGER, status TEXT,
                views_7d INTEGER, sales_7d INTEGER, rating REAL,
                is_hero INTEGER, note TEXT
            );
            CREATE TABLE IF NOT EXISTS reviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product TEXT, rating INTEGER, content TEXT
            );
            CREATE TABLE IF NOT EXISTS ads (
                channel TEXT PRIMARY KEY,
                spend_7d REAL, gmv_7d REAL, roi REAL
            );
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT, session_id TEXT, action TEXT,
                product_id TEXT, product_name TEXT,
                old_price REAL, new_price REAL, reason TEXT
            );
            """
        )
        if conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0:
            conn.executemany(
                "INSERT INTO products VALUES (:id,:name,:price,:stock,:status,:views_7d,:sales_7d,:rating,:is_hero,:note)",
                SEED_PRODUCTS,
            )
            conn.executemany(
                "INSERT INTO store_metrics VALUES (:day,:visitors,:orders,:conversion,:gmv)", SEED_METRICS
            )
            conn.executemany("INSERT INTO reviews(product,rating,content) VALUES (?,?,?)", SEED_REVIEWS)
            conn.executemany("INSERT INTO ads VALUES (:channel,:spend_7d,:gmv_7d,:roi)", SEED_ADS)
        conn.commit()
    finally:
        conn.close()


def reset_prices():
    """把商品价格恢复为种子价格（测试/演示用）。"""
    conn = _conn()
    try:
        for p in SEED_PRODUCTS:
            conn.execute("UPDATE products SET price=? WHERE id=?", (p["price"], p["id"]))
        conn.execute("DELETE FROM audit_log")
        conn.commit()
    finally:
        conn.close()


# ---------- 只读工具 ----------

def get_store_metrics(days=None) -> dict:
    """近 7 天店铺核心指标（days 为模型常传的可选参数，演示数据固定 7 天）。"""
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT day,visitors,orders,conversion,gmv FROM store_metrics ORDER BY day"
        ).fetchall()
    finally:
        conn.close()
    return {"store": STORE, "metrics_7d": [dict(r) for r in rows]}


def get_products(days=None) -> dict:
    """商品列表（价格/库存/销量/评分）；days 为兼容模型的可选参数。"""
    conn = _conn()
    try:
        rows = conn.execute("SELECT * FROM products ORDER BY id").fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        d = dict(r)
        d["is_hero"] = bool(d["is_hero"])
        d["price"] = _num(d["price"])
        out.append(d)
    return {"products": out}


def get_reviews(days=None) -> dict:
    """近期买家评价；days 为兼容模型的可选参数。"""
    conn = _conn()
    try:
        rows = conn.execute("SELECT product,rating,content FROM reviews ORDER BY id").fetchall()
    finally:
        conn.close()
    return {"reviews": [dict(r) for r in rows]}


def get_ads_data(days=None) -> dict:
    """各投放渠道近 7 天花费、成交与 ROI；days 为兼容模型的可选参数。"""
    conn = _conn()
    try:
        rows = conn.execute("SELECT channel,spend_7d,gmv_7d,roi FROM ads ORDER BY roi DESC").fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        d = dict(r)
        d["spend_7d"] = _num(d["spend_7d"])
        d["gmv_7d"] = _num(d["gmv_7d"])
        d["roi"] = _num(d["roi"])
        out.append(d)
    return {"ads": out}


def get_audit_log() -> dict:
    """已执行写操作的审计日志（新到旧）。"""
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT id,ts,session_id,action,product_id,product_name,old_price,new_price,reason"
            " FROM audit_log ORDER BY id DESC"
        ).fetchall()
    finally:
        conn.close()
    return {"audit_log": [dict(r) for r in rows]}


def _num(v):
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v


# ---------- 写操作（必须经过审批门才会被调用） ----------

class ActionError(ValueError):
    pass


def change_price(product_id: str, new_price, reason: str = "", session_id: str = "") -> dict:
    """改价：参数校验 + 持久化 + 写审计日志。只有在人工审批通过后才会被调用。"""
    try:
        new_price = float(new_price)
    except (TypeError, ValueError):
        raise ActionError("new_price 必须是数字")
    if not (0.01 <= new_price <= 100000):
        raise ActionError("new_price 超出合理范围(0.01 ~ 100000)")
    conn = _conn()
    try:
        row = conn.execute("SELECT * FROM products WHERE id=?", (product_id,)).fetchone()
        if row is None:
            raise ActionError("商品不存在: %s" % product_id)
        old = _num(row["price"])
        new_price = _num(new_price)
        if old == new_price:
            raise ActionError("新价格与当前价格相同，无需调整")
        conn.execute("UPDATE products SET price=? WHERE id=?", (new_price, product_id))
        cur = conn.execute(
            "INSERT INTO audit_log(ts,session_id,action,product_id,product_name,old_price,new_price,reason)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (_now(), session_id, "change_price", product_id, row["name"], old, new_price, reason),
        )
        audit_id = cur.lastrowid
        conn.commit()
    finally:
        conn.close()
    return {
        "ok": True,
        "changed": {
            "audit_id": audit_id,
            "action": "change_price",
            "product_id": product_id,
            "product_name": row["name"],
            "old_price": old,
            "new_price": new_price,
            "reason": reason,
        },
    }


def snapshot() -> dict:
    """当前状态快照（前端/测试用）。"""
    return {
        "store": copy.deepcopy(STORE),
        "products": get_products()["products"],
        "audit_log": get_audit_log()["audit_log"],
    }


_init_db()


if __name__ == "__main__":
    import json

    print("DB:", DB_PATH)
    print(json.dumps(snapshot(), ensure_ascii=False, indent=2))
