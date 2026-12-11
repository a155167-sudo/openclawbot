import json
import re

from fastapi import FastAPI
from fastapi.testclient import TestClient

import menu_pages as mp
import plan_landing


def test_every_item_has_unique_ascii_slug_and_nutrition():
    items = mp.load_items("menu.csv")
    slugs = [i["slug"] for i in items]
    assert len(slugs) == len(set(slugs))
    assert all(re.fullmatch(r"[a-z0-9-]+", s) for s in slugs)
    combos = [i for i in items if i["kind"] == "combo"]
    assert len(combos) == 48
    assert all(i["kcal"] and i["protein_g"] is not None and i["price"] for i in combos)
    assert "冷泡茶" not in [i["name"] for i in items]


def test_slug_examples():
    assert mp.slug_for("雞肉低碳") == "chicken-lowcarb"
    assert mp.slug_for("番牛番茄麵") == "tomato-beef-tomato-pasta"
    assert mp.slug_for("鷹嘴豆青蔬麵") == "chickpea-green-pasta"
    assert mp.slug_for("雞肉") == "add-chicken"


def test_dish_matches_menu_csv_numbers():
    item = mp.by_slug("chicken-lowcarb")
    assert item["name"] == "雞肉低碳" and item["price"] == 185 and item["kcal"] == 379
    prompt = mp.log_prompt(item, "https://x.test")
    assert "一日樂食「雞肉低碳」" in prompt and "379 大卡" in prompt and "不要重新估" in prompt
    assert "https://x.test/m/chicken-lowcarb" in prompt


def test_routes():
    app = FastAPI()
    mp.register_routes(app, base_url="https://x.test")
    c = TestClient(app)
    menu = c.get("/menu")
    assert menu.status_code == 200 and 'href="/m/chicken-lowcarb"' in menu.text and "單點" in menu.text
    data = c.get("/menu.json").json()
    chicken = next(i for i in data["items"] if i["slug"] == "chicken-lowcarb")
    assert chicken["url"] == "https://x.test/m/chicken-lowcarb" and chicken["protein_g"] > 30
    dish = c.get("/m/chicken-lowcarb")
    assert dish.status_code == 200 and "複製" in dish.text and "379" in dish.text
    ld = json.loads(re.search(r'application/ld\+json">(.*?)</script>', dish.text, re.S).group(1))
    assert ld["@type"] == "MenuItem" and ld["nutrition"]["calories"] == "379 kcal"
    assert c.get("/m/nope").status_code == 404
    ai = c.get("/ai")
    assert ai.status_code == 200 and ai.text.count('class="prompt"') == 5 and "不是醫療" in ai.text


def test_landing_links_and_llms():
    page = plan_landing.render_page(status={"enabled": False}, meal_low=140, meal_high=220, period_weeks=4,
                                    fee_tiers=((1000, 30, ""),), store_address="x", today="2026-12-10")
    assert 'href="/menu"' in page and 'href="/ai"' in page
    txt = plan_landing.llms_txt(meal_low=140, meal_high=220, period_weeks=4, store_address="x",
                                fee_tiers=((1000, 30, ""),))
    assert "/menu.json" in txt and "/m/chicken-lowcarb" in txt and "/ai" in txt


def test_pair_page_for_label_qr():
    app = FastAPI()
    mp.register_routes(app, base_url="https://x.test")
    c = TestClient(app)
    for a, b in mp.LABEL_PAIRS:
        assert c.get(f"/p/{mp.pair_slug(a, b)}").status_code == 200
    page = c.get("/p/chicken-pork").text
    assert page.count('class="dish"') == 12 and "雞肉低碳" in page and "豬肉番茄麵" in page
    assert page.count("複製</button>") == 12 and "379 大卡" in page
    assert c.get("/p/chicken-chicken").status_code == 404
