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

GOOD = {"name": "王小明", "phone": "0912-345-678", "days": "3", "pickup": "一般外送",
        "address": "台北市松山區南京東路四段 1 號", "avoid": "香菜", "note": "", "agree": "1"}


@pytest.fixture(autouse=True)
def _reset_rate():
    wr._rate_hits.clear()
    yield
    wr._rate_hits.clear()


def test_validate_accepts_good_form_and_normalizes_phone():
    data, errors = wr.validate(GOOD)
    assert errors == {}
    assert data["phone"] == "0912345678" and data["days"] == 3


@pytest.mark.parametrize("change, field", [
    ({"name": ""}, "name"), ({"phone": "12345"}, "phone"), ({"days": "4"}, "days"),
    ({"pickup": "空運"}, "pickup"), ({"address": ""}, "address"), ({"agree": ""}, "agree"),
    ({"note": "字" * 301}, "note"),
])
def test_validate_rejects(change, field):
    _, errors = wr.validate({**GOOD, **change})
    assert field in errors


def test_pickup_needs_no_address():
    data, errors = wr.validate({**GOOD, "pickup": "到店自取", "address": "不該存"})
    assert errors == {} and data["address"] == ""


def test_create_and_bind_once(tmp_path):
    db = tmp_path / "t.db"
    with closing(sqlite3.connect(db)) as conn:
        data, _ = wr.validate(GOOD)
        code = wr.create(conn, data, now="2026-12-10 18:00:00")
    assert re.fullmatch(f"[{wr.CODE_ALPHABET}]{{6}}", code)
    with closing(sqlite3.connect(db)) as conn:
        assert wr.bind(conn, code.lower(), "Uaaa", now="t")[0] == "bound"
    with closing(sqlite3.connect(db)) as conn:
        assert wr.bind(conn, code, "Uaaa", now="t")[0] == "already_mine"
        assert wr.bind(conn, code, "Ubbb", now="t")[0] == "taken"
        assert wr.bind(conn, "ZZZZZZ", "Uaaa", now="t")[0] == "not_found"


def test_rate_limit_per_client():
    assert all(wr.allow_request("ip1", now=1000 + i) for i in range(wr.PER_IP_PER_HOUR))
    assert not wr.allow_request("ip1", now=1010)
    assert wr.allow_request("ip2", now=1010)
    assert wr.allow_request("ip1", now=1000 + 3601)


def test_line_bind_reply(tmp_path):
    db = str(tmp_path / "t.db")
    with closing(sqlite3.connect(db)) as conn:
        code = wr.create(conn, wr.validate(GOOD)[0], now="t")
    sent = []
    reply = wr.handle_line_bind(f"預約碼 {code.lower()}", "Uaaa", db_path=db, now="t",
                                form_link_for=lambda uid: f"https://form/{uid}", notify_admin=sent.append)
    assert "https://form/Uaaa" in reply and code in sent[0]
    other = wr.handle_line_bind(f"預約碼：{code}", "Ubbb", db_path=db, now="t",
                                form_link_for=lambda uid: "x", notify_admin=sent.append)
    assert "其他 LINE 帳號" in other and len(sent) == 1
    assert wr.handle_line_bind("你好", "Uaaa", db_path=db, now="t", form_link_for=str, notify_admin=print) is None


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
    assert page.status_code == 200 and 'name="phone"' in page.text and "$3,360～$5,280" in page.text

    bad = client.post("/plan/reserve", data={**GOOD, "phone": "123"})
    assert bad.status_code == 422 and "請填手機號碼" in bad.text and "王小明" in bad.text

    ok = client.post("/plan/reserve", data=GOOD, follow_redirects=False)
    assert ok.status_code == 303
    code = ok.headers["location"].split("code=")[1]
    done = client.get(ok.headers["location"])
    assert code in done.text and quote("預約碼 " + code) in done.text and "$3,360～$5,280" in done.text
    assert "0912345678" not in done.text  # 結果頁不顯示個資
    assert len(notified) == 1 and "0912345678" in notified[0] and "香菜" in notified[0]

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
    offers = data[0]["makesOffer"]
    assert [o["lowPrice"] for o in offers] == [2240, 3360, 5600]
    assert data[1]["@type"] == "FAQPage" and len(data[1]["mainEntity"]) == len(plan_landing.FAQ_ITEMS)
    assert 'href="/plan/reserve"' in html_text and plan_landing.REOPEN_NOTICE in html_text
    later = plan_landing.render_page(
        status={"enabled": False}, meal_low=140, meal_high=220, period_weeks=4,
        fee_tiers=((1000, 30, ""),), store_address="x", today="2027-01-11")
    assert plan_landing.REOPEN_NOTICE not in later
    txt = plan_landing.llms_txt(meal_low=140, meal_high=220, period_weeks=4, store_address="台北",
                                fee_tiers=((1000, 30, ""), (3000, 60, "")))
    assert "/plan/reserve" in txt and "NT$2,240–3,520" in txt and "1 公里內 NT$30" in txt
