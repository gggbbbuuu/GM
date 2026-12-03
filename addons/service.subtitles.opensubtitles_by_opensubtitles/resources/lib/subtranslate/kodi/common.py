# -*- coding: utf-8 -*-
"""Shared Kodi helpers: add-on handle, strings, logging, settings, VFS."""
import json
import logging
import os
import re

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

from .. import engines, features, languages
from ..cache import Cache
from . import ADDON_ID

ADDON = xbmcaddon.Addon(ADDON_ID)
ADDON_NAME = ADDON.getAddonInfo("name")
ADDON_ICON = ADDON.getAddonInfo("icon")
PROFILE_DIR = xbmcvfs.translatePath(ADDON.getAddonInfo("profile"))
ADDON_PATH = xbmcvfs.translatePath(ADDON.getAddonInfo("path"))


def tr(string_id, *args):
    text = ADDON.getLocalizedString(string_id)
    return text % args if args else text


def lang_name(code):
    """Localized name of a language (falls back to the code)."""
    for i, lang in enumerate(languages.LANGUAGES):
        if lang.code == languages.normalize(code):
            return tr(32100 + i)
    return code or "?"


ERROR_MESSAGES = {
    "auth_error": 32210,
    "quota_error": 32211,
    "rate_limit": 32212,
    "unsupported_language": 32213,
    "network": 32214,
    "same_language": 32215,
    "invalid_subtitle": 32216,
    "config_error": 32221,
    "google_blocked": 32870,
    "local_unreachable": 33086,
}


def error_message(code, message=""):
    """Localized message for a TranslationError code."""
    string_id = ERROR_MESSAGES.get(code)
    return tr(string_id) if string_id else tr(32217, message or "?")


# -- logging -----------------------------------------------------------------
class _KodiHandler(logging.Handler):
    def __init__(self, debug):
        logging.Handler.__init__(self)
        self.debug = debug

    def emit(self, record):
        if record.levelno >= logging.ERROR:
            level = xbmc.LOGERROR
        elif record.levelno >= logging.WARNING:
            level = xbmc.LOGWARNING
        else:
            level = xbmc.LOGINFO if self.debug else xbmc.LOGDEBUG
        try:
            xbmc.log("[%s] %s" % (ADDON_ID, self.format(record)), level)
        except Exception:  # pragma: no cover - never break on logging
            pass


def _proc_values(path, names):
    values = {}
    try:
        with open(path) as handle:
            for line in handle:
                key, _, rest = line.partition(":")
                if key in names:
                    values[key] = int(rest.split()[0]) // 1024  # kB -> MB
    except (IOError, OSError, ValueError, IndexError):
        pass
    return values


def log_memory(event, collected=None):
    """0.40.5~beta2 (user request): with the detailed log, Kodi's memory at the start and the end of each video
    (Linux / Android: the whole Kodi process, its peak, and the memory left on the device), to see whether it
    grows during a session. Nothing on systems without /proc (Windows)."""
    logger = logging.getLogger("subtranslate")
    if not any(getattr(handler, "debug", False) for handler in logger.handlers):
        return  # only with SubTranslate's detailed log
    own = _proc_values("/proc/self/status", ("VmRSS", "VmHWM"))
    free = _proc_values("/proc/meminfo", ("MemAvailable", "MemTotal"))
    if not own and not free:
        return
    import gc

    logger.debug("Memory (%s): Kodi %s MB (peak %s MB), device %s MB free of %s MB; Python objects %d%s",
                 event, own.get("VmRSS", "?"), own.get("VmHWM", "?"), free.get("MemAvailable", "?"),
                 free.get("MemTotal", "?"), len(gc.get_objects()),
                 "" if collected is None else ", %d freed" % collected)


def setup_logging(debug):
    logger = logging.getLogger("subtranslate")
    logger.handlers = [_KodiHandler(debug)]
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    return logger


# -- JSON-RPC ------------------------------------------------------------------
def jsonrpc(method, **params):
    request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    try:
        return json.loads(xbmc.executeJSONRPC(json.dumps(request))).get("result")
    except (ValueError, TypeError):
        return None


def kodi_setting(setting_id):
    result = jsonrpc("Settings.GetSettingValue", setting=setting_id)
    return result.get("value") if isinstance(result, dict) else None


def _setting(addon, kind, setting_id, default):
    """Value of a setting, or ``default`` when Kodi does not know it.

    Kodi raises "Invalid setting type" for an id missing from settings.xml (a setting removed in a
    later version is only known while the user's settings file still holds its value)."""
    try:
        return getattr(addon, "getSetting" + kind)(setting_id)
    except Exception:
        return default


def _set(addon, kind, setting_id, value):
    """Change a setting; False when Kodi does not know it."""
    try:
        return getattr(addon, "setSetting" + kind)(setting_id, value) is not False
    except Exception:
        return False


def _string_list(addon, setting_id):
    """Value of a list[string] setting (multiple choice), as a list."""
    try:
        values = addon.getSettings().getStringList(setting_id)
    except Exception:  # older API or setting missing
        raw = addon.getSetting(setting_id) or ""
        values = [v for v in raw.replace("|", ",").split(",")]
    return [v.strip() for v in values if v and v.strip()]


# -- default subtitle service of Kodi -----------------------------------------
# Kodi settings > Player > Language > Download services: the service Kodi opens (and searches with) first
# in the subtitle window, for movies and for TV shows.
DEFAULT_SERVICE_SETTINGS = ("subtitles.movie", "subtitles.tv")


def is_default_service():
    return all(kodi_setting(setting) == ADDON_ID for setting in DEFAULT_SERVICE_SETTINGS)


def make_default_service():
    """Set SubTranslate as Kodi's default subtitle service (movies and TV shows); True on success."""
    results = [jsonrpc("Settings.SetSettingValue", setting=setting, value=ADDON_ID)
               for setting in DEFAULT_SERVICE_SETTINGS]
    return all(result is True for result in results) and is_default_service()


