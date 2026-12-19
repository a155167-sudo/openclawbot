import server


def test_handoff_texts_and_push(monkeypatch):
    monkeypatch.setattr(server, "issue_my_menu_link", lambda uid: "https://x/me/TOKEN")
    texts = server.ai_handoff_texts("U1")
    assert "貼回你訂餐的那個 AI 對話" in texts[0] and "不要轉給別人" in texts[0]
    assert texts[1].startswith("這是我在一日樂食的包月菜單和飲食紀錄：https://x/me/TOKEN")
    pushed = []
    monkeypatch.setattr(server.line_bot_api, "push_message", lambda uid, msgs: pushed.append((uid, msgs)))

    class NowTimer:
        def __init__(self, delay, fn):
            self.fn = fn

        def start(self):
            self.fn()
    monkeypatch.setattr(server.threading, "Timer", NowTimer)
    server._schedule_ai_handoff("U1")
    assert pushed and pushed[0][0] == "U1" and [m.text for m in pushed[0][1]] == texts


def test_concierge_tells_ai_about_handoff():
    import plan_landing
    assert "整段貼回這個對話" in plan_landing.ai_concierge("https://x", today="2027-02-01")
