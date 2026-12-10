import sqlite3
from contextlib import closing
from datetime import date, datetime
from types import SimpleNamespace

import pytest

import intervals_link as il
import my_menu_link as mml
import plan_landing


class Resp:
    def __init__(self, status, data=None):
        self.status_code, self._data = status, data

    def json(self):
        return self._data


def test_verify_key_uses_api_key_username_and_athlete_zero():
    calls = []

    def fake_get(url, auth, timeout):
        calls.append((url, auth))
        return Resp(200, {"id": "i12345", "name": "Ming"})

    ok, info = il.verify_key(" abcdefgh12345 ", http_get=fake_get)
    assert ok and info == {"id": "i12345", "name": "Ming"}
    assert calls == [("https://intervals.icu/api/v1/athlete/0", ("API_KEY", "abcdefgh12345"))]


@pytest.mark.parametrize("key, resp, text", [
    ("短", None, "格式不對"),
    ("abcdefgh12345", Resp(401), "金鑰不對"),
    ("abcdefgh12345", Resp(500), "暫時有問題"),
    ("abcdefgh12345", Resp(200, {}), "找不到運動員 ID"),
])
def test_verify_key_failures(key, resp, text):
    ok, msg = il.verify_key(key, http_get=lambda *a, **k: resp)
    assert not ok and text in msg


def test_save_remove_credentials(tmp_path):
    with closing(sqlite3.connect(tmp_path / "t.db")) as conn:
        assert il.credentials(conn, "U") is None
        il.save(conn, "U", athlete_id="i1", api_key="k1k1k1k1", name="", now="t")
        il.save(conn, "U", athlete_id="i2", api_key="k2k2k2k2", name="", now="t")
        assert il.credentials(conn, "U") == ("i2", "k2k2k2k2")
        assert il.status(conn, "U")["connected"]
        assert il.remove(conn, "U") and not il.status(conn, "U")["connected"]


def test_attempt_limit():
    il._attempts.clear()
    assert all(il.allow_attempt("U", now=100 + i) for i in range(il.ATTEMPTS_PER_HOUR))
    assert not il.allow_attempt("U", now=200)
    assert il.allow_attempt("U", now=100 + 3601)


def test_page_shows_form_or_connected_and_never_the_key():
    base = {"name": "", "generated_at": "", "upcoming": [], "recent": []}
    url = "https://example.com/me/T"
    page = mml.render_page(mml.build_payload({**base, "intervals": {"connected": False}}, page_url=url), page_url=url)
    assert f'action="{url}/intervals"' in page and 'name="api_key"' in page and 'type="password"' in page
    payload = mml.build_payload({**base, "intervals": {"connected": True, "athlete_id": "i1"}}, page_url=url)
    assert payload["intervals_icu"] == {**payload["intervals_icu"], "connected": True}
    assert "api_key\"" not in str(payload["intervals_icu"]).replace("api_key（", "")
    assert "已連結" in mml.render_page(payload, page_url=url)


def test_site_has_muse_setup_guide():
    page = plan_landing.render_page(status={"enabled": False}, meal_low=140, meal_high=220, period_weeks=4,
                                    fee_tiers=((1000, 30, ""),), store_address="x", today="2026-12-10")
    assert "密碼一定讓客人自己輸入" in page and "Developer Settings" in page
    txt = plan_landing.llms_txt(meal_low=140, meal_high=220, period_weeks=4, store_address="x",
                                fee_tiers=((1000, 30, ""),))
    assert "intervals.icu" in txt and "不要貼在聊天或 LINE 裡" in txt


@pytest.fixture()
def srv(tmp_path, monkeypatch):
    import server
    monkeypatch.setattr(server, "DB_PATH", str(tmp_path / "s.db"))
    monkeypatch.setattr(server, "PUBLIC_BASE_URL", "https://example.com")
    pushes, admin = [], []
    monkeypatch.setattr(server.line_bot_api, "push_message", lambda uid, msg: pushes.append((uid, msg.text)))
    monkeypatch.setattr(server, "_notify_admin_text", admin.append)
    monkeypatch.setattr(server, "_customer_name", lambda uid: "小明")
    il._attempts.clear()
    return server, pushes, admin


def test_connect_and_fallback_credentials(srv, monkeypatch):
    server, pushes, admin = srv
    monkeypatch.setattr(server.requests, "get", lambda url, auth, timeout: Resp(200, {"id": "i777", "name": "Ming"}))
    ok, text = server.connect_intervals_for("Uaaa", "abcdefgh12345")
    assert ok and "i777" in text and pushes[0][0] == "Uaaa" and "小明" in admin[0]
    assert server.linked_intervals_credentials("Uaaa") == ("i777", "abcdefgh12345")
    assert "abcdefgh12345" not in admin[0] and "abcdefgh12345" not in pushes[0][1]


def test_get_intervals_data_auth_fixed(monkeypatch):
    import server
    seen = {}

    def fake_get(url, auth, timeout):
        seen["auth"] = auth
        return Resp(200, {"icu_fitness": 50.4, "icu_fatigue": 60.6, "icu_training_load_balance": -10.2})

    monkeypatch.setattr(server.requests, "get", fake_get)
    assert server.get_intervals_data("i1", "key")["fitness"] == 50
    assert seen["auth"] == ("API_KEY", "key")
