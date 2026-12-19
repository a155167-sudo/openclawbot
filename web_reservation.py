"""網頁預約包月（/plan/reserve）：不用 LINE 也能一次填完包月資料。

給沒有 LINE 的人、以及替客人操作網頁的 AI 助理（例如 Meta Muse）用。
流程：網頁一次填完（跟 LINE 包月表單同樣的題目）→ 拿到 6 碼預約碼 → 管理員收到 LINE 通知 →
客人加 LINE 傳「預約碼 XXXXXX」→ 綁定 LINE 帳號，系統用「同一套包月表單程式」算價、排餐、建立待確認訂單 →
之後跟 LINE 表單完全一樣：#核准訂單 → 匯款 → #開通訂單。

首批名額在綁定 LINE、建立訂單時才佔，網頁亂填不會佔掉名額。
身高體重等資料只用來算熱量和排餐；沒綁定的預約 14 天後清掉這些資料。
"""
from __future__ import annotations

import hashlib
import html
import json

import traffic_source
import re
import secrets
import sqlite3
import threading
import time
from contextlib import closing
from urllib.parse import quote

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 去掉容易看錯的 0/O、1/I
CODE_LEN = 6
WEEKDAYS = ("週一", "週二", "週三", "週四", "週五", "週六")
PICKUP_OPTIONS = ("一般外送", "晚鳥外送", "到店自取")
DELIVERY_PICKUPS = {"一般外送", "晚鳥外送"}
GENDERS = ("女", "男")
WATCH_OPTIONS = ("有", "沒有")
PLAN_OPTIONS = ("四週包月", "一週體驗")
TRIAL_FORM_KEY = "方案長度"
GOALS = ("減脂", "維持體重", "增肌")
ACTIVITIES = ("久坐（幾乎不運動）", "輕度（每週運動 1–3 天）", "中度（每週運動 3–5 天）", "高度（每週運動 6–7 天）")
STAPLES = ("都不挑食", "飯食（十穀飯）", "原型（地瓜、南瓜）", "低碳（白菜）", "麵", "沙拉")
PROTEINS = ("雞肉", "豬肉", "牛肉", "海鮮（魚）", "素食（豆腐、鷹嘴豆）")
PICK_ROWS = ("豆腐", "鷹嘴豆", "雞肉", "豬肉", "牛肉", "番牛", "鱸魚", "鮭魚")  # 同 fixed_meal_picks.GRID_ROWS
PICK_COLS = ("便當", "食蔬", "低碳", "沙拉", "番茄麵", "青蔬麵")
PICK_NAMES = {r + c for r in PICK_ROWS for c in PICK_COLS}
LIMITS = {"name": 30, "phone": 20, "address": 120, "avoid": 200, "note": 300, "picks": 120}
PER_IP_PER_HOUR = 5
GLOBAL_PER_DAY = 200
UNBOUND_RETENTION_DAYS = 14
BIND_PATTERN = re.compile(r"^\s*預約碼\s*[:：#]?\s*([A-Za-z0-9]{6})\s*$")
UID_FORM_TITLE = "1. LINE UID (系統綁定用，請勿修改)"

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
    columns = {row[1] for row in conn.execute("PRAGMA table_info(web_reservations)")}
    for column, ddl in (("answers_json", "TEXT NOT NULL DEFAULT ''"), ("order_id", "INTEGER"),
                        ("result", "TEXT NOT NULL DEFAULT ''"), ("src", "TEXT NOT NULL DEFAULT ''"),
                        ("quote_json", "TEXT NOT NULL DEFAULT ''")):
        if column not in columns:
            conn.execute(f"ALTER TABLE web_reservations ADD COLUMN {column} {ddl}")
    conn.commit()


def normalize_phone(raw: str) -> str:
    digits = re.sub(r"[\s\-()]", "", str(raw or ""))
    if digits.startswith("+886"):
        digits = "0" + digits[4:]
    return digits


def _many(form, key: str) -> list[str]:
    if hasattr(form, "getlist"):
        values = form.getlist(key)
    else:
        value = form.get(key)
        values = value if isinstance(value, list) else ([value] if value else [])
    return [str(v).strip() for v in values if str(v).strip()]


def parse_picks(text: str) -> tuple[list[str], list[str]]:
    names = [p for p in re.split(r"[、,，;；\s/]+", str(text or "")) if p]
    good, bad = [], []
    for name in names:
        (good if name in PICK_NAMES else bad).append(name)
    return list(dict.fromkeys(good)), bad


def _number(raw: str, low: float, high: float) -> float | None:
    try:
        value = float(str(raw).strip())
    except ValueError:
        return None
    return value if low <= value <= high else None


