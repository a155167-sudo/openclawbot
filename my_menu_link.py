"""包月客人的「我的菜單」私人連結（/me/{token}）。

客人在 LINE 傳「我的菜單連結」拿到一個只有他知道的網址，可以交給自己的 AI 助理（例如 Meta Muse）
讀取：接下來的包月排餐（每餐熱量、蛋白質、碳水、脂肪），以及最近 7 天在 LINE 記錄的飲食。
頁面裡同時放一份給 AI 讀的 JSON（/me/{token}.json 也可以直接拿）。

隱私：只放餐點與營養數字，不放身高體重、目標熱量、地址、電話。
資料庫只存 token 的雜湊；重新索取會換新連結，舊連結立刻失效。
"""
from __future__ import annotations

import hashlib
import html
import json
import secrets
import sqlite3

COMMANDS = {"我的菜單連結", "菜單連結", "我的飲食紀錄連結"}
TOKEN_BYTES = 24


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS my_menu_links ("
        "user_id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL)"
    )
    conn.commit()


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue_token(conn: sqlite3.Connection, user_id: str, *, now: str) -> str:
    """發一個新連結（同一人只會有一個有效連結）。"""
    ensure_schema(conn)
    token = secrets.token_urlsafe(TOKEN_BYTES)
    conn.execute(
        "INSERT INTO my_menu_links (user_id, token_hash, created_at) VALUES (?,?,?) "
        "ON CONFLICT(user_id) DO UPDATE SET token_hash=excluded.token_hash, created_at=excluded.created_at",
        (user_id, _hash(token), now),
    )
    conn.commit()
    return token


def lookup_user(conn: sqlite3.Connection, token: str) -> str | None:
    if not token or len(token) > 64:
        return None
    ensure_schema(conn)
    row = conn.execute("SELECT user_id FROM my_menu_links WHERE token_hash=?", (_hash(token),)).fetchone()
    return row[0] if row else None


def link_reply(url: str) -> str:
    return (
        "這是你的「我的菜單」私人連結 👇\n"
        f"{url}\n\n"
        "裡面有接下來的包月菜單、每餐熱量和營養素，還有最近 7 天的飲食紀錄。"
        "可以把連結交給你的 AI 助理（例如 Muse），請它幫你記錄飲食。\n\n"
        "⚠️ 拿到連結的人都看得到內容，請不要公開分享。想讓舊連結失效，再傳一次「我的菜單連結」就會換新的。"
    )


def _num(value) -> str:
    if value is None:
        return "—"
    value = float(value)
    return f"{value:.0f}" if abs(value - round(value)) < 0.05 or value >= 100 else f"{value:.1f}"


def _totals(items: list[dict]) -> dict:
    out = {}
    for key in ("kcal", "protein_g", "carbs_g", "fat_g"):
        values = [item.get(key) for item in items]
        out[key] = None if any(v is None for v in values) else round(sum(values), 1)
    return out


def build_payload(data: dict) -> dict:
    """data: {name, generated_at, upcoming:[{date, meals:[{slot,name,kcal,protein_g,carbs_g,fat_g}]}],
    recent:[{date, items:[{time,slot,name,kcal,protein_g,carbs_g,fat_g,is_subscription}]}]}"""
    recent = []
    for day in data.get("recent", []):
        recent.append({**day, "totals": _totals(day.get("items", []))})
    upcoming = []
    for day in data.get("upcoming", []):
        upcoming.append({**day, "totals": _totals(day.get("meals", []))})
    return {
        "source": "一日樂食 Deli Express 南京店",
        "customer": data.get("name") or "",
        "generated_at": data.get("generated_at") or "",
        "units": {"kcal": "大卡", "protein_g": "公克", "carbs_g": "公克", "fat_g": "公克"},
        "note": "upcoming＝之後的包月排餐（還沒吃）；recent＝已在一日樂食 LINE 記錄的飲食（包月餐吃了才會出現在這裡）。"
                "包月餐的營養數字以一日樂食菜單為準。",
        "upcoming_subscription_meals": upcoming,
        "recent_food_log": recent,
    }


ROW_CSS = """
:root { --yolk:#F0C457; --char:#2B2622; --ink:#4A423B; --butter:#FFF6D9; --green:#2E7D6B; }
* { box-sizing:border-box; }
body { margin:0; background:#fff; color:var(--ink); font:400 16px/1.65 "Noto Sans TC", system-ui, sans-serif; }
header { background:var(--yolk); padding:20px 0 22px; }
.wrap { max-width:720px; margin:0 auto; padding:0 18px; }
h1 { color:var(--char); font-size:28px; margin:0; font-weight:900; }
h2 { color:var(--char); font-size:21px; margin:30px 0 8px; font-weight:900; }
.sub { margin:4px 0 0; color:var(--char); font-size:14px; }
.day { border:2px solid #EAE3D2; border-radius:14px; padding:12px 14px; margin:10px 0; }
.day h3 { margin:0 0 6px; font-size:17px; color:var(--char); }
table { width:100%; border-collapse:collapse; font-size:15px; }
th, td { text-align:right; padding:4px 6px; border-bottom:1px solid #F0EBDD; white-space:nowrap; }
th:first-child, td:first-child { text-align:left; white-space:normal; }
th { font-size:13px; color:#6B6258; font-weight:500; }
tr.total td { font-weight:700; color:var(--char); border-bottom:0; }
.tag { display:inline-block; font-size:12px; background:var(--butter); border-radius:6px; padding:0 6px; margin-right:4px; }
.empty { color:#6B6258; }
.box { background:var(--butter); border-radius:14px; padding:14px 16px; margin-top:12px; }
.prompt { white-space:pre-wrap; background:#fff; border:2px dashed #D9CFB8; border-radius:10px; padding:10px 12px; margin:8px 0 0; font-size:15px; }
button { font:inherit; font-weight:700; background:var(--char); color:#fff; border:0; border-radius:999px; padding:8px 18px; margin-top:8px; min-height:44px; cursor:pointer; }
"""


