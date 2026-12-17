"""一週體驗：原價、每人一次、不佔首批名額、不送三日分析；之後訂四週仍有首批與分析。"""
import sqlite3
from contextlib import closing

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import first_batch_trial as fbt
import plan_landing
import server
import web_reservation as wr
from tests.test_first_batch_trial import _snapshot, db  # noqa: F401  (fixture)


def _trial(uid):
    return {**_snapshot(uid), "plan_kind": "trial"}


def _row(path, oid):
    with closing(sqlite3.connect(path)) as c:
        return c.execute("SELECT plan_kind, first_batch, first_batch_discount FROM subscription_orders WHERE id=?",
                         (oid,)).fetchone()


def test_trial_order_no_seat_no_discount(db):  # noqa: F811
    path, _ = db
    oid = server.create_pending_subscription_form_order(_trial("U1"))
    assert _row(path, oid) == ("trial", 0, 0)
    with closing(sqlite3.connect(path)) as c:
        assert fbt.seats_taken(c) == 0
        assert server.order_is_trial(c, oid)


def test_trial_once_per_person(db):  # noqa: F811
    path, _ = db
    assert not server.user_has_trial_order("U1")
    oid = server.create_pending_subscription_form_order(_trial("U1"))
    assert server.user_has_trial_order("U1")
    with closing(sqlite3.connect(path)) as c:
        c.execute("UPDATE subscription_orders SET status='rejected' WHERE id=?", (oid,))
        c.commit()
    assert not server.user_has_trial_order("U1")  # 被拒絕的不算用過
    with closing(sqlite3.connect(path)) as c:
        c.execute("UPDATE subscription_orders SET status='activated' WHERE id=?", (oid,))
        c.commit()
    assert server.user_has_trial_order("U1")


def test_after_trial_four_weeks_still_first_batch(db):  # noqa: F811
    path, _ = db
    oid = server.create_pending_subscription_form_order(_trial("U1"))
    with closing(sqlite3.connect(path)) as c:
        c.execute("UPDATE subscription_orders SET status='activated' WHERE id=?", (oid,))
        c.commit()
        assert server._had_trial_activation(c, "U1")
    full = server.create_pending_subscription_form_order(_snapshot("U1"))
    plan_kind, first_batch, discount = _row(path, full)
    assert plan_kind in ("", None) and first_batch == 1 and discount == 300


def test_web_reservation_trial_payload():
    form = {"name": "王小明", "phone": "0912345678", "gender": "男", "age": "30", "height": "175",
            "weight": "70", "activity": wr.ACTIVITIES[1], "goal": wr.GOALS[0], "days": ["週一", "週三"],
            "pickup": "到店自取", "agree": "1", "staple": ["都不挑食"], "protein": ["雞肉"], "plan": "一週體驗", "pick": ["雞肉便當", "鮭魚低碳"]}

    class F(dict):
        def getlist(self, k):
            v = self.get(k)
            return v if isinstance(v, list) else ([v] if v else [])

    data, errors = wr.validate(F(form))
    assert not errors and data["plan"] == "一週體驗" and set(data["pick_list"]) == {"雞肉便當", "鮭魚低碳"}
    payload = wr.to_form_payload(data, uid="U1")
    assert payload[wr.TRIAL_FORM_KEY] == "一週體驗"
    assert payload["第一週想取餐的日期"] and payload["第二週想取餐的日期"] == []
    data2, _ = wr.validate(F({**form, "plan": "亂填"}))
    assert data2["plan"] == "四週包月" and wr.TRIAL_FORM_KEY not in wr.to_form_payload(data2, uid="U1")


def test_quote_step_shows_total_and_keeps_answers(tmp_path):
    app = FastAPI()
    ctx = {"meal_low": 140, "meal_high": 220, "period_weeks": 4}
    quote = {"found": True, "delivery_available": True, "distance_text": "1.2 公里", "fee_per_trip": 35,
             "late_bird_fee_per_trip": 18, "plans": []}
    wr.register_routes(app, db_path_getter=lambda: str(tmp_path / "t.db"), page_context=lambda: ctx,
                       oa_id="@x", friend_url="https://f", notify_admin=lambda t: None, now_text=lambda: "t",
                       quote_for=lambda req, addr: quote)
    client = TestClient(app)
    r = client.post("/plan/reserve", data={"action": "quote", "plan": "四週包月", "days": ["週一", "週三", "週五"],
                                           "pickup": "一般外送", "address": "台北市松山區南京東路四段 1 號"})
    # 24 餐 $3,360～$5,280 ＋ $35 × 12 趟 = $420
    assert r.status_code == 200 and "合計約 $3,780～$5,700" in r.text and 'value="週三" checked' in r.text
    t = client.post("/plan/reserve", data={"action": "quote", "plan": "一週體驗", "days": ["週一", "週三", "週五"],
                                           "pickup": "到店自取"})
    assert "合計約 $840～$1,320" in t.text and "首批" not in t.text.split('id="price"')[1].split("</div>")[0]
    e = client.post("/plan/reserve", data={"action": "quote", "pickup": "一般外送"})
    assert "請勾每週要吃的日子" in e.text and "外送請填地址" in e.text
    assert 'value="一週體驗" checked' in client.get("/plan/reserve", params={"plan": "一週體驗"}).text


