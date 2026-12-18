"""網頁預約當下的確切報價：用預約碼當排餐種子，試排和正式建單排到一樣的菜、一樣的金額。"""
import sqlite3
from contextlib import closing

from fastapi import FastAPI
from fastapi.testclient import TestClient

import server
import web_reservation as wr
from tests.test_subscription_form_uid_handler import ACTUAL_UID_TITLE, VALID_UID, _dish


def _setup(tmp_path, monkeypatch):
    db_file = str(tmp_path / "q.db")
    monkeypatch.setattr(server, "DB_PATH", db_file)
    server.init_db()
    monkeypatch.setattr(server, "FORM_WEBHOOK_SECRET", "s")
    monkeypatch.setattr(server, "gc", None)
    dishes = [_dish(n + "甲" * 180, p) for n, p in (("雞肉便當", 160), ("豬肉低碳", 190), ("雞肉食蔬", 175),
                                                     ("牛肉沙拉", 220), ("雞肉番茄麵", 185), ("豬肉便當", 170))]
    monkeypatch.setattr(server, "MAIN_DISHES", dishes)
    monkeypatch.setattr(server, "get_line_display_name_safe", lambda _uid: "測試")
    monkeypatch.setattr(server.line_bot_api, "push_message", lambda *a, **k: None)
    monkeypatch.delenv("FIRST_BATCH_TRIAL_ENABLED", raising=False)
    return db_file


def _payload(uid):
    p = {ACTUAL_UID_TITLE: uid, "您的稱呼 (姓名或暱稱)": "王", "本期取餐方式": "自取",
         "您的主食選擇（可複選）": ["都不挑食"], "您最喜歡的蛋白質是？（可複選）": ["雞肉", "豬肉", "牛肉"]}
    for week in ("第一", "第二", "第三", "第四"):
        p[f"{week}週想取餐的日期"] = ["週一", "週三", "週五"]
    return p


def test_preview_matches_real_order_and_writes_nothing(tmp_path, monkeypatch):
    db_file = _setup(tmp_path, monkeypatch)
    quotes = {seed: server.preview_web_reservation_quote({**_payload("PREVIEW"), server.PLAN_SEED_KEY: seed}, "到店自取")
              for seed in ("ABC234", "XYZ789")}
    q = quotes["ABC234"]
    assert q["status"] == "quoted" and q["meals"] == 24 and q["delivery_total"] == 0
    assert q["total"] == q["meal_total"] == sum(m["lunch_price"] + m["dinner_price"] for m in q["menu"])
    # 同一個種子再試一次，一模一樣
    again = server.preview_web_reservation_quote({**_payload("PREVIEW"), server.PLAN_SEED_KEY: "ABC234"}, "到店自取")
    assert again == q
    with closing(sqlite3.connect(db_file)) as c:
        assert c.execute("SELECT COUNT(*) FROM subscription_orders").fetchone()[0] == 0
    # 正式建單（同一個種子）金額相同
    with TestClient(server.app, base_url="https://testserver") as client:
        r = client.post("/form-data", json={**_payload(VALID_UID), server.PLAN_SEED_KEY: "ABC234"},
                        headers={"X-Webhook-Secret": "s"})
        assert r.status_code == 200, r.text
        oid = r.json()["order_id"]
    with closing(sqlite3.connect(db_file)) as c:
        snap = c.execute("SELECT form_payload_json FROM subscription_orders WHERE id=?", (oid,)).fetchone()[0]
    import json
    assert int(json.loads(snap)["total_with_delivery"]) == q["total"]


def test_preview_delivery_fee_and_late_bird(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(server, "calculate_delivery_quote", lambda addr: {
        "success": True, "delivery_available": True, "delivery_fee": 35, "distance_text": "1.2 公里", "address": addr})
    p = {**_payload("PREVIEW"), "本期取餐方式": "外送", "本期外送地址": "台北市松山區南京東路四段1號",
         server.PLAN_SEED_KEY: "ABC234"}
    reg = server.preview_web_reservation_quote(p, "一般外送")
    late = server.preview_web_reservation_quote(p, "晚鳥外送")
    assert reg["fee_per_trip"] == 35 and reg["trips"] == 12 and reg["delivery_total"] == 420
    assert late["fee_per_trip"] == 18 and late["total"] == late["meal_total"] + 18 * 12
    assert reg["meal_total"] == late["meal_total"]
    lines = wr.quote_lines(reg)
    assert "運費 $35 × 12 趟 = $420（1.2 公里）" in lines and lines[-1].startswith("合計 $")


def test_done_page_and_json_show_quote(tmp_path):
    db = str(tmp_path / "w.db")
    app = FastAPI()
    seen = []
    quote = {"status": "quoted", "meals": 6, "meal_total": 1050, "delivery": False, "delivery_ok": True,
             "delivery_available": True, "distance_text": "", "fee_per_trip": 0, "trips": 0, "delivery_total": 0,
             "total": 1050, "first_batch_discount": 0, "start_date": "2027-01-04", "menu": []}

    def exact(payload, pickup, code):
        seen.append((payload[wr.UID_FORM_TITLE], pickup, code))
        return quote
    notices = []
    wr.register_routes(app, db_path_getter=lambda: db,
                       page_context=lambda: {"meal_low": 140, "meal_high": 220, "period_weeks": 4},
                       oa_id="@x", friend_url="https://f", notify_admin=notices.append,
                       now_text=lambda: "2026-12-20 10:00:00", exact_quote=exact)
    c = TestClient(app)
    data = {"name": "王", "phone": "0912345678", "gender": "男", "age": "30", "height": "175", "weight": "70",
            "activity": wr.ACTIVITIES[1], "goal": wr.GOALS[0], "days": ["週一", "週三", "週五"], "pickup": "到店自取",
            "staple": ["都不挑食"], "protein": ["雞肉"], "agree": "1", "plan": "一週體驗"}
    r = c.post("/plan/reserve", data=data, follow_redirects=False)
    code = r.headers["location"].split("code=")[1]
    assert seen == [("PREVIEW", "到店自取", code)] and "合計 $1,050" in notices[-1]
    page = c.get("/plan/reserve/done", params={"code": code}).text
    assert "合計 $1,050" in page and "開始日：1/4（週一）" in page
    j = c.get("/plan/reserve/done.json", params={"code": code}).json()
    assert j["quote"]["total"] == 1050 and j["plan"] == "一週體驗" and "王" not in str(j) and "0912" not in str(j)
    assert c.get("/plan/reserve/done.json", params={"code": "ZZZZZZ"}).status_code == 404
