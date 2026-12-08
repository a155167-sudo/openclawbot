"""AI 供應商切換：同一個 client 介面，可以走 OpenAI 或 Google Gemini。

為什麼要有這層：OpenAI 會在 2027-01-14 關掉 gpt-4o／gpt-4o-mini，程式裡十幾個地方寫死這兩個模型。
這裡不改呼叫端，只把 `client.chat.completions.create(model="gpt-4o-mini", ...)` 轉到設定的供應商。

環境變數（都不設＝跟以前一樣全部走 OpenAI）：
- AI_PROVIDER：openai（預設）／gemini
- GEMINI_API_KEY：Gemini API 金鑰（Google AI Studio）
- GEMINI_MODEL_FAST：取代 gpt-4o-mini 與其他小模型（聊天、文字估熱量、週課表…）
- GEMINI_MODEL_VISION：取代 gpt-4o 的照片估熱量
- GEMINI_MODEL_SMART：取代 gpt-4o 的純文字工作（三日飲食分析 AI 擬稿）
  三個預設都是 GEMINI_DEFAULT_MODEL（gemini-flash-latest：Google 維護的「最新 Flash」別名）。
- GEMINI_REASONING_EFFORT：預設 low（Gemini 3.8 Flash 不支援 minimal）（思考越少越便宜、越快；填 none 代表不送這個參數）
- AI_FALLBACK_TO_OPENAI：預設 true；Gemini 出錯時改用 OpenAI 原本的模型再試一次。
- OPENAI_MODEL_MAP：選填，例如 "gpt-4o=gpt-5.4,gpt-4o-mini=gpt-5.4-mini"，
  OpenAI 舊模型下架後，備援改送新模型名稱。
"""
from __future__ import annotations

import os
import threading
from collections.abc import Mapping
from typing import Any

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
GEMINI_DEFAULT_MODEL = "gemini-flash-latest"
_MIN_GEMINI_MAX_TOKENS = 2048  # Gemini 的思考 token 也算在輸出上限裡，上限太小會被截斷


def _env(environ: Mapping[str, str], name: str, default: str = "") -> str:
    return str(environ.get(name) or default).strip()


def parse_model_map(text: str) -> dict[str, str]:
    out = {}
    for pair in str(text or "").split(","):
        if "=" in pair:
            old, new = (part.strip() for part in pair.split("=", 1))
            if old and new:
                out[old] = new
    return out


def _has_image(messages: Any) -> bool:
    for message in messages or ():
        content = message.get("content") if isinstance(message, Mapping) else None
        if isinstance(content, list) and any(
            isinstance(part, Mapping) and part.get("type") == "image_url" for part in content
        ):
            return True
    return False


def _strip_image_detail(messages: Any) -> Any:
    """Gemini 不認得 OpenAI 的 image_url.detail；拿掉，其他內容原封不動。"""
    if not _has_image(messages):
        return messages
    cleaned = []
    for message in messages:
        content = message.get("content") if isinstance(message, Mapping) else None
        if not isinstance(content, list):
            cleaned.append(message)
            continue
        parts = []
        for part in content:
            if isinstance(part, Mapping) and part.get("type") == "image_url":
                image = dict(part.get("image_url") or {})
                image.pop("detail", None)
                part = {**part, "image_url": image}
            parts.append(part)
        cleaned.append({**message, "content": parts})
    return cleaned


def _error_detail(exc: Exception) -> str:
    body = getattr(exc, "body", None)
    text = f"{exc} {body}" if body else str(exc)
    return text.replace("\n", " ")[:400]


