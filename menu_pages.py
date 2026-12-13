"""店裡每一道菜的營養頁，以及「用 AI 助理管健康」說明頁。

- /menu：全部菜單（主食＋蛋白質的組合與單點），每道一行，點進去是那道菜的頁面。
- /menu.json：同一份菜單給 AI 助理讀（熱量、蛋白質、碳水、脂肪、價格、內容物）。
- /m/{slug}：單一道菜。餐盒或收據上的 QR code 指到這裡；頁面有「複製給 AI 助理」的一段話，
  讓客人把這一餐用店家的準確數字記進自己的 AI 助理。不需要登入、不碰個資。
- /ai：「用 AI 助理管健康」，5 段可以直接複製的提示詞。
營養數字一律來自 menu.csv（已校正）。
"""
from __future__ import annotations

import csv
import hashlib
import html
import json
from functools import lru_cache
from pathlib import Path

from fastapi.responses import HTMLResponse, JSONResponse

PROTEINS = {"豆腐": "tofu", "鷹嘴豆": "chickpea", "雞肉": "chicken", "豬肉": "pork", "牛肉": "beef",
            "番牛": "tomato-beef", "鱸魚": "seabass", "鮭魚": "salmon"}
BOXES = {"便當": "bento", "食蔬": "veggie", "低碳": "lowcarb", "沙拉": "salad", "番茄麵": "tomato-pasta",
         "青蔬麵": "green-pasta"}
BOX_DESC = {"便當": "輕便當（十穀飯）", "食蔬": "田園食蔬（地瓜、南瓜）", "低碳": "低碳（白菜）", "沙拉": "生菜沙拉",
            "番茄麵": "番茄義大利麵", "青蔬麵": "青蔬義大利麵"}
SINGLE_SLUGS = {"糖心蛋": "egg", "蔬菜盒": "veg-box", "雞蛋豆腐": "egg-tofu", "洋芋泥": "mashed-potato",
                "地瓜": "sweet-potato", "燕麥豆漿": "oat-soymilk", "紅豆紫米豆漿": "redbean-soymilk",
                "南瓜豆漿": "pumpkin-soymilk", "冷泡茶": "cold-brew-tea"}
BASE_URL = "https://deliexpress-ai.com"
DISCLAIMER = "營養數字是店家依食材重量計算的標示值，僅供飲食記錄參考，不是醫療或營養診斷。"


def _f(row: dict, key: str):
    try:
        return round(float(str(row.get(key) or "").strip()), 1)
    except ValueError:
        return None


def _split_combo(name: str):
    for box in sorted(BOXES, key=len, reverse=True):
        if name.endswith(box) and name[: -len(box)] in PROTEINS:
            return name[: -len(box)], box
    return None, None


def slug_for(name: str) -> str:
    protein, box = _split_combo(name)
    if protein:
        return f"{PROTEINS[protein]}-{BOXES[box]}"
    if name in PROTEINS:
        return f"add-{PROTEINS[name]}"
    return SINGLE_SLUGS.get(name) or "item-" + hashlib.sha1(name.encode()).hexdigest()[:6]


