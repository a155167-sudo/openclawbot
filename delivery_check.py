"""外送範圍與月費試算（/plan/check）：給客人和 AI 助理用，不用 LINE。

輸入地址 → 用 LINE 估價同一支 calculate_delivery_quote 算距離和運費 →
列出每週 2／3／5 天、一般外送／晚鳥／自取的四週大概金額。順風車折扣要報名時才算得出來。
Google Maps 每查一次要錢，所以限制：每個來源每小時 20 次、全站每天 500 次。
"""
from __future__ import annotations

import html
import math
import threading
import time

PER_IP_PER_HOUR = 20
GLOBAL_PER_DAY = 500
_lock = threading.Lock()
_hits: dict[str, list[float]] = {}


def allow(client: str, *, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    with _lock:
        mine = [t for t in _hits.get(client, []) if now - t < 3600]
        allx = [t for t in _hits.get("*", []) if now - t < 86400]
        if len(mine) >= PER_IP_PER_HOUR or len(allx) >= GLOBAL_PER_DAY:
            _hits[client], _hits["*"] = mine, allx
            return False
        _hits[client], _hits["*"] = mine + [now], allx + [now]
        return True


def valid_address(address: str) -> bool:
    address = (address or "").strip()
    return 4 <= len(address) <= 120


def fee_tiers_text(fee_tiers) -> str:
    if not fee_tiers:
        return ""
    parts, prev = [], 0
    for max_m, fee, _zone in fee_tiers:
        parts.append(f"{prev / 1000:g}–{max_m / 1000:g} 公里 ${fee}" if prev else f"{max_m / 1000:g} 公里內 ${fee}")
        prev = max_m
    return "、".join(parts) + f"；超過 {prev / 1000:g} 公里不外送（這是一日樂食唯一的運費表）"


def estimate(quote: dict, *, meal_low: int, meal_high: int, period_weeks: int, fee_tiers=()) -> dict:
    """依估價結果算四週金額區間。"""
    base_fee = int(quote.get("delivery_fee") or 0) if quote.get("delivery_available") else None
    late_fee = math.ceil(base_fee / 2) if base_fee is not None else None
    plans = []
    for days in (2, 3, 5):
        meals = days * 2 * period_weeks
        trips = days * period_weeks
        row = {"days_per_week": days, "meals": meals, "meal_low": meals * meal_low, "meal_high": meals * meal_high,
               "pickup_total": [meals * meal_low, meals * meal_high]}
        if base_fee is not None:
            row["regular_fee_total"] = base_fee * trips
            row["regular_total"] = [meals * meal_low + base_fee * trips, meals * meal_high + base_fee * trips]
            row["late_bird_fee_total"] = late_fee * trips
            row["late_bird_total"] = [meals * meal_low + late_fee * trips, meals * meal_high + late_fee * trips]
        plans.append(row)
    return {
        "address": quote.get("address") or "",
        "found": bool(quote.get("success")),
        "delivery_available": bool(quote.get("delivery_available")),
        "distance_text": quote.get("distance_text") or "",
        "fee_per_trip": base_fee,
        "late_bird_fee_per_trip": late_fee,
        "plans": plans,
        "fee_tiers": fee_tiers_text(fee_tiers),
        "note": "金額＝四週餐費（一餐 ${}–{}，依菜色）＋運費（一天一趟，午晚兩餐一起送）。"
                "外送一般約 11:30–12:00 送達、晚鳥 13:00–14:00（運費半價）；週六不外送；自取免運。"
                "順路的話每趟可能再折 $10，報名時才會算。首批新客第一期餐費 9 折。".format(meal_low, meal_high),
    }


def _money(pair) -> str:
    return f"${pair[0]:,}～${pair[1]:,}"


def render(result: dict | None, *, address: str = "", error: str = "", css: str = "") -> str:
    out = ""
    if error:
        out = f'<p style="color:#B42318;font-weight:700">{html.escape(error)}</p>'
    elif result:
        if not result["found"]:
            out = "<p><b>找不到這個地址</b>，請寫完整一點（例如加上區和路名）。</p>"
        else:
            head = (f"<p>距離店面約 <b>{html.escape(result['distance_text'])}</b>，"
                    + (f"<b>可以外送</b>：一般外送每趟 ${result['fee_per_trip']}、晚鳥每趟 ${result['late_bird_fee_per_trip']}。</p>"
                       if result["delivery_available"] else "<b>超過外送範圍</b>，可以選到店自取。</p>"))
            rows = ""
            for p in result["plans"]:
                cells = [f"每週 {p['days_per_week']} 天（{p['meals']} 餐）", _money(p["pickup_total"])]
                if result["delivery_available"]:
                    cells += [_money(p["regular_total"]), _money(p["late_bird_total"])]
                rows += "<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>"
            cols = "<th>方案</th><th>自取</th>" + ("<th>一般外送</th><th>晚鳥外送</th>" if result["delivery_available"] else "")
            out = (head + f"<table><thead><tr>{cols}</tr></thead><tbody>{rows}</tbody></table>"
                   f'<p class="hint">{html.escape(result["note"])}</p>'
                   '<p><a class="btn" href="/plan/reserve">一次填完預約</a></p>')
    return f"""<!doctype html><html lang="zh-Hant-TW"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex">
<title>外送範圍與月費試算｜一日樂食</title><style>{css}</style></head>
<body><header><div class="wrap"><a class="brand" href="/plan">← 一日樂食 Deli Express</a><h1>外送範圍與月費試算</h1></div></header>
<main><div class="wrap">
<form method="get" action="/plan/check">
  <label for="address"><b>你的地址（或附近地標）</b></label>
  <input type="text" id="address" name="address" value="{html.escape(address, quote=True)}" maxlength="120"
    placeholder="例如：台北市松山區南京東路四段 1 號" style="width:100%;font:inherit;padding:12px;border:2px solid #CFC7B8;border-radius:12px;margin:6px 0">
  <button type="submit">查詢</button>
</form>
{out}
<p class="hint" style="margin-top:24px">給 AI 助理：也可以用 /plan/check.json?address=… 取得同樣的結果。</p>
</div></main></body></html>"""
