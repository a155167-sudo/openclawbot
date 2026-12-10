"""包月客人連結 intervals.icu（運動資料）。

客人（或他同意後的 AI 助理）在「我的菜單」私人連結上貼 intervals.icu 的 API 金鑰：
系統當場用 /athlete/0（＝金鑰本人）試連，成功才存，並自動取得運動員 ID。
金鑰存在 SQLite（不放共用試算表）；舊客人仍可沿用試算表的 Intervals_ID／Intervals_API_Key。
intervals.icu 的 Basic Auth：帳號固定是字串 "API_KEY"，密碼是金鑰。
"""
from __future__ import annotations

import re
import sqlite3
import threading
import time

API_BASE = "https://intervals.icu/api/v1"
KEY_PATTERN = re.compile(r"^[A-Za-z0-9_\-]{8,100}$")
ATTEMPTS_PER_HOUR = 10

_lock = threading.Lock()
_attempts: dict[str, list[float]] = {}


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS intervals_links ("
        "user_id TEXT PRIMARY KEY, athlete_id TEXT NOT NULL, api_key TEXT NOT NULL, "
        "athlete_name TEXT NOT NULL DEFAULT '', connected_at TEXT NOT NULL)"
    )
    conn.commit()


def allow_attempt(user_id: str, *, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    with _lock:
        recent = [t for t in _attempts.get(user_id, []) if now - t < 3600]
        if len(recent) >= ATTEMPTS_PER_HOUR:
            _attempts[user_id] = recent
            return False
        _attempts[user_id] = recent + [now]
        return True


def verify_key(api_key: str, *, http_get) -> tuple[bool, dict | str]:
    """用金鑰呼叫 /athlete/0；回傳 (成功, {id, name} 或錯誤說明)。http_get 方便測試替換。"""
    api_key = (api_key or "").strip()
    if not KEY_PATTERN.fullmatch(api_key):
        return False, "金鑰格式不對：請到 intervals.icu 的 Settings → Developer Settings，按 API Key 旁的 (view) 整段複製。"
    try:
        response = http_get(f"{API_BASE}/athlete/0", auth=("API_KEY", api_key), timeout=10)
    except Exception:
        return False, "現在連不上 intervals.icu，請稍後再試。"
    if response.status_code in (401, 403):
        return False, "intervals.icu 說這把金鑰不對，請重新複製一次（或按 Generate 產生新的）。"
    if response.status_code != 200:
        return False, f"intervals.icu 暫時有問題（{response.status_code}），請稍後再試。"
    try:
        data = response.json()
    except ValueError:
        return False, "intervals.icu 回傳的資料讀不懂，請稍後再試。"
    athlete_id = str((data or {}).get("id") or "").strip()
    if not athlete_id:
        return False, "找不到運動員 ID，請稍後再試。"
    return True, {"id": athlete_id, "name": str(data.get("name") or "").strip()}


def save(conn: sqlite3.Connection, user_id: str, *, athlete_id: str, api_key: str, name: str, now: str) -> None:
    ensure_schema(conn)
    conn.execute(
        "INSERT INTO intervals_links (user_id, athlete_id, api_key, athlete_name, connected_at) VALUES (?,?,?,?,?) "
        "ON CONFLICT(user_id) DO UPDATE SET athlete_id=excluded.athlete_id, api_key=excluded.api_key, "
        "athlete_name=excluded.athlete_name, connected_at=excluded.connected_at",
        (user_id, athlete_id, api_key.strip(), name, now),
    )
    conn.commit()


def remove(conn: sqlite3.Connection, user_id: str) -> bool:
    ensure_schema(conn)
    cur = conn.execute("DELETE FROM intervals_links WHERE user_id=?", (user_id,))
    conn.commit()
    return cur.rowcount > 0


def credentials(conn: sqlite3.Connection, user_id: str) -> tuple[str, str] | None:
    ensure_schema(conn)
    row = conn.execute("SELECT athlete_id, api_key FROM intervals_links WHERE user_id=?", (user_id,)).fetchone()
    return (row[0], row[1]) if row else None


def status(conn: sqlite3.Connection, user_id: str) -> dict:
    ensure_schema(conn)
    row = conn.execute("SELECT athlete_id, connected_at FROM intervals_links WHERE user_id=?", (user_id,)).fetchone()
    return {"connected": bool(row), "athlete_id": row[0] if row else "", "connected_at": row[1] if row else ""}


MUSE_SETUP_GUIDE = """幫包月客人連結 intervals.icu（運動資料），只在客人同意後進行：
1. 先問客人：要用哪個 Email 註冊、名字、平常用什麼手錶或 App 記運動（Garmin、Coros、華為、Polar、Suunto、Strava…）。
   用 Apple Watch 的話，intervals.icu 沒有直接支援，要另外裝同步 App 或透過 Strava，先跟客人說明。
2. 打開 https://intervals.icu 註冊：Email、名字你可以幫忙填；密碼一定讓客人自己輸入，驗證信也由客人自己點。
3. 註冊後到 Settings 連結客人的手錶帳號（Garmin Connect、Strava…）；手錶帳號的登入和「同意」由客人自己完成。
4. 到 https://intervals.icu/settings 最下面的 Developer Settings，按 API Key 旁的 (view)；沒有的話按 Generate。
5. 把 API Key 貼到客人「我的菜單」私人連結頁面的「連結運動資料」欄位送出（不要貼在聊天或 LINE 裡）。
   頁面會當場試連，顯示「已連結」就完成。客人在 LINE 傳「我的菜單連結」可以拿到那個頁面。"""