# -- things said once ----------------------------------------------------------
# Remembered as settings which settings.xml does not declare: Kodi creates them (hidden) and keeps them in the
# settings.xml of the add-on's profile folder. A new Addon object each time: it reads the values saved now.
def remembered(setting_id):
    return xbmcaddon.Addon(ADDON_ID).getSetting(setting_id) == "true"


def remember(setting_id):
    xbmcaddon.Addon(ADDON_ID).setSetting(setting_id, "true")


# -- communication with the background service ------------------------------
STATUS_PROPERTY = "%s.status" % ADDON_ID
SERVICE_PROPERTY = "%s.service" % ADDON_ID
OWNER_PROPERTY = "%s.service_owner" % ADDON_ID  # 0.37.0~beta19: the service instance in charge


def home_window():
    return xbmcgui.Window(10000)


def service_running():
    return home_window().getProperty(SERVICE_PROPERTY) == "ready"


def get_status():
    try:
        return json.loads(home_window().getProperty(STATUS_PROPERTY) or "{}")
    except ValueError:
        return {}


def set_status(status):
    home_window().setProperty(STATUS_PROPERTY, json.dumps(status))


def notify_service(message, data):
    """Send a message to the service (received as ``Other.<message>``)."""
    jsonrpc("JSONRPC.NotifyAll", sender=ADDON_ID, message=message, data=data)


# -- settings ------------------------------------------------------------------
def _engine_config(a, service, batch_size):
    """Settings of one translation service, as given to its engine."""
    sid, pre = service.id, service.prefix

    def string(setting_id):
        return _setting(a, "String", setting_id, "")  # Ollama / LM Studio have no key setting
    if service.kind == "openai":
        return {"preset": sid, "api_key": string(pre + "_api_key"),
                "model": string(pre + "_model"), "batch_size": batch_size,
                "base_url": string(pre + "_url") if service.url_editable else "",
                "account_id": string(pre + "_account_id") if sid == "cloudflare" else ""}
    if service.kind in ("claude", "gemini"):
        return {"api_key": string(pre + "_api_key"), "model": string(pre + "_model"),
                "batch_size": batch_size}
    if sid == "deepl":
        return {"api_key": string("deepl_api_key")}
    if sid == "azure":
        return {"api_key": string("azure_api_key"), "region": string("azure_region")}
    if sid == "mymemory":
        return {"email": string("mymemory_email")}
    if sid == "libretranslate":
        return {"url": string("libretranslate_url"),
                "api_key": string("libretranslate_api_key")}
    return {}


def _forget_unusable_model(a, service, config):
    """A saved model that cannot translate (guard, speech, embedding... chosen before 0.28.1) is cleared:
    the settings then show the suggested model, which is used (0.28.2, nothing for the user to do)."""
    from ..engines import openai_compat

    model = (config.get("model") or "").strip()
    if service.kind == "openai" and model and openai_compat._NOT_TEXT_MODEL.search(model):
        logging.getLogger("subtranslate").info("%s: model %s cannot translate, the suggested model is used",
                                               service.name, model)
        config["model"] = ""
        _set(a, "String", service.prefix + "_model", "")


SERVICES_VERSION = 1  # settings layout of the translation services (1 = one section per service, 0.24.0)


def migrate_services(a):
    """Once: turn the settings of 0.23 and before (main engine, fallback, one OpenAI-compatible
    service) into the per-service settings. Keys, model and address are kept; the services that
    were used or that have a key are enabled; a main engine other than Google stays first."""
    if _setting(a, "Int", "services_version", 0) >= SERVICES_VERSION:
        return
    used = [_setting(a, "String", "engine", "") or "google", _setting(a, "String", "fallback_engine", "")]
    preset = _setting(a, "String", "openai_preset", "") or "groq"
    if preset not in engines.catalog.OPENAI_COMPATIBLE:
        preset = "custom"
    if "openai" in used:
        used = [preset if e == "openai" else e for e in used]
        target = engines.catalog.get(preset)
        for old, new in (("openai_api_key", "_api_key"), ("openai_model", "_model")):
            if _setting(a, "String", old, ""):
                _set(a, "String", target.prefix + new, _setting(a, "String", old, ""))
        if _setting(a, "String", "openai_base_url", "") and target.url_editable:
            _set(a, "String", target.prefix + "_url", _setting(a, "String", "openai_base_url", ""))
    keys = {"deepl": "deepl_api_key", "gemini": "gemini_api_key", "azure": "azure_api_key",
            "libretranslate": "libretranslate_url"}
    for sid, service in engines.catalog.BY_ID.items():
        if sid in used or (sid in keys and _setting(a, "String", keys[sid], "")):
            _set(a, "Bool", service.prefix + "_enabled", True)
    # The former main engine stays first (unless Google, the former default), the fallback second.
    if used[0] != "google" and used[0] in engines.catalog.BY_ID:
        _set(a, "String", "first_service", used[0])
    if used[1] in engines.catalog.BY_ID and used[1] != used[0]:
        _set(a, "String", "second_service", used[1])
    _set(a, "Int", "services_version", SERVICES_VERSION)


CARDS_VERSION = 2


def migrate_cards(a):
    """Once per step.
    1 (0.37.0~beta20): "Learn with the original version" (beta18-19) also detected the track chosen in Kodi's
      menu; that is now the option "Track of the video chosen in Kodi's menu": kept on for those users.
    2 (0.37.0~beta21, user request): the AI service of the cards is OVHcloud by default (was "Automatic"); those
      who already used the cards keep "Automatic"."""
    version = _setting(a, "Int", "cards_version", 0)
    if version >= CARDS_VERSION:
        return
    if version < 1 and _setting(a, "Bool", "cards_learn", False):
        _set(a, "Bool", "cards_embedded", True)
    if version < 2 and (version >= 1 or _setting(a, "Bool", "cards_enabled", False)) \
            and _setting(a, "String", "cards_service", "ovh") == "ovh":
        _set(a, "String", "cards_service", "auto")
    _set(a, "Int", "cards_version", CARDS_VERSION)


