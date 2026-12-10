"""網頁預約包月（/plan/reserve）：不用 LINE 也能先送出預約。

給沒有 LINE 的人、以及替客人操作網頁的 AI 助理（例如 Meta Muse）用。
流程：網頁填基本資料 → 拿到預約碼 → 管理員收到 LINE 通知 →
客人加 LINE 傳「預約碼 XXXXXX」→ 綁定 LINE 帳號、收到包月表單連結 → 照原本流程核准、匯款、開通。

只收聯絡與取餐資料，不收身高體重、健康狀況（那些還是在 LINE 的包月表單填）。
預約碼只用來對應這筆預約，綁定後就不能再被別的 LINE 帳號使用。
"""
from __future__ import annotations

import hashlib
import html
import re
import secrets
import sqlite3
import threading
import time
from contextlib import closing
from urllib.parse import quote

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse

CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 去掉容易看錯的 0/O、1/I
CODE_LEN = 6
DAYS_OPTIONS = (2, 3, 5)
PICKUP_OPTIONS = ("一般外送", "晚鳥外送", "到店自取")
DELIVERY_PICKUPS = {"一般外送", "晚鳥外送"}
LIMITS = {"name": 30, "phone": 20, "address": 120, "avoid": 200, "note": 300}
PER_IP_PER_HOUR = 5
GLOBAL_PER_DAY = 200
BIND_PATTERN = re.compile(r"^\s*預約碼\s*[:：#]?\s*([A-Za-z0-9]{6})\s*$")

_rate_lock = threading.Lock()
_rate_hits: dict[str, list[float]] = {}


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS web_reservations (
            code TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            name TEXT NOT NULL,
            phone TEXT NOT NULL,
            days_per_week INTEGER NOT NULL,
            pickup TEXT NOT NULL,
            address TEXT NOT NULL DEFAULT '',
            avoid TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'new',
            bound_uid TEXT,
            bound_at TEXT,
            client_hash TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.commit()


def normalize_phone(raw: str) -> str:
    digits = re.sub(r"[\s\-()]", "", str(raw or ""))
    if digits.startswith("+886"):
        digits = "0" + digits[4:]
    return digits


def validate(form: dict) -> tuple[dict, dict]:
    """回傳 (乾淨的資料, 錯誤訊息)。錯誤訊息的 key 是欄位名。"""
    get = lambda k: str(form.get(k) or "").strip()  # noqa: E731
    data = {k: get(k) for k in ("name", "phone", "days", "pickup", "address", "avoid", "note")}
    errors = {}
    if not data["name"]:
        errors["name"] = "請填稱呼"
    phone = normalize_phone(data["phone"])
    if not re.fullmatch(r"09\d{8}", phone):
        errors["phone"] = "請填手機號碼，例如 0912345678"
    data["phone"] = phone
    try:
        days = int(data["days"])
    except ValueError:
        days = 0
    if days not in DAYS_OPTIONS:
        errors["days"] = "請選每週吃幾天"
    data["days"] = days
    if data["pickup"] not in PICKUP_OPTIONS:
        errors["pickup"] = "請選取餐方式"
    if data["pickup"] in DELIVERY_PICKUPS and not data["address"]:
        errors["address"] = "外送請填地址"
    if data["pickup"] == "到店自取":
        data["address"] = ""
    for key, limit in LIMITS.items():
        if len(data[key] if key != "phone" else phone) > limit:
            errors[key] = f"最多 {limit} 字"
    if not form.get("agree"):
        errors["agree"] = "請勾選同意店家聯絡你"
    return data, errors


def _new_code() -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LEN))


def create(conn: sqlite3.Connection, data: dict, *, now: str, client_hash: str = "") -> str:
    ensure_schema(conn)
    for _ in range(10):
        code = _new_code()
        try:
            conn.execute(
                "INSERT INTO web_reservations (code, created_at, name, phone, days_per_week, pickup, "
                "address, avoid, note, client_hash) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (code, now, data["name"], data["phone"], data["days"], data["pickup"],
                 data["address"], data["avoid"], data["note"], client_hash),
            )
            conn.commit()
            return code
        except sqlite3.IntegrityError:
            continue
    raise RuntimeError("無法產生預約碼")


