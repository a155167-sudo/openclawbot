"""包月加點：客人（或他的 AI 助理）在「我的菜單」私人連結上，替有包月送餐的日子加點單品。

規則（Jason 2026-12-11 定案）：
- 只能加在有包月送餐的日子，跟當天便當一起送／一起取。
- 截止：送餐前一天 21:00（台灣時間，env MENU_ADDON_CUTOFF_HOUR 可調）。
- 費用記帳，下期續約一起算；店家用「#加點帳」看、「#加點結清 UID」結清。
- 客人在 LINE 收到確認，截止前可傳「取消加點 編號」取消。
"""
from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime, timedelta

ADDON_ITEMS = (  # 菜單上的單點（名稱要跟 menu.csv 一樣）
    "雞肉", "豬肉", "牛肉", "番牛", "鱸魚", "鮭魚", "豆腐", "鷹嘴豆", "雞蛋豆腐", "糖心蛋",
    "蔬菜盒", "地瓜", "洋芋泥", "燕麥豆漿", "紅豆紫米豆漿", "南瓜豆漿",
)
MAX_QTY = 3
MAX_PER_DAY_PER_USER = 10
CANCEL_PATTERN = re.compile(r"^\s*取消加點\s*#?\s*(\d+)\s*$")


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS menu_addons (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            service_date TEXT NOT NULL,
            item TEXT NOT NULL,
            qty INTEGER NOT NULL,
            unit_price INTEGER NOT NULL,
            kcal REAL, protein_g REAL, carbs_g REAL, fat_g REAL,
            status TEXT NOT NULL DEFAULT 'ordered',
            created_at TEXT NOT NULL,
            cancelled_at TEXT,
            settled_at TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_menu_addons_user ON menu_addons(user_id, service_date)")
    conn.commit()


def cutoff_for(service_date: date, cutoff_hour: int) -> datetime:
    """送餐前一天的截止時間（台灣時間，naive）。"""
    prev = service_date - timedelta(days=1)
    return datetime(prev.year, prev.month, prev.day, cutoff_hour, 0)


def eligible_dates(upcoming_dates, now: datetime, cutoff_hour: int) -> list[date]:
    """有包月送餐、而且還沒過截止的日子。"""
    out = []
    for raw in upcoming_dates:
        day = raw if isinstance(raw, date) else date.fromisoformat(str(raw))
        if now < cutoff_for(day, cutoff_hour):
            out.append(day)
    return sorted(set(out))


def addon_menu(dishes) -> list[dict]:
    by_name = {d.get("name"): d for d in dishes}
    menu = []
    for name in ADDON_ITEMS:
        dish = by_name.get(name)
        if not dish or not dish.get("price"):
            continue
        menu.append({"item": name, "price": int(dish["price"]), "kcal": dish.get("cal"),
                     "protein_g": dish.get("pro"), "carbs_g": dish.get("carbs"), "fat_g": dish.get("fat")})
    return menu


def create(conn: sqlite3.Connection, *, user_id: str, service_date: date, item: dict, qty: int,
           now: datetime) -> int:
    ensure_schema(conn)
    today_count = conn.execute(
        "SELECT COUNT(*) FROM menu_addons WHERE user_id=? AND substr(created_at,1,10)=?",
        (user_id, now.strftime("%Y-%m-%d")),
    ).fetchone()[0]
    if today_count >= MAX_PER_DAY_PER_USER:
        raise ValueError("今天加點次數太多了，請改傳「找客服」。")
    cur = conn.execute(
        "INSERT INTO menu_addons (user_id, service_date, item, qty, unit_price, kcal, protein_g, carbs_g, fat_g, "
        "created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (user_id, service_date.isoformat(), item["item"], qty, item["price"], item.get("kcal"),
         item.get("protein_g"), item.get("carbs_g"), item.get("fat_g"), now.strftime("%Y-%m-%d %H:%M:%S")),
    )
    conn.commit()
    return int(cur.lastrowid)


