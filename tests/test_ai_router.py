from types import SimpleNamespace

import pytest

import ai_router
from ai_router import AIRouter, AIRouterSettings, build_ai_client, parse_model_map


class FakeClient:
    def __init__(self, name, fail=None):
        self.name, self.fail, self.calls = name, fail, []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise self.fail
        return SimpleNamespace(model=kwargs["model"], provider=self.name)


IMAGE_MSG = [{"role": "user", "content": [
    {"type": "text", "text": "估熱量"},
    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,xx", "detail": "high"}},
]}]
TEXT_MSG = [{"role": "user", "content": "排骨飯"}]


def _router(env, openai=None, gemini=None):
    logs = []
    router = AIRouter(openai or FakeClient("openai"), gemini, AIRouterSettings(env), log=logs.append)
    return router, logs


def test_default_is_openai_and_unchanged():
    openai = FakeClient("openai")
    router, _ = _router({}, openai=openai, gemini=FakeClient("gemini"))
    out = router.chat.completions.create(model="gpt-4o-mini", messages=TEXT_MSG, max_tokens=700)
    assert out.provider == "openai"
    assert openai.calls == [{"model": "gpt-4o-mini", "messages": TEXT_MSG, "max_tokens": 700}]


def test_gemini_maps_models_by_task():
    gemini = FakeClient("gemini")
    env = {"AI_PROVIDER": "gemini", "GEMINI_MODEL_FAST": "g-fast", "GEMINI_MODEL_VISION": "g-vision",
           "GEMINI_MODEL_SMART": "g-smart"}
    router, _ = _router(env, gemini=gemini)
    router.chat.completions.create(model="gpt-4o-mini", messages=TEXT_MSG)
    router.chat.completions.create(model="gpt-5.4-mini", messages=TEXT_MSG)
    router.chat.completions.create(model="gpt-4o", messages=IMAGE_MSG)
    router.chat.completions.create(model="gpt-4o", messages=TEXT_MSG)
    router.chat.completions.create(model="gemini-custom", messages=TEXT_MSG)
    assert [c["model"] for c in gemini.calls] == ["g-fast", "g-fast", "g-vision", "g-smart", "gemini-custom"]


def test_gemini_kwargs_are_adapted():
    gemini = FakeClient("gemini")
    router, _ = _router({"AI_PROVIDER": "gemini"}, gemini=gemini)
    router.chat.completions.create(model="gpt-4o", messages=IMAGE_MSG, max_tokens=700,
                                   response_format={"type": "json_object"}, timeout=30)
    sent = gemini.calls[0]
    assert sent["model"] == ai_router.GEMINI_DEFAULT_MODEL
    assert sent["max_tokens"] == 2048 and sent["reasoning_effort"] == "low"
    assert sent["response_format"] == {"type": "json_object"} and sent["timeout"] == 30
    image_part = sent["messages"][0]["content"][1]
    assert image_part["image_url"] == {"url": "data:image/jpeg;base64,xx"}
    assert IMAGE_MSG[0]["content"][1]["image_url"]["detail"] == "high"  # 原本的訊息沒被改到

    gemini.calls.clear()
    router.chat.completions.create(model="gpt-5.4-mini", messages=TEXT_MSG, max_completion_tokens=3000)
    assert "max_completion_tokens" not in gemini.calls[0] and gemini.calls[0]["max_tokens"] == 3000


def test_reasoning_effort_none_is_not_sent():
    gemini = FakeClient("gemini")
    router, _ = _router({"AI_PROVIDER": "gemini", "GEMINI_REASONING_EFFORT": "none"}, gemini=gemini)
    router.chat.completions.create(model="gpt-4o-mini", messages=TEXT_MSG)
    assert "reasoning_effort" not in gemini.calls[0]


def test_gemini_failure_falls_back_to_openai_with_original_kwargs():
    openai, gemini = FakeClient("openai"), FakeClient("gemini", fail=RuntimeError("400 bad schema"))
    router, logs = _router({"AI_PROVIDER": "gemini"}, openai=openai, gemini=gemini)
    out = router.chat.completions.create(model="gpt-4o", messages=IMAGE_MSG, max_tokens=700)
    assert out.provider == "openai"
    assert openai.calls[0]["model"] == "gpt-4o" and openai.calls[0]["max_tokens"] == 700
    assert openai.calls[0]["messages"][0]["content"][1]["image_url"]["detail"] == "high"
    assert "改用 OpenAI" in logs[0] and "400 bad schema" in logs[0]
    assert router.stats == {"gemini_ok": 0, "gemini_error": 1, "fallback_ok": 1}


def test_fallback_can_be_disabled_and_openai_models_remapped():
    gemini = FakeClient("gemini", fail=RuntimeError("boom"))
    router, _ = _router({"AI_PROVIDER": "gemini", "AI_FALLBACK_TO_OPENAI": "false"}, gemini=gemini)
    with pytest.raises(RuntimeError):
        router.chat.completions.create(model="gpt-4o-mini", messages=TEXT_MSG)

    openai = FakeClient("openai")
    router, _ = _router({"OPENAI_MODEL_MAP": "gpt-4o=gpt-6-luna, gpt-4o-mini = gpt-6-luna-mini"}, openai=openai)
    router.chat.completions.create(model="gpt-4o-mini", messages=TEXT_MSG)
    assert openai.calls[0]["model"] == "gpt-6-luna-mini"
    assert parse_model_map("a=b,bad,=x,c=") == {"a": "b"}


def test_create_can_still_be_monkeypatched_like_openai_client():
    router, _ = _router({})
    router.chat.completions.create = lambda **kw: "patched"
    assert router.chat.completions.create(model="x") == "patched"


def test_build_without_gemini_key_stays_on_openai():
    logs = []
    router = build_ai_client("sk-test", {"AI_PROVIDER": "gemini"}, log=logs.append)
    assert not router.uses_gemini and "沒有設定 GEMINI_API_KEY" in logs[0]
    router = build_ai_client("sk-test", {"AI_PROVIDER": "gemini", "GEMINI_API_KEY": "k"}, log=logs.append)
    assert router.uses_gemini
    assert str(router.gemini.base_url).startswith("https://generativelanguage.googleapis.com/v1beta/openai")


def test_effective_model_reports_real_model():
    router, _ = _router({"AI_PROVIDER": "gemini", "GEMINI_MODEL_SMART": "g-smart"}, gemini=FakeClient("gemini"))
    assert router.effective_model("gpt-4o") == "g-smart"
    router, _ = _router({})
    assert router.effective_model("gpt-4o") == "gpt-4o"
