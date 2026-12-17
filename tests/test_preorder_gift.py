"""裝潢預約期（最早開始日）與送禮。"""
from datetime import date, datetime, timedelta

import first_batch_trial as fbt
import plan_landing
import server


def test_earliest_start_floor(monkeypatch):
    now = datetime(2026, 12, 17, 15, 0)  # 週四
    monkeypatch.delenv("SUBSCRIPTION_EARLIEST_START", raising=False)
    assert fbt.subscription_start_date(now) == date(2026, 12, 21)
    assert fbt.preorder_start(now.date()) is None
    monkeypatch.setenv("SUBSCRIPTION_EARLIEST_START", "2027-01-04")
    assert fbt.subscription_start_date(now) == date(2027, 1, 4)
    assert fbt.preorder_start(now.date()) == date(2027, 1, 4)
    assert fbt.payment_deadline_for(date(2027, 1, 4)) == datetime(2027, 1, 3, 20, 0)
    # 開幕後照常：下一個週一
    assert fbt.subscription_start_date(datetime(2027, 1, 6, 9)) == date(2027, 1, 11)
    assert fbt.preorder_start(date(2027, 1, 6)) is None
    # 不是週一的設定會對齊到週一；亂填就忽略
    monkeypatch.setenv("SUBSCRIPTION_EARLIEST_START", "2027-01-02")
    assert fbt.earliest_start() == date(2027, 1, 4)
    monkeypatch.setenv("SUBSCRIPTION_EARLIEST_START", "1/4")
    assert fbt.subscription_start_date(now) == date(2026, 12, 21)


def test_vip_lead_days_and_start_line(monkeypatch):
    monkeypatch.setattr(server, "tw_today", lambda: date(2026, 12, 20))
    assert server._order_start_lead_days('{"start_date": "2027-01-04"}') == 15
    assert server._order_start_lead_days('{"start_date": "2026-12-01"}') == 0
    assert server._order_start_lead_days("{}") == 0 and server._order_start_lead_days("壞掉") == 0
    monkeypatch.setenv("SUBSCRIPTION_EARLIEST_START", "2027-01-04")
    line = server._start_date_line(date(2027, 1, 4))
    assert "1/4（週一）" in line and "1/3 晚上 8 點前" in line and "現在先不用付" in line
    monkeypatch.delenv("SUBSCRIPTION_EARLIEST_START")
    assert server._start_date_line(date(2026, 12, 28)) == "📅 開始日：12/28（週一）\n"


def test_landing_preorder_and_gift(monkeypatch):
    monkeypatch.setenv("SUBSCRIPTION_EARLIEST_START", "2027-01-04")
    kw = dict(meal_low=140, meal_high=220, period_weeks=4, fee_tiers=((1000, 30, ""), (1500, 35, "")),
              store_address="x")
    page = plan_landing.render_page(status={"enabled": False}, today="2026-12-17", **kw)
    assert "現在預約，1/4（週一）開幕當天起送" in page and "1/3 晚上 8 點前" in page
    assert "送給在乎的人" in page and "不是治療飲食" in page and "%E9%80%81%E7%A6%AE" in page
    later = plan_landing.render_page(status={"enabled": False}, today="2027-01-20", **kw)
    assert "現在預約" not in later and "全新開幕" not in later
    script = plan_landing.ai_concierge("https://x", today="2026-12-17")
    assert "現在是預約期" in script and "不要問收禮人的身高體重" in script
    assert "現在是預約期" not in plan_landing.ai_concierge("https://x", today="2027-01-20")
    txt = plan_landing.llms_txt(meal_low=140, meal_high=220, period_weeks=4, store_address="x",
                                fee_tiers=((1000, 30, ""),))
    assert "## 送給家人或朋友" in txt and plan_landing.GIFT_PROMPT in txt
    assert any(q == "可以買來送人嗎？" for q, _ in plan_landing.FAQ_ITEMS)


def test_gift_reply_text():
    assert "送禮" in server.GIFT_COMMANDS
    assert "轉傳這段" in server.GIFT_REPLY and "/plan/reserve" in server.GIFT_REPLY and "錢我付" in server.GIFT_REPLY