def bind(conn: sqlite3.Connection, code: str, uid: str, *, now: str) -> tuple[str, dict | None]:
    """把預約碼綁到 LINE 帳號。回傳 (結果, 預約)；結果：bound / already_mine / taken / not_found。"""
    ensure_schema(conn)
    code = code.upper()
    conn.row_factory = sqlite3.Row
    conn.execute("BEGIN IMMEDIATE")
    row = conn.execute("SELECT * FROM web_reservations WHERE code = ?", (code,)).fetchone()
    if row is None:
        conn.rollback()
        return "not_found", None
    reservation = dict(row)
    if reservation["bound_uid"]:
        conn.rollback()
        return ("already_mine" if reservation["bound_uid"] == uid else "taken"), reservation
    conn.execute(
        "UPDATE web_reservations SET bound_uid = ?, bound_at = ?, status = 'bound' WHERE code = ?",
        (uid, now, code),
    )
    conn.commit()
    reservation.update(bound_uid=uid, bound_at=now, status="bound")
    return "bound", reservation


def allow_request(client: str, *, now: float | None = None) -> bool:
    """同一個來源每小時最多 5 筆、全站每天最多 200 筆，擋灌單。"""
    now = time.time() if now is None else now
    with _rate_lock:
        mine = [t for t in _rate_hits.get(client, []) if now - t < 3600]
        everyone = [t for t in _rate_hits.get("*", []) if now - t < 86400]
        if len(mine) >= PER_IP_PER_HOUR or len(everyone) >= GLOBAL_PER_DAY:
            _rate_hits[client], _rate_hits["*"] = mine, everyone
            return False
        _rate_hits[client] = mine + [now]
        _rate_hits["*"] = everyone + [now]
        return True


