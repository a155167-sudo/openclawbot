import server


def _run(monkeypatch, result, env=None):
    calls, notes = [], []
    monkeypatch.setattr(server, "process_subscription_form_payload", lambda payload, **k: result)
    monkeypatch.setattr(server.web_reservation, "record_result", lambda *a, **k: None)
    monkeypatch.setattr(server, "update_subscription_order_status",
                        lambda oid, st, admin, note="": calls.append((oid, st, admin)) or (True, "ok"))
    monkeypatch.setattr(server, "_notify_admin_text", notes.append)
    monkeypatch.setattr(server, "remember_subscription_delivery_choice", lambda *a, **k: None)
    if env is None:
        monkeypatch.delenv("WEB_RESERVATION_AUTO_APPROVE", raising=False)
    else:
        monkeypatch.setenv("WEB_RESERVATION_AUTO_APPROVE", env)
    server._run_web_reservation_order({"code": "ABC234", "answers_json": "{}"},
                                      {server.web_reservation.UID_FORM_TITLE: "U1"})
    return calls, notes


def test_pending_web_order_is_auto_approved(monkeypatch):
    calls, notes = _run(monkeypatch, {"status": "pending", "order_id": 12})
    assert calls == [(12, "approved", "AUTO_WEB_RESERVATION")]
    assert "已自動核准" in notes[-1] and "#開通訂單 12" in notes[-1]


def test_manual_review_and_switch_off_are_not_auto_approved(monkeypatch):
    assert _run(monkeypatch, {"status": "pending_manual_delivery_review"})[0] == []
    assert _run(monkeypatch, {"status": "pending", "order_id": 12}, env="false")[0] == []