def _table(items: list[dict], *, label_key: str, show_time: bool) -> str:
    rows = []
    for item in items:
        tag = '<span class="tag">包月</span>' if item.get("is_subscription") else ""
        when = f"{html.escape(item.get('time') or '')} " if show_time and item.get("time") else ""
        slot = html.escape(item.get("slot") or "")
        rows.append(
            f"<tr><td>{when}{slot + '｜' if slot else ''}{tag}{html.escape(item.get(label_key) or '')}</td>"
            f"<td>{_num(item.get('kcal'))}</td><td>{_num(item.get('protein_g'))}</td>"
            f"<td>{_num(item.get('carbs_g'))}</td><td>{_num(item.get('fat_g'))}</td></tr>"
        )
    total = _totals(items)
    rows.append(
        f'<tr class="total"><td>合計</td><td>{_num(total["kcal"])}</td><td>{_num(total["protein_g"])}</td>'
        f'<td>{_num(total["carbs_g"])}</td><td>{_num(total["fat_g"])}</td></tr>'
    )
    return ("<table><thead><tr><th>餐點</th><th>大卡</th><th>蛋白質 g</th><th>碳水 g</th><th>脂肪 g</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table>")


def muse_prompt(url: str) -> str:
    return (
        f"這是我在一日樂食的包月菜單和飲食紀錄：{url}\n"
        f"（同樣的資料也有 JSON 格式：{url}.json）\n"
        "請讀取這個連結，然後：\n"
        "1. 把「最近 7 天的飲食紀錄」記進我的飲食日記，每餐記熱量、蛋白質、碳水、脂肪。\n"
        "2. 記住「接下來的包月菜單」。之後我說「今天包月午餐／晚餐吃了」，就照連結上那天的餐點記錄。\n"
        "3. 我在外面吃的東西會直接告訴你或拍照給你，請幫我估算後一起記。\n"
        "4. 每天晚上幫我整理今天總共吃了多少熱量和蛋白質。\n"
        "包月餐的營養數字以連結上的為準，不要自己重新估。"
    )


def render_page(payload: dict, *, page_url: str) -> str:
    upcoming = payload["upcoming_subscription_meals"]
    recent = payload["recent_food_log"]
    up_html = "".join(
        f'<div class="day"><h3>{html.escape(d["label"])}</h3>{_table(d["meals"], label_key="name", show_time=False)}</div>'
        for d in upcoming
    ) or '<p class="empty">目前沒有排好的包月餐。</p>'
    recent_html = "".join(
        f'<div class="day"><h3>{html.escape(d["label"])}</h3>'
        + (_table(d["items"], label_key="name", show_time=True) if d["items"] else '<p class="empty">這天沒有紀錄。</p>')
        + "</div>"
        for d in recent
    ) or '<p class="empty">最近 7 天沒有紀錄。</p>'
    prompt = muse_prompt(page_url)
    data_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    who = html.escape(payload.get("customer") or "")
    return f"""<!doctype html>
<html lang="zh-Hant-TW"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<meta name="referrer" content="no-referrer">
<title>我的菜單｜一日樂食</title>
<style>{ROW_CSS}</style></head>
<body>
<header><div class="wrap"><h1>{who + " 的" if who else "我的"}菜單與飲食紀錄</h1>
<p class="sub">一日樂食 Deli Express・更新於 {html.escape(payload.get("generated_at") or "")}</p></div></header>
<main><div class="wrap">
<div class="box">
  <b>交給 AI 助理記錄</b>：複製下面這段，貼給你的 AI 助理（例如 Muse）就好。
  <p class="prompt" id="prompt">{html.escape(prompt)}</p>
  <button type="button" onclick="navigator.clipboard&&navigator.clipboard.writeText(document.getElementById('prompt').innerText).then(()=>this.textContent='已複製')">複製</button>
</div>
<p class="sub" style="color:#6B6258">給 AI 讀的資料格式：<a href="{html.escape(page_url, quote=True)}.json" rel="nofollow">{html.escape(page_url)}.json</a></p>
<h2>接下來的包月菜單</h2>
{up_html}
<h2>最近 7 天的飲食紀錄</h2>
<p class="sub" style="color:#6B6258">在一日樂食 LINE 記的才會出現；包月餐點「已吃」或餐期過後自動記入。</p>
{recent_html}
<p class="sub" style="color:#6B6258;margin-top:24px">這個連結是你的私人連結，請不要公開分享。想換新連結，在 LINE 傳「我的菜單連結」。</p>
</div></main>
<script type="application/json" id="deli-express-food-data">{data_json}</script>
</body></html>"""