def migrate_hi(a):
    """0.40.9~beta2 (user request): "Prefer subtitles without hearing-impaired notes" (on / off) became "Subtitles
    for the hearing impaired" (avoid / no preference / prefer): those who had turned it off keep no preference.
    Once (``hi_version``)."""
    if _setting(a, "Int", "hi_version", 0) >= 1:
        return
    if _setting(a, "Bool", "prefer_no_hi", True) is False:
        _set(a, "String", "hi_mode", "any")
    _set(a, "Int", "hi_version", 1)


class Settings(object):
    def __init__(self, addon=None):
        # A new Addon object each time: a long-lived one (the service) would keep
        # the values read when it was created and miss later changes.
        a = addon or xbmcaddon.Addon(ADDON_ID)
        self.target_language = a.getSettingString("target_language") or "auto"
        self.source_languages = _string_list(a, "source_languages")
        # "source_language" (single choice before 0.21.0) is no longer read: Kodi logged "Invalid setting
        # type" on every start for it (0.28.1).
        try:
            migrate_services(a)
        except Exception:  # never prevent the add-on from working
            logging.getLogger("subtranslate").exception("Migration of the translation services failed")
        try:
            migrate_cards(a)
        except Exception:
            logging.getLogger("subtranslate").exception("Migration of the Context Cards settings failed")
        try:
            migrate_hi(a)
        except Exception:
            logging.getLogger("subtranslate").exception("Migration of the hearing-impaired setting failed")
        self.max_line_length = a.getSettingInt("max_line_length") or 42
        self.rewrap = a.getSettingBool("rewrap")
        self.save_next_to_video = a.getSettingBool("save_next_to_video")
        self.notify = a.getSettingBool("notify")
        self.cache_enabled = a.getSettingBool("cache_enabled")
        self.debug = a.getSettingBool("debug")
        # 0.40.5~beta4; feature/lektor: not read when left out of the build (no such setting: Kodi logged
        # "EXCEPTION: Invalid setting type" at each start of the VoiceOver variant)
        self.usage_stats = bool(_setting(a, "Bool", "usage_stats", True)) if features.USAGE_STATS else False
        self.formality = a.getSettingString("formality") or "default"
        self.progress_mode = a.getSettingString("progress_mode") or "ask"
        self.first_window_minutes = a.getSettingInt("first_window_minutes") or 2
        self.pause_while_waiting = a.getSettingBool("pause_while_waiting")
        self.auto_on_play = a.getSettingBool("auto_on_play")
        self.include_other_addons = a.getSettingBool("include_other_addons")
        self.remove_sdh = a.getSettingBool("remove_sdh")
        self.bilingual = a.getSettingBool("bilingual")
        self.bilingual_layout = a.getSettingString("bilingual_layout") or "stacked"
        self.bilingual_swap = a.getSettingBool("bilingual_swap")
        self.bilingual_positions = {
            "stack_position": a.getSettingInt("stack_position"),
            "stack_spacing": a.getSettingInt("stack_spacing"),
            "split_top": a.getSettingInt("split_top"),
            "split_bottom": a.getSettingInt("split_bottom"),
            "side_left": a.getSettingInt("side_left"),
            "side_right": a.getSettingInt("side_right"),
            "side_linked": a.getSettingBool("side_linked"),
        }
        self.translation_size = a.getSettingInt("translation_size") or 100
        self.source_size = a.getSettingInt("source_size") or 75
        self.translation_color = a.getSettingString("translation_color") or "white"
        self.source_color = a.getSettingString("source_color") or "light_yellow"
        self.source_italic = a.getSettingBool("source_italic")
        self.subtitle_background = a.getSettingBool("subtitle_background")
        self.load_both = a.getSettingBool("load_both")
        self.online_enabled = a.getSettingBool("online_enabled")
        self.presearch = a.getSettingBool("presearch")
        self.search_memory = a.getSettingInt("search_memory")  # minutes, 0 = never kept
        self.hi_mode = _setting(a, "String", "hi_mode", "avoid") or "avoid"  # 0.40.9~beta2: avoid / any / prefer
        self.prefer_no_hi = self.hi_mode == "avoid"
        self.provider_configs = {
            "opensubtitles": {"state_dir": PROFILE_DIR,  # token and quota (0.35.0); no user key any more
                              "username": a.getSettingString("os_username"),
                              "password": a.getSettingString("os_password"),
                              "enabled": True},
            "subdl": {"api_key": a.getSettingString("subdl_api_key"), "enabled": True},
            "subsource": {"api_key": a.getSettingString("subsource_api_key"), "enabled": True},
            "yify": {"enabled": a.getSettingBool("yify_enabled")},
            "opensubtitles_org": {"enabled": a.getSettingBool("osorg_enabled")},
            "gestdown": {"enabled": a.getSettingBool("gestdown_enabled")},
            "bsplayer": {"enabled": a.getSettingBool("bsplayer_enabled")},
            "subztv": {"enabled": a.getSettingBool("subztv_enabled")},
        }
        self.send_media_info = a.getSettingBool("llm_send_media_info")
        # Context Cards (0.37.0): read with defaults, the tab is missing from builds without the function.
        self.cards_enabled = bool(_setting(a, "Bool", "cards_enabled", False))
        self.cards_service = _setting(a, "String", "cards_service", "ovh") or "ovh"  # beta21: OVHcloud by default
        self.cards_backup = _setting(a, "String", "cards_backup", "none") or "none"  # beta15
        self.cards_language = _setting(a, "String", "cards_language", "auto") or "auto"  # beta18
        self.cards_pause_shown_only = bool(_setting(a, "Bool", "cards_pause_shown_only", False))  # beta18
        self.cards_level = _setting(a, "String", "cards_level", "intermediate") or "intermediate"
        self.cards_density = _setting(a, "String", "cards_density", "normal") or "normal"
        # 0.39.2~beta8 (user request): downloaded subtitles synchronised on a text track of the video
        self.sync_video_track = _setting(a, "String", "sync_video_track", "local") or "local"
        # 0.39.2~beta12 (user request): sync by ear: reminder of the 2nd point, measured reaction time
        reaction = _setting(a, "Int", "ear_reaction_ms", 300)
        self.ear_reaction_ms = 300 if reaction is None else max(0, min(1000, int(reaction)))
        # 0.40.2~beta3: the language of the line to look for (auto: heard when written like yours, else yours)
        self.ear_line_language = _setting(a, "String", "ear_line_language", "auto") or "auto"
        # 0.39.2~beta5 (user request): cards also when the audio is in the language of the explanations
        self.cards_same_language = bool(_setting(a, "Bool", "cards_same_language", False))
        from ..context_cards import KINDS

        self.cards_kinds = [kind for kind in KINDS if _setting(a, "Bool", "cards_" + kind, True)]
        self.cards_as_is = bool(_setting(a, "Bool", "cards_as_is", True))
        self.cards_auto = bool(_setting(a, "Bool", "cards_auto", True))  # 0.37.0~beta4
        self.cards_progress = _setting(a, "String", "cards_progress", "first") or "first"
        self.cards_pause_panel = bool(_setting(a, "Bool", "cards_pause_panel", True))  # 0.37.0~beta5
        self.cards_embedded = bool(_setting(a, "Bool", "cards_embedded", False))  # beta6: tracks of the video
        self.cards_early = bool(_setting(a, "Bool", "cards_early", True))  # beta12: first cards shown early
        self.message_style = _setting(a, "String", "message_style", "box") or "box"  # beta11: box or notifications
        self.cards_seconds = _setting(a, "Int", "cards_seconds", 7) or 7
        self.cards_display = _setting(a, "String", "cards_display", "card") or "card"  # 0.38.0~beta1
        self.cards_position = _setting(a, "String", "cards_position", "right") or "right"
        self.cards_size = _setting(a, "Int", "cards_size", 100) or 100
        opacity = _setting(a, "Int", "cards_opacity", 70)
        self.cards_opacity = 70 if opacity is None else opacity
        batch_size = a.getSettingInt("llm_batch_size") or 80
        self.engine_configs = {}
        self.enabled = {}
        self.priorities = {}
        # First and second services chosen in General (0.25.0): "auto" = by priority.
        self.first_service = _setting(a, "String", "first_service", "auto") or "auto"
        self.second_service = _setting(a, "String", "second_service", "auto") or "auto"
        # Then the other enabled services, by priority (0.25.0~beta5); off: the primary and secondary only.
        self.other_services = _setting(a, "Bool", "other_services", True)
        # Failures in a row before giving way (0.29.0): translation services (temporary failures) / sources
        self.service_failures = a.getSettingInt("service_failures") or 2
        self.source_failures = a.getSettingInt("source_failures") or 5
        for service in engines.catalog.SERVICES:
            self.enabled[service.id] = a.getSettingBool(service.prefix + "_enabled")
            self.priorities[service.id] = a.getSettingInt(service.prefix + "_priority") or service.priority
            self.engine_configs[service.id] = _engine_config(a, service, batch_size)
            _forget_unusable_model(a, service, self.engine_configs[service.id])

    def configured(self, service_id):
        """Enabled and with what the service needs (key, server address)."""
        service = engines.catalog.get(service_id)
        config = self.engine_configs.get(service_id, {})
        if service is None or not (self.enabled.get(service_id) or service_id in self.chosen()):
            return False
        if service.key and not (config.get("api_key") or "").strip():
            return False
        if service_id == "libretranslate" and not (config.get("url") or "").strip():
            return False
        if service_id == "cloudflare" and not (config.get("account_id") or "").strip():
            return False
        if service.url_editable and not (config.get("base_url") or service.url):
            return False
        return True

    def chosen(self):
        """The first and second services chosen in General (a chosen service needs no switch)."""
        return [sid for sid in (self.first_service, self.second_service) if sid in engines.catalog.BY_ID]

    def _arrange(self, ids):
        """``ids`` (in priority order) with the chosen primary service first and the secondary one second.
        "By priority" for the primary: the top of the list; for the secondary: the next one. Without
        "Then the other services", only these two."""
        rest = [sid for sid in ids if sid not in self.chosen()]
        first = self.first_service if self.first_service in ids else None
        second = self.second_service if self.second_service in ids and self.second_service != first else None
        head = [first] if first else rest[:1]
        rest = [sid for sid in rest if sid not in head]
        arranged = head + ([second] if second else []) + rest
        return arranged if self.other_services else arranged[:2]

    def ordered_services(self):
        """Ids of the enabled (or chosen) services, configured or not, in the order they are used."""
        ids = [sid for sid in engines.catalog.order(self.priorities)
               if self.enabled.get(sid) or sid in self.chosen()]
        return self._arrange(ids)

    def service_order(self):
        """Ids of the services used, in order: enabled (or chosen) and configured."""
        return self._arrange([sid for sid in engines.catalog.order(self.priorities) if self.configured(sid)])

    def engine_chain(self, skip_paused=True):
        """Every enabled and configured service, by priority: the next one takes over when one fails.
        Services set aside for a while (``engine_health``) are left out, unless all of them are."""
        order = self.service_order()
        if skip_paused and len(order) > 1:
            from . import engine_health

            order = engine_health.filter_chain(order, self.engine_configs)
        chain = [watch_model(engines.create(sid, self.engine_configs.get(sid))) for sid in order]
        if not chain:
            chain.append(engines.create("google"))
        return chain

    # -- output format -----------------------------------------------------------
    @property
    def output_extension(self):
        return BILINGUAL_EXT if self.bilingual else SIMPLE_EXT

    def bilingual_style(self):
        from .. import bilingual

        return bilingual.Style(self.bilingual_layout, self.translation_size, self.source_size,
                               self.translation_color, self.source_color, self.source_italic,
                               self.subtitle_background, swap=self.bilingual_swap, **self.bilingual_positions)

    def render_output(self, source_cues, translated_srt):
        """Text of the file given to Kodi: the translation (SRT) or both languages (ASS)."""
        if not self.bilingual:
            return translated_srt
        from .. import bilingual

        return bilingual.render_from_srt(source_cues, translated_srt, self.bilingual_style())

    def pipeline_options(self, target, video):
        from .. import pipeline

        # The language of the chosen subtitle is always detected (and confirmed by the engine): the
        # "preferred source language" only chooses which languages are searched, and their order.
        return pipeline.Options(
            target, None, self.max_line_length, self.rewrap,
            formality=self.formality,
            media=media_info() if self.send_media_info and video else None,
            remove_sdh=self.remove_sdh,
        )

    def provider(self, provider_id):
        from .. import providers

        return providers.create(provider_id, self.provider_configs.get(provider_id))

    def providers(self):
        """Enabled and configured online providers, in priority order."""
        from .. import providers

        if not self.online_enabled:
            return []
        from . import health

        result = []
        for provider_id in providers.PROVIDERS:
            config = self.provider_configs.get(provider_id, {})
            instance = providers.create(provider_id, config)
            if config.get("enabled") and instance.configured:
                if instance.auto_disable and health.is_disabled(provider_id):
                    continue  # switched off after repeated failures, until its next attempt
                result.append(instance)
        return result

    def switched_off(self):
        """``[(provider, next attempt time)]``: enabled sources switched off after repeated failures."""
        from .. import providers
        from . import health

        if not self.online_enabled:
            return []
        result = []
        for provider_id, cls in providers.PROVIDERS.items():
            config = self.provider_configs.get(provider_id, {})
            if cls.auto_disable and config.get("enabled") and health.is_disabled(provider_id):
                result.append((providers.create(provider_id, config), health.next_try(provider_id)))
        return result

    def missing_keys(self):
        """Sources that need a personal API key that is not configured (shown in the details, hints)."""
        from .. import providers

        if not self.online_enabled:
            return []
        missing = []
        for provider_id in providers.PROVIDERS:
            instance = providers.create(provider_id, self.provider_configs.get(provider_id))
            if instance.requires_key and not instance.configured:
                missing.append(instance)
        return missing

    def cache(self):
        return Cache(os.path.join(PROFILE_DIR, "cache")) if self.cache_enabled else None

    def resolve_target(self, preferred=None):
        """Target language: setting, else Kodi's preferred subtitle language."""
        if self.target_language and self.target_language != "auto":
            return self.target_language
        for candidate in (preferred, kodi_setting("locale.subtitlelanguage"),
                          xbmc.getLanguage(xbmc.ISO_639_1)):
            code = languages.normalize(candidate) if candidate else None
            if code:
                return code
        return "en"


