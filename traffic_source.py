"""廣告／群發成效：網址帶 ?src=line、?src=ig，記下各來源的瀏覽數，網頁預約也記來源。

只存「日期＋來源＋頁面＋次數」，不存 IP 或任何個人資料。管理員指令「#預約來源 [天數]」看報表。
"""
from __future__ import annotations

import re
import sqlite3
from contextlib import closing

SRC_RE = re.compile(r"^[a-z0-9_-]{1,24}$")
COMMAND_RE = re.compile(r"^#預約來源(?:\s+(\d{1,3}))?$")
DIRECT = "（沒帶來源）"
# 讓頁面上往 /plan 底下的連結都帶著 src，客人點進預約表時來源不會掉
CARRY_SCRIPT = """<script>
(function () {
  try {
    var src = new URLSearchParams(location.search).get("src");
    if (!src || !/^[a-z0-9_-]{1,24}$/.test(src)) return;
    document.querySelectorAll('a[href^="/plan"], a[href^="/menu"], a[href^="/ai"]').forEach(function (a) {
      var u = new URL(a.getAttribute("href"), location.origin);
      if (!u.searchParams.get("src")) u.searchParams.set("src", src);
      a.setAttribute("href", u.pathname + u.search + u.hash);
    });
    document.querySelectorAll('form[action^="/plan"]').forEach(function (f) {
      if (f.querySelector('input[name="src"]')) return;
      var i = document.createElement("input");
      i.type = "hidden"; i.name = "src"; i.value = src; f.appendChild(i);
    });
  } catch (e) {}
})();
</script>"""


def clean(src) -> str:
    value = str(src or "").strip().lower()
    return value if SRC_RE.match(value) else ""


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS source_visits (day TEXT NOT NULL, src TEXT NOT NULL, path TEXT NOT NULL, "
        "n INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (day, src, path))"
    )
    conn.commit()


def record_visit(db_path: str, src, path: str, day: str) -> None:
    """只記有帶 src 的瀏覽；失敗不影響頁面。"""
    src = clean(src)
    if not src:
        return
    try:
        with closing(sqlite3.connect(db_path, timeout=5)) as conn:
            ensure_schema(conn)
            conn.execute(
                "INSERT INTO source_visits (day, src, path, n) VALUES (?,?,?,1) "
                "ON CONFLICT(day, src, path) DO UPDATE SET n = n + 1", (day, src, path[:40]))
            conn.commit()
    except sqlite3.Error as exc:
        print(f"⚠️ 來源記錄失敗: {type(exc).__name__}")


def report(conn: sqlite3.Connection, *, since_day: str, days: int) -> str:
    ensure_schema(conn)
    visits: dict[str, dict[str, int]] = {}
    for src, path, n in conn.execute(
            "SELECT src, path, SUM(n) FROM source_visits WHERE day >= ? GROUP BY src, path", (since_day,)):
        visits.setdefault(src, {})[path] = n
    reservations: dict[str, list[int]] = {}
    try:
        rows = conn.execute(
            "SELECT COALESCE(NULLIF(src, ''), ?), COUNT(*), SUM(bound_uid IS NOT NULL), SUM(order_id IS NOT NULL) "
            "FROM web_reservations WHERE created_at >= ? GROUP BY 1", (DIRECT, since_day)).fetchall()
    except sqlite3.OperationalError:
        rows = []
    for src, total, bound, ordered in rows:
        reservations[src] = [int(total or 0), int(bound or 0), int(ordered or 0)]
    if not visits and not reservations:
        return f"📊 近 {days} 天還沒有帶來源的瀏覽或網頁預約。\n連結加上 ?src=line 或 ?src=ig 就會開始記。"
    lines = [f"📊 近 {days} 天各來源（{since_day} 起）"]
    for src in sorted(set(visits) | set(reservations), key=lambda s: (s == DIRECT, s)):
        v = visits.get(src, {})
        page = sum(n for p, n in v.items() if p in ("/", "/plan"))
        form = v.get("/plan/reserve", 0)
        total, bound, ordered = reservations.get(src, [0, 0, 0])
        lines.append(f"\n【{src}】")
        if src != DIRECT:
            lines.append(f"・看介紹頁 {page} 次、打開預約表 {form} 次")
        lines.append(f"・網頁預約 {total} 筆、傳碼到 LINE {bound} 筆、建立訂單 {ordered} 筆")
    lines.append("\n（從 LINE 直接用表單訂的不會算在這裡）")
    return "\n".join(lines)
