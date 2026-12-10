import json
import re
import sqlite3
from contextlib import closing
from urllib.parse import quote

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import plan_landing
import web_reservation as wr

GOOD = {
    "name": "王小明", "phone": "0912-345-678", "gender": "男", "age": "35", "height": "175", "weight": "80",
    "activity": "輕度（每週運動 1–3 天）", "goal": "減脂", "days": ["週一", "週三", "週五"],
    "pickup": "一般外送", "address": "台北市松山區南京東路四段 1 號", "staple": ["都不挑食"],
    "protein": ["雞肉", "豬肉"], "avoid": "香菜", "picks": "雞肉低碳、豬肉便當", "note": "", "agree": "1",
}


@pytest.fixture(autouse=True)
def _reset_rate():
    wr._rate_hits.clear()
    yield
    wr._rate_hits.clear()


def test_validate_accepts_good_form():
    data, errors = wr.validate(GOOD)
    assert errors == {}
    assert data["phone"] == "0912345678" and data["days"] == ["週一", "週三", "週五"]
    assert data["pick_list"] == ["雞肉低碳", "豬肉便當"] and data["weight"] == 80


@pytest.mark.parametrize("change, field", [
    ({"name": ""}, "name"), ({"phone": "12345"}, "phone"), ({"gender": ""}, "gender"),
    ({"age": "abc"}, "age"), ({"height": "1.75"}, "height"), ({"weight": "500"}, "weight"),
    ({"activity": "很多"}, "activity"), ({"goal": ""}, "goal"), ({"days": []}, "days"),
    ({"days": ["週一", "週六"]}, "days"), ({"pickup": "空運"}, "pickup"), ({"address": ""}, "address"),
    ({"staple": []}, "staple"), ({"protein": []}, "protein"), ({"picks": "雞肉披薩"}, "picks"),
    ({"agree": ""}, "agree"), ({"note": "字" * 301}, "note"),
])
def test_validate_rejects(change, field):
    _, errors = wr.validate({**GOOD, **change})
    assert field in errors


def test_pickup_allows_saturday_and_drops_address():
    data, errors = wr.validate({**GOOD, "pickup": "到店自取", "days": ["週六"], "address": "不該存"})
    assert errors == {} and data["address"] == ""


def test_payload_matches_line_form_titles():
    data, _ = wr.validate(GOOD)
    payload = wr.to_form_payload(wr._answers(data), "U" + "a" * 32)
    assert payload[wr.UID_FORM_TITLE] == "U" + "a" * 32
    assert payload["本期取餐方式"] == "外送" and payload["本期外送地址"].startswith("台北市")
    assert payload["第四週想取餐的日期"] == ["週一", "週三", "週五"]
    assert payload["想固定吃的餐點（選填，可複選）"] == ["雞肉低碳", "豬肉便當"]
    assert payload["身高"] == "175" and payload["目標"] == "減脂"


def _make(db, form=GOOD, now="2026-12-10 18:00:00"):
    with closing(sqlite3.connect(db)) as conn:
        return wr.create(conn, wr.validate(form)[0], now=now)


def test_create_and_bind_once(tmp_path):
    db = tmp_path / "t.db"
    code = _make(db)
    assert re.fullmatch(f"[{wr.CODE_ALPHABET}]{{6}}", code)
    with closing(sqlite3.connect(db)) as conn:
        assert wr.bind(conn, code.lower(), "Uaaa", now="t")[0] == "bound"
    with closing(sqlite3.connect(db)) as conn:
        assert wr.bind(conn, code, "Uaaa", now="t")[0] == "already_mine"
        assert wr.bind(conn, code, "Ubbb", now="t")[0] == "taken"
        assert wr.bind(conn, "ZZZZZZ", "Uaaa", now="t")[0] == "not_found"


def test_unbound_answers_purged_after_14_days(tmp_path):
    db = tmp_path / "t.db"
    old = _make(db, now="2026-11-01 10:00:00")
    _make(db, now="2026-11-20 10:00:00")
    with closing(sqlite3.connect(db)) as conn:
        row = conn.execute("SELECT answers_json, phone FROM web_reservations WHERE code=?", (old,)).fetchone()
    assert row == ("", "0912345678")