def media_info():
    """Description of the video being played, used as context by the AI engines."""
    def label(name):
        return xbmc.getInfoLabel("VideoPlayer.%s" % name)

    imdb = label("UniqueID(imdb)") or label("IMDBNumber")
    return {
        "show": label("TVShowTitle"),
        "title": label("Title") or label("OriginalTitle"),
        "season": label("Season"),
        "episode": label("Episode"),
        "year": label("Year"),
        "plot": label("Plot") or label("PlotOutline"),
        "imdb": imdb if imdb.startswith("tt") else "",
        "tmdb": label("UniqueID(tmdb)"),
        "tvdb": label("UniqueID(tvdb)"),
    }


# -- VFS -------------------------------------------------------------------------
def read_bytes(path, limit=8 * 1024 * 1024):
    handle = xbmcvfs.File(path, "rb")
    try:
        return bytes(handle.readBytes(limit))
    finally:
        handle.close()


def read_text(path):
    from .. import encoding

    return encoding.decode(read_bytes(path))[0]


def write_text(path, text):
    handle = xbmcvfs.File(path, "wb")
    try:
        return handle.write(bytearray(text.encode("utf-8")))
    finally:
        handle.close()


def join(folder, name):
    sep = "\\" if ("\\" in folder and "/" not in folder) else "/"
    return folder.rstrip("/\\") + sep + name


