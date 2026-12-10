# -*- coding: utf-8 -*-
"""Every translation service the add-on knows, with its settings section and default order.

Each service has its own settings (on/off, key, model, priority). The enabled and configured
services form a chain, tried from the lowest priority number to the highest: when one fails
(invalid key, quota, too many requests...), the next one takes over.
"""


class Service(object):
    def __init__(self, id, name, section, priority, kind="openai", url="", model="", key=True,
                 enabled=False, url_editable=False, strings=None):
        self.id = id
        self.name = name
        # ai_free / free: no account, never charged; ai_quota / quota: free up to a quota, paid beyond when the
        # user turns billing on (2026-12-02, user request: "free" said of services that can be paid); ai_paid /
        # paid: trial credits at most; ai_local / local: the user's own computer.
        self.section = section
        self.priority = priority  # default position in the chain (1 = tried first)
        self.kind = kind  # engine class: openai (OpenAI-compatible), or the engine id
        self.url = url  # address of an OpenAI-compatible service
        self.model = model  # suggested model (the user can change it)
        self.key = key  # an API key is required
        self.enabled = enabled  # enabled by default (services that need nothing)
        self.url_editable = url_editable  # local servers and custom services only
        self.strings = strings  # (name, help line) string ids; set below for the first services
        # Prefix of its settings ids ("<prefix>_enabled"...): the id, except for OpenAI, whose former
        # "openai_api_key" / "openai_model" belong to the OpenAI-compatible service of 0.23 (kept hidden).
        self.prefix = "oai" if id == "openai" else id


# Default order (user decision, 0.24.0): paid AIs and the best AIs first (Qwen and Kimi after xAI),
# then DeepL / Microsoft,
# AI on this network, Google, its Mozhi front-ends, the free AI tiers, then the slow free services.
SERVICES = [
    Service("claude", "Claude (Anthropic)", "ai_paid", 1, kind="claude", model="claude-opus-5-5"),
    Service("openai", "OpenAI", "ai_paid", 2, url="https://api.openai.com/v1", model="gpt-4o-mini"),
    Service("gemini", "Gemini (Google)", "ai_quota", 3, kind="gemini", model="gemini-flash-lite-latest"),
    Service("deepseek", "DeepSeek", "ai_paid", 4, url="https://api.deepseek.com/v1", model="deepseek-chat"),
    Service("mistral", "Mistral", "ai_paid", 5, url="https://api.mistral.ai/v1", model="mistral-small-latest"),  # no free plan any more (user, 2026-12-02)
    Service("xai", "xAI (Grok)", "ai_paid", 6, url="https://api.x.ai/v1", model="grok-3-mini"),
    Service("together", "Together AI", "ai_paid", 9, url="https://api.together.xyz/v1",
            model="meta-llama/Llama-3.3-70B-Instruct-Turbo"),
    Service("custom", "OpenAI-compatible", "ai_paid", 10, key=False, url_editable=True),
    Service("deepl", "DeepL", "quota", 11, kind="deepl"),
    Service("azure", "Microsoft Translator", "quota", 12, kind="azure"),
    Service("ollama", "Ollama", "ai_local", 13, url="http://localhost:11434/v1", model="qwen2.5:7b", key=False,
            url_editable=True),
    Service("lmstudio", "LM Studio", "ai_local", 14, url="http://localhost:1234/v1", key=False, url_editable=True),
    Service("google", "Google Translate", "free", 15, kind="google", key=False, enabled=True),
    Service("mozhi", "Mozhi", "free", 16, kind="mozhi", key=False, enabled=True),
    Service("groq", "Groq", "ai_quota", 17, url="https://api.groq.com/openai/v1", model="openai/gpt-oss-120b"),  # 0.37.0~beta17: llama gone
    Service("cerebras", "Cerebras", "ai_paid", 18, url="https://api.cerebras.ai/v1", model="llama-3.3-70b"),
    Service("openrouter", "OpenRouter", "ai_quota", 19, url="https://openrouter.ai/api/v1",
            model="google/gemma-4-31b-it:free"),
    Service("libretranslate", "LibreTranslate", "local", 24, kind="libretranslate", key=False),
    Service("mymemory", "MyMemory", "free", 25, kind="mymemory", key=False, enabled=True),
    # 0.24.0~beta3 (user request): Chinese AI services, international addresses.
    Service("qwen", "Qwen (Alibaba)", "ai_paid", 7, url="https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
            model="qwen-plus", strings=(33070, 33073)),
    Service("kimi", "Kimi (Moonshot)", "ai_paid", 8, url="https://api.moonshot.ai/v1", model="kimi-latest",
            strings=(33071, 33074)),
    Service("glm", "GLM (Z.ai)", "ai_quota", 20, url="https://api.z.ai/api/paas/v4", model="glm-4.5-flash",
            strings=(33072, 33075)),
    # 0.27.0 (user request): more free AI. Cloudflare needs the account id; OVH works without a key
    # (2 requests per minute and per model), a key raises the limit. 0.32.0 (user decision): OVH on by
    # default, after Google and Mozhi and before MyMemory (5,000 characters a day without an e-mail).
    Service("nvidia", "NVIDIA NIM", "ai_quota", 21, url="https://integrate.api.nvidia.com/v1",
            model="nvidia/nemotron-3.5-super-vl-120b-a12b", strings=(33130, 33133)),
    Service("cloudflare", "Cloudflare Workers AI", "ai_quota", 22,
            url="https://api.cloudflare.com/client/v4/accounts/{account}/ai/v1",
            model="@cf/mistralai/mistral-small-3.1-24b-instruct", strings=(33131, 33134)),
    Service("ovh", "OVHcloud AI Endpoints", "ai_free", 23, url="https://oai.endpoints.kepler.ai.cloud.ovh.net/v1",
            model="Mistral-Small-3.2-24B-Instruct-2506", key=False, enabled=True, strings=(33132, 33135)),
    # 0.30.0 (user request): many open models at low prices (no free model any more, $1 offered).
    Service("siliconflow", "SiliconFlow", "ai_paid", 26, url="https://api.siliconflow.com/v1",
            model="deepseek-ai/DeepSeek-V4.1-Flash", strings=(33186, 33187)),
]
for _index, _service in enumerate(SERVICES):
    if _service.strings is None:  # the first 19 services: names 33010-33028, help lines 33030-33048
        _service.strings = (33010 + _index, 33030 + _index)

