import sqlite3
from contextlib import closing

from fastapi import FastAPI
from fastapi.testclient import TestClient

import plan_landing
import server
import traffic_source as ts
import web_reservation as wr


def test_clean_and_command():
    assert ts.clean("IG") == "ig" and ts.clean("line_1225") == "line_1225"
    assert ts.clean("<script>") == "" and ts.clean("x" * 30) == "" and ts.clean(None) == ""
    assert ts.COMMAND_RE.match("#預約來源") and ts.COMMAND_RE.match("#預約來源 7").group(1) == "7"
    assert server.is_admin_only_command("#預約來源") and server.is_admin_only_command("#預約來源 7")


def test_visits_reservations_and_report(tmp_path):
    db = str(tmp_path / "t.db")
    app = FastAPI()
    ctx = {"meal_low": 140, "meal_high": 220, "period_weeks": 4, "store_address": "x",
           "fee_tiers": ((1000, 30, ""),)}
    plan_landing.register_plan_landing_routes(app, db_path_getter=lambda: db, page_context=lambda: ctx)
    notices = []
    wr.register_routes(app, db_path_getter=lambda: db,
                       page_context=lambda: {"meal_low": 140, "meal_high": 220, "period_weeks": 4},
                       oa_id="@x", friend_url="https://f", notify_admin=notices.append,
                       now_text=lambda: "2026-12-20 10:00:00")
    c = TestClient(app)
    page = c.get("/plan", params={"src": "ig"}).text
    assert "URLSearchParams" in page
    c.get("/plan", params={"src": "ig"}); c.get("/", params={"src": "line"}); c.get("/plan", params={"src": "壞"})
    form = c.get("/plan/reserve", params={"src": "ig"}).text
    assert 'name="src" value="ig"' in form
    data = {"name": "王", "phone": "0912345678", "gender": "男", "age": "30", "height": "175", "weight": "70",
            "activity": wr.ACTIVITIES[1], "goal": wr.GOALS[0], "days": ["週一"], "pickup": "到店自取",
            "staple": ["都不挑食"], "protein": ["雞肉"], "agree": "1", "src": "ig"}
    r = c.post("/plan/reserve", data=data, follow_redirects=False)
    assert r.status_code == 303 and "來源：ig" in notices[-1]
    c.post("/plan/reserve", data={**data, "src": ""}, follow_redirects=False)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("UPDATE web_reservations SET bound_uid='U1', order_id=3 WHERE src='ig'")
        conn.commit()
        text = ts.report(conn, since_day="2026-01-01", days=30)
    assert "【ig】" in text and "看介紹頁 2 次、打開預約表 1 次" in text
    assert "網頁預約 1 筆、傳碼到 LINE 1 筆、建立訂單 1 筆" in text
    assert "【line】" in text and "【（沒帶來源）】" in text and "壞" not in text


def test_report_empty(tmp_path):
    with closing(sqlite3.connect(str(tmp_path / "e.db"))) as conn:
        assert "還沒有" in ts.report(conn, since_day="2026-01-01", days=30)