def dirname(path):
    index = max(path.rfind("/"), path.rfind("\\"))
    return path[: index + 1] if index >= 0 else ""


def basename(path):
    index = max(path.rfind("/"), path.rfind("\\"))
    return path[index + 1:]


def ensure_dir(path):
    if not xbmcvfs.exists(path if path.endswith(("/", "\\")) else path + "/"):
        xbmcvfs.mkdirs(path)


# -- single-language and bilingual versions of a translation ------------------------
SIMPLE_EXT = ".srt"
BILINGUAL_EXT = ".bilingual.ass"
ORIGINAL_EXT = ".original.srt"  # copy of the source cues: the display can be rebuilt without translating
LAST_OUTPUT_PROPERTY = "%s.lastoutput" % ADDON_ID


OUTPUT_DIR = "special://temp/subtranslate/out/"
KEEP_OUTPUTS = 30  # folders of the last translations kept in Kodi's temporary folder


def new_output_folder():
    """A new folder for the files of one translation (the oldest ones are removed)."""
    import shutil
    import time

    root = xbmcvfs.translatePath(OUTPUT_DIR)
    if not os.path.isdir(root):
        os.makedirs(root)
    folders = sorted((d for d in os.listdir(root) if d.isdigit()), key=int)
    for old in folders[:max(0, len(folders) - KEEP_OUTPUTS + 1)]:
        shutil.rmtree(os.path.join(root, old), ignore_errors=True)
    name = str(int(time.time() * 1000))
    while os.path.exists(os.path.join(root, name)):
        name = str(int(name) + 1)
    os.makedirs(os.path.join(root, name))
    return OUTPUT_DIR + name + "/"


def output_paths(base):
    """``(simple, bilingual, original)`` paths of an output (OutputNames, or an old-style base)."""
    if hasattr(base, "simple"):
        return base.simple, base.bilingual, base.original
    return base + SIMPLE_EXT, base + BILINGUAL_EXT, base + ORIGINAL_EXT