def test_landing_price_example_and_faq():
    tiers = ((1000, 30, ""), (1500, 35, ""), (2000, 40, ""))
    page = plan_landing.render_page(status={"enabled": True, "limit": 15, "taken": 12, "left": 3}, meal_low=140, meal_high=220,
                                    period_weeks=4, fee_tiers=tiers, store_address="x", today="2026-12-13")
    # 5 天 × 4 週：40 餐 $5,600～$8,800 ＋ $35 × 20 趟 $700
    assert "合計約 $6,300～$9,500" in page and "首批 9 折後：約 $5,740～$8,620" in page
    assert "/plan/check" in page and "一週體驗" in page and "改期" in page and "微波" in page


def test_form_pipeline_trial_end_to_end(tmp_path, monkeypatch):
    from tests.test_subscription_form_uid_handler import ACTUAL_UID_TITLE, VALID_UID, _dish
    db_file = str(tmp_path / "trial.db")
    monkeypatch.setattr(server, "DB_PATH", db_file)
    server.init_db()
    monkeypatch.setattr(server, "FORM_WEBHOOK_SECRET", "s")
    monkeypatch.setattr(server, "gc", None)
    monkeypatch.setattr(server, "MAIN_DISHES", [_dish("雞肉便當" + "甲" * 180, 180), _dish("豬肉低碳" + "乙" * 180, 190),
                                                _dish("雞肉食蔬" + "丙" * 180, 200)])
    monkeypatch.setattr(server.random, "sample", lambda population, count: population[:count])
    monkeypatch.setattr(server, "get_line_display_name_safe", lambda _uid: "測試")
    pushes = []
    monkeypatch.setattr(server.line_bot_api, "push_message", lambda uid, message, **_k: pushes.append((uid, message)))
    monkeypatch.setenv("FIRST_BATCH_TRIAL_ENABLED", "true")
    payload = {ACTUAL_UID_TITLE: VALID_UID, "您的稱呼 (姓名或暱稱)": "體驗", "本期取餐方式": "自取",
               "您的主食選擇（可複選）": ["都不挑食"], "您最喜歡的蛋白質是？（可複選）": ["雞肉", "豬肉"],
               server.TRIAL_FORM_KEY: "一週體驗"}
    for week in ("第一", "第二", "第三", "第四"):
        payload[f"{week}週想取餐的日期"] = ["週一", "週三", "週五"] if week == "第一" else []
    with TestClient(server.app, base_url="https://testserver") as client:
        r = client.post("/form-data", json=payload, headers={"X-Webhook-Secret": "s"})
        assert r.status_code == 200, r.text
        oid = r.json()["order_id"]
        again = client.post("/form-data", json=payload, headers={"X-Webhook-Secret": "s"})
        assert again.status_code == 422 and "每人限一次" in again.text
    with closing(sqlite3.connect(db_file)) as c:
        kind, fb, meals = c.execute("SELECT plan_kind, first_batch, meal_count FROM subscription_orders WHERE id=?",
                                    (oid,)).fetchone()
    assert kind == "trial" and fb == 0 and meals == 6
    texts = [getattr(m, "text", "") for _u, m in pushes]
    assert any("一週體驗" in t for t in texts)


def test_seats_hidden_until_someone_buys_and_refund_faq():
    assert fbt.seats_text(15, 15) == "限 15 名" and fbt.seats_text(12, 15) == "目前剩 12 名"
    kw = dict(meal_low=140, meal_high=220, period_weeks=4, fee_tiers=((1000, 30, ""), (1500, 35, "")),
              store_address="x", today="2026-12-13")
    empty = plan_landing.render_page(status={"enabled": True, "limit": 15, "taken": 0, "left": 15}, **kw)
    assert "限量 15 名" in empty and "還剩" not in empty
    some = plan_landing.render_page(status={"enabled": True, "limit": 15, "taken": 2, "left": 13}, **kw)
    assert "還剩 <b>13</b> 名" in some
    assert "全額退款" in empty and "暫停" in empty and "換外送地址" in empty


def test_concierge_intro_before_distance_and_fit_sections():
    script = plan_landing.ai_concierge("https://x")
    assert script.index("不知道怎麼吃") < script.index("才問距離") < script.index("plan/check")
    kw = dict(meal_low=140, meal_high=220, period_weeks=4, fee_tiers=((1000, 30, ""), (1500, 35, "")),
              store_address="x", today="2026-12-13")
    page = plan_landing.render_page(status={"enabled": False}, **kw)
    assert "吃一天長怎樣" in page and "984 kcal" in page and "83 g" in page
    assert "適合你，如果" in page and "行程不固定也能吃" in page and "晚鳥外送" in page
    txt = plan_landing.llms_txt(meal_low=140, meal_high=220, period_weeks=4, store_address="x",
                                fee_tiers=((1000, 30, ""),))
    assert "## 適合誰" in txt and "616 kcal" in txt and "。；" not in txt


def test_concierge_asks_lunch_place_and_guides_trial():
    script = plan_landing.ai_concierge("https://x")
    assert "平日中午通常在哪裡吃" in script and "預算" in script and "一週體驗約 6 餐" in script
    assert "10. 不能替他付款" in script
    faq = dict(plan_landing.FAQ_ITEMS)
    assert "送到公司" in "".join(faq) and "300 kcal" in faq["減脂會不會吃太少？"]
