"""模拟商家后台数据 + 只读/写工具。

真实项目里这里会换成电商平台、ERP、广告后台的 API 网关；
demo 里用内存数据，方便观察 Agent 的读写边界。
"""

import copy
import json
import threading

LOCK = threading.Lock()

STATE = {
    "store": {
        "name": "山野茶铺旗舰店",
        "category": "茶叶/冲饮",
    },
    "metrics": [
        # day, visitors, orders, conversion(%), gmv(元)
        {"day": "12-12", "visitors": 3820, "orders": 148, "conversion": 3.87, "gmv": 9860},
        {"day": "12-13", "visitors": 3640, "orders": 136, "conversion": 3.74, "gmv": 9020},
        {"day": "12-14", "visitors": 3580, "orders": 132, "conversion": 3.69, "gmv": 8710},
        {"day": "12-15", "visitors": 3700, "orders": 104, "conversion": 2.81, "gmv": 6890},
        {"day": "12-16", "visitors": 3510, "orders": 91, "conversion": 2.59, "gmv": 6020},
        {"day": "12-17", "visitors": 3430, "orders": 82, "conversion": 2.39, "gmv": 5410},
        {"day": "12-18", "visitors": 3360, "orders": 79, "conversion": 2.35, "gmv": 5230},
    ],
    "products": [
        {
            "id": "p1",
            "name": "冷萃乌龙茶",
            "price": 59,
            "stock": 12,
            "status": "在售",
            "views_7d": 8600,
            "sales_7d": 312,
            "rating": 4.6,
            "is_hero": True,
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
            "is_hero": False,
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
            "is_hero": False,
            "note": "差评集中在偏甜和包装破损",
        },
    ],
    "reviews": [
        {"product": "蜜桃乌龙茶", "rating": 2, "content": "太甜了，香精味有点重"},
        {"product": "蜜桃乌龙茶", "rating": 1, "content": "外箱破损，茶包撒了一半"},
        {"product": "冷萃乌龙茶", "rating": 2, "content": "想回购结果显示没货了，等了好几天"},
        {"product": "冷萃乌龙茶", "rating": 5, "content": "口感清爽，希望多备点货"},
        {"product": "桂花乌龙礼盒", "rating": 4, "content": "送礼挺体面，就是详情页看不出适不适合送长辈"},
        {"product": "蜜桃乌龙茶", "rating": 2, "content": "物流慢，口味偏甜"},
    ],
    "ads": [
        {"channel": "搜索推广", "spend_7d": 1500, "gmv_7d": 3600, "roi": 2.40},
        {"channel": "直播投流", "spend_7d": 2200, "gmv_7d": 2860, "roi": 1.30},
        {"channel": "信息流", "spend_7d": 1800, "gmv_7d": 1440, "roi": 0.80},
    ],
    "audit_log": [],
}


def get_store_metrics() -> dict:
    """近 7 天店铺核心指标。"""
    return {"store": STATE["store"], "metrics_7d": STATE["metrics"]}


def get_products() -> dict:
    """商品列表（价格/库存/销量/评分）。"""
    return {"products": STATE["products"]}


def get_reviews() -> dict:
    """近期买家评价。"""
    return {"reviews": STATE["reviews"]}


def get_ads_data() -> dict:
    """各投放渠道近 7 天花费、成交与 ROI。"""
    return {"ads": STATE["ads"]}


def get_audit_log() -> dict:
    """已执行写操作的审计日志。"""
    return {"audit_log": STATE["audit_log"]}


# ---------- 写操作（必须经过审批门才会被调用） ----------

def change_price(product_id: str, new_price: float, reason: str = "") -> dict:
    with LOCK:
        for p in STATE["products"]:
            if p["id"] == product_id:
                old = p["price"]
                p["price"] = new_price
                entry = {
                    "action": "change_price",
                    "product_id": product_id,
                    "product_name": p["name"],
                    "old_price": old,
                    "new_price": new_price,
                    "reason": reason,
                }
                STATE["audit_log"].append(entry)
                return {"ok": True, "changed": entry}
        return {"ok": False, "error": f"商品不存在: {product_id}"}


def snapshot() -> dict:
    """给前端/测试看的当前状态快照。"""
    return copy.deepcopy(STATE)


if __name__ == "__main__":
    print(json.dumps(get_products(), ensure_ascii=False, indent=2))
