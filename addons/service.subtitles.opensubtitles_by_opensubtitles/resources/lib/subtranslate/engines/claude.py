# -*- coding: utf-8 -*-
"""Claude (Anthropic) through its own Messages API, with the user's key.

Key: https://platform.claude.com (API keys). A Kodi add-on cannot ship the Anthropic Python SDK
(compiled dependencies), so the documented HTTP API is called directly, like the other engines.
The suggested model is the current Opus; any other model can be set (e.g. claude-haiku-5-5,
much cheaper). Effort is set to "low": translating subtitles needs little reasoning.
"""
import re

from .auto_model import ModelGoneError
from .base import AuthError, ConfigError, EngineError, QuotaError, RateLimitError
from .llm import InvalidOutput, LLMEngine

BASE_URL = "https://api.anthropic.com/v1"
API_VERSION = "2026-10-21"


class ClaudeEngine(LLMEngine):
    id = "claude"
    name = "Claude"
    default_model = "claude-opus-5-5"
    max_tokens = 16000

    @property
    def api_key(self):
        return (self.config.get("api_key") or "").strip()

    def _headers(self):
        if not self.api_key:
            raise AuthError("Claude: no API key configured")
        return {"x-api-key": self.api_key, "anthropic-version": API_VERSION}

    def _check(self, resp):
        if resp.status == 200:
            return
        body = resp.text
        if resp.status in (401, 403):
            raise AuthError("Claude: invalid API key")
        if resp.status == 404:
            raise ModelGoneError("Claude: model %r not found" % self.model)  # another one takes over (0.31.0)
        if resp.status == 400 and re.search(r"credit balance|billing", body, re.I):
            raise QuotaError("Claude: no credit left")
        if resp.status == 429:
            raise RateLimitError("Claude: too many requests", retry_after=_retry_after(resp))
        if resp.status >= 500:  # including 529 "overloaded"
            raise RateLimitError("Claude: service unavailable (HTTP %d)" % resp.status)
        raise EngineError("Claude: HTTP %d %s" % (resp.status, body[:200]))

    def complete(self, system, user):
        body = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": user}],
            "output_config": {"effort": "low"},
        }
        resp = self.http.post(BASE_URL + "/messages", json_body=body, headers=self._headers())
        if resp.status == 400 and "effort" in resp.text.lower() and "output_config" in body:
            body.pop("output_config")  # older model without effort: retry without it
            resp = self.http.post(BASE_URL + "/messages", json_body=body, headers=self._headers())
        self._check(resp)
        try:
            data = resp.json()
            blocks = data.get("content") or []
        except (ValueError, AttributeError):
            raise EngineError("Claude: unexpected answer")
        reason = data.get("stop_reason")
        if reason == "max_tokens":
            raise InvalidOutput("answer truncated")
        if reason == "refusal":
            raise EngineError("Claude: request declined")
        return "".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text")

    def models(self):
        resp = self.http.get(BASE_URL + "/models", params={"limit": 100}, headers=self._headers())
        self._check(resp)
        try:
            return sorted(str(item["id"]) for item in resp.json().get("data", []))
        except (ValueError, KeyError, TypeError, AttributeError):
            return []

    def test(self, target="fr"):
        available = self.models()
        if available and self.model not in available:
            raise ConfigError("Claude: model %r not found. Available: %s" % (self.model, ", ".join(available[:15])))
        return LLMEngine.test(self, target)


def _retry_after(resp):
    value = resp.header("retry-after")
    try:
        return float(value) if value else None
    except ValueError:
        return None
