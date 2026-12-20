# -*- coding: utf-8 -*-
"""Google Gemini API with the user's own key (free tier available).

Key: https://aistudio.google.com/apikey
The default model is the ``gemini-flash-lite-latest`` alias (0.26.0): on the free tier the newest
Flash models are often "experiencing high demand" (HTTP 503) while Flash-Lite answers in a second.
A model that answers 503, or whose own daily free quota is used up, is replaced once by that alias
for the rest of the engine's life (Flash-Lite has its own, larger quota).
"""
import json
import re

from .auto_model import ModelGoneError
from .base import AuthError, ConfigError, EngineError, QuotaError, RateLimitError
from .llm import InvalidOutput, LLMEngine

BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
FREE_RPM = 15


class GeminiEngine(LLMEngine):
    id = "gemini"
    name = "Gemini"
    default_model = "gemini-flash-lite-latest"
    busy_fallback = "gemini-flash-lite-latest"

    def __init__(self, config=None, http=None):
        LLMEngine.__init__(self, config, http)
        self._use_thinking_level = True
        self._busy_model = None  # set when the chosen model is overloaded (503)
        # Free tier: about 15 requests per minute (0.27.0). 2026-12-02 (user request: a paid tier not slowed
        # down): not paced until Google refuses a request of the free tier ("free_tier" in its answer).
        self.min_interval = 0.0

    @property
    def api_key(self):
        return (self.config.get("api_key") or "").strip()

    def _headers(self):
        if not self.api_key:
            raise AuthError("Gemini: no API key configured")
        return {"x-goog-api-key": self.api_key}

    def _check(self, resp):
        if resp.status == 200:
            return
        body = resp.text
        if resp.status in (401, 403) or "API_KEY_INVALID" in body or "API key not valid" in body:
            raise AuthError("Gemini: invalid API key")
        if resp.status == 402:  # 2026-12-08 (user's log: "Gemini: HTTP 402"): no credit / quota of the account
            raise QuotaError("Gemini: no quota left (%s)" % (_google_message(body) or "HTTP 402"))
        if resp.status == 404:
            raise ModelGoneError("Gemini: model %r not found" % self.model)  # another one takes over (0.31.0)
        if resp.status == 429:
            if re.search(r"per ?day|PerDay", body):
                raise QuotaError("Gemini: daily quota exhausted")
            if "free_tier" in body:  # the free tier: its pace from now on
                self.min_interval = 60.0 / FREE_RPM * 1.05
            raise RateLimitError("Gemini: too many requests", retry_after=_retry_delay(resp))
        if resp.status >= 500:
            raise RateLimitError("Gemini: %s (HTTP %d)" % (_google_message(body) or "service unavailable", resp.status))
        if resp.status == 400 and "location is not supported" in body:
            raise ConfigError("Gemini: not available in your country")
        raise EngineError("Gemini: HTTP %d %s" % (resp.status, body[:200]))

    def complete(self, system, user):
        config = {"responseMimeType": "application/json"}
        if self._use_thinking_level:
            config["thinkingConfig"] = {"thinkingLevel": "low"}
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": config,
        }
        model = self._busy_model or self.model
        url = "%s/models/%s:generateContent" % (BASE_URL, model)
        resp = self.http.post(url, json_body=body, headers=self._headers())
        busy = resp.status == 503 or (resp.status == 429 and re.search(r"per ?day|PerDay", resp.text))
        if busy and self._busy_model is None and model != self.busy_fallback:
            # Overloaded, or its own daily free quota used up: the lighter model (own quota) takes over.
            self._busy_model = self.busy_fallback
            return self.complete(system, user)
        if resp.status == 400 and self._use_thinking_level and "thinking" in resp.text.lower():
            self._use_thinking_level = False  # older model: retry without it
            return self.complete(system, user)
        self._check(resp)
        try:
            data = resp.json()
        except ValueError:
            raise EngineError("Gemini: unexpected answer")
        candidates = data.get("candidates") or []
        if not candidates:
            reason = (data.get("promptFeedback") or {}).get("blockReason", "no answer")
            raise EngineError("Gemini: blocked (%s)" % reason)
        candidate = candidates[0]
        if candidate.get("finishReason") == "MAX_TOKENS":
            raise InvalidOutput("answer truncated")
        if candidate.get("finishReason") in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "RECITATION"):
            raise EngineError("Gemini: blocked (%s)" % candidate.get("finishReason"))
        parts = (candidate.get("content") or {}).get("parts") or []
        return "".join(p.get("text", "") for p in parts if not p.get("thought"))

    @property
    def cache_id(self):
        return "%s:%s" % (self.id, self._busy_model or self._cache_model())

    def models(self):
        """Models of the key that can generate text (``generateContent``)."""
        resp = self.http.get(BASE_URL + "/models", params={"pageSize": 200}, headers=self._headers())
        self._check(resp)
        try:
            items = resp.json().get("models", [])
        except (ValueError, AttributeError):
            return []
        names = [str(m.get("name", "")).split("/")[-1] for m in items
                 if "generateContent" in (m.get("supportedGenerationMethods") or [])]
        skip = ("tts", "image", "embedding", "live", "audio")
        return sorted(n for n in names if n and not any(s in n for s in skip))

    def test(self, target="fr"):
        resp = self.http.get("%s/models/%s" % (BASE_URL, self.model), headers=self._headers())
        self._check(resp)
        result = LLMEngine.test(self, target)
        if self._busy_model:
            result += "  (%s busy: %s used)" % (self.model, self._busy_model)
        return result


def _retry_delay(resp):
    value = resp.header("Retry-After")
    if value:
        try:
            return float(value)
        except ValueError:
            pass
    try:
        for detail in json.loads(resp.text).get("error", {}).get("details", []):
            delay = detail.get("retryDelay")
            if delay:
                return float(delay.rstrip("s"))
    except (ValueError, AttributeError):
        pass
    return None


def _google_message(body):
    """The "message" of a Google error answer (e.g. "This model is currently experiencing high demand...")."""
    try:
        return " ".join(str(json.loads(body).get("error", {}).get("message", "")).split())[:160]
    except (ValueError, AttributeError):
        return ""
