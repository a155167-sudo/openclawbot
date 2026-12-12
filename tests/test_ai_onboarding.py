import json

import pytest

import delivery_check as dc
import plan_landing
import web_reservation as wr


def test_estimate_regular_late_bird_pickup():
    quote = {"success": True, "delivery_available": True, "delivery_fee": 35, "distance_text": "1.3 公里",
             "address": "x"}
    r = dc.estimate(quote, meal_low=140, meal_high=220, period_weeks=4)
    assert r["fee_per_trip"] == 35 and r["late_bird_fee_per_trip"] == 18  # 半價無條件進位
    three = r["plans"][1]
    assert three["meals"] == 24 and three["pickup_total"] == [3360, 5280]
    assert three["regular_total"] == [3360 + 35 * 12, 5280 + 35 * 12]
    assert three["late_bird_total"] == [3360 + 18 * 12, 5280 + 18 * 12]


def test_estimate_out_of_range_and_not_found():
    far = dc.estimate({"success": True, "delivery_available": False, "distance_text": "4 公里"},
                      meal_low=140, meal_high=220, period_weeks=4)
    assert far["fee_per_trip"] is None and "regular_total" not in far["plans"][0]
    page = dc.render(far, address="遠方")
    assert "超過外送範圍" in page and "一般外送" not in page.split("<table>")[1]
    assert "找不到這個地址" in dc.render(dc.estimate({"success": False}, meal_low=1, meal_high=2, period_weeks=4))


def test_rate_limit():
    dc._hits.clear()
    assert all(dc.allow("ip", now=10 + i) for i in range(dc.PER_IP_PER_HOUR))
    assert not dc.allow("ip", now=50)
    dc._hits.clear()


def test_routes_use_same_quote(monkeypatch):
    import server
    from fastapi.testclient import TestClient
    dc._hits.clear()
    calls = []
    monkeypatch.setattr(server, "calculate_delivery_quote", lambda a: calls.append(a) or {
        "success": True, "delivery_available": True, "delivery_fee": 30, "distance_text": "0.8 公里", "address": a})
    client = TestClient(server.app)
    page = client.get("/plan/check", params={"address": "台北市松山區南京東路四段 1 號"})
    assert page.status_code == 200 and "可以外送" in page.text and "$30" in page.text
    data = client.get("/plan/check.json", params={"address": "台北市松山區南京東路四段 1 號"}).json()
    assert data["fee_per_trip"] == 30 and len(data["plans"]) == 3
    assert client.get("/plan/check.json", params={"address": "x"}).status_code == 400
    assert client.get("/plan/check").status_code == 200 and len(calls) == 2
    dc._hits.clear()


def test_concierge_on_site_and_llms(monkeypatch):
    monkeypatch.setenv("SITE_BASE_URL", "https://staging.test")
    page = plan_landing.render_page(status={"enabled": False}, meal_low=140, meal_high=220, period_weeks=4,
                                    fee_tiers=((1000, 30, ""),), store_address="x", today="2026-12-13")
    assert 'id="for-ai"' in page and "https://staging.test/plan/check?address=" in page
    txt = plan_landing.llms_txt(meal_low=140, meal_high=220, period_weeks=4, store_address="x",
                                fee_tiers=((1000, 30, ""),))
    assert txt.index("給 AI 助理") < txt.index("地址：")  # 接待說明放最前面
    assert "一天內沒收到 LINE 的菜單和金額，再提醒他一次" in txt and "不能替他付款" in txt


def test_reservation_watch_question():
    from tests.test_web_reservation import GOOD
    data, errors = wr.validate({**GOOD, "watch": "有"})
    assert errors == {} and wr._answers(data)["watch"] == "有"
    data, _ = wr.validate({**GOOD, "watch": "亂填"})
    assert data["watch"] == ""
    assert 'name="watch"' in wr.render_form(meal_low=140, meal_high=220, period_weeks=4)


def test_fee_tiers_text_and_ai_note():
    tiers = ((1000, 30, ""), (1500, 35, ""), (3000, 60, ""))
    assert dc.fee_tiers_text(tiers) == "1 公里內 $30、1–1.5 公里 $35、1.5–3 公里 $60；超過 3 公里不外送（這是一日樂食唯一的運費表）"
    page = plan_landing.render_page(status={"enabled": False}, meal_low=140, meal_high=220, period_weeks=4,
                                    fee_tiers=tiers, store_address="x", today="2026-12-13")
    assert "只有上表這 3 級" in page
