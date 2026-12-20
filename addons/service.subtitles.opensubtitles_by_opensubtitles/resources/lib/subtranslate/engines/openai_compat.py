# -*- coding: utf-8 -*-
"""Any service exposing the OpenAI "chat completions" API.

One engine class covers OpenAI, Mistral, DeepSeek, xAI, Together, Groq, Cerebras, OpenRouter
and local servers (Ollama, LM Studio) through presets, or any custom URL. Since 0.24.0 each
preset is a service of its own (own key, model and priority), with the preset id as engine id.
The default models are only suggestions: the user can set any model, and
"Test connection" lists the models offered by the service.
"""
import json
import re

from ..http import HttpClient, NetworkError
from .auto_model import ModelGoneError
from .base import AuthError, ConfigError, EngineError, QuotaError, RateLimitError, UnreachableError

# Free models a service accepts without listing them in /models (checked with a free key, 2026-11-13).
UNLISTED_FREE = {"glm": ["glm-4.5-flash", "glm-4.7-flash"]}
# Free models that work, best first: put first in "Choose the model" and marked "free". NVIDIA lists many
# models a free account cannot use ("Not found for account") or that do not answer in time; these are the
# "Free Endpoint" chat models of build.nvidia.com (by popularity) tested with a free key on 2026-11-14,
# 40 subtitle lines without thinking: super-vl 4.6-5.0 s, ultra 7.6-9.9 s, lightning 5-6.5 s (a grammar
# slip), bolt 7-9 s, minimax 22 s then 503, laguna 9 s (formal "nous").
WORKING_FIRST = {"nvidia": ["nvidia/nemotron-3.5-super-vl-120b-a12b", "nvidia/nemotron-3-ultra-550b-a55b",
                            "nvidia/nemotron-3.5-lightning-30b-a3b", "nvidia/nemotron-3.5-bolt-e4b",
                            "minimaxai/minimax-m3.1-flash", "poolside/laguna-xs-2.1"]}

# Requests per minute of the free offers (0.27.0): requests are spaced out accordingly, so that a free
# service is not refused in the middle of a film. The limits a service announces in its answers
# (ratelimit headers) are followed too, and they are higher with a paid key.
FREE_RPM = {"ovh": 2, "groq": 10, "openrouter": 20, "nvidia": 40, "cloudflare": 300}  # Mistral: paid only (2026-12-02)
# 2026-12-02 (user request: no slowing down to the free limits with a paid plan; nothing tells the plan to a
# key): these services are not paced from the start; their first "too many requests" says the limit of the plan
# ("requests per minute (RPM): Limit 30"), followed from then on.
PACED_AFTER_LIMIT = ("groq",)
_RPM_LIMIT = re.compile(r"requests per minute \(RPM\): Limit (\d+)", re.I)
# 2026-12-07 (user report, Groq free: "json_validate_failed", "rate_limit_exceeded (OTPM)"; Groq's free tier from
# 2026-12-14: 10 requests per minute and 100 per day, per model): the tokens per minute are followed too (the
# "remaining tokens" of each answer), a limit of tokens per minute is waited for (not a failure), a request
# larger than the limit is split, and a model whose daily quota is spent gives way to another model of the service.
_TOKEN_LIMIT = re.compile(r"tokens per minute \((O?TPM)\): Limit (\d+), Used (\d+), Requested (\d+)", re.I)
_DAILY = re.compile(r"per day|\(TPD\)|\(RPD\)|daily", re.I)
FREE_DAILY_REQUESTS = 1000  # a plan with at most this many requests a day is a free one (Groq: 1000, then 100)
TOKEN_WAIT_MAX = 60  # seconds waited at most for the tokens of the minute
_SPENT = {}  # (service, model) -> the day its daily quota was spent (models switched until the next day)
GROQ_BATCH = 40  # 2026-12-07: lines in one request to Groq (the free minute has 8,000 tokens)
SLOW_RPM = 5  # at most this many requests per minute: more lines in each request
SLOW_BATCH = 150