class AIRouterSettings:
    def __init__(self, environ: Mapping[str, str] = os.environ):
        self.provider = _env(environ, "AI_PROVIDER", "openai").lower()
        default = _env(environ, "GEMINI_DEFAULT_MODEL", GEMINI_DEFAULT_MODEL)
        self.fast = _env(environ, "GEMINI_MODEL_FAST", default)
        self.vision = _env(environ, "GEMINI_MODEL_VISION", default)
        self.smart = _env(environ, "GEMINI_MODEL_SMART", default)
        self.reasoning_effort = _env(environ, "GEMINI_REASONING_EFFORT", "low").lower()
        self.fallback = _env(environ, "AI_FALLBACK_TO_OPENAI", "true").lower() not in ("0", "false", "no", "off")
        self.openai_model_map = parse_model_map(_env(environ, "OPENAI_MODEL_MAP"))

    def gemini_model_for(self, requested: str, messages: Any) -> str:
        requested = str(requested or "")
        if requested.startswith("gemini"):
            return requested  # 呼叫端已經指定 Gemini 模型（例如 HEALTH_CHECK_AI_DRAFT_MODEL）
        if requested == "gpt-4o" or requested.startswith("gpt-4o-20"):
            return self.vision if _has_image(messages) else self.smart
        return self.fast


class _Completions:
    def __init__(self, router: "AIRouter"):
        self._router = router

    def create(self, **kwargs):
        return self._router.create(**kwargs)


class _Chat:
    def __init__(self, router: "AIRouter"):
        self.completions = _Completions(router)


class AIRouter:
    """有 `.chat.completions.create(**kwargs)` 的物件，跟 OpenAI client 用法一樣。"""

    def __init__(self, openai_client: Any, gemini_client: Any = None,
                 settings: AIRouterSettings | None = None, log=print):
        self.openai = openai_client
        self.gemini = gemini_client
        self.settings = settings or AIRouterSettings()
        self.log = log
        self.chat = _Chat(self)
        self._lock = threading.Lock()
        self.stats = {"gemini_ok": 0, "gemini_error": 0, "fallback_ok": 0}

    @property
    def uses_gemini(self) -> bool:
        return self.settings.provider == "gemini" and self.gemini is not None

    def effective_model(self, requested: str, messages: Any = None) -> str:
        """實際會用的模型名稱（給 log 和畫面顯示用；Gemini 失敗退回時以 log 的警告為準）。"""
        if self.uses_gemini:
            return self.settings.gemini_model_for(requested, messages)
        return self.settings.openai_model_map.get(str(requested), str(requested))

    def _gemini_kwargs(self, kwargs: dict) -> dict:
        adapted = dict(kwargs)
        adapted["model"] = self.settings.gemini_model_for(kwargs.get("model"), kwargs.get("messages"))
        adapted["messages"] = _strip_image_detail(kwargs.get("messages"))
        if "max_completion_tokens" in adapted:
            adapted["max_tokens"] = adapted.pop("max_completion_tokens")
        if adapted.get("max_tokens"):
            adapted["max_tokens"] = max(int(adapted["max_tokens"]), _MIN_GEMINI_MAX_TOKENS)
        effort = self.settings.reasoning_effort
        if effort and effort != "none" and "reasoning_effort" not in adapted:
            adapted["reasoning_effort"] = effort
        return adapted

    def _openai_kwargs(self, kwargs: dict) -> dict:
        model = str(kwargs.get("model") or "")
        mapped = self.settings.openai_model_map.get(model)
        return {**kwargs, "model": mapped} if mapped else dict(kwargs)

    def create(self, **kwargs):
        if not self.uses_gemini:
            return self.openai.chat.completions.create(**self._openai_kwargs(kwargs))
        gemini_kwargs = self._gemini_kwargs(kwargs)
        try:
            response = self.gemini.chat.completions.create(**gemini_kwargs)
        except Exception as exc:
            with self._lock:
                self.stats["gemini_error"] += 1
            detail = _error_detail(exc)
            if not (self.settings.fallback and self.openai is not None):
                self.log(f"❌ Gemini 呼叫失敗 model={gemini_kwargs['model']} {type(exc).__name__}: {detail}")
                raise
            self.log(f"⚠️ Gemini 失敗，改用 OpenAI model={gemini_kwargs['model']} "
                     f"原本={kwargs.get('model')} {type(exc).__name__}: {detail}")
            response = self.openai.chat.completions.create(**self._openai_kwargs(kwargs))
            with self._lock:
                self.stats["fallback_ok"] += 1
            return response
        with self._lock:
            self.stats["gemini_ok"] += 1
        return response