def cancel(conn: sqlite3.Connection, *, user_id: str, addon_id: int, now: datetime, cutoff_hour: int):
    """回傳 (結果, 加點)；結果：cancelled / not_found / too_late / already。"""
    ensure_schema(conn)
    row = conn.execute(
        "SELECT id, service_date, item, qty, unit_price, status FROM menu_addons WHERE id=? AND user_id=?",
        (addon_id, user_id),
    ).fetchone()
    if not row:
        return "not_found", None
    addon = dict(zip(("id", "service_date", "item", "qty", "unit_price", "status"), row))
    if addon["status"] != "ordered":
        return "already", addon
    if now >= cutoff_for(date.fromisoformat(addon["service_date"]), cutoff_hour):
        return "too_late", addon
    conn.execute("UPDATE menu_addons SET status='cancelled', cancelled_at=? WHERE id=?",
                 (now.strftime("%Y-%m-%d %H:%M:%S"), addon_id))
    conn.commit()
    return "cancelled", addon


def list_for_user(conn: sqlite3.Connection, user_id: str, from_date: date) -> list[dict]:
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT id, service_date, item, qty, unit_price FROM menu_addons "
        "WHERE user_id=? AND status='ordered' AND service_date>=? ORDER BY service_date, id",
        (user_id, from_date.isoformat()),
    ).fetchall()
    return [{"id": r[0], "date": r[1], "item": r[2], "qty": r[3], "amount": r[3] * r[4]} for r in rows]


def list_for_date(conn: sqlite3.Connection, service_date: date, name_of) -> str:
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT id, user_id, item, qty FROM menu_addons WHERE service_date=? AND status='ordered' ORDER BY user_id, id",
        (service_date.isoformat(),),
    ).fetchall()
    head = f"🧺 {service_date.month}/{service_date.day} 加點"
    if not rows:
        return f"{head}：沒有"
    totals: dict[str, int] = {}
    lines = [head + f"（{len(rows)} 筆）"]
    for addon_id, uid, item, qty in rows:
        totals[item] = totals.get(item, 0) + qty
        lines.append(f"#{addon_id} {name_of(uid)}：{item} ×{qty}")
    lines.append("備料合計：" + "、".join(f"{k}×{v}" for k, v in totals.items()))
    return "\n".join(lines)


def unbilled_text(conn: sqlite3.Connection, name_of) -> str:
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT user_id, COUNT(*), SUM(qty*unit_price) FROM menu_addons "
        "WHERE status='ordered' AND settled_at IS NULL GROUP BY user_id ORDER BY SUM(qty*unit_price) DESC"
    ).fetchall()
    if not rows:
        return "🧾 加點帳：目前沒有未結清的加點。"
    lines = ["🧾 加點帳（未結清，下期一起算）"]
    for uid, count, amount in rows:
        lines.append(f"{name_of(uid)}：{count} 筆 ${int(amount):,}\n  結清：#加點結清 {uid}")
    return "\n".join(lines)


def settle(conn: sqlite3.Connection, user_id: str, now: datetime) -> tuple[int, int]:
    ensure_schema(conn)
    row = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(qty*unit_price),0) FROM menu_addons "
        "WHERE user_id=? AND status='ordered' AND settled_at IS NULL", (user_id,),
    ).fetchone()
    conn.execute("UPDATE menu_addons SET settled_at=? WHERE user_id=? AND status='ordered' AND settled_at IS NULL",
                 (now.strftime("%Y-%m-%d %H:%M:%S"), user_id))
    conn.commit()
    return int(row[0]), int(row[1])


def confirm_text(addon_id: int, service_date: date, item: str, qty: int, amount: int, cutoff: datetime) -> str:
    return (
        f"🧺 已加點 #{addon_id}：{service_date.month}/{service_date.day} {item} ×{qty}（${amount}，下期一起算）\n"
        f"會跟當天的包月餐一起送。{cutoff.month}/{cutoff.day} {cutoff:%H:%M} 前想取消，傳「取消加點 {addon_id}」。"
    )