REACH_TIMEOUT = 8
# Answers meaning "this model cannot translate" (not a chat model)
_NOT_CHAT = re.compile(r"classification model|not a chat model|does not support chat|chat is not supported|"
                       r"not supported for chat", re.I)
# Answers meaning "this model does not exist (any more) or is not offered to you" (0.31.0)
_GONE = re.compile(r"model_not_found|model_decommissioned|decommissioned|does not exist|no longer (supported|"
                   r"available)|not found|unknown model|invalid model|model .{0,80}(deprecated|retired|"
                   r"not supported|not available)", re.I)
# Models that cannot translate, left out of "Choose the model": guards, speech, embeddings, rerankers...
_NOT_TEXT_MODEL = re.compile(r"guard|whisper|\btts\b|-tts|tts-|embed|rerank|moderation|orpheus|playai|"
                             r"\bocr\b|-ocr|parse|retriever|reward|safety", re.I)  # seconds: a server of the local network answers at once, or not at all
from .llm import InvalidOutput, LLMEngine

def _groq_effort(model):
    """Groq's ``reasoning_effort`` for a model that thinks before answering: gpt-oss "low" (it cannot be "none"),
    Qwen 3 "none" (2026-12-08, user decision: fewer tokens of the free minute and day). None for the others."""
    name = model.lower()
    if "gpt-oss" in name:
        return "low"
    if re.search(r"qwen-?3", name):
        return "none"
    return None


class DailyQuotaError(QuotaError):
    """The daily quota of the model is spent (and no other model of the service is left)."""


class TokenLimitError(RateLimitError):
    """The tokens of the minute are used up: waited for, then sent again (not a failure of the service)."""

    wait_ok = True


# preset id: (label, base URL, suggested model, key required)
PRESETS = {
    "groq": ("Groq", "https://api.groq.com/openai/v1", "openai/gpt-oss-120b", True),
    "openrouter": ("OpenRouter", "https://openrouter.ai/api/v1", "google/gemma-4-31b-it:free", True),
    "mistral": ("Mistral", "https://api.mistral.ai/v1", "mistral-small-latest", True),
    "cerebras": ("Cerebras", "https://api.cerebras.ai/v1", "llama-3.3-70b", True),
    "deepseek": ("DeepSeek", "https://api.deepseek.com/v1", "deepseek-chat", True),
    "openai": ("OpenAI", "https://api.openai.com/v1", "gpt-4o-mini", True),
    "xai": ("xAI (Grok)", "https://api.x.ai/v1", "grok-3-mini", True),
    "qwen": ("Qwen", "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", "qwen-plus", True),
    "kimi": ("Kimi", "https://api.moonshot.ai/v1", "kimi-latest", True),
    "glm": ("GLM", "https://api.z.ai/api/paas/v4", "glm-4.5-flash", True),
    "nvidia": ("NVIDIA NIM", "https://integrate.api.nvidia.com/v1", "nvidia/nemotron-3.5-super-vl-120b-a12b", True),
    "cloudflare": ("Cloudflare", "https://api.cloudflare.com/client/v4/accounts/{account}/ai/v1",
                   "@cf/mistralai/mistral-small-3.1-24b-instruct", True),
    "ovh": ("OVHcloud", "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1", "Mistral-Small-3.2-24B-Instruct-2506", False),
    "siliconflow": ("SiliconFlow", "https://api.siliconflow.com/v1", "deepseek-ai/DeepSeek-V4.1-Flash", True),
    "together": ("Together AI", "https://api.together.xyz/v1", "meta-llama/Llama-3.3-70B-Instruct-Turbo", True),
    "ollama": ("Ollama", "http://localhost:11434/v1", "qwen2.5:7b", False),
    "lmstudio": ("LM Studio", "http://localhost:1234/v1", "", False),
    "custom": ("OpenAI-compatible", "", "", False),
}