def write_both_outputs(settings, base, source_cues, translated_srt, cards=None, keep_names=False):
    """Write the translation (``EN»FR ... .fr.srt``) and both languages (``Dual EN»FR ... .fr.ass``).

    ``base``: ``filenames.OutputNames`` (or an old-style path without extension). Returns
    ``(preferred_path, preferred_text, alternate_path)`` according to the "bilingual" setting.
    Both are registered as SubTranslate outputs (never offered as sources).
    """
    from .. import bilingual
    from ..subtitle import compose_srt

    from . import context_cards

    bilingual_text = bilingual.render_from_srt(source_cues, translated_srt, settings.bilingual_style())
    simple_text = translated_srt
    if hasattr(base, "cards"):
        base.cards = False  # set again below when the cards are added
    if cards is None and hasattr(base, "cards"):  # made before (cache): shown at once (0.37.0)
        cards = context_cards.lookup(settings, source_cues, base.source_lang, base.target)
    # keep_names (0.39.2~beta5): cards taken away (the audio changed) in the same "Ctx" files, read again by Kodi
    if (cards or keep_names) and hasattr(base, "cards") and context_cards.enabled(settings):
        cards = cards or []
        from .. import context_cards as cards_module
        from ..subtitle import parse_srt

        # With the cards both versions are ASS files (named "... Ctx"); the plain translation is kept.
        base.cards = True
        style = context_cards.card_style(settings)
        simple_text = cards_module.add_to_ass(
            cards_module.single_ass(parse_srt(translated_srt), settings.subtitle_background), cards, style)
        bilingual_text = cards_module.add_to_ass(bilingual_text, cards, style)
    simple_path, bilingual_path, original_path = output_paths(base)
    write_text(simple_path, simple_text)
    write_text(bilingual_path, bilingual_text)
    write_text(original_path, compose_srt(source_cues))
    if hasattr(base, "translation"):
        write_text(base.translation, translated_srt)
    cache = settings.cache()
    if cache is not None:
        cache.register_output(translated_srt)
        cache.register_output(bilingual_text)
        if simple_text is not translated_srt:
            cache.register_output(simple_text)
    if settings.bilingual:
        return bilingual_path, bilingual_text, simple_path
    return simple_path, simple_text, bilingual_path


def remember_output(video, base, target=None):
    """Remember the versions of the last translation (bilingual switch, live display changes)."""
    simple, bilingual_path, original = output_paths(base)
    data = {"video": video or "", "simple": simple, "bilingual": bilingual_path, "original": original,
            "target": target or getattr(base, "target", "")}
    if hasattr(base, "translation"):
        data["translation"] = base.translation  # the plain translation (the simple version may carry cards)
    if hasattr(base, "to_dict"):
        data["names"] = base.to_dict()
    else:
        data["base"] = base
    home_window().setProperty(LAST_OUTPUT_PROPERTY, json.dumps(data))


def display_signature(settings):
    """Settings that change how a translated subtitle looks (applied live, without translating)."""
    return (settings.bilingual, settings.bilingual_style().signature(), settings.load_both,
            settings.max_line_length, settings.rewrap)


def cards_signature(settings):
    """Settings that change how the Context Cards look in the subtitle (0.39.2~beta1: applied live)."""
    from .context_cards import card_style

    return card_style(settings).signature()


def last_output():
    try:
        return json.loads(home_window().getProperty(LAST_OUTPUT_PROPERTY) or "{}")
    except ValueError:
        return {}


def current_subtitle_index():
    """Index of the subtitle stream shown by the video player (None if unknown)."""
    players = jsonrpc("Player.GetActivePlayers") or []
    for player in players:
        if player.get("type") == "video":
            props = jsonrpc("Player.GetProperties", playerid=player.get("playerid"),
                            properties=["currentsubtitle"]) or {}
            index = (props.get("currentsubtitle") or {}).get("index")
            return index if isinstance(index, int) else None
    return None


def current_subtitle_name():
    """Name of the subtitle stream shown (an external file: its name without the language and extension,
    then " (External)" in the interface language), None if unknown."""
    players = jsonrpc("Player.GetActivePlayers") or []
    for player in players:
        if player.get("type") == "video":
            props = jsonrpc("Player.GetProperties", playerid=player.get("playerid"),
                            properties=["currentsubtitle"]) or {}
            name = (props.get("currentsubtitle") or {}).get("name")
            return name if isinstance(name, str) else None
    return None


def current_subtitle():
    """``{"name", "language", "isexternal", "index"}`` of the subtitle stream shown, or {} (0.39.2~beta20)."""
    players = jsonrpc("Player.GetActivePlayers") or []
    for player in players:
        if player.get("type") == "video":
            props = jsonrpc("Player.GetProperties", playerid=player.get("playerid"),
                            properties=["currentsubtitle", "subtitleenabled"]) or {}
            current = props.get("currentsubtitle") or {}
            return current if isinstance(current, dict) and props.get("subtitleenabled", True) else {}
    return {}


def _stream_words(text):
    """0.40.4~beta10 (user's log: "... WEB-DL.fr.ass" shown by Kodi as "... WEB DL (External)"): names compared
    on their letters and digits only."""
    return " ".join(re.split(r"[\W_]+", text or "", flags=re.UNICODE)).strip().lower()


def _without_cards(words):
    return " ".join(w for w in words.split(" ") if w != "ctx")


def shown_file(name, paths, any_cards=False):
    """The file of ``paths`` whose stream is named ``name`` (``current_subtitle_name``), else None.

    ``any_cards`` (0.40.4~beta11, user's log): the same subtitle with or without its Context Cards ("Ctx" in the
    name) counts as the same (the sync by ear moves both)."""
    words = _stream_words(name)
    if any_cards:
        words = _without_cards(words)
    for path in paths:
        if not path:
            continue
        stem = basename(path).rsplit(".", 2)[0]  # "ST·Dual EN»FR Ctx Movie.fr.ass" -> "ST·Dual EN»FR Ctx Movie"
        if name == stem or name.startswith(stem + " "):
            return path
        own = _stream_words(stem)
        if any_cards:
            own = _without_cards(own)
        if own and (words == own or words.startswith(own + " ")):
            return path
    return None


def _audio_streams():
    """``(current, streams, video)`` of the video being played (``current``: code or ""), or None."""
    players = jsonrpc("Player.GetActivePlayers") or []
    for player in players:
        if player.get("type") == "video":
            props = jsonrpc("Player.GetProperties", playerid=player.get("playerid"),
                            properties=["currentaudiostream", "audiostreams"]) or {}
            current = languages.normalize((props.get("currentaudiostream") or {}).get("language") or "") or ""
            try:
                video = xbmc.Player().getPlayingFile()
            except RuntimeError:
                video = ""
            return current, props.get("audiostreams") or [], video
    return None


