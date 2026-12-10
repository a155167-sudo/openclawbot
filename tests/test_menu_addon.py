import json
import re
import sqlite3
from contextlib import closing
from datetime import date, datetime

import pytest

import menu_addon as ma
import my_menu_link as mml

DISHES = [
    {"name": "雞肉", "cal": 176.2, "pro": 24.8, "carbs": 0.0, "fat": 7.88, "price": 55},
    {"name": "豆腐", "cal": 136.3, "pro": 13.8, "carbs": 8.6, "fat": 6.4, "price": 35},
    {"name": "冷泡茶", "cal": 2, "pro": 0, "carbs": 153.6, "fat": 4.8, "price": 40},
    {"name": "雞肉便當", "cal": 605, "pro": 43.2, "carbs": 77, "fat": 14, "price": 160},
]


def test_cutoff_and_eligible_dates():
    up = ["2026-12-14", "2026-12-16"]
    assert ma.eligible_dates(up, datetime(2026, 12, 13, 20, 59), 21) == [date(2026, 12, 14), date(2026, 12, 16)]
    assert ma.eligible_dates(up, datetime(2026, 12, 13, 21, 0), 21) == [date(2026, 12, 16)]


def test_menu_only_single_items():
    names = [m["item"] for m in ma.addon_menu(DISHES)]
    assert names == ["雞肉", "豆腐"]  # 便當、冷泡茶不在加點清單


def test_create_cancel_settle(tmp_path):
    db = tmp_path / "t.db"
    item = ma.addon_menu(DISHES)[0]
    with closing(sqlite3.connect(db)) as conn:
        a = ma.create(conn, user_id="Uaaa", service_date=date(2026, 12, 14), item=item, qty=2,
                      now=datetime(2026, 12, 12, 9))
        b = ma.create(conn, user_id="Uaaa", service_date=date(2026, 12, 16), item=item, qty=1,
                      now=datetime(2026, 12, 12, 9))
        assert ma.cancel(conn, user_id="Ubbb", addon_id=a, now=datetime(2026, 12, 12, 10), cutoff_hour=21)[0] == "not_found"
        assert ma.cancel(conn, user_id="Uaaa", addon_id=a, now=datetime(2026, 12, 13, 21, 1), cutoff_hour=21)[0] == "too_late"
        assert ma.cancel(conn, user_id="Uaaa", addon_id=b, now=datetime(2026, 12, 12, 10), cutoff_hour=21)[0] == "cancelled"
        assert ma.cancel(conn, user_id="Uaaa", addon_id=b, now=datetime(2026, 12, 12, 10), cutoff_hour=21)[0] == "already"
        assert [o["id"] for o in ma.list_for_user(conn, "Uaaa", date(2026, 12, 12))] == [a]
        listing = ma.list_for_date(conn, date(2026, 12, 14), lambda uid: "小明")
        assert f"#{a} 小明：雞肉 ×2" in listing and "備料合計：雞肉×2" in listing
        assert "$110" in ma.unbilled_text(conn, lambda uid: "小明")
        assert ma.settle(conn, "Uaaa", datetime(2026, 12, 20)) == (1, 110)
        assert "沒有未結清" in ma.unbilled_text(conn, lambda uid: "小明")


def test_daily_limit(tmp_path):
    item = ma.addon_menu(DISHES)[0]
    with closing(sqlite3.connect(tmp_path / "t.db")) as conn:
        for _ in range(ma.MAX_PER_DAY_PER_USER):
            ma.create(conn, user_id="U", service_date=date(2026, 12, 14), item=item, qty=1, now=datetime(2026, 12, 12, 9))
        with pytest.raises(ValueError):
            ma.create(conn, user_id="U", service_date=date(2026, 12, 14), item=item, qty=1, now=datetime(2026, 12, 12, 9))