def test_rate_limit_per_client():
    assert all(wr.allow_request("ip1", now=1000 + i) for i in range(wr.PER_IP_PER_HOUR))
    assert not wr.allow_request("ip1", now=1010)
    assert wr.allow_request("ip2", now=1010)
    assert wr.allow_request("ip1", now=1000 + 3601)


def test_line_bind_starts_order_once(tmp_path):
    db = str(tmp_path / "t.db")
    code = _make(db)
    sent, started = [], []
    kw = dict(db_path=db, now="t", form_link_for=lambda uid: f"https://form/{uid}", notify_admin=sent.append,
              start_order=lambda res, payload: started.append(payload))
    reply = wr.handle_line_bind(f"預約碼 {code.lower()}", "Uaaa", **kw)
    assert "排餐、算金額" in reply and "https://form" not in reply
    assert len(started) == 1 and started[0][wr.UID_FORM_TITLE] == "Uaaa"
    again = wr.handle_line_bind(f"預約碼：{code}", "Uaaa", **kw)
    assert "正在處理" in again and len(started) == 1
    wr.record_result(db, code, status="pending", order_id=12)
    assert "#12" in wr.handle_line_bind(f"預約碼 {code}", "Uaaa", **kw)
    assert "其他 LINE 帳號" in wr.handle_line_bind(f"預約碼 {code}", "Ubbb", **kw)
    assert wr.handle_line_bind("你好", "Uaaa", **kw) is None


def test_old_reservation_without_answers_gets_form_link(tmp_path):
    db = str(tmp_path / "t.db")
    code = _make(db)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("UPDATE web_reservations SET answers_json=''")
        conn.commit()
    started = []
    reply = wr.handle_line_bind(f"預約碼 {code}", "Uaaa", db_path=db, now="t",
                                form_link_for=lambda uid: f"https://form/{uid}", notify_admin=lambda _t: None,
                                start_order=lambda *a: started.append(a))
    assert "https://form/Uaaa" in reply and started == []


def _app(tmp_path, notified):
    app = FastAPI()
    db = str(tmp_path / "t.db")
    ctx = {"meal_low": 140, "meal_high": 220, "period_weeks": 4}
    wr.register_routes(app, db_path_getter=lambda: db, page_context=lambda: ctx, oa_id="@a25080337",
                       friend_url="https://line.me/R/ti/p/@a25080337", notify_admin=notified.append,
                       now_text=lambda: "2026-12-10 18:00:00")
    return TestClient(app), db


def test_routes_full_flow(tmp_path):
    notified = []
    client, db = _app(tmp_path, notified)
    page = client.get("/plan/reserve")
    assert page.status_code == 200 and 'name="weight"' in page.text and "每週 3 天約 $3,360～$5,280" in page.text

    bad = client.post("/plan/reserve", data={**GOOD, "phone": "123"})
    assert bad.status_code == 422 and "請填手機號碼" in bad.text and "王小明" in bad.text
    assert 'value="週三" checked' in bad.text  # 複選的答案會留著

    ok = client.post("/plan/reserve", data=GOOD, follow_redirects=False)
    assert ok.status_code == 303
    code = ok.headers["location"].split("code=")[1]
    done = client.get(ok.headers["location"])
    assert code in done.text and quote("預約碼 " + code) in done.text
    assert "週一、週三、週五" in done.text and "$3,360～$5,280" in done.text
    assert "0912345678" not in done.text
    assert len(notified) == 1 and "0912345678" in notified[0] and "雞肉低碳" in notified[0]
    assert "體重" not in notified[0]  # 管理員通知不放身高體重

    assert client.get("/plan/reserve/done?code=ZZZZZZ", follow_redirects=False).status_code == 303


def test_honeypot_and_rate_limit(tmp_path):
    notified = []
    client, db = _app(tmp_path, notified)
    assert client.post("/plan/reserve", data={**GOOD, "website": "spam"}, follow_redirects=False).status_code == 303
    for _ in range(wr.PER_IP_PER_HOUR):
        client.post("/plan/reserve", data=GOOD, follow_redirects=False)
    assert client.post("/plan/reserve", data=GOOD).status_code == 429
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM web_reservations").fetchone()[0] == wr.PER_IP_PER_HOUR
    assert len(notified) == wr.PER_IP_PER_HOUR