def validate(form) -> tuple[dict, dict]:
    """回傳 (乾淨的資料, 錯誤訊息)。錯誤訊息的 key 是欄位名。form 可以是 dict 或 FormData。"""
    get = lambda k: str(form.get(k) or "").strip()  # noqa: E731
    data = {k: get(k) for k in ("name", "phone", "pickup", "address", "avoid", "note", "gender",
                                "age", "height", "weight", "activity", "goal", "picks", "watch", "plan")}
    if data["plan"] not in PLAN_OPTIONS:
        data["plan"] = "四週包月"
    if data["watch"] not in WATCH_OPTIONS:
        data["watch"] = ""
    errors: dict[str, str] = {}
    if not data["name"]:
        errors["name"] = "請填稱呼"
    data["phone"] = normalize_phone(data["phone"])
    if not re.fullmatch(r"09\d{8}", data["phone"]):
        errors["phone"] = "請填手機號碼，例如 0912345678"
    if data["gender"] not in GENDERS:
        errors["gender"] = "請選性別（用來估熱量）"
    age = _number(data["age"], 12, 100)
    height = _number(data["height"], 120, 220)
    weight = _number(data["weight"], 30, 250)
    if age is None:
        errors["age"] = "請填年齡（12–100）"
    if height is None:
        errors["height"] = "請填身高，單位公分（120–220）"
    if weight is None:
        errors["weight"] = "請填體重，單位公斤（30–250）"
    data.update(age=int(age or 0), height=height or 0, weight=weight or 0)
    if data["activity"] not in ACTIVITIES:
        errors["activity"] = "請選平常的活動量"
    if data["goal"] not in GOALS:
        errors["goal"] = "請選目標"
    days = [d for d in WEEKDAYS if d in _many(form, "days")]
    if not days:
        errors["days"] = "請勾每週要吃的日子"
    data["days"] = days
    if data["pickup"] not in PICKUP_OPTIONS:
        errors["pickup"] = "請選取餐方式"
    if data["pickup"] in DELIVERY_PICKUPS:
        if not data["address"]:
            errors["address"] = "外送請填地址"
        if "週六" in days:
            errors["days"] = "週六不外送，請改選其他天，或改成到店自取"
    else:
        data["address"] = ""
    staples = [s for s in STAPLES if s in _many(form, "staple")]
    proteins = [p for p in PROTEINS if p in _many(form, "protein")]
    if not staples:
        errors["staple"] = "請至少選一種主食（都可以就選「都不挑食」）"
    if not proteins:
        errors["protein"] = "請至少選一種喜歡的蛋白質"
    data.update(staple=staples, protein=proteins)
    picks, bad = parse_picks(" ".join([data["picks"], *_many(form, "pick")]))
    if bad:
        errors["picks"] = f"菜單沒有：{'、'.join(bad[:5])}。品名是「蛋白質＋餐盒」，例如雞肉低碳、豬肉便當"
    data["pick_list"] = picks
    for key, limit in LIMITS.items():
        if len(str(data[key])) > limit:
            errors[key] = f"最多 {limit} 字"
    if not form.get("agree"):
        errors["agree"] = "請勾選同意"
    return data, errors


def to_form_payload(answers: dict, uid: str) -> dict:
    """把網頁答案轉成跟 LINE 包月表單（Google Form）一樣的格式，交給同一支程式處理。"""
    days = list(answers["days"])
    trial = answers.get("plan") == "一週體驗"
    payload = {
        UID_FORM_TITLE: uid,
        "您的稱呼 (姓名或暱稱)": answers["name"],
        "本期取餐方式": "外送" if answers["pickup"] in DELIVERY_PICKUPS else "自取",
        "第一週想取餐的日期": days,
        "第二週想取餐的日期": [] if trial else days,
        "第三週想取餐的日期": [] if trial else days,
        "第四週想取餐的日期": [] if trial else days,
        "您的主食選擇（可複選）": list(answers["staple"]),
        "您最喜歡的蛋白質是？（可複選）": list(answers["protein"]),
        "目標": answers["goal"],
        "性別": answers["gender"],
        "年齡": str(answers["age"]),
        "身高": f"{answers['height']:g}",
        "體重": f"{answers['weight']:g}",
        "活動量": answers["activity"],
    }
    if trial:
        payload[TRIAL_FORM_KEY] = "一週體驗"
    if answers.get("address"):
        payload["本期外送地址"] = answers["address"]
    if answers.get("avoid"):
        payload["飲食禁忌"] = answers["avoid"]
    if answers.get("pick_list"):
        payload["想固定吃的餐點（選填，可複選）"] = list(answers["pick_list"])
    return payload


