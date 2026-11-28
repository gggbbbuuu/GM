# -*- coding: utf-8 -*-
"""Microsoft Azure AI Translator (Translator Text API v3) with the user's own key.

The free tier (F0) translates 2 million characters per month. The key and the
region of the Azure resource ("francecentral", "westeurope"...; empty or
"global" for a global resource) are entered in the settings.
"""
from .. import languages
from .base import (
    AuthError,
    ConfigError,
    Engine,
    EngineError,
    QuotaError,
    RateLimitError,
    Translation,
    UnsupportedLanguageError,
)

URL = "https://api.cognitive.microsofttranslator.com/translate"

# SubTranslate code -> Azure code, when they differ.
_CODES = {
    "pt-BR": "pt", "pt-PT": "pt-pt", "zh-CN": "zh-Hans", "zh-TW": "zh-Hant",
    "sr": "sr-Latn", "tl": "fil", "nb": "nb",
}


class AzureEngine(Engine):
    id = "azure"
    name = "Microsoft Translator"
    requires_key = True
    max_chars = 10000  # the API accepts 50 000; smaller requests stay under the per-minute limit
    max_items = 100

    @property
    def api_key(self):
        return (self.config.get("api_key") or "").strip()

    @property
    def region(self):
        return (self.config.get("region") or "").strip().lower().replace(" ", "")

    def target_code(self, target):
        lang = languages.get(target)
        if lang is None:
            raise UnsupportedLanguageError("Microsoft Translator: unsupported language %r" % target)
        return _CODES.get(lang.code, lang.code.split("-")[0])

    def source_code(self, source):
        code = self.target_code(source)
        return "pt" if code == "pt-pt" else code  # no regional variant for the source

    def _headers(self):
        if not self.api_key:
            raise AuthError("Microsoft Translator: no API key configured")
        headers = {"Ocp-Apim-Subscription-Key": self.api_key}
        if self.region and self.region != "global":
            headers["Ocp-Apim-Subscription-Region"] = self.region
        return headers

    def _check(self, resp):
        if resp.status == 200:
            return
        try:
            error = resp.json().get("error") or {}
        except (ValueError, AttributeError):
            error = {}
        code = int(error.get("code") or 0)
        message = error.get("message") or resp.text[:200]
        if resp.status == 401:
            if code == 401015 or "region" in message.lower():
                raise ConfigError("Microsoft Translator: wrong region for this key (%s)" % message)
            raise AuthError("Microsoft Translator: invalid API key")
        if resp.status == 403:
            if code == 403001 or "quota" in message.lower():
                raise QuotaError("Microsoft Translator: free monthly quota exhausted")
            raise AuthError("Microsoft Translator: access denied (%s)" % message)
        if resp.status == 429:
            if code == 429000 or "quota" in message.lower():
                raise QuotaError("Microsoft Translator: quota exhausted")
            raise RateLimitError("Microsoft Translator: too many requests", retry_after=_retry_after(resp))
        if resp.status == 400:
            if code in (400019, 400035, 400036) or "language" in message.lower():
                raise UnsupportedLanguageError("Microsoft Translator: %s" % message)
            raise EngineError("Microsoft Translator: %s" % message)
        if resp.status >= 500:
            raise RateLimitError("Microsoft Translator: service unavailable (HTTP %d)" % resp.status)
        raise EngineError("Microsoft Translator: HTTP %d %s" % (resp.status, message))

    def _translate(self, texts, target, source, context):
        params = {"api-version": "3.0", "to": target, "textType": "plain"}
        if source:
            params["from"] = source
        resp = self.http.post(URL, params=params, json_body=[{"Text": t} for t in texts],
                              headers=self._headers())
        self._check(resp)
        try:
            items = resp.json()
            out = [item["translations"][0]["text"] for item in items]
            detected = (items[0].get("detectedLanguage") or {}).get("language") if items else None
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise EngineError("Microsoft Translator: unexpected answer")
        return Translation(out, languages.normalize(detected) if detected else None)


def _retry_after(resp):
    try:
        value = resp.header("Retry-After")
        return float(value) if value else None
    except (TypeError, ValueError):
        return None