def test_landing_has_structured_data_llms_and_links():
    html_text = plan_landing.render_page(
        status={"enabled": False}, meal_low=140, meal_high=220, period_weeks=4,
        fee_tiers=((1000, 30, ""), (3000, 60, "")), store_address="台北市松山區", today="2026-12-10")
    blob = re.search(r'<script type="application/ld\+json">(.*?)</script>', html_text, re.S).group(1)
    data = json.loads(blob)
    assert [o["lowPrice"] for o in data[0]["makesOffer"]] == [2240, 3360, 5600]
    assert data[1]["@type"] == "FAQPage" and len(data[1]["mainEntity"]) == len(plan_landing.FAQ_ITEMS)
    assert 'href="/plan/reserve"' in html_text and plan_landing.REOPEN_NOTICE in html_text
    later = plan_landing.render_page(
        status={"enabled": False}, meal_low=140, meal_high=220, period_weeks=4,
        fee_tiers=((1000, 30, ""),), store_address="x", today="2027-01-11")
    assert plan_landing.REOPEN_NOTICE not in later
    txt = plan_landing.llms_txt(meal_low=140, meal_high=220, period_weeks=4, store_address="台北",
                                fee_tiers=((1000, 30, ""), (3000, 60, "")))
    assert "/plan/reserve" in txt and "NT$2,240–3,520" in txt and "身高" in txt and "不用再填表" in txt


def _bound_reservation(db_path, form, uid):
    with closing(sqlite3.connect(db_path)) as conn:
        code = wr.create(conn, wr.validate(form)[0], now="2026-12-10 18:00:00")
        conn.execute("UPDATE web_reservations SET bound_uid=? WHERE code=?", (uid, code))
        conn.commit()
        cur = conn.execute("SELECT * FROM web_reservations WHERE code=?", (code,))
        reservation = dict(zip([d[0] for d in cur.description], cur.fetchone()))
    return reservation, wr.to_form_payload(json.loads(reservation["answers_json"]), uid)


def test_web_reservation_creates_same_pending_order_as_line_form(tmp_path, monkeypatch):
    """網頁答案 → 綁定 LINE → 用包月表單同一支程式建立待確認訂單。"""
    import server
    from tests.test_subscription_form_uid_handler import VALID_UID, _install_isolated_form_dependencies

    db_path, pushes = _install_isolated_form_dependencies(tmp_path, monkeypatch)
    monkeypatch.setattr(server, "_notify_admin_text", lambda _t: None)
    form = {**GOOD, "pickup": "到店自取", "address": "", "days": ["週一", "週三"], "picks": "", "avoid": ""}
    reservation, payload = _bound_reservation(db_path, form, VALID_UID)
    server._run_web_reservation_order(reservation, payload)  # 測試裡同步跑，不開背景執行緒

    with closing(sqlite3.connect(db_path)) as conn:
        order = conn.execute("SELECT id, user_id, form_payload_json FROM subscription_orders").fetchone()
        res = conn.execute("SELECT status, order_id FROM web_reservations").fetchone()
    assert order[1] == VALID_UID and res == ("pending", order[0])
    snapshot = json.loads(order[2])
    assert snapshot["name"] == "王小明" and snapshot["weight"] == 80 and snapshot["height"] == 175
    assert len(snapshot["master_api_rows"]) == 8  # 每週 2 天 × 4 週
    assert any("包月資料已收到" in text for uid, text in pushes if uid == VALID_UID)


def test_web_reservation_failure_tells_customer_and_admin(tmp_path, monkeypatch):
    import server
    from tests.test_subscription_form_uid_handler import VALID_UID, _install_isolated_form_dependencies

    db_path, pushes = _install_isolated_form_dependencies(tmp_path, monkeypatch)
    admin = []
    monkeypatch.setattr(server, "_notify_admin_text", admin.append)
    form = {**GOOD, "pickup": "到店自取", "address": "", "avoid": "雞、豬", "picks": ""}
    reservation, payload = _bound_reservation(db_path, form, VALID_UID)
    server._run_web_reservation_order(reservation, payload)
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT status FROM web_reservations").fetchone()[0] == "failed"
        assert conn.execute("SELECT COUNT(*) FROM subscription_orders").fetchone()[0] == 0
    assert any("找客服" in text for uid, text in pushes if uid == VALID_UID)
    assert any(reservation["code"] in text for text in admin)