class OpenAICompatEngine(LLMEngine):
    id = "openai"

    def __init__(self, config=None, http=None):
        config = dict(config or {})
        preset_id = config.get("preset") or "groq"
        preset = PRESETS.get(preset_id, PRESETS["custom"])
        self.id = preset_id if preset_id in PRESETS else "custom"
        if preset[0] in ("Ollama", "LM Studio") and not config.get("timeout"):
            config["timeout"] = 300  # local models can be slow
        LLMEngine.__init__(self, config, http)
        self.preset = preset
        self.next_allowed = 0.0  # time before which the service asked not to be called (ratelimit headers)
        rpm = self.free_rpm(config)
        if rpm and self.id in PACED_AFTER_LIMIT:
            rpm = None  # 2026-12-02: a paid plan is not slowed down; the pace is learnt from the first refusal
        if rpm:
            self.min_interval = 60.0 / rpm * 1.05
            if rpm <= SLOW_RPM and not int(config.get("batch_size") or 0) > SLOW_BATCH:
                self.max_items, self.max_chars = SLOW_BATCH, SLOW_BATCH * 100
        self.optional = {"response_format": True, "temperature": True}
        if self.id == "groq":
            # 2026-12-07 (user's log: about 7,000 of the 8,000 tokens of a free minute used by one request of 80
            # lines, gpt-oss thinking at its "medium" default): 40 lines a request, and gpt-oss asked to think little
            self.optional["reasoning_effort"] = True
            if not int(config.get("batch_size") or 0):
                self.max_items, self.max_chars = GROQ_BATCH, GROQ_BATCH * 100
        if self.id == "glm":
            self.optional["thinking"] = True  # GLM thinks by default: much slower for subtitles
        if self.id == "siliconflow":
            self.optional["enable_thinking"] = True  # its hybrid models (Qwen, GLM...): no thinking
        if self.no_think:
            # Reasoning ("thinking") models loop for minutes on subtitles: ask them not to think (0.26.0).
            # Each server understands its own switch; one it refuses is dropped and the request sent again.
            self.optional.update({"reasoning_effort": True, "chat_template_kwargs": True, "think": True,
                                  "max_tokens": True})

    def free_rpm(self, config):
        """Requests per minute of the free offer, or None (paid key, or no known limit)."""
        rpm = FREE_RPM.get(self.id)
        key = (config.get("api_key") or "").strip()
        if self.id == "ovh" and key:
            return None  # with a key: 400 per minute, announced in the answers
        if self.id == "openrouter":
            model = (config.get("model") or "").strip() or self.preset[2]
            free = model.endswith(":free") or model in ("openrouter/free", "auto")  # "auto": a free model
            return rpm if free else None
        return rpm

    last_tokens = 0  # tokens of the last request (prompt and answer), from its answer

    def _note_tokens(self, resp):
        """2026-12-07: the tokens left for the minute (Groq: ``x-ratelimit-remaining-tokens``): when the next
        request (about as large as the last one) would not fit, it waits for their reset. A free plan (few
        requests a day) is paced to its requests per minute from its first answer."""
        import time

        if self.id in PACED_AFTER_LIMIT and not getattr(self, "_plan_known", False):
            daily = _first_header(resp, ("x-ratelimit-limit-requests",))
            try:
                if daily is not None:
                    self._plan_known = True
                    if int(float(daily)) <= FREE_DAILY_REQUESTS:
                        self.min_interval = max(self.min_interval, 60.0 / FREE_RPM.get(self.id, 30) * 1.05)
            except ValueError:
                pass
        if resp.status == 200:
            try:
                self.last_tokens = int((resp.json().get("usage") or {}).get("total_tokens") or 0)
            except (ValueError, AttributeError, TypeError):
                pass
        left = _first_header(resp, ("x-ratelimit-remaining-tokens",))
        if left is None or not self.last_tokens:
            return
        try:
            if int(float(left)) >= self.last_tokens:
                return
        except ValueError:
            return
        reset = _seconds(_first_header(resp, ("x-ratelimit-reset-tokens",)))
        self.next_allowed = max(self.next_allowed, time.time() + (reset if reset is not None else 60.0))

    def _spent_today(self, model):
        import time

        return _SPENT.get((self.id, model)) == time.strftime("%Y-%m-%d")

    def _next_model(self):
        """2026-12-07: the daily quota of the model is spent (Groq: per model): another model of the service
        for the rest of the day, without changing the setting. False when none is left."""
        import time

        from . import auto_model

        _SPENT[(self.id, self.model)] = time.strftime("%Y-%m-%d")
        try:
            names = self.models()
        except Exception:  # noqa: BLE001 - the quota error is raised instead
            names = []
        spent = [name for name in names if self._spent_today(name)]
        new = auto_model.pick(self.id, names, getattr(self, "model_dates", None), exclude=spent)
        if not new or new == self.model:
            return False
        self._forced_model = new
        return True

    def _note_limits(self, resp):
        """Follow the limits announced in the answer: when no request is left, wait for the reset."""
        import time

        self._note_tokens(resp)
        remaining = _first_header(resp, ("x-ratelimit-remaining-requests", "x-ratelimit-remaining-minute",
                                         "ratelimit-remaining"))
        structured = resp.header("ratelimit")  # Cloudflare: '"default";r=1199;t=1' (r = left, t = reset)
        if remaining is None and structured:
            left, reset = re.search(r"\br=(\d+)", structured), re.search(r"\bt=(\d+)", structured)
            if left and int(left.group(1)) == 0:
                self.next_allowed = time.time() + (float(reset.group(1)) if reset else 60.0)
            return
        if remaining is None:
            return
        try:
            if int(float(remaining)) > 0:
                return
        except ValueError:
            return
        reset = _seconds(_first_header(resp, ("x-ratelimit-reset-requests", "ratelimit-reset", "retry-after")))
        self.next_allowed = time.time() + (reset if reset is not None else 60.0)

    @property
    def name(self):
        return self.preset[0]

    @property
    def requires_key(self):
        return self.preset[3]

    @property
    def default_model(self):
        return self.preset[2]

    @property
    def base_url(self):
        url = ((self.config.get("base_url") or "").strip() or self.preset[1]).rstrip("/")
        if "{account}" in url:  # Cloudflare: the account id is part of the address
            url = url.replace("{account}", (self.config.get("account_id") or "").strip())
        if url and "://" not in url:
            url = "http://" + url  # "192.168.1.10:1234" typed without the scheme
        scheme, _, rest = url.partition("://")
        if self.local and "/" not in rest:
            url += "/v1"  # Ollama / LM Studio address typed without its /v1 path
        return url

    @property
    def local(self):
        return self.id in ("ollama", "lmstudio")

    @property
    def no_think(self):
        """Ask reasoning models not to think: local servers, and NVIDIA (its free models are reasoning ones:
        with thinking they answer nothing in time, without it in half a second; checked 2026-11-14)."""
        return self.local or self.id == "nvidia"

    @property
    def model(self):
        model = (self.config.get("model") or "").strip()
        if model and (_NOT_TEXT_MODEL.search(model) or model == getattr(self, "_refused_model", None)):
            # A model that cannot translate (a "guard" model chosen before 0.28.1, or refused as not a chat
            # model): the suggested one is used instead, without asking the user to change it (0.28.2).
            model = ""
        model = model or self.default_model
        if not model and self.local:
            model = self._loaded_model()
        if self.local or self.id == "custom":
            return model  # the user's own server: its models are the user's business
        return self._chosen_model(model)

    def _loaded_model(self):
        """Local server without a model set: LM Studio's loaded model, else the first chat model offered."""
        if getattr(self, "_auto_model", None) is None:
            self._auto_model = ""
            try:
                self.check_reachable()  # no answer: remembered, the request fails at once (complete)
                if self.id == "lmstudio":  # its native API tells which model is loaded
                    root = self.base_url[:-3] if self.base_url.endswith("/v1") else self.base_url
                    resp = self.http.get(root + "/api/v0/models", headers=self._headers())
                    if resp.status == 200:
                        items = resp.json().get("data", [])
                        loaded = [i.get("id") for i in items if i.get("state") == "loaded" and i.get("type") != "embeddings"]
                        self._auto_model = str(loaded[0]) if loaded else ""
                if not self._auto_model:
                    names = [m for m in self.models() if "embed" not in m.lower()]
                    self._auto_model = names[0] if names else ""
            except UnreachableError as err:
                self._unreachable = err
            except Exception:  # the request itself will tell what is wrong
                pass
        return self._auto_model

    @property
    def cache_id(self):
        return "openai:%s:%s" % (self.base_url, self._cache_model())

    def _headers(self):
        key = (self.config.get("api_key") or "").strip()
        if not self.base_url:
            raise ConfigError("%s: no server URL configured" % self.name)
        if not key and self.requires_key:
            raise AuthError("%s: no API key configured" % self.name)
        if "/accounts//" in self.base_url:
            raise ConfigError("%s: no account id configured" % self.name)
        headers = {"Authorization": "Bearer %s" % key} if key else {}
        if "openrouter.ai" in self.base_url:
            headers.update({"HTTP-Referer": "https://repo-mcfly.lexik.net/", "X-Title": "Opensubtitles and more"})
        return headers

    def _check(self, resp):
        if resp.status == 200:
            return
        body = resp.text
        if resp.status == 403 and self.id == "cloudflare" and self.model:
            # 2026-12-08 (user's log: "invalid API key" right after choosing a model, the key tested fine): the model
            # is not offered to this account: another model of the list takes over (said), the key is not blamed
            raise ModelGoneError("%s: model %r not available to this account (%s)" % (self.name, self.model, _detail(body)))
        if resp.status in (401, 403):
            raise AuthError("%s: invalid API key" % self.name)
        if resp.status == 402:
            raise QuotaError("%s: no credit left" % self.name)
        if not self.local and self.id != "custom" and (
                resp.status in (404, 410) or (resp.status in (400, 422) and _GONE.search(body))):
            # The model was retired, renamed or is not offered to this account (Groq "model_not_found" /
            # "model_decommissioned", NVIDIA "end of life" / "Not found for account"...): another one of
            # the service's list takes over (0.31.0).
            raise ModelGoneError("%s: model %r not available (%s)" % (self.name, self.model, _detail(body)))
        if resp.status == 410 or (resp.status == 404 and "not found for account" in body.lower()):
            raise ConfigError("%s: model %r not available (%s)" % (self.name, self.model, _detail(body)))
        if resp.status == 404:
            raise ConfigError("%s: model %r or URL not found" % (self.name, self.model))
        if resp.status in (400, 422) and _NOT_CHAT.search(body):
            # e.g. Groq with a "guard" model: "messages must contain a single user message for text
            # classification models" (0.28.1): a wrong setting, not a temporary failure
            raise ConfigError("%s: model %r is not a chat model (%s)" % (self.name, self.model, _detail(body)))

        if resp.status == 413:
            raise InvalidOutput("request too large")
        if resp.status == 429:
            if "insufficient_quota" in body:
                raise QuotaError("%s: daily quota exhausted" % self.name)
            if _DAILY.search(body):
                raise DailyQuotaError("%s: daily quota exhausted" % self.name)
            tokens = _TOKEN_LIMIT.search(body)
            if tokens:
                limit, used, wanted = (int(tokens.group(i)) for i in (2, 3, 4))
                if wanted > limit:
                    raise InvalidOutput("request too large")  # never fits: the lines are split
                wait = _retry_after(resp)
                raise TokenLimitError("%s: %s limit, %d of %d tokens used" % (self.name, tokens.group(1).upper(),
                                                                                used, limit),
                                      retry_after=min(wait if wait is not None else 60.0, TOKEN_WAIT_MAX))
            if self.id in PACED_AFTER_LIMIT:  # the plan's limit, followed from now on
                found = _RPM_LIMIT.search(body)
                rpm = int(found.group(1)) if found else FREE_RPM.get(self.id, 30)
                self.min_interval = max(self.min_interval, 60.0 / max(1, rpm) * 1.05)
            raise RateLimitError("%s: too many requests" % self.name, retry_after=_retry_after(resp))
        if resp.status >= 500:
            raise RateLimitError("%s: service unavailable (HTTP %d)" % (self.name, resp.status))
        raise EngineError("%s: HTTP %d %s" % (self.name, resp.status, body[:200]))

    def complete(self, system, user):
        unreachable = getattr(self, "_unreachable", None)
        if unreachable is not None:
            raise unreachable
        if self._spent_today(self.model):  # its daily quota spent in an earlier translation: another model
            self._next_model()
        no_think = self.no_think
        prompt = system + "\n/no_think" if no_think else system  # Qwen3 and other hybrid models: no thinking
        body = {"messages": [{"role": "system", "content": prompt}, {"role": "user", "content": user}]}
        if no_think:
            for option, value in (("reasoning_effort", "none"),  # OpenAI style (LM Studio, Ollama...)
                                  ("chat_template_kwargs", {"enable_thinking": False}),  # llama.cpp, vLLM
                                  ("think", False),  # Ollama
                                  # an answer is about as long as the lines sent: a thinking loop is cut
                                  ("max_tokens", max(2048, len(user) // 2 + 512))):
                if self.optional.get(option):
                    body[option] = value
        if self.optional.get("enable_thinking"):
            body["enable_thinking"] = False  # SiliconFlow; refused by some models: dropped below
        if self.optional.get("thinking"):
            body["thinking"] = {"type": "disabled"}  # refused by models that always think: dropped below
        if self.model:
            body["model"] = self.model
        if self.id == "groq" and self.optional.get("reasoning_effort"):
            effort = _groq_effort(self.model or "")
            if effort:  # (a model that refuses it: dropped below and sent again)
                body["reasoning_effort"] = effort
        if self.optional["temperature"]:
            body["temperature"] = 0.2
        if self.optional["response_format"]:
            body["response_format"] = {"type": "json_object"}
        resp = self.http.post(self.base_url + "/chat/completions", json_body=body, headers=self._headers())
        self._note_limits(resp)
        if resp.status in (400, 422) and _NOT_CHAT.search(resp.text) and self.model != self.default_model \
                and self.default_model and getattr(self, "_refused_model", None) is None:
            # The chosen model cannot translate: the suggested model takes over (0.28.2).
            self._refused_model = self.model
            return self.complete(system, user)
        if resp.status == 400 and "json_validate_failed" in resp.text and self.optional["response_format"]:
            # 2026-12-07 (user report, Groq): the model's answer was not strict JSON and Groq refused it: sent again
            # without the JSON mode (the answer is read all the same)
            self.optional["response_format"] = False
            return self.complete(system, user)
        if resp.status == 429 and _DAILY.search(resp.text) and "insufficient_quota" not in resp.text \
                and self._next_model():
            return self.complete(system, user)
        if resp.status in (400, 422):
            message = resp.text.lower().replace("_", "")
            for option in [o for o, on in self.optional.items() if on]:
                if option.replace("_", "") in message:
                    self.optional[option] = False  # not supported by this model: retry without
                    return self.complete(system, user)
            switches = [o for o in ("reasoning_effort", "chat_template_kwargs", "think") if self.optional.get(o)]
            if switches:  # refused without saying which field: send it again without the "no thinking" switches
                for option in switches:
                    self.optional[option] = False
                return self.complete(system, user)
        self._check(resp)
        try:
            choice = resp.json()["choices"][0]
            content = choice["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise EngineError("%s: unexpected answer" % self.name)
        if choice.get("finish_reason") == "length":
            raise InvalidOutput("answer truncated")
        return content

    free_models = frozenset()  # OpenRouter: models without charge (set by models())

    def models(self):
        """Model ids offered by the service ([] when it does not list them). OpenRouter: the free models
        first, then the paid ones (text models only)."""
        if self.id == "cloudflare":  # its OpenAI-compatible API does not list models: its model search does
            url = self.base_url[:-len("/ai/v1")] + "/ai/models/search"
            resp = self.http.get(url, params={"task": "Text Generation", "per_page": 200}, headers=self._headers())
        elif self.id == "siliconflow":  # chat models only (it also lists images, audio, embeddings...)
            resp = self.http.get(self.base_url + "/models", params={"type": "text", "sub_type": "chat"},
                                 headers=self._headers())
        else:
            resp = self.http.get(self.base_url + "/models", headers=self._headers())
        if resp.status in (401, 403):
            raise AuthError("%s: invalid API key" % self.name)
        if resp.status != 200:
            return []
        try:
            data = resp.json()
            if self.id == "cloudflare":
                return sorted(str(item["name"]) for item in data.get("result", []) if item.get("name"))
            items = data.get("data", data.get("models", [])) if isinstance(data, dict) else data
            if self.id != "openrouter":
                self.model_dates = {str(item.get("id") or item.get("name")): item.get("created") or 0
                                    for item in items if isinstance(item, dict)}
                names = sorted(str(item.get("id") or item.get("name")) for item in items)
                names = [n for n in names if not _NOT_TEXT_MODEL.search(n)]
                extra = [m for m in UNLISTED_FREE.get(self.id, []) if m not in names]
                if extra:  # GLM: its free models are not listed; shown first, marked "free"
                    self.free_models = frozenset(UNLISTED_FREE[self.id])
                    names = sorted(self.free_models) + [n for n in names if n not in self.free_models]
                first = [m for m in WORKING_FIRST.get(self.id, []) if m in names]
                if first:
                    self.free_models = frozenset(first)
                return first + [n for n in names if n not in first]
            free, paid = [], []
            for item in items:
                outputs = (item.get("architecture") or {}).get("output_modalities") or ["text"]
                if outputs != ["text"]:
                    continue  # music, images...
                price = item.get("pricing") or {}
                no_charge = str(price.get("prompt")) in ("0", "0.0") and str(price.get("completion")) in ("0", "0.0")
                (free if no_charge or str(item["id"]).endswith(":free") else paid).append(str(item["id"]))
            self.free_models = frozenset(free)
            return sorted(free) + sorted(paid)
        except (ValueError, AttributeError, TypeError, KeyError):
            return []

    def check_reachable(self):
        """Local server: a quick request first, so that a wrong address or a server that does not listen
        on the network fails in seconds with a clear message (requests to a local model wait 5 minutes)."""
        http = HttpClient(timeout=REACH_TIMEOUT) if isinstance(self.http, HttpClient) else self.http
        try:
            http.get(self.base_url + "/models", headers=self._headers())
        except NetworkError as err:
            raise UnreachableError("%s: no answer from %s (%s)" % (self.name, self.base_url, err))

    def test(self, target="fr"):
        if self.local:
            self.check_reachable()
        available = self.models()
        try:
            return LLMEngine.test(self, target)
        except (ConfigError, EngineError) as err:
            # Some services accept models they do not list (GLM's free ones): the model is only judged
            # missing when the translation itself fails.
            if "not available (" in str(err):
                raise  # retired, or not offered to this account: the service's own reason
            if available and self.model and self.model not in available:
                raise ConfigError("%s: model %r not found. Available: %s" % (
                    self.name, self.model, ", ".join(available[:15])))
            raise


def _retry_after(resp):
    value = resp.header("Retry-After")
    try:
        if value:
            return float(value)
    except ValueError:
        pass
    match = re.search(r"try again in ([\d.]+)(ms|s)", resp.text)
    if match:
        seconds = float(match.group(1))
        return seconds / 1000.0 if match.group(2) == "ms" else seconds
    return None


def _first_header(resp, names):
    for name in names:
        value = resp.header(name)
        if value not in (None, ""):
            return value
    return None


def _seconds(value):
    """Seconds of "4", "1.5", "20ms", "6m0s", "1m30.5s" (formats of the ratelimit headers)."""
    if value in (None, ""):
        return None
    text = str(value).strip()
    try:
        return float(text)
    except ValueError:
        pass
    total, found = 0.0, False
    for number, unit in re.findall(r"([\d.]+)(ms|h|m|s)", text):
        found = True
        total += float(number) * {"ms": 0.001, "s": 1, "m": 60, "h": 3600}[unit]
    return total if found else None


def _detail(body):
    """The explanation of an error answer ("detail", or "error.message"), on one line."""
    try:
        data = json.loads(body)
        text = data.get("detail") or (data.get("error") or {}).get("message") or data.get("title") or ""
    except (ValueError, AttributeError):
        text = body
    return " ".join(str(text).split())[:160]
