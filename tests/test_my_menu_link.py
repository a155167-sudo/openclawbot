import json
import re
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

import my_menu_link as mml
import plan_landing


def test_token_issue_lookup_and_rotate(tmp_path):
    db = tmp_path / "t.db"
    with closing(sqlite3.connect(db)) as conn:
        first = mml.issue_token(conn, "Uaaa", now="t1")
        assert mml.lookup_user(conn, first) == "Uaaa"
        second = mml.issue_token(conn, "Uaaa", now="t2")
        assert first != second and len(second) >= 32
        assert mml.lookup_user(conn, first) is None  # 舊連結立刻失效
        assert mml.lookup_user(conn, second) == "Uaaa"
        assert mml.lookup_user(conn, "x" * 100) is None
        raw = conn.execute("SELECT token_hash FROM my_menu_links").fetchone()[0]
        assert second not in raw  # 只存雜湊


DATA = {
    "name": "小明", "generated_at": "2026-12-11 09:00",
    "upcoming": [{"date": "2026-12-11", "label": "12/11（五）", "meals": [
        {"slot": "晚餐", "name": "雞肉低碳", "kcal": 420, "protein_g": 38, "carbs_g": 20, "fat_g": 18}]}],
    "recent": [
        {"date": "2026-12-11", "label": "12/11（五）", "items": [
            {"time": "12:10", "slot": "午餐", "name": "豬肉便當", "kcal": 600, "protein_g": 35, "carbs_g": 70,
             "fat_g": 18, "is_subscription": True},
            {"time": "15:30", "slot": "", "name": "珍奶<半糖>", "kcal": 300, "protein_g": 2, "carbs_g": 55,
             "fat_g": None, "is_subscription": False}]},
        {"date": "2026-12-10", "label": "12/10（四）", "items": []},
    ],
}


def test_payload_totals_and_unknowns():
    payload = mml.build_payload(DATA)
    day = payload["recent_food_log"][0]
    assert day["totals"]["kcal"] == 900 and day["totals"]["protein_g"] == 37
    assert day["totals"]["fat_g"] is None  # 有一筆不知道脂肪，合計就不假裝知道
    assert payload["upcoming_subscription_meals"][0]["totals"]["kcal"] == 420
    assert "weight" not in json.dumps(payload) and "tdee" not in json.dumps(payload).lower()


def test_page_has_prompt_json_and_escapes():
    url = "https://example.com/me/TOKEN"
    page = mml.render_page(mml.build_payload(DATA), page_url=url)
    assert "noindex" in page and "no-referrer" in page
    assert url in page and "不要自己重新估" in page
    assert "珍奶&lt;半糖&gt;" in page and "<半糖>" not in page.split('id="deli-express-food-data">')[0]
    blob = re.search(r'id="deli-express-food-data">(.*?)</script>', page, re.S).group(1)
    assert json.loads(blob)["customer"] == "小明"
    assert "這天沒有紀錄" in page and '<span class="tag">包月</span>' in page


def test_landing_guide_and_llms_mention_link():
    page = plan_landing.render_page(status={"enabled": False}, meal_low=140, meal_high=220, period_weeks=4,
                                    fee_tiers=((1000, 30, ""),), store_address="x", today="2026-12-10")
    assert "我的菜單連結" in page
    txt = plan_landing.llms_txt(meal_low=140, meal_high=220, period_weeks=4, store_address="x",
                                fee_tiers=((1000, 30, ""),))
    assert "/me/" in txt and ".json" in txt


# ---- server 整合：只讀、篩選與今日總覽一致、權限 ----

@pytest.fixture()
def srv(tmp_path, monkeypatch):
    import server
    db = tmp_path / "s.db"
    monkeypatch.setattr(server, "DB_PATH", str(db))
    monkeypatch.setattr(server, "PUBLIC_BASE_URL", "https://example.com")
    server._MY_MENU_CACHE.clear()
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE health_profile (user_id TEXT PRIMARY KEY, name TEXT, sheet_name TEXT, tdee REAL, protein REAL)")
        conn.execute("INSERT INTO health_profile VALUES ('Uaaa', '小明', '', 1800, 110)")
        conn.commit()
    return server