def plan_weeks(plan: str, period_weeks: int) -> int:
    return 1 if plan == "一週體驗" else period_weeks


def _new_code() -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LEN))


def _answers(data: dict) -> dict:
    keys = ("name", "pickup", "address", "avoid", "gender", "age", "height", "weight", "activity",
            "goal", "days", "staple", "protein", "pick_list", "watch", "plan")
    return {k: data.get(k, "") for k in keys}


def create(conn: sqlite3.Connection, data: dict, *, now: str, client_hash: str = "", src: str = "") -> str:
    ensure_schema(conn)
    purge_unbound(conn, now=now)
    for _ in range(10):
        code = _new_code()
        try:
            conn.execute(
                "INSERT INTO web_reservations (code, created_at, name, phone, days_per_week, pickup, "
                "address, avoid, note, client_hash, answers_json, src) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (code, now, data["name"], data["phone"], len(data["days"]), data["pickup"],
                 data["address"], data["avoid"], data["note"], client_hash,
                 json.dumps(_answers(data), ensure_ascii=False), traffic_source.clean(src)),
            )
            conn.commit()
            return code
        except sqlite3.IntegrityError:
            continue
    raise RuntimeError("無法產生預約碼")


def purge_unbound(conn: sqlite3.Connection, *, now: str) -> None:
    """沒綁定 LINE 的預約，14 天後清掉身高體重等答案（聯絡資料留著給店家追蹤）。"""
    conn.execute(
        "UPDATE web_reservations SET answers_json = '' WHERE bound_uid IS NULL AND answers_json != '' "
        "AND created_at < datetime(?, ?)", (now, f"-{UNBOUND_RETENTION_DAYS} days"),
    )
    conn.commit()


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


def save_quote(conn: sqlite3.Connection, code: str, quote: dict) -> None:
    conn.execute("UPDATE web_reservations SET quote_json = ? WHERE code = ?",
                 (json.dumps(quote, ensure_ascii=False), code))
    conn.commit()


def quote_lines(quote: dict | None) -> list[str]:
    """確切報價的幾行字（網頁、管理員通知共用）；沒有報價回空清單。"""
    if not quote:
        return []
    if quote.get("status") != "quoted":
        return [f"這份資料還排不出菜單：{quote.get('detail') or '請在 LINE 找客服'}"]
    lines = [f"餐費 {quote['meals']} 餐 ${quote['meal_total']:,}"]
    if quote.get("delivery"):
        if not quote.get("delivery_available"):
            return lines + ["⚠️ 這個地址超過 3 公里外送範圍，傳預約碼後請改成到店自取"]
        if not quote.get("delivery_ok"):
            lines.append("運費：地圖暫時查不到，傳預約碼後由店家確認")
        else:
            lines.append(f"運費 ${quote['fee_per_trip']} × {quote['trips']} 趟 = ${quote['delivery_total']:,}"
                         + (f"（{quote['distance_text']}）" if quote.get("distance_text") else ""))
    lines.append(f"合計 ${quote['total']:,}")
    if quote.get("first_batch_discount"):
        lines.append(f"首批新客餐費 9 折，再省 ${quote['first_batch_discount']:,} → ${quote['total'] - quote['first_batch_discount']:,}")
    return lines


def record_result(db_path: str, code: str, *, status: str, order_id: int | None = None, result: str = "") -> None:
    with closing(sqlite3.connect(db_path, timeout=10)) as conn:
        ensure_schema(conn)
        conn.execute("UPDATE web_reservations SET status = ?, order_id = ?, result = ? WHERE code = ?",
                     (status, order_id, result[:200], code))
        conn.commit()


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
        f"方案：{data.get('plan') or '四週包月'}",
        *([f"來源：{data['src']}"] if data.get("src") else []),
        f"每週 {'、'.join(data['days'])}（共 {meals} 餐，餐費約 ${low:,}～${high:,}）",
        f"取餐：{data['pickup']}",
    ]
    if data["address"]:
        lines.append(f"地址：{data['address']}")
    if data["avoid"]:
        lines.append(f"不吃：{data['avoid']}")
    if data.get("pick_list"):
        lines.append(f"想固定吃：{'、'.join(data['pick_list'])}")
    if data["note"]:
        lines.append(f"備註：{data['note']}")
    lines.append("客人在 LINE 傳預約碼後，會直接變成「包月待確認訂單」通知你；一天內沒傳，可以打電話聯絡。")
    return "\n".join(lines)