def build_ai_client(openai_api_key: str, environ: Mapping[str, str] = os.environ, log=print):
    """建立程式共用的 client。沒設 AI_PROVIDER=gemini 時，行為和原本完全一樣（只是多包一層）。"""
    from openai import OpenAI

    settings = AIRouterSettings(environ)
    openai_client = OpenAI(api_key=openai_api_key) if openai_api_key else None
    gemini_client = None
    gemini_key = _env(environ, "GEMINI_API_KEY")
    if settings.provider == "gemini":
        if gemini_key:
            gemini_client = OpenAI(api_key=gemini_key, base_url=GEMINI_BASE_URL, max_retries=1)
            log(f"✅ AI 供應商：Gemini（快速={settings.fast}，照片={settings.vision}，分析={settings.smart}，"
                f"思考={settings.reasoning_effort}，失敗改用 OpenAI={'是' if settings.fallback else '否'}）")
        else:
            log("🚨 AI_PROVIDER=gemini 但沒有設定 GEMINI_API_KEY，改用 OpenAI")
    else:
        log("ℹ️ AI 供應商：OpenAI")
    if openai_client is None and gemini_client is None:
        openai_client = OpenAI(api_key=openai_api_key or "missing")
    return AIRouter(openai_client, gemini_client, settings, log=log)


def log_available_gemini_models(router: AIRouter, log=print) -> None:
    """啟動後在背景列出可用的 Gemini Flash 模型，方便確認模型名稱（只讀，不花額度）。"""
    if not router.uses_gemini:
        return

    def run():
        try:
            names = sorted(
                str(getattr(item, "id", "")) for item in router.gemini.models.list()
                if "flash" in str(getattr(item, "id", "")) or "pro" in str(getattr(item, "id", ""))
            )
            log("ℹ️ 可用的 Gemini 模型：" + ", ".join(name.replace("models/", "") for name in names[:40]))
        except Exception as exc:
            log(f"⚠️ 讀不到 Gemini 模型清單：{type(exc).__name__}: {str(exc)[:200]}")

        probe_gemini(router, log)

    threading.Thread(target=run, name="gemini-model-list", daemon=True).start()


def probe_gemini(router: AIRouter, log=print) -> None:
    """啟動時用幾個極短的請求確認 Gemini 吃哪些參數（每次部署約 5 個小請求，幾乎不花錢）。"""
    model = router.settings.fast
    msg = [{"role": "user", "content": "回答一個字：好"}]
    variants = {
        "基本": {},
        "max_tokens": {"max_tokens": 2048},
        f"思考={router.settings.reasoning_effort}": {"reasoning_effort": router.settings.reasoning_effort},
        "json_schema": {"response_format": {"type": "json_schema", "json_schema": {
            "name": "probe", "strict": True, "schema": {
                "type": "object", "properties": {"ok": {"type": "boolean"}},
                "required": ["ok"], "additionalProperties": False}}}},
        "json": {"response_format": {"type": "json_object"},
                 "messages": [{"role": "user", "content": '回 JSON：{"ok": true}'}]},
    }
    for name, extra in variants.items():
        kwargs = {"model": model, "messages": msg, **extra}
        try:
            resp = router.gemini.chat.completions.create(**kwargs)
            text = str(resp.choices[0].message.content or "")[:40].replace("\n", " ")
            log(f"🧪 Gemini 測試 {name}：OK {text}")
        except Exception as exc:
            log(f"🧪 Gemini 測試 {name}：失敗 {type(exc).__name__}: {_error_detail(exc)}")