def test_routes_require_valid_token(srv):
    from fastapi import HTTPException
    url = srv.issue_my_menu_link("Uaaa")
    token = url.rsplit("/", 1)[1]
    assert url.startswith("https://example.com/me/")
    page = srv.my_menu_page(token)
    assert page.headers["cache-control"] == "no-store" and "小明" in page.body.decode()
    data = json.loads(srv.my_menu_json(token).body)
    assert data["customer"] == "小明" and len(data["recent_food_log"]) == 7
    assert data["daily_target"] == {"kcal": 1800.0, "protein_g": 110.0}
    with pytest.raises(HTTPException):
        srv.my_menu_page("not-a-real-token")


def test_upcoming_reads_sheet_without_writing(srv, monkeypatch):
    from datetime import date
    rows = [
        {"日期": "2026/12/10", "午餐": "雞肉便當", "晚餐": "豬肉低碳", "午餐熱量": "500", "午餐蛋白": "40"},
        {"日期": "2026/12/11", "午餐": "雞肉便當", "晚餐": "豬肉低碳", "午餐熱量": "500", "午餐蛋白": "40"},
        {"日期": "2026/12/12", "午餐安排": "雞肉便當 ($160)", "晚餐安排": "豬肉低碳 ($185)"},
    ]

    class Book:
        def worksheet(self, title):
            assert title == "小明_aaaa"
            return object()

    monkeypatch.setattr(srv, "gc", SimpleNamespace(open_by_key=lambda _k: Book()))
    monkeypatch.setattr(srv, "get_user_sheet_rows", lambda _ws: rows)
    monkeypatch.setattr(srv, "MAIN_DISHES", [
        {"name": "雞肉便當", "cal": 480, "pro": 38, "carbs": 55, "fat": 12},
        {"name": "豬肉低碳", "cal": 400, "pro": 35, "carbs": 15, "fat": 20},
    ])
    with closing(sqlite3.connect(srv.DB_PATH)) as conn:
        conn.execute("CREATE TABLE planned_meal_checks (user_id TEXT, meal_date TEXT, meal_slot TEXT)")
        conn.execute("INSERT INTO planned_meal_checks VALUES ('Uaaa', '2026-12-11', '午餐')")
        conn.commit()
        days = srv._my_menu_upcoming(conn, "Uaaa", "小明_aaaa", date(2026, 12, 11))
    assert [d["date"] for d in days] == ["2026-12-11", "2026-12-12"]
    assert [m["slot"] for m in days[0]["meals"]] == ["晚餐"]  # 今天午餐已吃，不再列
    lunch = days[1]["meals"][0]
    assert lunch["name"] == "雞肉便當"  # 分頁上的價格不帶進來
    assert lunch["kcal"] == 480 and lunch["carbs_g"] == 55  # 分頁沒寫熱量就用菜單
    assert days[1]["meals"][1]["fat_g"] == 20


def test_prompt_and_page_show_json_url():
    url = "https://example.com/me/TOKEN"
    page = mml.render_page(mml.build_payload(DATA), page_url=url)
    assert f"{url}.json" in mml.muse_prompt(url)
    assert f'href="{url}.json"' in page  # 看得到、點得到，不只藏在原始碼


def test_subscription_log_gets_carbs_fat_from_menu(srv, monkeypatch):
    from datetime import date
    row = tuple([None] * 26)
    monkeypatch.setattr(srv, "_daily_food_rows", lambda conn, uid, d: [row] if d == "2026-12-09" else [])
    monkeypatch.setattr(srv, "_ledger_item_from_row", lambda conn, r: {
        "product_name": "鷹嘴豆低碳", "consumed_at": "2026-12-09T04:10:00", "meal_slot": "午餐",
        "nutrition": {"calories_kcal": 367, "protein_g": 24.3}, "subscription_meal_id": "d1:午餐",
        "is_nutrition_countable": True, "is_meal_photo_origin": False})
    monkeypatch.setattr(srv, "MAIN_DISHES", [{"name": "鷹嘴豆低碳", "cal": 367, "pro": 24.3, "carbs": 30, "fat": 14}])
    with closing(sqlite3.connect(srv.DB_PATH)) as conn:
        days = srv._my_menu_recent(conn, "Uaaa", date(2026, 12, 10))
    item = next(d for d in days if d["date"] == "2026-12-09")["items"][0]
    assert item["carbs_g"] == 30 and item["fat_g"] == 14 and item["time"] == "12:10" and item["is_subscription"]


def test_access_log_hides_token():
    import logging
    import server
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                               ("1.2.3.4", "GET", "/me/SECRETtoken_-1", "1.1", 200), None)
    server._RedactMyMenuToken().filter(record)
    assert "SECRET" not in record.getMessage() and "/me/***" in record.getMessage()