def bind_reply(result: str, code: str, reservation: dict | None, form_link: str) -> str:
    code = code.upper()
    if result == "bound" and reservation and reservation.get("answers_json"):
        return f"收到你的網頁預約（{code}）🙌\n正在用你填的資料排餐、算金額，大約 1 分鐘內傳給你。"
    if result == "already_mine" and reservation and reservation.get("order_id"):
        return f"這筆預約（{code}）已經建立訂單 #{reservation['order_id']} 了，傳「我的方案」可以看目前狀態。"
    if result == "already_mine" and reservation and reservation.get("answers_json"):
        return f"這筆預約（{code}）已經收到了，正在處理；有問題可以傳「找客服」。"
    if result in ("bound", "already_mine"):
        return (
            f"收到你的網頁預約（{code}）🙌\n"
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
.wrap { max-width:640px; margin:0 auto; padding:0 20px; }
.brand { font-weight:900; color:var(--char); text-decoration:none; }
h1 { color:var(--char); font-size:clamp(28px,7vw,36px); line-height:1.25; margin:14px 0 6px; font-weight:900; }
h2 { color:var(--char); font-size:21px; margin:8px 0 0; font-weight:900; }
main { padding:28px 0 60px; }
form { display:grid; gap:22px; }
fieldset { border:0; margin:0; padding:0; display:grid; gap:8px; min-width:0; }
legend, label.f { font-weight:700; color:var(--char); padding:0; margin-bottom:6px; }
input[type=text], input[type=tel], input[type=number], textarea { width:100%; font:inherit; padding:12px 14px;
  border:2px solid #CFC7B8; border-radius:12px; background:#fff; color:var(--char); }
input:focus, textarea:focus { outline:3px solid var(--yolk); border-color:var(--char); }
textarea { min-height:84px; resize:vertical; }
.row3 { display:grid; grid-template-columns:repeat(3, minmax(0,1fr)); gap:12px; }
.opts { display:flex; flex-wrap:wrap; gap:10px; }
.opt { display:flex; align-items:center; gap:8px; border:2px solid #CFC7B8; border-radius:12px; padding:10px 14px;
  min-height:48px; cursor:pointer; }
.opt input { width:20px; height:20px; accent-color:var(--char); flex-shrink:0; }
.opt small { color:#6B6258; }
.hint { font-size:14px; color:#6B6258; margin:0; }
.err { color:var(--err); font-size:15px; font-weight:700; margin:0; }
.agree { display:flex; gap:10px; align-items:flex-start; }
.agree input { width:22px; height:22px; margin-top:3px; accent-color:var(--char); flex-shrink:0; }
button, .btn { font:inherit; font-weight:900; font-size:18px; background:var(--char); color:#fff; border:0; border-radius:999px;
  padding:14px 26px; min-height:52px; cursor:pointer; text-decoration:none; display:inline-flex; align-items:center; gap:10px; }
.btn.line { background:var(--line); }
.box { background:var(--butter); border-radius:16px; padding:18px 20px; }
.code { font:900 40px/1.2 ui-monospace, "SFMono-Regular", Menlo, monospace; letter-spacing:.12em; color:var(--char); }
.hp { position:absolute; left:-9999px; width:1px; height:1px; overflow:hidden; }
ol { padding-left:1.3em; margin:8px 0 0; }
hr { border:0; border-top:2px dashed #E5DECF; margin:6px 0; }
.grid { border-collapse:collapse; font-size:14px; }
.grid th, .grid td { padding:4px 6px; text-align:center; border-bottom:1px solid #F0EBDD; white-space:nowrap; }
.grid input { width:22px; height:22px; accent-color:var(--char); }
@media (max-width:420px) { .row3 { grid-template-columns:1fr; } }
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


def _choices(kind: str, name: str, options, selected, descs=None, required=False) -> str:
    chosen = set(selected if isinstance(selected, (list, tuple, set)) else [selected])
    req = " required" if required and kind == "radio" else ""
    return "".join(
        f'<label class="opt"><input type="{kind}" name="{name}" value="{html.escape(o, quote=True)}"'
        f'{" checked" if o in chosen else ""}{req}>{html.escape(o)}'
        f'{f" <small>{html.escape(descs[o])}</small>" if descs and o in descs else ""}</label>'
        for o in options
    )


def _picks_grid(selected) -> str:
    chosen = set(selected or [])
    head = "".join(f"<th>{html.escape(c)}</th>" for c in PICK_COLS)
    rows = "".join(
        f"<tr><th>{html.escape(r)}</th>" + "".join(
            f'<td><input type="checkbox" name="pick" value="{html.escape(r + c, quote=True)}" '
            f'aria-label="{html.escape(r + c, quote=True)}"{" checked" if r + c in chosen else ""}></td>'
            for c in PICK_COLS) + "</tr>"
        for r in PICK_ROWS)
    return f'<div style="overflow-x:auto"><table class="grid"><thead><tr><th></th>{head}</tr></thead><tbody>{rows}</tbody></table></div>'


def quote_box(quote: dict | None, *, plan: str, days: list, pickup: str) -> str:
    """「先看價格」的結果；quote 是 delivery_check.estimate 的結果（自取時可以是 None）。"""
    if not days:
        return ""
    n = len(days)
    if quote is not None and pickup in DELIVERY_PICKUPS:
        if not quote.get("found"):
            return '<div class="box" id="price"><b>找不到這個地址</b>，請寫完整一點再按一次「先看價格」。</div>'
        if not quote.get("delivery_available"):
            return ('<div class="box" id="price"><b>這個地址超過外送範圍</b>（約 '
                    f'{html.escape(quote.get("distance_text") or "")}），可以改成到店自取。</div>')
    weeks = plan_weeks(plan, 4)
    meals = n * 2 * weeks
    trips = n * weeks
    fee = 0
    if pickup in DELIVERY_PICKUPS and quote:
        fee = int(quote.get("late_bird_fee_per_trip") if pickup == "晚鳥外送" else quote.get("fee_per_trip") or 0)
    low, high = meals * 140, meals * 220
    if quote and quote.get("plans"):
        row = next((p for p in quote["plans"] if p["days_per_week"] == n), None)
        if row and weeks == 4:
            low, high = row["meal_low"], row["meal_high"]
    fee_line = f"＋運費 ${fee} × {trips} 趟 = ${fee * trips:,}" if fee else ("自取免運" if pickup == "到店自取" else "")
    first_batch = "" if plan == "一週體驗" else "<br>首批新客第一期餐費再打 9 折。"
    return f"""<div class="box" id="price"><b>{html.escape(plan)}・每週 {n} 天・{html.escape(pickup)}</b><br>
餐費 {meals} 餐 ${low:,}～${high:,}（一餐依菜色 $140～220）{('<br>' + fee_line) if fee_line else ''}<br>
<b>合計約 ${low + fee * trips:,}～${high + fee * trips:,}</b>{first_batch}
<br><span class="hint">實際金額依排到的菜色，送出後在 LINE 會看到確切數字。</span></div>"""


def render_form(*, values=None, errors: dict | None = None, meal_low: int, meal_high: int,
                period_weeks: int, notice: str = "", price_html: str = "") -> str:
    values = values or {}
    errors = errors or {}
    one = lambda k: str(values.get(k) or "")  # noqa: E731
    many = lambda k: _many(values, k) if values else []  # noqa: E731
    v = lambda k: html.escape(one(k), quote=True)  # noqa: E731
    e = lambda k: f'<p class="err">{html.escape(errors[k])}</p>' if k in errors else ""  # noqa: E731
    pickup_desc = {"一般外送": "約 11:30–12:00 送達", "晚鳥外送": "13:00–14:00，運費半價", "到店自取": "免運"}
    plan_desc = {"四週包月": "首批新客第一期 9 折、送三日飲食分析", "一週體驗": "原價、每人一次，先吃吃看"}
    notice_html = f'<p class="err" role="alert">{html.escape(notice)}</p>' if notice else ""
    plan_value = one("plan") or "四週包月"
    price_hint = "、".join(f"每週 {d} 天約 ${d * 2 * period_weeks * meal_low:,}～${d * 2 * period_weeks * meal_high:,}"
                           for d in (2, 3, 5))
    body = f"""
<p>先選怎麼吃、按「先看價格」看大概多少錢；想訂再往下填。送出後拿到 6 碼預約碼，到一日樂食 LINE 傳碼，就會收到排好的菜單和確切金額，<b>確認後才需要匯款</b>。</p>
{notice_html}
<form method="post" action="/plan/reserve#price" novalidate>
  <div class="hp" aria-hidden="true"><label>網站<input type="text" name="website" tabindex="-1" autocomplete="off"></label></div>
  <input type="hidden" name="src" value="{v('src')}">
  <h2>1. 怎麼吃、多少錢</h2>
  <fieldset><legend>方案</legend><div class="opts">{_choices("radio", "plan", PLAN_OPTIONS, plan_value, plan_desc)}</div></fieldset>
  <p class="hint">一餐 ${meal_low}～${meal_high}，依菜色不同。四週餐費：{price_hint}；一週體驗是四分之一。外送另計運費。</p>
  <fieldset><legend>每週哪幾天吃（每天午餐＋晚餐）</legend>
    <div class="opts">{_choices("checkbox", "days", WEEKDAYS, many("days"))}</div>{e('days')}
    <p class="hint">週六不外送，只能自取。之後臨時不吃，可以在 LINE 改期到別天。</p></fieldset>
  <fieldset><legend>取餐方式</legend><div class="opts">{_choices("radio", "pickup", PICKUP_OPTIONS, one("pickup"), pickup_desc, required=True)}</div>{e('pickup')}
    <p class="hint">午晚兩個便當一起送；晚餐請冷藏，吃前連餐盒微波即可。外送範圍 3 公里內，運費依距離 $30～$60／趟。</p></fieldset>
  <div><label class="f" for="address">外送地址（自取免填）</label>
    <input type="text" id="address" name="address" value="{v('address')}" maxlength="{LIMITS['address']}" autocomplete="street-address">{e('address')}</div>
  <div><button type="submit" name="action" value="quote" formnovalidate>先看價格</button></div>
  {price_html}
  <hr>
  <h2>2. 算熱量用的資料</h2>
  <p class="hint">只用來算你一天需要的熱量和蛋白質、排餐；不會給其他人，也不會用在廣告。</p>
  <fieldset><legend>性別</legend><div class="opts">{_choices("radio", "gender", GENDERS, one("gender"), required=True)}</div>{e('gender')}</fieldset>
  <div class="row3">
    <div><label class="f" for="age">年齡</label><input type="number" id="age" name="age" value="{v('age')}" inputmode="numeric" min="12" max="100" required>{e('age')}</div>
    <div><label class="f" for="height">身高（公分）</label><input type="number" id="height" name="height" value="{v('height')}" inputmode="decimal" min="120" max="220" step="0.1" required>{e('height')}</div>
    <div><label class="f" for="weight">體重（公斤）</label><input type="number" id="weight" name="weight" value="{v('weight')}" inputmode="decimal" min="30" max="250" step="0.1" required>{e('weight')}</div>
  </div>
  <fieldset><legend>平常活動量</legend><div class="opts">{_choices("radio", "activity", ACTIVITIES, one("activity"), required=True)}</div>{e('activity')}</fieldset>
  <fieldset><legend>目標</legend><div class="opts">{_choices("radio", "goal", GOALS, one("goal"), required=True)}</div>{e('goal')}</fieldset>
  <hr>
  <h2>3. 口味</h2>
  <fieldset><legend>喜歡的主食（可複選）</legend><div class="opts">{_choices("checkbox", "staple", STAPLES, many("staple"))}</div>{e('staple')}</fieldset>
  <fieldset><legend>喜歡的蛋白質（可複選）</legend><div class="opts">{_choices("checkbox", "protein", PROTEINS, many("protein"))}</div>{e('protein')}</fieldset>
  <div><label class="f" for="avoid">不吃的食物（選填）</label>
    <input type="text" id="avoid" name="avoid" value="{v('avoid')}" maxlength="{LIMITS['avoid']}" placeholder="例如：牛肉、香菜">{e('avoid')}</div>
  <fieldset><legend>想固定吃的餐點（選填，可複選）</legend>
    {_picks_grid(many("pick") + parse_picks(one("picks"))[0])}{e('picks')}
    <p class="hint">勾 2 樣以上會輪流排；只勾 1 樣，每天午餐固定這道、晚餐自動搭配；不勾就由系統配。</p></fieldset>
  <fieldset><legend>有在用運動手錶或 Strava 嗎？（選填）</legend><div class="opts">{_choices("radio", "watch", WATCH_OPTIONS, one("watch"))}</div>
    <p class="hint">有的話，開通後可以把訓練紀錄接進來，週課表和每天該吃多少會照實際運動量調整。</p></fieldset>
  <hr>
  <h2>4. 聯絡方式</h2>
  <div><label class="f" for="name">稱呼</label>
    <input type="text" id="name" name="name" value="{v('name')}" maxlength="{LIMITS['name']}" autocomplete="name" required>{e('name')}</div>
  <div><label class="f" for="phone">手機</label>
    <input type="tel" id="phone" name="phone" value="{v('phone')}" maxlength="{LIMITS['phone']}" autocomplete="tel" inputmode="tel" placeholder="0912345678" required>{e('phone')}</div>
  <div><label class="f" for="note">備註（選填）</label>
    <textarea id="note" name="note" maxlength="{LIMITS['note']}">{v('note')}</textarea>{e('note')}</div>
  <div><label class="agree"><input type="checkbox" name="agree" value="1"{" checked" if values.get("agree") else ""} required>
    <span>我同意一日樂食用這些資料計算熱量、排餐，並用 LINE 或電話聯絡我確認訂單。</span></label>{e('agree')}</div>
  <div><button type="submit" name="action" value="submit">送出預約</button></div>
</form>"""
    return _page("網頁預約包月", body)


def render_done(*, code: str, summary: str, meals: int, low: int, high: int, bind_url: str, friend_url: str,
                quote: dict | None = None) -> str:
    q = quote_lines(quote)
    if q:
        price = "<br>".join(html.escape(x) for x in q)
        start = (quote or {}).get("start_date") or ""
        if start:
            try:
                price += f"<br>開始日：{int(start[5:7])}/{int(start[8:10])}（週一）"
            except ValueError:
                pass
        price += '<br><span class="hint">菜單已經排好，傳預約碼後在 LINE 看到的是同一份。</span>'
    else:
        price = f"共 {meals} 餐・餐費約 ${low:,}～${high:,}（外送另計運費）"
    body = f"""
<div class="box">
  <p>你的預約碼</p>
  <p class="code">{html.escape(code)}</p>
  <p>{html.escape(summary)}<br>{price}</p>
  <p class="hint"><a href="/plan/reserve/done.json?code={html.escape(code)}">給 AI 助理看的報價（JSON）</a></p>
</div>
<h2 style="margin-top:28px">最後一步：到 LINE 傳預約碼</h2>
<ol>
  <li>加一日樂食 LINE，傳「預約碼 {html.escape(code)}」</li>
  <li>大約 1 分鐘內收到排好的菜單和金額</li>
  <li>同時收到匯款資訊，付款後回傳末五碼，確認收款就開通</li>
  <li>開通後 LINE 會傳一段給 AI 助理的文字，貼回你的 AI 對話（例如 Muse），它就能每天幫你記錄</li>
</ol>
<p style="margin-top:22px"><a class="btn line" href="{html.escape(bind_url, quote=True)}">用 LINE 傳預約碼</a></p>
<p class="hint" style="margin-top:12px">按了沒反應？先<a href="{html.escape(friend_url, quote=True)}">加一日樂食 LINE 好友</a>，再自己打「預約碼 {html.escape(code)}」。沒有 LINE 也沒關係，我們會打電話給你。</p>
"""
    return _page("預約好了", body)


def register_routes(app, *, db_path_getter, page_context, oa_id: str, friend_url: str, notify_admin, now_text,
                    quote_for=None, exact_quote=None):
    """notify_admin(text) 推播給管理員；now_text() 回傳台灣時間字串；
    quote_for(request, address) 回傳 delivery_check.estimate 的結果（或 None）。"""

    def _ctx():
        ctx = page_context()
        return ctx["meal_low"], ctx["meal_high"], ctx["period_weeks"]

    @app.get("/plan/reserve", response_class=HTMLResponse, include_in_schema=False)
    def reserve_form(plan: str = "", src: str = ""):
        low, high, weeks = _ctx()
        traffic_source.record_visit(db_path_getter(), src, "/plan/reserve", now_text()[:10])
        values = {"plan": plan} if plan in PLAN_OPTIONS else {}
        if traffic_source.clean(src):
            values["src"] = traffic_source.clean(src)
        return HTMLResponse(render_form(values=values, meal_low=low, meal_high=high, period_weeks=weeks),
                            headers={"Cache-Control": "no-cache"})

    @app.post("/plan/reserve", response_class=HTMLResponse, include_in_schema=False)
    async def reserve_submit(request: Request):
        low, high, weeks = _ctx()
        form = await request.form()
        if form.get("website"):  # 機器人才會填隱藏欄位
            return RedirectResponse("/plan", status_code=303)
        plan = str(form.get("plan") or "四週包月")
        days = [d for d in WEEKDAYS if d in _many(form, "days")]
        pickup = str(form.get("pickup") or "")
        if form.get("action") == "quote":
            errors = {}
            if not days:
                errors["days"] = "請勾每週要吃的日子"
            if pickup not in PICKUP_OPTIONS:
                errors["pickup"] = "請選取餐方式"
            address = str(form.get("address") or "").strip()
            if pickup in DELIVERY_PICKUPS and not address:
                errors["address"] = "外送請填地址"
            quote = None
            if not errors and pickup in DELIVERY_PICKUPS and quote_for is not None:
                quote = quote_for(request, address)
            price = "" if errors else quote_box(quote, plan=plan, days=days, pickup=pickup)
            return HTMLResponse(render_form(values=form, errors=errors, meal_low=low, meal_high=high,
                                            period_weeks=weeks, price_html=price),
                                headers={"Cache-Control": "no-store"})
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
            code = create(conn, data, now=now_text(), client_hash=client, src=str(form.get("src") or ""))
        quote = None
        if exact_quote is not None:
            try:
                quote = exact_quote(to_form_payload(_answers(data), uid="PREVIEW"), data["pickup"], code)
                with closing(sqlite3.connect(db_path_getter(), timeout=10)) as conn:
                    save_quote(conn, code, quote)
            except Exception as exc:  # 報價失敗不擋預約，客人一樣拿得到碼
                print(f"⚠️ 網頁預約試排失敗 {code}: {type(exc).__name__}")
                quote = None
        data["src"] = traffic_source.clean(form.get("src"))
        meals = len(data["days"]) * 2 * plan_weeks(data["plan"], weeks)
        try:
            notify_admin(admin_message(code, data, meals=meals, low=meals * low, high=meals * high)
                         + ("\n💰 " + "\n".join(quote_lines(quote)) if quote else ""))
        except Exception as exc:  # 通知失敗不影響客人拿到預約碼
            print(f"⚠️ 網頁預約通知管理員失敗 {code}: {type(exc).__name__}")
        return RedirectResponse(f"/plan/reserve/done?code={code}", status_code=303)

    @app.get("/plan/reserve/done.json", include_in_schema=False)
    def reserve_done_json(code: str = ""):
        """給 AI 助理：預約碼的確切報價與排好的菜單（不含姓名、電話、地址）。"""
        code = code.upper()
        if not re.fullmatch(f"[{CODE_ALPHABET}]{{{CODE_LEN}}}", code):
            return JSONResponse({"error": "預約碼格式不對"}, status_code=404)
        with closing(sqlite3.connect(db_path_getter(), timeout=10)) as conn:
            ensure_schema(conn)
            row = conn.execute("SELECT pickup, answers_json, quote_json FROM web_reservations WHERE code = ?",
                               (code,)).fetchone()
        if row is None:
            return JSONResponse({"error": "找不到這個預約碼"}, status_code=404)
        try:
            answers, quote = json.loads(row[1] or "{}"), json.loads(row[2] or "null")
        except ValueError:
            answers, quote = {}, None
        return JSONResponse({
            "code": code, "plan": answers.get("plan") or "四週包月", "days": answers.get("days") or [],
            "pickup": row[0], "quote": quote,
            "summary": quote_lines(quote),
            "next_step": f"請本人加一日樂食 LINE（{oa_id}）傳「預約碼 {code}」，會收到同一份菜單、金額和匯款資訊；付款期限前匯款即可。",
        }, headers={"Cache-Control": "no-store"})

    @app.get("/plan/reserve/done", response_class=HTMLResponse, include_in_schema=False)
    def reserve_done(code: str = ""):
        code = code.upper()
        if not re.fullmatch(f"[{CODE_ALPHABET}]{{{CODE_LEN}}}", code):
            return RedirectResponse("/plan/reserve", status_code=303)
        low, high, weeks = _ctx()
        with closing(sqlite3.connect(db_path_getter(), timeout=10)) as conn:
            ensure_schema(conn)
            row = conn.execute("SELECT days_per_week, pickup, answers_json, quote_json FROM web_reservations "
                               "WHERE code = ?", (code,)).fetchone()
        if row is None:
            return RedirectResponse("/plan/reserve", status_code=303)
        try:
            answers = json.loads(row[2] or "{}")
        except ValueError:
            answers = {}
        days = answers.get("days") or []
        plan = answers.get("plan") or "四週包月"
        summary = f"{plan}・每週 {'、'.join(days) if days else str(row[0]) + ' 天'}・{row[1]}"
        meals = row[0] * 2 * plan_weeks(plan, weeks)
        try:
            quote = json.loads(row[3] or "null")
        except ValueError:
            quote = None
        return HTMLResponse(render_done(code=code, summary=summary, meals=meals, low=meals * low, high=meals * high,
                                        bind_url=line_bind_url(oa_id, code), friend_url=friend_url, quote=quote),
                            headers={"Cache-Control": "no-store"})


def handle_line_bind(text: str, uid: str, *, db_path: str, now: str, form_link_for, notify_admin,
                     start_order=None) -> str | None:
    """LINE 收到「預約碼 XXXXXX」時呼叫；不是這個格式回 None。

    start_order(reservation, payload) 會在第一次綁定、而且預約有完整答案時被呼叫，
    由 server 在背景用包月表單同一支程式建立待確認訂單。
    """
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
        if reservation.get("answers_json") and start_order is not None:
            answers = json.loads(reservation["answers_json"])
            start_order(reservation, to_form_payload(answers, uid))
    needs_link = result in ("bound", "already_mine") and not (reservation or {}).get("answers_json")
    return bind_reply(result, code, reservation, form_link_for(uid) if needs_link else "")