@lru_cache(maxsize=4)
def load_items(csv_path: str = "menu.csv") -> tuple[dict, ...]:
    items = []
    with open(Path(csv_path), encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            name = str(row.get("品項") or "").strip()
            if not name:
                continue
            protein, box = _split_combo(name)
            kind = "combo" if protein else "single"
            if name == "冷泡茶":  # 營養資料待確認，先不列
                continue
            items.append({
                "slug": slug_for(name), "name": name, "kind": kind, "protein": protein or "", "box": box or "",
                "price": int(float(row.get("價格") or 0)) or None,
                "kcal": round(float(row["熱量(kcal)"])) if _f(row, "熱量(kcal)") is not None else None,
                "protein_g": _f(row, "蛋白質(g)"), "carbs_g": _f(row, "碳水化合物(g)"), "fat_g": _f(row, "脂肪(g)"),
                "sugar_g": _f(row, "糖(g)"), "sodium_mg": _f(row, "鈉(mg)"),
                "contents": str(row.get("內容物") or "").strip(),
            })
    return tuple(items)


def by_slug(slug: str, csv_path: str = "menu.csv") -> dict | None:
    return next((i for i in load_items(csv_path) if i["slug"] == slug), None)


def _n(v) -> str:
    if v is None:
        return "—"
    return f"{v:.0f}" if float(v).is_integer() else f"{v:.1f}"


def log_prompt(item: dict, base_url: str = BASE_URL) -> str:
    return (
        f"幫我記這餐：一日樂食「{item['name']}」，熱量 {_n(item['kcal'])} 大卡、蛋白質 {_n(item['protein_g'])} g、"
        f"碳水 {_n(item['carbs_g'])} g、脂肪 {_n(item['fat_g'])} g。"
        "這是店家依食材重量計算的營養標示，請照這個數字記，不要重新估。"
        f"（資料來源：{base_url}/m/{item['slug']}）"
    )


CSS = """
:root { --yolk:#F0C457; --char:#2B2622; --ink:#4A423B; --butter:#FFF6D9; }
* { box-sizing:border-box; }
body { margin:0; background:#fff; color:var(--ink); font:400 17px/1.7 "Noto Sans TC", system-ui, sans-serif; }
header { background:var(--yolk); padding:20px 0 24px; }
.wrap { max-width:680px; margin:0 auto; padding:0 18px; }
.brand { font-weight:900; color:var(--char); text-decoration:none; }
h1 { color:var(--char); font-size:clamp(28px,7vw,38px); line-height:1.25; margin:10px 0 4px; font-weight:900; }
h2 { color:var(--char); font-size:22px; margin:30px 0 8px; font-weight:900; }
.price { font-weight:900; color:var(--char); font-size:20px; }
.nut { display:grid; grid-template-columns:repeat(4, minmax(0,1fr)); gap:8px; margin:16px 0; }
.nut div { background:var(--butter); border-radius:12px; padding:10px; text-align:center; }
.nut b { display:block; font-size:24px; color:var(--char); line-height:1.2; }
.nut span { font-size:13px; }
.box { background:var(--butter); border-radius:14px; padding:14px 16px; margin:16px 0; }
.prompt { white-space:pre-wrap; background:#fff; border:2px dashed #D9CFB8; border-radius:10px; padding:10px 12px; margin:8px 0 0; font-size:15px; }
button, .btn { font:inherit; font-weight:900; background:var(--char); color:#fff; border:0; border-radius:999px;
  padding:10px 22px; min-height:46px; margin-top:8px; cursor:pointer; text-decoration:none; display:inline-block; }
.hint { font-size:14px; color:#6B6258; }
table { width:100%; border-collapse:collapse; font-size:15px; }
th, td { padding:6px 4px; border-bottom:1px solid #F0EBDD; text-align:right; white-space:nowrap; }
th:first-child, td:first-child { text-align:left; white-space:normal; }
th { font-size:13px; color:#6B6258; font-weight:500; }
a { color:var(--char); }
"""

COPY_JS = """<script>
function copyText(id, btn){var t=document.getElementById(id).innerText;
 function done(){btn.textContent='已複製';setTimeout(function(){btn.textContent='複製';},1800);}
 if(navigator.clipboard){navigator.clipboard.writeText(t).then(done,function(){sel(id);});}else{sel(id);}
 function sel(i){var r=document.createRange();r.selectNodeContents(document.getElementById(i));
  var s=window.getSelection();s.removeAllRanges();s.addRange(r);}}
</script>"""


def _page(title: str, body: str, *, head_extra: str = "", description: str = "") -> str:
    desc = f'<meta name="description" content="{html.escape(description, quote=True)}">' if description else ""
    return f"""<!doctype html>
<html lang="zh-Hant-TW"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}｜一日樂食 Deli Express</title>{desc}
<style>{CSS}</style>{head_extra}</head>
<body><header><div class="wrap"><a class="brand" href="/plan">一日樂食 Deli Express</a>
<h1>{html.escape(title)}</h1></div></header>
<main><div class="wrap">{body}
<p class="hint" style="margin-top:32px">{html.escape(DISCLAIMER)}</p></div></main>{COPY_JS}</body></html>"""


def render_dish(item: dict, base_url: str = BASE_URL) -> str:
    prompt = log_prompt(item, base_url)
    ld = {
        "@context": "https://schema.org", "@type": "MenuItem", "name": item["name"],
        "url": f"{base_url}/m/{item['slug']}",
        "offers": {"@type": "Offer", "price": item["price"], "priceCurrency": "TWD"} if item["price"] else None,
        "nutrition": {"@type": "NutritionInformation", "calories": f"{_n(item['kcal'])} kcal",
                      "proteinContent": f"{_n(item['protein_g'])} g", "carbohydrateContent": f"{_n(item['carbs_g'])} g",
                      "fatContent": f"{_n(item['fat_g'])} g", "sugarContent": f"{_n(item['sugar_g'])} g",
                      "sodiumContent": f"{_n(item['sodium_mg'])} mg"},
    }
    head = '<script type="application/ld+json">' + json.dumps(ld, ensure_ascii=False).replace("</", "<\\/") + "</script>"
    sub = BOX_DESC.get(item["box"], "") + (f" ＋ {item['protein']}" if item["protein"] else "")
    contents = f'<p class="hint">內容物：{html.escape(item["contents"])}</p>' if item["contents"] else ""
    body = f"""
<p>{html.escape(sub)}{' ・ ' if sub and item['price'] else ''}{f'<span class="price">${item["price"]}</span>' if item['price'] else ''}</p>
<div class="nut">
  <div><b>{_n(item['kcal'])}</b><span>大卡</span></div>
  <div><b>{_n(item['protein_g'])}</b><span>蛋白質 g</span></div>
  <div><b>{_n(item['carbs_g'])}</b><span>碳水 g</span></div>
  <div><b>{_n(item['fat_g'])}</b><span>脂肪 g</span></div>
</div>
<p class="hint">糖 {_n(item['sugar_g'])} g・鈉 {_n(item['sodium_mg'])} mg</p>
{contents}
<div class="box">
  <b>記到你的 AI 助理</b>（例如 Muse）：複製下面這段貼給它。
  <p class="prompt" id="p">{html.escape(prompt)}</p>
  <button type="button" onclick="copyText('p', this)">複製</button>
</div>
<p><a href="/ai">還不知道 AI 助理能幫你管健康？看這裡 →</a></p>
<p><a href="/menu">看全部菜單</a>・<a href="/plan">想每天都算好？看包月</a></p>"""
    return _page(item["name"], body, head_extra=head,
                 description=f"一日樂食 {item['name']}：{_n(item['kcal'])} 大卡、蛋白質 {_n(item['protein_g'])} g")


def render_menu(items) -> str:
    def rows(sel):
        return "".join(
            f'<tr><td><a href="/m/{i["slug"]}">{html.escape(i["name"])}</a></td><td>{_n(i["kcal"])}</td>'
            f'<td>{_n(i["protein_g"])}</td><td>{_n(i["carbs_g"])}</td><td>{_n(i["fat_g"])}</td>'
            f'<td>{"$" + str(i["price"]) if i["price"] else "—"}</td></tr>' for i in sel)
    head = "<tr><th>品項</th><th>大卡</th><th>蛋白質</th><th>碳水</th><th>脂肪</th><th>價格</th></tr>"
    sections = []
    for box, desc in BOX_DESC.items():
        sel = [i for i in items if i["box"] == box]
        if sel:
            sections.append(f"<h2>{html.escape(desc)}</h2><table><thead>{head}</thead><tbody>{rows(sel)}</tbody></table>")
    singles = [i for i in items if i["kind"] == "single"]
    if singles:
        sections.append(f"<h2>單點・加點</h2><table><thead>{head}</thead><tbody>{rows(singles)}</tbody></table>")
    body = f"""
<p>主食＋蛋白質自由配，每一道都標好熱量和營養素（蛋白質、碳水、脂肪以公克計）。點品名可以看詳細資料，
並複製一段話給你的 AI 助理記錄。給 AI 讀的資料：<a href="/menu.json">/menu.json</a></p>
<p><a href="/ai">用 AI 助理管健康 →</a></p>
{''.join(sections)}"""
    return _page("菜單與營養標示", body, description="一日樂食全部菜單的熱量、蛋白質、碳水、脂肪與價格")


PAIR_SLUGS = {f"{a}-{b}": (pa, pb) for pa, a in PROTEINS.items() for pb, b in PROTEINS.items() if pa != pb}
LABEL_PAIRS = (("雞肉", "豬肉"), ("牛肉", "番牛"), ("鱸魚", "鮭魚"), ("豆腐", "鷹嘴豆"))


def pair_slug(a: str, b: str) -> str:
    return f"{PROTEINS[a]}-{PROTEINS[b]}"


def render_pair(items, proteins, base_url: str = BASE_URL) -> str:
    """餐盒貼紙 QR 打開的頁面：這張貼紙上的兩種蛋白質，每道菜都有「複製給 AI 助理」。"""
    blocks = []
    n = 0
    for protein in proteins:
        rows = []
        for item in [i for i in items if i["protein"] == protein]:
            n += 1
            rows.append(f"""<div class="dish">
  <div class="dt"><a href="/m/{item['slug']}"><b>{html.escape(item['name'])}</b></a>
    <span class="hint">{_n(item['kcal'])} 大卡・蛋白質 {_n(item['protein_g'])}g・碳水 {_n(item['carbs_g'])}g・脂肪 {_n(item['fat_g'])}g</span></div>
  <span class="hidden" id="d{n}">{html.escape(log_prompt(item, base_url))}</span>
  <button type="button" onclick="copyText('d{n}', this)">複製</button>
</div>""")
        blocks.append(f"<h2>{html.escape(protein)}</h2>{''.join(rows)}")
    body = f"""
<div class="box">找到你這盒的那一道 → 按「<b>複製</b>」→ 貼給你的 AI 助理（例如 Muse），它就會照店家的數字記錄。
<br><a href="/ai">第一次用 AI 助理？看這裡</a></div>
{''.join(blocks)}
<p><a href="/menu">看全部菜單</a>・<a href="/plan">想每天都算好？看包月</a></p>"""
    return _page("・".join(proteins) + " 營養標示", body,
                 head_extra="<style>.dish{display:flex;align-items:center;justify-content:space-between;gap:10px;"
                            "border-bottom:1px solid #F0EBDD;padding:8px 0}.dish button{margin:0;flex:none}"
                            ".dt{display:flex;flex-direction:column}.hidden{position:absolute;left:-9999px}</style>",
                 description="一日樂食 " + "、".join(proteins) + " 各餐點的熱量與營養素")


START_PROMPT = "我想吃得健康，又不想自己算熱量。幫我看 deliexpress-ai.com 適不適合我，適合的話帶我試一週。"

AI_PROMPTS = (
    ("每天幫我記錄、算還差多少",
     "從今天開始幫我記錄每一餐。我會跟你說吃了什麼或拍照給你，請估熱量和蛋白質；如果是一日樂食的餐，"
     "請以他們網站（deliexpress-ai.com/menu）上的營養標示為準。我的目標是每天約 ____ 大卡、蛋白質 ____ g。"
     "每天晚上 8 點告訴我今天吃了多少、還差多少。"),
    ("外食點餐，幫我挑",
     "我現在在 ____（便利商店／餐廳名稱），今天還差大約 ____ g 蛋白質、____ 大卡。"
     "幫我挑 2～3 個最符合的組合，說明為什麼。附近有一日樂食的話，也可以參考他們的菜單 deliexpress-ai.com/menu。"),
    ("每週回顧",
     "幫我整理這一週：每天大概吃了多少熱量和蛋白質、哪幾天沒達標、體重有沒有變化。"
     "給我下週最值得改的一件事就好，不要一次給太多。"),
    ("做一張我的健康追蹤表",
     "幫我做一張追蹤表，每天記：體重、腰圍（每週一次）、睡了幾小時、運動做了什麼、有沒有吃到蛋白質目標。"
     "讓我每天跟你說一句就能更新，每週給我看趨勢。"),
    ("配合運動吃",
     "我今天做了 ____（運動內容、大概多久）。幫我算晚餐大概該吃多少熱量和蛋白質比較好恢復，"
     "並給我 2 個選擇（可以參考 deliexpress-ai.com/menu 的餐點）。"),
)


def render_ai_guide() -> str:
    cards = "".join(
        f"""<h2>{n}. {html.escape(title)}</h2>
<p class="prompt" id="ai{n}">{html.escape(text)}</p>
<button type="button" onclick="copyText('ai{n}', this)">複製</button>"""
        for n, (title, text) in enumerate(AI_PROMPTS, 1)
    )
    body = f"""
<p>Muse 這類 AI 助理會記得你說過的事、會主動提醒，也能幫你做表格。拿來管飲食和健康很合適——
只要先跟它說清楚你要什麼。下面 5 段話，複製後把底線 ____ 換成你的情況，貼給它就好。</p>
<div class="box"><b>最簡單的開始</b>：複製這句貼給你的 AI 助理——
<p id="start" style="font-weight:700;margin:8px 0">{html.escape(START_PROMPT)}</p>
<button type="button" onclick="copyText('start', this)">複製</button>
<br>它會讀完網站，看你適不適合、中午的地方能不能外送、一週體驗大概多少錢。</div>
<div class="box"><b>在一日樂食吃飯的時候</b>：餐盒或收據上的 QR code 掃一下，會打開那一餐的營養標示，
按「複製」貼給 AI 助理，它就會照店家的準確數字記，不用自己猜。</div>
{cards}
<h2>想每一餐都幫你算好？</h2>
<p>一日樂食包月會依你的身高體重和目標，排好四週的午餐和晚餐，每餐都標好營養；
包月客人還有私人連結，可以整份交給 AI 助理。<a href="/plan">看包月方案 →</a></p>
<p class="hint">AI 助理的建議只適合一般飲食與生活習慣；有疾病、正在服藥或懷孕，請先問醫師。</p>"""
    return _page("用 AI 助理管健康", body, description="5 段提示詞，讓 Muse 這類 AI 助理幫你記錄飲食、挑外食、做每週回顧")


def register_routes(app, *, csv_path_getter=lambda: "menu.csv", base_url: str = BASE_URL):
    @app.get("/menu", response_class=HTMLResponse, include_in_schema=False)
    def menu_page():
        return HTMLResponse(render_menu(load_items(csv_path_getter())), headers={"Cache-Control": "public, max-age=600"})

    @app.get("/menu.json", include_in_schema=False)
    def menu_json():
        items = [{k: v for k, v in i.items() if k != "kind"} | {"url": f"{base_url}/m/{i['slug']}"}
                 for i in load_items(csv_path_getter())]
        return JSONResponse({
            "source": "一日樂食 Deli Express 南京店", "currency": "TWD",
            "units": {"kcal": "大卡", "protein_g": "公克", "carbs_g": "公克", "fat_g": "公克", "sugar_g": "公克",
                      "sodium_mg": "毫克"},
            "note": DISCLAIMER + "組合餐＝主食（box）＋蛋白質（protein）；單點可加在任何一餐。",
            "items": items,
        }, headers={"Cache-Control": "public, max-age=600"})

    @app.get("/m/{slug}", response_class=HTMLResponse, include_in_schema=False)
    def dish_page(slug: str):
        item = by_slug(slug, csv_path_getter())
        if item is None:
            return HTMLResponse(_page("找不到這道菜", '<p><a href="/menu">看全部菜單</a></p>'), status_code=404)
        return HTMLResponse(render_dish(item, base_url), headers={"Cache-Control": "public, max-age=600"})

    @app.get("/p/{pair}", response_class=HTMLResponse, include_in_schema=False)
    def pair_page(pair: str):
        proteins = PAIR_SLUGS.get(pair)
        if proteins is None:
            return HTMLResponse(_page("找不到這張貼紙", '<p><a href="/menu">看全部菜單</a></p>'), status_code=404)
        return HTMLResponse(render_pair(load_items(csv_path_getter()), proteins, base_url),
                            headers={"Cache-Control": "public, max-age=600"})

    @app.get("/ai", response_class=HTMLResponse, include_in_schema=False)
    def ai_guide():
        return HTMLResponse(render_ai_guide(), headers={"Cache-Control": "public, max-age=600"})
