import sqlite3

import server
from tests.test_subscription_activation_retry import UID, _install_activation_db


def test_activation_auto_redeems_once_and_message_needs_no_code(tmp_path, monkeypatch):
    db_path, pushes, _ = _install_activation_db(tmp_path, monkeypatch)
    redeemed = []

    def fake_redeem(uid, code):
        redeemed.append((uid, code))
        with sqlite3.connect(db_path) as conn:
            conn.execute("UPDATE vips SET is_used=1 WHERE code=?", (code,))
        return "2027-02-04", "🎉 兌換成功"
    monkeypatch.setattr(server, "redeem_code", fake_redeem)
    monkeypatch.setattr(server, "_notify_admin_text", lambda t: None)
    assert server.update_subscription_order_status(1, "activated", "admin")[0] is False  # 第一次 Sheet 失敗
    assert redeemed == []
    ok, reply = server.update_subscription_order_status(1, "activated", "admin")
    assert ok is True and "會員權限已自動啟用" in reply
    assert server.update_subscription_order_status(1, "activated", "admin")[0] is True  # 重送不再兌換
    with sqlite3.connect(db_path) as conn:
        code = conn.execute("SELECT vip_code FROM subscription_orders WHERE id=1").fetchone()[0]
    assert redeemed == [(UID, code)]
    assert len(pushes) == 1 and "不用再傳任何碼" in pushes[0][1]


def test_auto_redeem_failure_tells_admin(tmp_path, monkeypatch):
    db_path, _, _ = _install_activation_db(tmp_path, monkeypatch)
    with sqlite3.connect(db_path) as conn:
        conn.execute("INSERT INTO vips VALUES('#VIPORDER-AAA111',48,31,30,0)")
    monkeypatch.setattr(server, "redeem_code", lambda uid, code: (None, "❌ 無效"))
    note = server._auto_redeem_activation_code(1, UID, "#VIPORDER-AAA111")
    assert "自動啟用會員失敗" in note and "備查開通碼" in note
    monkeypatch.setattr(server, "redeem_code", lambda uid, code: ("2027-02-04", "ok"))
    assert "已自動啟用（到 2027-02-04）" in server._auto_redeem_activation_code(1, UID, "#VIPORDER-AAA111")


def test_handoff_only_for_web_reservation_orders(tmp_path, monkeypatch):
    db = tmp_path / "w.db"
    monkeypatch.setattr(server, "DB_PATH", str(db))
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE web_reservations (code TEXT, order_id INTEGER)")
        conn.execute("INSERT INTO web_reservations VALUES('ABC234', 7)")
    assert server._order_from_web_reservation(7) is True
    assert server._order_from_web_reservation(8) is False