def client_key(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    ip = forwarded.split(",")[0].strip() or (request.client.host if request.client else "")
    return hashlib.sha256(ip.encode()).hexdigest()[:16]


def admin_message(code: str, data: dict, *, meals: int, low: int, high: int) -> str:
    lines = [
        f"🌐【網頁預約 {code}】",
        f"稱呼：{data['name']}",
        f"手機：{data['phone']}",
        f"每週 {data['days']} 天，四週 {meals} 餐（餐費約 ${low:,}～${high:,}）",
        f"取餐：{data['pickup']}",
    ]
    if data["address"]:
        lines.append(f"地址：{data['address']}")
    if data["avoid"]:
        lines.append(f"不吃：{data['avoid']}")
    if data["note"]:
        lines.append(f"備註：{data['note']}")
    lines.append("客人加 LINE 傳預約碼後會自動綁定並收到包月表單；沒有傳的話可以打電話聯絡。")
    return "\n".join(lines)


def bind_reply(result: str, code: str, form_link: str) -> str:
    if result in ("bound", "already_mine"):
        return (
            f"收到你的網頁預約（{code.upper()}）🙌\n"
            "最後一步：填這份包月表單（身高體重、目標、地址），送出後我們會估好金額、確認開始日，再告訴你匯款方式。\n"
            f"{form_link}"
        )
    if result == "taken":
        return "這個預約碼已經綁定其他 LINE 帳號了。如果是你本人的預約，請傳「找客服」讓我們協助。"
    return "找不到這個預約碼，請確認有沒有打錯（6 碼英數字）。也可以直接傳「找客服」。"


def line_bind_url(oa_id: str, code: str) -> str:
    return f"https://line.me/R/oaMessage/{quote(oa_id)}/?{quote('預約碼 ' + code)}"


PAGE_CSS = """
:root { --yolk:#F0C457; --char:#2B2622; --ink:#4A423B; --butter:#FFF6D9; --err:#B42318; --line:#06C755; }
* { box-sizing: border-box; }
body { margin:0; background:#fff; color:var(--ink); font:400 17px/1.7 "Noto Sans TC", system-ui, sans-serif; }
header { background:var(--yolk); padding:22px 0 26px; }
.wrap { max-width:620px; margin:0 auto; padding:0 20px; }
.brand { font-weight:900; color:var(--char); text-decoration:none; }
h1 { color:var(--char); font-size:clamp(28px,7vw,36px); line-height:1.25; margin:14px 0 6px; font-weight:900; }
main { padding:28px 0 60px; }
form { display:grid; gap:22px; }
fieldset { border:0; margin:0; padding:0; display:grid; gap:8px; }
legend, label.f { font-weight:700; color:var(--char); padding:0; margin-bottom:6px; }
input[type=text], input[type=tel], textarea { width:100%; font:inherit; padding:12px 14px; border:2px solid #CFC7B8;
  border-radius:12px; background:#fff; color:var(--char); }
input:focus, textarea:focus { outline:3px solid var(--yolk); border-color:var(--char); }
textarea { min-height:84px; resize:vertical; }
.opts { display:flex; flex-wrap:wrap; gap:10px; }
.opt { display:flex; align-items:center; gap:8px; border:2px solid #CFC7B8; border-radius:12px; padding:10px 14px;
  min-height:48px; cursor:pointer; }
.opt input { width:20px; height:20px; accent-color:var(--char); }
.opt small { color:#6B6258; }
.hint { font-size:14px; color:#6B6258; margin:0; }
.err { color:var(--err); font-size:15px; font-weight:700; margin:0; }
.agree { display:flex; gap:10px; align-items:flex-start; }
.agree input { width:22px; height:22px; margin-top:3px; accent-color:var(--char); }
button, .btn { font:inherit; font-weight:900; font-size:18px; background:var(--char); color:#fff; border:0; border-radius:999px;
  padding:14px 26px; min-height:52px; cursor:pointer; text-decoration:none; display:inline-flex; align-items:center; gap:10px; }
.btn.line { background:var(--line); }
.box { background:var(--butter); border-radius:16px; padding:18px 20px; }
.code { font:900 40px/1.2 ui-monospace, "SFMono-Regular", Menlo, monospace; letter-spacing:.12em; color:var(--char); }
.hp { position:absolute; left:-9999px; width:1px; height:1px; overflow:hidden; }
ol { padding-left:1.3em; margin:8px 0 0; }
"""


def _page(title: str, body: str) -> str:
    return f"""<!doctype html>
<html lang="zh-Hant-TW"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>{html.escape(title)}｜一日樂食</title>
<style>{PAGE_CSS}</style></head>
<body><header><div class="wrap"><a class="brand" href="/plan">← 一日樂食 Deli Express</a>
<h1>{html.escape(title)}</h1></div></header>
<main><div class="wrap">{body}</div></main></body></html>"""


def render_form(*, values: dict | None = None, errors: dict | None = None, meal_low: int, meal_high: int,
                period_weeks: int, notice: str = "") -> str:
    values, errors = values or {}, errors or {}
    v = lambda k: html.escape(str(values.get(k) or ""), quote=True)  # noqa: E731
    e = lambda k: f'<p class="err" id="{k}-err">{html.escape(errors[k])}</p>' if k in errors else ""  # noqa: E731
    days_opts = "".join(
        f'<label class="opt"><input type="radio" name="days" value="{d}"'
        f'{" checked" if str(values.get("days")) == str(d) else ""} required>'
        f'每週 {d} 天 <small>（四週 {d * 2 * period_weeks} 餐，約 ${d * 2 * period_weeks * meal_low:,}～'
        f'${d * 2 * period_weeks * meal_high:,}）</small></label>'
        for d in DAYS_OPTIONS
    )
    pickup_desc = {"一般外送": "約 11:30–12:00 送達", "晚鳥外送": "13:00–14:00，運費半價", "到店自取": "免運"}
    pickup_opts = "".join(
        f'<label class="opt"><input type="radio" name="pickup" value="{p}"'
        f'{" checked" if values.get("pickup") == p else ""} required>{p} <small>{pickup_desc[p]}</small></label>'
        for p in PICKUP_OPTIONS
    )
    notice_html = f'<p class="err" role="alert">{html.escape(notice)}</p>' if notice else ""
    body = f"""
<p>沒有 LINE、或想先留資料的話，在這裡填好就能先預約。一餐 ${meal_low}～${meal_high}，依菜色不同；每期 {period_weeks} 週，午晚兩餐一起送。</p>
<p class="hint">送出後會拿到 6 碼預約碼。之後加一日樂食 LINE 傳預約碼，填完包月表單，我們確認金額和開始日後才需要匯款。現在送出不用付錢。</p>
{notice_html}
<form method="post" action="/plan/reserve" novalidate>
  <div class="hp" aria-hidden="true"><label>網站<input type="text" name="website" tabindex="-1" autocomplete="off"></label></div>
  <div><label class="f" for="name">稱呼</label>
    <input type="text" id="name" name="name" value="{v('name')}" maxlength="{LIMITS['name']}" autocomplete="name" required>{e('name')}</div>
  <div><label class="f" for="phone">手機</label>
    <input type="tel" id="phone" name="phone" value="{v('phone')}" maxlength="{LIMITS['phone']}" autocomplete="tel" inputmode="tel" placeholder="0912345678" required>{e('phone')}</div>
  <fieldset><legend>每週吃幾天（每天午餐＋晚餐）</legend><div class="opts">{days_opts}</div>{e('days')}</fieldset>
  <fieldset><legend>取餐方式</legend><div class="opts">{pickup_opts}</div>{e('pickup')}
    <p class="hint">外送範圍 3 公里內，運費依距離 $30～$60／趟，週六不外送。</p></fieldset>
  <div><label class="f" for="address">外送地址（自取免填）</label>
    <input type="text" id="address" name="address" value="{v('address')}" maxlength="{LIMITS['address']}" autocomplete="street-address">{e('address')}</div>
  <div><label class="f" for="avoid">不吃的食物（選填）</label>
    <input type="text" id="avoid" name="avoid" value="{v('avoid')}" maxlength="{LIMITS['avoid']}" placeholder="例如：牛肉、香菜">{e('avoid')}</div>
  <div><label class="f" for="note">備註（選填）</label>
    <textarea id="note" name="note" maxlength="{LIMITS['note']}">{v('note')}</textarea>{e('note')}</div>
  <div><label class="agree"><input type="checkbox" name="agree" value="1"{" checked" if values.get("agree") else ""} required>
    <span>我同意一日樂食用 LINE 或電話聯絡我，確認這筆預約。</span></label>{e('agree')}</div>
  <div><button type="submit">送出預約</button></div>
</form>"""
    return _page("網頁預約包月", body)


def render_done(*, code: str, data: dict, meals: int, low: int, high: int, bind_url: str, friend_url: str) -> str:
    body = f"""
<div class="box">
  <p>你的預約碼</p>
  <p class="code">{html.escape(code)}</p>
  <p>每週 {data['days']} 天・四週 {meals} 餐・{html.escape(data['pickup'])}<br>餐費約 ${low:,}～${high:,}（外送另計運費）</p>
</div>
<h2 style="color:var(--char);font-size:22px;margin:28px 0 6px">接下來</h2>
<ol>
  <li>加一日樂食 LINE，傳「預約碼 {html.escape(code)}」</li>
  <li>收到包月表單，填身高體重和目標</li>
  <li>我們確認金額和開始日，告訴你匯款方式</li>
</ol>
<p style="margin-top:22px"><a class="btn line" href="{html.escape(bind_url, quote=True)}">用 LINE 傳預約碼</a></p>
<p class="hint" style="margin-top:12px">按了沒反應？先<a href="{html.escape(friend_url, quote=True)}">加一日樂食 LINE 好友</a>，再自己打「預約碼 {html.escape(code)}」。沒有 LINE 也沒關係，我們會打電話給你。</p>
"""
    return _page("預約好了", body)


def register_routes(app, *, db_path_getter, page_context, oa_id: str, friend_url: str, notify_admin, now_text):
    """notify_admin(text) 推播給管理員；now_text() 回傳台灣時間字串。"""

    def _ctx():
        ctx = page_context()
        return ctx["meal_low"], ctx["meal_high"], ctx["period_weeks"]

    @app.get("/plan/reserve", response_class=HTMLResponse, include_in_schema=False)
    def reserve_form():
        low, high, weeks = _ctx()
        return HTMLResponse(render_form(meal_low=low, meal_high=high, period_weeks=weeks),
                            headers={"Cache-Control": "no-cache"})

    @app.post("/plan/reserve", response_class=HTMLResponse, include_in_schema=False)
    async def reserve_submit(request: Request):
        low, high, weeks = _ctx()
        form = dict((await request.form()).items())
        if form.get("website"):  # 機器人才會填隱藏欄位
            return RedirectResponse("/plan", status_code=303)
        data, errors = validate(form)
        if errors:
            return HTMLResponse(render_form(values=form, errors=errors, meal_low=low, meal_high=high,
                                            period_weeks=weeks, notice="有欄位要修正，請看下方紅字。"),
                                status_code=422)
        client = client_key(request)
        if not allow_request(client):
            return HTMLResponse(render_form(values=form, meal_low=low, meal_high=high, period_weeks=weeks,
                                            notice="送出太多次了，請稍後再試，或直接加 LINE 找我們。"),
                                status_code=429)
        with closing(sqlite3.connect(db_path_getter(), timeout=10)) as conn:
            code = create(conn, data, now=now_text(), client_hash=client)
        meals = data["days"] * 2 * weeks
        try:
            notify_admin(admin_message(code, data, meals=meals, low=meals * low, high=meals * high))
        except Exception as exc:  # 通知失敗不影響客人拿到預約碼
            print(f"⚠️ 網頁預約通知管理員失敗 {code}: {type(exc).__name__}")
        return RedirectResponse(f"/plan/reserve/done?code={code}", status_code=303)

    @app.get("/plan/reserve/done", response_class=HTMLResponse, include_in_schema=False)
    def reserve_done(code: str = ""):
        code = code.upper()
        if not re.fullmatch(f"[{CODE_ALPHABET}]{{{CODE_LEN}}}", code):
            return RedirectResponse("/plan/reserve", status_code=303)
        low, high, weeks = _ctx()
        with closing(sqlite3.connect(db_path_getter(), timeout=10)) as conn:
            ensure_schema(conn)
            row = conn.execute("SELECT days_per_week, pickup FROM web_reservations WHERE code = ?",
                               (code,)).fetchone()
        if row is None:
            return RedirectResponse("/plan/reserve", status_code=303)
        data = {"days": row[0], "pickup": row[1]}
        meals = row[0] * 2 * weeks
        return HTMLResponse(render_done(code=code, data=data, meals=meals, low=meals * low, high=meals * high,
                                        bind_url=line_bind_url(oa_id, code), friend_url=friend_url),
                            headers={"Cache-Control": "no-store"})


def handle_line_bind(text: str, uid: str, *, db_path: str, now: str, form_link_for, notify_admin) -> str | None:
    """LINE 收到「預約碼 XXXXXX」時呼叫；不是這個格式回 None。"""
    match = BIND_PATTERN.match(text or "")
    if not match:
        return None
    code = match.group(1).upper()
    with closing(sqlite3.connect(db_path, timeout=10)) as conn:
        result, reservation = bind(conn, code, uid, now=now)
    if result == "bound":
        try:
            notify_admin(f"🔗 網頁預約 {code}（{reservation['name']}）已綁定 LINE：{uid}")
        except Exception as exc:
            print(f"⚠️ 網頁預約綁定通知失敗 {code}: {type(exc).__name__}")
    return bind_reply(result, code, form_link_for(uid) if result in ("bound", "already_mine") else "")