BY_ID = {service.id: service for service in SERVICES}
OPENAI_COMPATIBLE = [service.id for service in SERVICES if service.kind == "openai"]


def get(service_id):
    return BY_ID.get(service_id)


def order(priorities):
    """Service ids sorted by priority (``{id: number}``, default order for the others and for ties)."""
    return [s.id for s in sorted(SERVICES, key=lambda s: (priorities.get(s.id, s.priority), s.priority))]


FREE_SECTIONS = ("ai_free", "free", "ai_quota", "quota", "ai_local", "local")  # nothing to pay to start


def menu_order():
    """Services of the "Translation engine" / "Fallback engine" menus: the free ones first (free AI, free
    services, local), then the paid ones, each in the default order (user request, 0.26.0)."""
    default = order({})
    return ([sid for sid in default if BY_ID[sid].section in FREE_SECTIONS]
            + [sid for sid in default if BY_ID[sid].section not in FREE_SECTIONS])


# 2026-12-08 (user report: "... set aside until its settings change (key refused): ..." cut by the message box):
# short names in the messages (the whole names stay in the settings)
SHORT = {"claude": "Claude", "openai": "OpenAI", "gemini": "Gemini", "deepseek": "DeepSeek", "mistral": "Mistral",
         "xai": "Grok", "together": "Together", "custom": "OpenAI-compatible", "deepl": "DeepL", "azure": "Microsoft",
         "ollama": "Ollama", "lmstudio": "LM Studio", "google": "Google", "mozhi": "Mozhi", "groq": "Groq",
         "cerebras": "Cerebras", "openrouter": "OpenRouter", "libretranslate": "LibreTranslate",
         "mymemory": "MyMemory", "qwen": "Qwen", "kimi": "Kimi", "glm": "GLM", "nvidia": "NVIDIA",
         "cloudflare": "Cloudflare", "ovh": "OVHcloud", "siliconflow": "SiliconFlow"}


def short_name(service):
    """Short name of a service (an id, or an engine with ``id`` / ``name``)."""
    sid = service if isinstance(service, str) else getattr(service, "id", "")
    if sid in SHORT:
        return SHORT[sid]
    return getattr(service, "name", None) or (BY_ID[sid].name if sid in BY_ID else str(service))