def test_payload_and_page_have_targets_and_form():
    data = {
        "name": "小明", "generated_at": "x", "target": {"kcal": 1800, "protein_g": 110},
        "upcoming": [{"date": "2026-12-14", "label": "12/14（一）", "meals": []}],
        "recent": [{"date": "2026-12-12", "label": "12/12", "items": [
            {"name": "雞肉便當", "kcal": 605, "protein_g": 43.2, "carbs_g": 77, "fat_g": 14}]}],
        "addon": {"cutoff_hour": 21, "dates": ["2026-12-14"], "menu": ma.addon_menu(DISHES),
                  "orders": [{"id": 3, "date": "2026-12-14", "item": "雞肉", "qty": 1, "amount": 55}]},
    }
    url = "https://example.com/me/T"
    payload = mml.build_payload(data, page_url=url)
    assert payload["daily_target"]["protein_g"] == 110
    assert payload["today"]["protein_g_remaining"] == pytest.approx(66.8)
    assert payload["addon"]["order_url"] == url + "/addon" and payload["addon"]["dates"] == ["2026-12-14"]
    page = mml.render_page(payload, page_url=url)
    assert f'action="{url}/addon"' in page and 'name="item"' in page and "還差" in page and "#3" in page
    assert "晚上 9 點前" in mml.muse_prompt(url) and "我沒同意不要下單" in mml.muse_prompt(url)


@pytest.fixture()
def srv(tmp_path, monkeypatch):
    import server
    db = tmp_path / "s.db"
    monkeypatch.setattr(server, "DB_PATH", str(db))
    monkeypatch.setattr(server, "PUBLIC_BASE_URL", "https://example.com")
    monkeypatch.setattr(server, "MAIN_DISHES", DISHES)
    monkeypatch.setattr(server, "tw_now", lambda: datetime(2026, 12, 12, 10, 0))
    monkeypatch.setattr(server, "tw_today", lambda: date(2026, 12, 12))
    monkeypatch.setattr(server, "collect_my_menu_data", lambda uid: {
        "name": "小明", "generated_at": "x", "target": {"kcal": 1800, "protein_g": 110},
        "upcoming": [{"date": "2026-12-14", "label": "", "meals": []}], "recent": []})
    pushes, admin = [], []
    monkeypatch.setattr(server.line_bot_api, "push_message", lambda uid, msg: pushes.append((uid, msg.text)))
    monkeypatch.setattr(server, "_notify_admin_text", admin.append)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE health_profile (user_id TEXT PRIMARY KEY, name TEXT)")
        conn.execute("INSERT INTO health_profile VALUES ('Uaaa','小明')")
        conn.commit()
    return server, pushes, admin


def test_place_addon_validates_and_notifies(srv):
    server, pushes, admin = srv
    assert server.place_menu_addon("Uaaa", date_text="2026-12-13", item_name="雞肉", qty_text="1")[0] is False
    assert server.place_menu_addon("Uaaa", date_text="2026-12-14", item_name="雞肉便當", qty_text="1")[0] is False
    assert server.place_menu_addon("Uaaa", date_text="2026-12-14", item_name="雞肉", qty_text="9")[0] is False
    ok, text = server.place_menu_addon("Uaaa", date_text="2026-12-14", item_name="雞肉", qty_text="2")
    assert ok and "$110" in text and "取消加點" in text
    assert pushes[0][0] == "Uaaa" and "小明" in admin[0]
    addon_id = int(re.search(r"#(\d+)", text).group(1))
    assert "已取消" in server.cancel_menu_addon_text("Uaaa", addon_id)
    assert "取消加點" in admin[-1]


def test_addon_route_and_digest(srv, monkeypatch):
    server, pushes, admin = srv
    with closing(sqlite3.connect(server.DB_PATH)) as conn:
        token = mml.issue_token(conn, "Uaaa", now="t")

    class Req:
        async def form(self):
            return {"date": "2026-12-14", "item": "豆腐", "qty": "1"}

    import asyncio
    resp = asyncio.run(server.my_menu_addon(token, Req()))
    assert resp.status_code == 200 and "已加點" in resp.body.decode()
    monkeypatch.setattr(server, "tw_today", lambda: date(2026, 12, 13))
    server.send_menu_addon_digest()
    assert "12/14 加點" in admin[-1] and "豆腐 ×1" in admin[-1]
    data = json.loads(server.my_menu_json(token).body)
    assert data["addon"]["my_orders"][0]["item"] == "豆腐"


def test_admin_commands_registered():
    import server
    assert server.is_admin_only_command("#加點清單") and server.is_admin_only_command("#加點帳")
    assert server.is_admin_only_command("#加點結清 Uaaa") and server.is_admin_only_command("#加點清單 12/14")