def _release_language(video):
    from ..matching import dubbed_language, filename_from_url

    return dubbed_language(filename_from_url(video or ""))


HEARD_FILE = "heard.json"  # 0.39.2~beta5: the language heard, as answered by the user, per video
HEARD_KEEP = 200
UNKNOWN = "-"  # "I don't know"
HEARD_ASKED_PROPERTY = "%s.heardasked." % ADDON_ID


def _heard_answers():
    try:
        with open(os.path.join(PROFILE_DIR, HEARD_FILE), encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (IOError, OSError, ValueError):
        return {}


def chosen_heard(video):
    """The user's answer for this video: a code, ``UNKNOWN`` ("I don't know"), or None (never asked)."""
    return _heard_answers().get(video) if video else None


def remember_heard(video, code):
    answers = _heard_answers()
    answers.pop(video, None)
    answers[video] = code or UNKNOWN
    while len(answers) > HEARD_KEEP:
        answers.pop(next(iter(answers)))
    try:
        ensure_dir(PROFILE_DIR)
        with open(os.path.join(PROFILE_DIR, HEARD_FILE), "w", encoding="utf-8") as handle:
            json.dump(answers, handle)
    except (IOError, OSError) as err:
        logging.getLogger("subtranslate").warning("Cannot keep the language heard: %s", err)


def audio_language(target=None):
    """Language of the original version, for the results (canonical code), or None when unknown.

    The track being played; when it is already in ``target`` (a dubbed version), the language of the
    first other track of the file, usually the original version. The track played has no language: the
    language the user said they hear (0.39.2~beta5), when not ``target``; else the work's original language
    (Wikidata, 0.39.2~beta3); else the other tracks.
    """
    found = _audio_streams()
    if found is None:
        return None
    current, streams, video = found
    if current and not (target and languages.same_language(current, target)):
        return current
    if not current:
        said = chosen_heard(video)
        if said and said != UNKNOWN and not (target and languages.same_language(said, target)):
            return said
        work = work_language()
        if work:
            return work
    for stream in streams:
        other = languages.normalize((stream or {}).get("language") or "")
        if other and not (target and languages.same_language(other, target)):
            return other
    return current or None


def heard_language():
    """The language actually heard (0.39.2~beta4, user request: Context Cards follow what is heard), or None when
    unknown. The track played; without a language (beta5): the user's answer for this video; with one audio
    track only, the release name ("TRUEFRENCH"...), else the work's original language (Wikidata); several
    tracks: unknown (the one played may be a dub). Never another track of the file."""
    found = _audio_streams()
    if found is None:
        return None
    current, streams, video = found
    if current:
        return current
    said = chosen_heard(video)
    if said:
        return None if said == UNKNOWN else said
    if len(streams) > 1:
        return None
    tagged = _release_language(video)
    if tagged:
        return None if tagged == "dubbed" else (languages.normalize(tagged) or tagged)
    return work_language()


def audio_without_language():
    """The audio track played has no language (0.39.2~beta5)."""
    found = _audio_streams()
    return found is not None and not found[0]


def heard_question_needed(video):
    """Ask the user which language they hear (0.39.2~beta5): the track played has no language, nothing found by
    itself, never answered for this video, not already asked in this Kodi session."""
    found = _audio_streams()
    if found is None or found[0] or not video:
        return False
    if chosen_heard(video) or home_window().getProperty(HEARD_ASKED_PROPERTY + video):
        return False
    return heard_language() is None


def current_audio():
    """``(index, language)`` of the audio track played, for its changes (0.39.2~beta5), or None."""
    players = jsonrpc("Player.GetActivePlayers") or []
    for player in players:
        if player.get("type") == "video":
            props = jsonrpc("Player.GetProperties", playerid=player.get("playerid"),
                            properties=["currentaudiostream"]) or {}
            stream = props.get("currentaudiostream") or {}
            return stream.get("index"), languages.normalize(stream.get("language") or "") or ""
    return None


WORK_LANGUAGE_PROPERTY = "%s.worklanguage." % ADDON_ID


def work_language(info=None):
    """Original language of the film / series being played, from Wikidata (0.39.2~beta3), or None. Asked
    only when the audio played has no language; kept for the Kodi session (the add-on and the service share
    it), except when Wikidata was not reached."""
    from .. import wikidata
    from ..http import HttpClient

    info = info if info is not None else media_info()
    is_episode = bool(info.get("show") and info.get("episode"))
    ident = info.get("imdb") or ("" if is_episode else info.get("tmdb") or "")
    if not ident:
        return None
    window = home_window()
    name = WORK_LANGUAGE_PROPERTY + ident
    known = window.getProperty(name)
    if known:
        return None if known == "-" else known
    try:
        code = wikidata.original_language(HttpClient(timeout=wikidata.TIMEOUT), info.get("imdb"),
                                          info.get("tmdb"), is_episode)
    except wikidata.NotReached as err:
        logging.getLogger("subtranslate").info("Wikidata: not reached (%s)", err)
        return None
    window.setProperty(name, code or "-")
    logging.getLogger("subtranslate").info("Audio without language: original language of %s from Wikidata: %s", ident, code or "unknown")
    return code


def kodi_download_languages():
    """Kodi settings > Player > Language > "Languages to download subtitles for", as codes."""
    value = kodi_setting("subtitles.languages") or []
    if isinstance(value, str):
        value = [v.strip() for v in value.split(",")]
    codes = []
    for name in value:
        code = languages.normalize(name) if name else None
        if code and code not in codes:
            codes.append(code)
    return codes


# -- history of translations -------------------------------------------------------
HISTORY_SIZE = 20


def _history_path():
    return os.path.join(PROFILE_DIR, "history.json")


def load_history():
    try:
        with open(_history_path(), encoding="utf-8") as handle:
            return json.load(handle)
    except (IOError, OSError, ValueError):
        return []


def add_history(video, origin, source_lang, target, engines_used, cues):
    """Remember a translation (most recent first, at most HISTORY_SIZE)."""
    import time

    from ..matching import filename_from_url

    entries = load_history()
    entries.insert(0, {"date": time.strftime("%Y-%m-%d %H:%M"), "video": filename_from_url(video) or video or "", "origin": origin or "",
                       "source": source_lang or "", "target": target or "", "engines": list(engines_used or []),
                       "cues": cues})
    try:
        if not os.path.isdir(PROFILE_DIR):
            os.makedirs(PROFILE_DIR)
        with open(_history_path(), "w", encoding="utf-8") as handle:
            json.dump(entries[:HISTORY_SIZE], handle, ensure_ascii=False, indent=1)
    except (IOError, OSError) as err:
        logging.getLogger("subtranslate").warning("Cannot write history: %s", err)


def _usage_path():
    return os.path.join(PROFILE_DIR, "usage.json")


def load_usage():
    """``{"2026-11": {"Google Translate": 123456, ...}, ...}``."""
    try:
        with open(_usage_path(), encoding="utf-8") as handle:
            return json.load(handle)
    except (IOError, OSError, ValueError):
        return {}


def add_usage(usage):
    """Add the characters sent to each engine to the current month."""
    import time

    if not usage:
        return
    data = load_usage()
    month = data.setdefault(time.strftime("%Y-%m"), {})
    for engine_name, chars in usage.items():
        month[engine_name] = month.get(engine_name, 0) + int(chars)
    for key in sorted(data)[:-12]:  # keep one year
        del data[key]
    try:
        if not os.path.isdir(PROFILE_DIR):
            os.makedirs(PROFILE_DIR)
        with open(_usage_path(), "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=1)
    except (IOError, OSError) as err:
        logging.getLogger("subtranslate").warning("Cannot write usage: %s", err)


def colored(text, color):
    """Kodi label colour markup."""
    return "[COLOR %s]%s[/COLOR]" % (color, text) if color else text


TWIN_SOURCE = ("OS", "FF00FF00")  # lime


def source_name(provider, twin=""):
    """``(name, colour)`` shown for the source of a result: its own, or ``TWIN_SOURCE`` for a subtitle found on
    OpenSubtitles.org and on OpenSubtitles.com (``twin``: the ref of the copy kept aside)."""
    return TWIN_SOURCE if twin else (provider.name, provider.color)


def finished_message(source_lang, target, origin, engines_used):
    """"Translated English -> French (Addic7ed · release) with Gemini"."""
    return tr(32325, lang_name(source_lang) if source_lang else "?", lang_name(target), origin or "?",
              ", ".join(engines_used or []) or "cache")


IN_SERVICE = False  # set by the background service (it alone shows the message box)


def _box_style():
    try:
        return xbmcaddon.Addon(ADDON_ID).getSettingString("message_style") != "notify"
    except Exception:
        return True


# 0.40.1~beta1 (user report): Kodi's windows and menus that can be over the video (Estuary: the subtitle menu of the
# player, then the subtitle window): the add-on's box (a modal dialog taking the keys) waits until they are closed.
OVER_PLAYER = ("videoosd", "osdsubtitlesettings", "osdaudiosettings", "osdvideosettings", "osdcmssettings",
               "subtitlesearch", "fullscreeninfo", "playerprocessinfo", "videobookmarks", "contextmenu",
               "selectdialog", "yesnodialog", "okdialog", "progressdialog", "pvrosdchannels", "pvrosdguide")
OVER_PLAYER_CONDITION = " | ".join("Window.IsVisible(%s)" % name for name in OVER_PLAYER)


def player_alone():
    """The video is shown full screen with no other window or menu of Kodi over it."""
    try:
        return bool(xbmc.getCondVisibility("Window.IsActive(fullscreenvideo)")) and \
            not xbmc.getCondVisibility(OVER_PLAYER_CONDITION) and not xbmc.getCondVisibility("Window.IsActive(10153)")
    except Exception:
        return False


def notify(message, error=False, time_ms=5000, transient=False, in_box=False):
    """A message: during video playback in the add-on's box by default (beta11: some skins, such as Arctic Zephyr
    Rounded, hide Kodi's notifications during playback), else a Kodi notification. ``time_ms`` 0: kept until
    replaced or closed (box only).

    0.40.2~beta1 (user request: Kodi's notifications kept to a minimum during playback): with the box style, a
    message that cannot be shown in the box right now (the subtitle window or a menu over the video, a box waiting
    for OK) waits for it (the last 3, for 2 minutes), never a Kodi notification; ``transient`` (progress) is
    dropped instead. Kodi's notification: nothing playing, the "Kodi notification" style, or no service."""
    try:
        playing = xbmc.Player().isPlayingVideo()
    except Exception:
        playing = False
    # 0.40.4~beta6 (user request): ``in_box`` (sync by ear, translation, bilingual, sources, Context Cards): during
    # playback in the box whatever the message style; a Kodi notification only when no video plays.
    if playing and (in_box or _box_style()):
        seconds = (time_ms or 0) / 1000.0
        if IN_SERVICE:
            from .toast import TOAST

            if player_alone() and TOAST.say(message, seconds):
                return
            if transient or TOAST.queue(message, seconds):
                return
        elif service_running():
            notify_service("message", {"text": message, "seconds": seconds, "transient": bool(transient)})
            return
    icon = xbmcgui.NOTIFICATION_ERROR if error else ADDON_ICON
    xbmcgui.Dialog().notification(ADDON_NAME, message, icon, time_ms or 5000)


def watch_model(engine):
    """When the saved model of an AI service disappears and another one takes over (0.31.0): the setting
    becomes "auto" (the best model of the service's list, until the user chooses one) and the user is
    told once."""
    service = engines.catalog.get(getattr(engine, "id", ""))
    if service is None or not hasattr(engine, "on_model_change"):
        return engine

    def changed(_engine, old, new):
        logging.getLogger("subtranslate").info("%s: model %s not available, automatic choice: %s", service.id, old, new)
        _set(ADDON, "String", service.prefix + "_model", "auto")
        notify(tr(33221, tr(service.strings[0]), old, new), time_ms=8000)

    engine.on_model_change = changed
    return engine

